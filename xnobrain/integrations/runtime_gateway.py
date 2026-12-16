"""Private streaming gRPC adapter for Control/node-gateway Runtime traffic."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import suppress

import aiohttp
import grpc

from xnobrain.common.v1 import http_stream_pb2 as http_pb2
from xnobrain.runtime.v1 import runtime_gateway_pb2 as gateway_pb2
from xnobrain.runtime.v1 import runtime_gateway_pb2_grpc as gateway_grpc
from xnobrain.trusted_context import (
    CHANNEL_MANAGE_AGENT_HEADER,
    CHANNEL_MANAGE_SIGNATURE_HEADER,
    CONTROL_EXECUTION_ORG_HEADER,
    CONTROL_EXECUTION_SIGNATURE_HEADER,
    SNAPSHOT_OPERATION_HEADER,
    SNAPSHOT_SHA_HEADER,
    SNAPSHOT_SIGNATURE_HEADER,
    SNAPSHOT_SIZE_HEADER,
    TRUSTED_CATALOG_RECIPE_HEADER,
    TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER,
    TRUSTED_CONVERSATION_CONTEXT_HEADER,
    TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER,
    TRUSTED_IDENTITY_HEADERS,
    TRUSTED_NATIVE_PROVIDER_INTENT_HEADER,
    TRUSTED_NATIVE_PROVIDER_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    agent_management_path_agent,
    decode_verified_catalog_recipe,
    decode_verified_conversation_context,
    decode_verified_native_provider_intent,
    principal_signature,
    run_start_agent,
    snapshot_intent,
    snapshot_signature,
    verify_channel_manager,
    verify_control_execution_org,
)
from xnobrain.upload_timing import UploadTiming, relay_trace_headers

_MAX_CHUNK_BYTES = 64 * 1024
_METHOD_RE = re.compile(r"^[A-Z][A-Z0-9_-]{0,31}$")
_FORBIDDEN_REQUEST_HEADERS = {
    "authorization",
    "cookie",
    "host",
    "proxy-authorization",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "traceparent",
    "tracestate",
    "baggage",
}
_FORBIDDEN_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
}


def _metadata_value(context: grpc.aio.ServicerContext, name: str) -> str:
    lowered = name.lower()
    for item in context.invocation_metadata():
        if item.key.lower() == lowered:
            return str(item.value)
    return ""


def _request_headers(values) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for header in values:
        name = str(header.name or "").strip().lower()
        if (
            not name
            or name in _FORBIDDEN_REQUEST_HEADERS
            or name in TRUSTED_IDENTITY_HEADERS
            or name
            in {
                SNAPSHOT_SHA_HEADER,
                SNAPSHOT_SIZE_HEADER,
                SNAPSHOT_OPERATION_HEADER,
                SNAPSHOT_SIGNATURE_HEADER,
            }
        ):
            continue
        for value in header.values:
            result.append((name, bytes(value).decode("latin-1")))
    return result


def _verified_context_headers(
    values,
    token: str,
    subject: str,
    tenant_id: str,
    organization_id: str,
) -> list[tuple[str, str]]:
    """Relay only ownership claims signed by the authenticated Control facade."""
    captured: dict[str, list[str]] = {}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name not in {
            TRUSTED_CONVERSATION_CONTEXT_HEADER,
            TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER,
        }:
            continue
        captured.setdefault(name, []).extend(
            bytes(value).decode("latin-1") for value in header.values
        )
    contexts = captured.get(TRUSTED_CONVERSATION_CONTEXT_HEADER, [])
    signatures = captured.get(TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER, [])
    if len(contexts) != 1 or len(signatures) != 1:
        return []
    encoded_context = contexts[0].strip()
    signature = signatures[0].strip()
    verified = decode_verified_conversation_context(
        token,
        subject,
        tenant_id,
        organization_id,
        encoded_context,
        signature,
    )
    if verified is None:
        return []
    return [
        (TRUSTED_CONVERSATION_CONTEXT_HEADER, encoded_context),
        (TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER, signature),
    ]


def _verified_catalog_recipe_headers(
    values,
    token: str,
    method: str,
    path: str,
    subject: str,
    tenant_id: str,
    organization_id: str,
) -> list[tuple[str, str]]:
    """Relay verified recipes only for installs and matching catalog detaches."""
    route = re.fullmatch(
        r"/xnobrain/api/runtime/v1/"
        r"(?:agents-plugins/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/"
        r"(?:install-catalog|([A-Za-z0-9][A-Za-z0-9._-]{0,127})/disconnect)"
        r"|agents-integrations/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/operations)",
        path,
    )
    if method != "POST" or not route or ".." in path:
        return []
    captured: dict[str, list[str]] = {}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name not in {
            TRUSTED_CATALOG_RECIPE_HEADER,
            TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER,
        }:
            continue
        captured.setdefault(name, []).extend(
            bytes(value).decode("latin-1") for value in header.values
        )
    recipes = captured.get(TRUSTED_CATALOG_RECIPE_HEADER, [])
    signatures = captured.get(TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER, [])
    if len(recipes) != 1 or len(signatures) != 1:
        return []
    encoded_recipe = recipes[0].strip()
    signature = signatures[0].strip()
    verified = decode_verified_catalog_recipe(
        token,
        subject,
        tenant_id,
        organization_id,
        encoded_recipe,
        signature,
    )
    if verified is None or (route[1] is not None and verified.get("id") != route[1]):
        return []
    return [
        (TRUSTED_CATALOG_RECIPE_HEADER, encoded_recipe),
        (TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER, signature),
    ]


def _verified_native_provider_intent_headers(
    values,
    token: str,
    method: str,
    path: str,
    subject: str,
    tenant_id: str,
    organization_id: str,
) -> list[tuple[str, str]]:
    """Relay only a signed package intent for the exact install/update route."""
    if method != "POST" or not path.startswith(
        "/xnobrain/api/runtime/v1/agents-extension-operations/"
    ):
        return []
    captured: dict[str, list[str]] = {}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name not in {
            TRUSTED_NATIVE_PROVIDER_INTENT_HEADER,
            TRUSTED_NATIVE_PROVIDER_SIGNATURE_HEADER,
        }:
            continue
        captured.setdefault(name, []).extend(
            bytes(value).decode("latin-1") for value in header.values
        )
    intents = captured.get(TRUSTED_NATIVE_PROVIDER_INTENT_HEADER, [])
    signatures = captured.get(TRUSTED_NATIVE_PROVIDER_SIGNATURE_HEADER, [])
    if len(intents) != 1 or len(signatures) != 1:
        return []
    encoded_intent = intents[0].strip()
    signature = signatures[0].strip()
    verified = decode_verified_native_provider_intent(
        token,
        method,
        path,
        subject,
        tenant_id,
        organization_id,
        encoded_intent,
        signature,
    )
    if verified is None:
        return []
    return [
        (TRUSTED_NATIVE_PROVIDER_INTENT_HEADER, encoded_intent),
        (TRUSTED_NATIVE_PROVIDER_SIGNATURE_HEADER, signature),
    ]


def _verified_channel_manager_headers(
    values,
    token: str,
    method: str,
    path: str,
    subject: str,
    tenant_id: str,
    organization_id: str,
    raw_query: str = "",
) -> list[tuple[str, str]]:
    """Relay one Control-signed management grant for the path's exact agent."""
    path_agent = agent_management_path_agent(path) or run_start_agent(path, method, raw_query)
    if not path_agent:
        return []
    captured = {CHANNEL_MANAGE_AGENT_HEADER: [], CHANNEL_MANAGE_SIGNATURE_HEADER: []}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name in captured:
            captured[name].extend(bytes(value).decode("latin-1").strip() for value in header.values)
    agents = captured[CHANNEL_MANAGE_AGENT_HEADER]
    signatures = captured[CHANNEL_MANAGE_SIGNATURE_HEADER]
    if len(agents) != 1 or len(signatures) != 1:
        return []
    if agents[0] != path_agent:
        return []
    if not verify_channel_manager(
        token, method, path, subject, tenant_id, organization_id, agents[0], signatures[0]
    ):
        return []
    return [
        (CHANNEL_MANAGE_AGENT_HEADER, agents[0]),
        (CHANNEL_MANAGE_SIGNATURE_HEADER, signatures[0]),
    ]


def _verified_control_execution_org_headers(
    values, token: str, method: str, path: str, subject: str, tenant_id: str, organization_id: str
) -> list[tuple[str, str]]:
    captured = {CONTROL_EXECUTION_ORG_HEADER: [], CONTROL_EXECUTION_SIGNATURE_HEADER: []}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name in captured:
            captured[name].extend(bytes(value).decode("latin-1").strip() for value in header.values)
    orgs = captured[CONTROL_EXECUTION_ORG_HEADER]
    signatures = captured[CONTROL_EXECUTION_SIGNATURE_HEADER]
    if len(orgs) != 1 or len(signatures) != 1:
        return []
    if not verify_control_execution_org(
        token, method, path, subject, tenant_id, organization_id, orgs[0], signatures[0]
    ):
        return []
    return [
        (CONTROL_EXECUTION_ORG_HEADER, orgs[0]),
        (CONTROL_EXECUTION_SIGNATURE_HEADER, signatures[0]),
    ]


def _verified_snapshot_headers(
    values,
    token: str,
    method: str,
    path: str,
    subject: str,
    tenant_id: str,
    organization_id: str,
) -> list[tuple[str, str]]:
    intent = snapshot_intent(method, path)
    if not intent or not token or not subject:
        return []
    names = (
        SNAPSHOT_SHA_HEADER,
        SNAPSHOT_SIZE_HEADER,
        SNAPSHOT_OPERATION_HEADER,
        SNAPSHOT_SIGNATURE_HEADER,
    )
    captured: dict[str, list[str]] = {}
    for header in values:
        name = str(header.name or "").strip().lower()
        if name in names:
            captured.setdefault(name, []).extend(
                bytes(value).decode("latin-1") for value in header.values
            )
    signatures = captured.get(SNAPSHOT_SIGNATURE_HEADER, [])
    if len(signatures) != 1 or any(len(captured.get(name, [])) > 1 for name in names):
        return []
    sha256 = next(iter(captured.get(SNAPSHOT_SHA_HEADER, [])), "")
    size = next(iter(captured.get(SNAPSHOT_SIZE_HEADER, [])), "")
    operation_id = next(iter(captured.get(SNAPSHOT_OPERATION_HEADER, [])), "")
    if intent == "export":
        if sha256 or size or operation_id:
            return []
    elif not (
        len(sha256) == 64
        and all(char in "0123456789abcdef" for char in sha256)
        and size.isdecimal()
        and str(int(size)) == size
        and operation_id
    ):
        return []
    signature = snapshot_signature(
        token, method, path, subject, tenant_id, organization_id, sha256, size, operation_id
    )
    if not hmac.compare_digest(signatures[0], signature):
        return []
    return [
        (name, value)
        for name, value in (
            (SNAPSHOT_SHA_HEADER, sha256),
            (SNAPSHOT_SIZE_HEADER, size),
            (SNAPSHOT_OPERATION_HEADER, operation_id),
            (SNAPSHOT_SIGNATURE_HEADER, signature),
        )
        if value
    ]


def _response_headers(values) -> list[http_pb2.Header]:
    grouped: dict[str, list[bytes]] = {}
    for name, value in values:
        normalized = str(name or "").strip().lower()
        if not normalized or normalized in _FORBIDDEN_RESPONSE_HEADERS:
            continue
        grouped.setdefault(normalized, []).append(str(value).encode("latin-1"))
    return [http_pb2.Header(name=name, values=items) for name, items in grouped.items()]


class RuntimeGatewayService(
    gateway_grpc.RuntimeGatewayServiceServicer,
    gateway_grpc.NodeGatewayServiceServicer,
):
    """Relay authenticated gRPC frames into the existing local HTTP app.

    The NodeGateway-compatible method lets the explicit four-container dev
    topology connect Control directly to this Runtime without an extra gateway
    process. Workspace project/instance fields are discarded at this trusted
    development boundary.
    """

    def __init__(self, token: str, http_port: int, rebalances=None, memory=None):
        self._token = token
        self._http_port = http_port
        self._rebalances = rebalances
        self._memory = memory

    async def _memory_command(self, request, context, action):
        supplied = _metadata_value(context, "x-xnobrain-internal-token")
        if not self._token or not supplied or not hmac.compare_digest(supplied, self._token):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid service identity")
        if self._memory is None:
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "memory reclaim unavailable")
        try:
            if action == "activity":
                value = self._memory.activity(request.workspace_id, request.policy)
                return gateway_pb2.WorkspaceMemoryActivity(**value)
            value = await self._memory.command(
                request.identity, action, getattr(request, "prepare_token", "")
            )
            return gateway_pb2.WorkspaceMemoryReclaimStatus(**value)
        except Exception:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "memory reclaim unavailable")

    async def GetWorkspaceMemoryActivity(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceGetWorkspaceMemoryActivityResponse(
            activity=await self._memory_command(request, context, "activity")
        )

    async def PrepareWorkspaceMemoryReclaim(self, request, context):
        return gateway_pb2.RuntimeGatewayServicePrepareWorkspaceMemoryReclaimResponse(
            status=await self._memory_command(request, context, "prepare")
        )

    async def ExecuteWorkspaceMemoryReclaim(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceExecuteWorkspaceMemoryReclaimResponse(
            status=await self._memory_command(request, context, "execute")
        )

    async def GetWorkspaceMemoryReclaimStatus(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceGetWorkspaceMemoryReclaimStatusResponse(
            status=await self._memory_command(request, context, "status")
        )

    async def FinishWorkspaceMemoryReclaim(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceFinishWorkspaceMemoryReclaimResponse(
            status=await self._memory_command(request, context, "finish")
        )

    async def _rebalance(self, request, context, action):
        supplied = _metadata_value(context, "x-xnobrain-internal-token")
        if not self._token or not supplied or not hmac.compare_digest(supplied, self._token):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid service identity")
        if self._rebalances is None:
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "workspace maintenance unavailable")
        try:
            value = await self._rebalances.command(request.identity, action)
        except Exception:
            # Exceptions can contain private storage paths; expose a fixed code.
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "workspace maintenance unavailable"
            )
        return gateway_pb2.RebalanceRuntimeStatus(**value)

    async def PrepareRebalance(self, request, context):
        return gateway_pb2.RuntimeGatewayServicePrepareRebalanceResponse(
            status=await self._rebalance(request, context, "prepare")
        )

    async def GetRebalanceStatus(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceGetRebalanceStatusResponse(
            status=await self._rebalance(request, context, "status")
        )

    async def ResumeRebalance(self, request, context):
        return gateway_pb2.RuntimeGatewayServiceResumeRebalanceResponse(
            status=await self._rebalance(request, context, "resume")
        )

    async def Proxy(self, request_iterator, context):
        try:
            first = await anext(request_iterator)
        except StopAsyncIteration:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "request head is required")
        supplied = _metadata_value(context, "x-xnobrain-internal-token")
        if not supplied or not hmac.compare_digest(supplied, self._token):
            # grpc.aio requires a bidirectional handler to read its initial
            # frame before aborting reliably. No request content is relayed
            # until this service identity check succeeds.
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "invalid internal service identity",
            )
        if first.WhichOneof("frame") != "head":
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "request head must be first")

        received_head = first.head
        head = received_head.http if hasattr(received_head, "http") else received_head
        method = str(head.method or "").strip().upper()
        path = str(head.path or "").strip()
        if not _METHOD_RE.fullmatch(method) or not path.startswith("/") or "://" in path:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid HTTP request head")
        if not str(head.principal.user_id or "").strip():
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "verified principal is required")

        trace_headers = relay_trace_headers(
            {name: _metadata_value(context, name) for name in ("traceparent", "tracestate")}
        )
        upload_match = (
            re.fullmatch(
                r"/xnobrain/api/runtime/v1/bundles/uploads/([a-f0-9]{32})/parts/([0-9]{1,10})", path
            )
            if method == "PUT"
            else None
        )
        timing = UploadTiming(
            upload_match[1] if upload_match else "",
            upload_match[2] if upload_match else "",
            trace_headers,
        )
        relay_started = time.monotonic()

        async def request_body() -> AsyncIterator[bytes]:
            body_started = time.monotonic()
            sequence = 0
            async for frame in request_iterator:
                kind = frame.WhichOneof("frame")
                if kind == "end":
                    timing.record("runtime_relay_body", body_started)
                    return
                if kind != "body_chunk":
                    await context.abort(
                        grpc.StatusCode.INVALID_ARGUMENT, "invalid request frame order"
                    )
                chunk = frame.body_chunk
                if chunk.sequence != sequence or len(chunk.data) > _MAX_CHUNK_BYTES:
                    await context.abort(
                        grpc.StatusCode.INVALID_ARGUMENT, "invalid request body chunk"
                    )
                sequence += 1
                if chunk.data:
                    yield bytes(chunk.data)
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "request end frame is required")

        target = f"http://127.0.0.1:{self._http_port}{path}"
        raw_query = str(head.raw_query or "").lstrip("?")
        if raw_query:
            target += "?" + raw_query
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10)
        relay_headers = _request_headers(head.headers)
        relay_headers.extend(trace_headers.items())
        if path == "/xnobrain/api/runtime/v1/system/time-control" or path.startswith(
            "/xnobrain/api/runtime/v1/system/time-control/"
        ):
            relay_headers.append(("x-xnobrain-time-token", self._token))
        subject = str(head.principal.user_id)
        tenant_id = str(head.principal.tenant_id or "")
        organization_id = str(head.principal.organization_id or "")
        relay_headers.extend(
            _verified_context_headers(
                head.headers,
                self._token,
                subject,
                tenant_id,
                organization_id,
            )
        )
        relay_headers.extend(
            _verified_catalog_recipe_headers(
                head.headers,
                self._token,
                method,
                path,
                subject,
                tenant_id,
                organization_id,
            )
        )
        relay_headers.extend(
            _verified_snapshot_headers(
                head.headers,
                self._token,
                method,
                path,
                subject,
                tenant_id,
                organization_id,
            )
        )
        relay_headers.extend(
            _verified_native_provider_intent_headers(
                head.headers,
                self._token,
                method,
                path,
                subject,
                tenant_id,
                organization_id,
            )
        )
        relay_headers.extend(
            _verified_channel_manager_headers(
                head.headers,
                self._token,
                method,
                path,
                subject,
                tenant_id,
                organization_id,
                raw_query,
            )
        )
        relay_headers.extend(
            _verified_control_execution_org_headers(
                head.headers, self._token, method, path, subject, tenant_id, organization_id
            )
        )
        relay_headers.extend(
            (
                (TRUSTED_SUBJECT_HEADER, subject),
                (TRUSTED_TENANT_HEADER, tenant_id),
                (TRUSTED_ORGANIZATION_HEADER, organization_id),
                (
                    TRUSTED_SIGNATURE_HEADER,
                    principal_signature(
                        self._token,
                        subject,
                        tenant_id,
                        organization_id,
                    ),
                ),
            )
        )
        async with aiohttp.ClientSession(
            timeout=timeout,
            trust_env=False,
            auto_decompress=False,
        ) as session:
            try:
                async with session.request(
                    method,
                    target,
                    headers=relay_headers,
                    data=request_body(),
                    allow_redirects=False,
                ) as response:
                    timing.record(
                        "runtime_loopback_head", relay_started, failed=response.status >= 400
                    )
                    yield gateway_pb2.RuntimeGatewayServiceProxyResponse(
                        head=http_pb2.HttpResponseHead(
                            status_code=response.status,
                            headers=_response_headers(response.headers.items()),
                        )
                    )
                    sequence = 0
                    async for data in response.content.iter_chunked(_MAX_CHUNK_BYTES):
                        yield gateway_pb2.RuntimeGatewayServiceProxyResponse(
                            body_chunk=http_pb2.BodyChunk(sequence=sequence, data=data)
                        )
                        sequence += 1
                    yield gateway_pb2.RuntimeGatewayServiceProxyResponse(end=http_pb2.StreamEnd())
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, TimeoutError):
                timing.record("runtime_loopback_head", relay_started, failed=True)
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE, "Runtime HTTP service is unavailable"
                )


_TRUE = frozenset({"1", "true", "yes", "on"})
_LOGGER = logging.getLogger(__name__)


def _grpc_enabled() -> bool:
    return os.getenv("RUNTIME_GRPC_ENABLED", "").strip().lower() in _TRUE


async def start_runtime_gateway(rebalances=None, memory=None):
    """Start the optional private gRPC listener in the FastAPI process."""
    if not _grpc_enabled():
        return None
    token = os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "RUNTIME_INTERNAL_SERVICE_TOKEN is required when Runtime gRPC is enabled"
        )
    grpc_port = int(os.getenv("RUNTIME_GRPC_PORT", "3001"))
    http_port = int(os.getenv("API_SERVER_PORT", "3000"))
    if grpc_port < 1 or grpc_port > 65535 or http_port < 1 or http_port > 65535:
        raise RuntimeError("Runtime HTTP and gRPC ports must be between 1 and 65535")

    server = grpc.aio.server(
        options=(
            ("grpc.max_receive_message_length", 128 * 1024),
            ("grpc.max_send_message_length", 128 * 1024),
        )
    )
    relay = RuntimeGatewayService(token, http_port, rebalances, memory)
    gateway_grpc.add_RuntimeGatewayServiceServicer_to_server(relay, server)
    gateway_grpc.add_NodeGatewayServiceServicer_to_server(relay, server)
    if server.add_insecure_port(f"0.0.0.0:{grpc_port}") == 0:
        raise RuntimeError("could not bind Runtime gRPC listener")
    await server.start()
    return server


class RuntimeGatewaySupervisor:
    """Rebind private gRPC while FastAPI is still up; process death is systemd."""

    def __init__(
        self,
        check_interval: float = 5.0,
        backoff_cap: float = 30.0,
        *,
        rebalances=None,
        memory=None,
    ):
        self._rebalances = rebalances
        self._memory = memory
        self._check_interval = check_interval
        self._backoff_cap = backoff_cap
        self._backoff = check_interval
        self._lock = asyncio.Lock()
        self._stopping = False
        self._server = None

    async def start(self):
        self._server = await self._start_gateway()
        return self._server

    async def _start_gateway(self):
        if self._memory is not None:
            return await start_runtime_gateway(self._rebalances, self._memory)
        if self._rebalances is not None:
            return await start_runtime_gateway(self._rebalances)
        return await start_runtime_gateway()

    async def run(self) -> None:
        if not _grpc_enabled():
            return
        while not self._stopping:
            await asyncio.sleep(self._backoff)
            if self._stopping:
                return
            if await self._accepts_connections():
                self._backoff = self._check_interval
                continue
            async with self._lock:
                if self._stopping:
                    return
                await self._rebind()

    async def stop(self) -> None:
        self._stopping = True
        async with self._lock:
            server = self._server
            self._server = None
            if server is not None:
                await server.stop(grace=5)

    async def _accepts_connections(self) -> bool:
        try:
            port = int(os.getenv("RUNTIME_GRPC_PORT", "3001"))
        except ValueError:
            return False
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            return False
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
        return True

    async def _rebind(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            with suppress(Exception):
                await server.stop(grace=1)
        try:
            self._server = await self._start_gateway()
            self._backoff = self._check_interval
            _LOGGER.warning("Runtime gRPC listener rebound")
        except Exception:
            self._backoff = min(max(self._backoff, self._check_interval) * 2, self._backoff_cap)
            _LOGGER.warning("Runtime gRPC listener rebind failed; retrying")


__all__ = [
    "RuntimeGatewayService",
    "RuntimeGatewaySupervisor",
    "start_runtime_gateway",
]
