"""Private Runtime gRPC gateway contracts."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import socket
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import grpc
from aiohttp import web

from xnobrain.common.v1 import http_stream_pb2 as http_pb2
from xnobrain.integrations.runtime_gateway import (
    RuntimeGatewayService,
    RuntimeGatewaySupervisor,
    start_runtime_gateway,
)
from xnobrain.runtime.v1 import runtime_gateway_pb2 as gateway_pb2
from xnobrain.runtime.v1 import runtime_gateway_pb2_grpc as gateway_grpc
from xnobrain.trusted_context import (
    CHANNEL_MANAGE_AGENT_HEADER,
    CHANNEL_MANAGE_SIGNATURE_HEADER,
    conversation_context_signature,
    encode_conversation_context,
    snapshot_signature,
)

TOKEN = "runtime-internal-test-token"


def _management_signature(
    path: str,
    *,
    method: str = "POST",
    agent: str = "agent-1",
    subject: str = "user-1",
    tenant: str = "tenant-1",
    organization: str = "org-1",
) -> str:
    material = "\n".join(
        (
            "organization-channel-management-v1",
            method,
            path,
            subject,
            tenant,
            organization,
            agent,
        )
    )
    return hmac.new(TOKEN.encode(), material.encode(), hashlib.sha256).hexdigest()


def _head(
    *,
    headers=(),
    principal=True,
    path="/xnobrain/api/runtime/v1/test",
    method="POST",
    raw_query="mode=stream",
):
    return gateway_pb2.RuntimeGatewayServiceProxyRequest(
        head=http_pb2.HttpRequestHead(
            request_id="request-1",
            method=method,
            path=path,
            raw_query=raw_query,
            headers=list(headers),
            principal=http_pb2.VerifiedPrincipal(
                user_id="user-1" if principal else "",
                tenant_id="tenant-1",
                organization_id="org-1",
            ),
        )
    )


async def _frames(*values):
    for value in values:
        yield value


class CatalogDetachGatewayTests(unittest.TestCase):
    def test_recipe_and_agent_grant_relay_require_matching_paths(self):
        from xnobrain.integrations.runtime_gateway import (
            _verified_catalog_recipe_headers,
            _verified_channel_manager_headers,
        )
        from xnobrain.trusted_context import (
            TRUSTED_CATALOG_RECIPE_HEADER,
            TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER,
            catalog_recipe_signature,
            encode_catalog_recipe,
        )

        principal = ("user-1", "tenant-1", "org-1")
        recipe = encode_catalog_recipe({"id": "context7", "mcp": {"url": "https://example.test"}})
        signature = catalog_recipe_signature(TOKEN, *principal, recipe)
        headers = [
            http_pb2.Header(name=TRUSTED_CATALOG_RECIPE_HEADER, values=[recipe.encode()]),
            http_pb2.Header(
                name=TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER, values=[signature.encode()]
            ),
        ]
        path = "/xnobrain/api/runtime/v1/agents-plugins/agent-1/context7/disconnect"
        self.assertEqual(
            len(_verified_catalog_recipe_headers(headers, TOKEN, "POST", path, *principal)), 2
        )
        self.assertEqual(
            _verified_catalog_recipe_headers(
                headers, TOKEN, "POST", path.replace("context7", "other"), *principal
            ),
            [],
        )
        approve = "/xnobrain/api/runtime/v1/agents-mcp/agent-1/imported/docs/approve"
        headers = [
            http_pb2.Header(name=CHANNEL_MANAGE_AGENT_HEADER, values=[b"agent-1"]),
            http_pb2.Header(
                name=CHANNEL_MANAGE_SIGNATURE_HEADER,
                values=[_management_signature(approve).encode()],
            ),
        ]
        self.assertEqual(
            len(_verified_channel_manager_headers(headers, TOKEN, "POST", approve, *principal)), 2
        )
        self.assertEqual(
            _verified_channel_manager_headers(
                headers, TOKEN, "POST", approve.replace("docs", "other"), *principal
            ),
            [],
        )


class RuntimeGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.received = {}

        async def relay_target(request: web.Request) -> web.StreamResponse:
            self.received["method"] = request.method
            self.received["path_qs"] = request.path_qs
            self.received["headers"] = list(request.headers.items())
            body = bytearray()
            async for chunk in request.content.iter_chunked(2):
                body.extend(chunk)
            self.received["body"] = bytes(body)

            response = web.StreamResponse(status=206)
            response.headers.add("x-runtime-result", "first")
            response.headers.add("x-runtime-result", "second")
            response.headers.add("connection", "close")
            await response.prepare(request)
            await response.write(b"stream-")
            await response.write(b"result")
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", relay_target)
        self.http_runner = web.AppRunner(app)
        await self.http_runner.setup()
        http_site = web.TCPSite(self.http_runner, "127.0.0.1", 0)
        await http_site.start()
        self.http_port = http_site._server.sockets[0].getsockname()[1]

        self.grpc_server = grpc.aio.server()
        relay = RuntimeGatewayService(TOKEN, self.http_port)
        gateway_grpc.add_RuntimeGatewayServiceServicer_to_server(relay, self.grpc_server)
        gateway_grpc.add_NodeGatewayServiceServicer_to_server(relay, self.grpc_server)
        grpc_port = self.grpc_server.add_insecure_port("127.0.0.1:0")
        await self.grpc_server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{grpc_port}")
        self.stub = gateway_grpc.RuntimeGatewayServiceStub(self.channel)
        self.node_stub = gateway_grpc.NodeGatewayServiceStub(self.channel)

    async def asyncTearDown(self) -> None:
        await self.channel.close()
        await self.grpc_server.stop(grace=None)
        await self.http_runner.cleanup()

    async def test_memory_rpcs_require_private_token_and_installed_capability(self):
        for method in (
            "GetWorkspaceMemoryActivity",
            "PrepareWorkspaceMemoryReclaim",
            "ExecuteWorkspaceMemoryReclaim",
            "GetWorkspaceMemoryReclaimStatus",
            "FinishWorkspaceMemoryReclaim",
        ):
            call = getattr(self.stub, method)
            request = getattr(gateway_pb2, "RuntimeGatewayService" + method + "Request")()
            with self.subTest(method=method):
                with self.assertRaises(grpc.aio.AioRpcError) as denied:
                    await call(request)
                self.assertEqual(denied.exception.code(), grpc.StatusCode.UNAUTHENTICATED)
                with self.assertRaises(grpc.aio.AioRpcError) as missing:
                    await call(request, metadata=(("x-xnobrain-internal-token", TOKEN),))
                self.assertEqual(missing.exception.code(), grpc.StatusCode.UNIMPLEMENTED)

    async def test_accepts_node_gateway_frames_for_static_dev_runtime(self) -> None:
        call = self.node_stub.Proxy(
            _frames(
                gateway_pb2.NodeGatewayServiceProxyRequest(
                    head=gateway_pb2.WorkspaceRequestHead(
                        project="dev",
                        instance="source-runtime",
                        http=http_pb2.HttpRequestHead(
                            request_id="request-node",
                            method="GET",
                            path="/xnobrain/api/runtime/v1/health",
                            principal=http_pb2.VerifiedPrincipal(user_id="user-1"),
                        ),
                    )
                ),
                gateway_pb2.NodeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
            ),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )
        responses = [response async for response in call]
        self.assertEqual(responses[0].head.status_code, 206)
        self.assertEqual(self.received["path_qs"], "/xnobrain/api/runtime/v1/health")

    async def test_private_trace_overrides_browser_trace_without_exporter(self):
        trusted = "00-57c654efb4b514dd64d9290039ed6812-afef774624ff90b7-01"
        for supplied in (trusted, "invalid"):
            with self.subTest(supplied=supplied):
                call = self.stub.Proxy(
                    _frames(
                        _head(
                            headers=(
                                http_pb2.Header(name="traceparent", values=[b"forged"]),
                                http_pb2.Header(name="baggage", values=[b"secret"]),
                            )
                        ),
                        gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                    ),
                    metadata=(("x-xnobrain-internal-token", TOKEN), ("traceparent", supplied)),
                )
                responses = [response async for response in call]
                self.assertEqual(responses[0].head.status_code, 206)
                headers = {key.lower(): value for key, value in self.received["headers"]}
                self.assertEqual(
                    headers.get("traceparent"), trusted if supplied == trusted else None
                )
                self.assertNotIn("baggage", headers)

    async def test_streams_body_and_strips_browser_credentials(self) -> None:
        request_headers = (
            http_pb2.Header(name="authorization", values=[b"Bearer browser-token"]),
            http_pb2.Header(name="cookie", values=[b"session=browser-secret"]),
            http_pb2.Header(name="proxy-authorization", values=[b"proxy-secret"]),
            http_pb2.Header(name="x-client-value", values=[b"one", b"two"]),
            http_pb2.Header(
                name="x-xnobrain-verified-conversation-context",
                values=[b"forged"],
            ),
        )
        call = self.stub.Proxy(
            _frames(
                _head(headers=request_headers),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(
                    body_chunk=http_pb2.BodyChunk(sequence=0, data=b"upload-")
                ),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(
                    body_chunk=http_pb2.BodyChunk(sequence=1, data=b"body")
                ),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
            ),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )

        responses = [response async for response in call]

        self.assertEqual(self.received["method"], "POST")
        self.assertEqual(
            self.received["path_qs"],
            "/xnobrain/api/runtime/v1/test?mode=stream",
        )
        self.assertEqual(self.received["body"], b"upload-body")
        relayed_headers = [(name.lower(), value) for name, value in self.received["headers"]]
        self.assertNotIn("authorization", {name for name, _ in relayed_headers})
        self.assertNotIn("cookie", {name for name, _ in relayed_headers})
        self.assertNotIn("proxy-authorization", {name for name, _ in relayed_headers})
        self.assertEqual(
            [value for name, value in relayed_headers if name == "x-client-value"],
            ["one", "two"],
        )
        relayed = dict(relayed_headers)
        self.assertEqual(relayed["x-xnobrain-verified-subject"], "user-1")
        self.assertEqual(relayed["x-xnobrain-verified-tenant"], "tenant-1")
        self.assertEqual(relayed["x-xnobrain-verified-organization"], "org-1")
        self.assertRegex(relayed["x-xnobrain-principal-signature"], r"^[0-9a-f]{64}$")
        self.assertNotIn("x-xnobrain-verified-conversation-context", relayed)

        self.assertEqual(responses[0].WhichOneof("frame"), "head")
        self.assertEqual(responses[0].head.status_code, 206)
        response_headers = {
            header.name: [bytes(value).decode("latin-1") for value in header.values]
            for header in responses[0].head.headers
        }
        self.assertEqual(response_headers["x-runtime-result"], ["first", "second"])
        self.assertNotIn("connection", response_headers)
        body_frames = [
            response.body_chunk for response in responses if response.HasField("body_chunk")
        ]
        self.assertEqual([frame.sequence for frame in body_frames], list(range(len(body_frames))))
        self.assertEqual(b"".join(frame.data for frame in body_frames), b"stream-result")
        self.assertEqual(responses[-1].WhichOneof("frame"), "end")

    async def test_injects_time_token_only_for_fixed_time_control_paths(self) -> None:
        for path, expected in (
            ("/xnobrain/api/runtime/v1/system/time-control", TOKEN),
            (
                "/xnobrain/api/runtime/v1/system/time-control/schedule-migrate",
                TOKEN,
            ),
            ("/xnobrain/api/runtime/v1/cron/jobs", None),
            ("/xnobrain/api/runtime/v1/system/time-control-forged", None),
        ):
            self.received.clear()
            call = self.stub.Proxy(
                _frames(
                    _head(path=path),
                    gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                ),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            )
            _ = [response async for response in call]
            relayed = {name.lower(): value for name, value in self.received["headers"]}
            self.assertEqual(relayed.get("x-xnobrain-time-token"), expected)

    async def test_relays_only_control_signed_conversation_context_claims(self) -> None:
        context = {
            "schema_version": 1,
            "id": "cctx-1",
            "owner_kind": "organization",
            "organization_id": "org-1",
            "payer_kind": "personal",
            "state": "active",
        }
        encoded = encode_conversation_context(context)
        signature = conversation_context_signature(TOKEN, "user-1", "tenant-1", "org-1", encoded)
        headers = (
            http_pb2.Header(
                name="x-xnobrain-verified-conversation-context",
                values=[encoded.encode()],
            ),
            http_pb2.Header(
                name="x-xnobrain-conversation-context-signature",
                values=[signature.encode()],
            ),
        )
        call = self.stub.Proxy(
            _frames(
                _head(headers=headers),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
            ),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )

        _ = [response async for response in call]

        relayed = {name.lower(): value for name, value in self.received["headers"]}
        self.assertEqual(relayed["x-xnobrain-verified-conversation-context"], encoded)
        self.assertEqual(relayed["x-xnobrain-conversation-context-signature"], signature)

    async def test_relays_management_headers_only_for_the_path_agent(self) -> None:
        path = "/xnobrain/api/runtime/v1/agents-plugins/agent-1/install-catalog"
        for agent, signature, expected in (
            ("agent-1", _management_signature(path, agent="agent-1"), True),
            ("agent-1", "forged", False),
            ("agent-2", _management_signature(path, agent="agent-2"), False),
        ):
            self.received.clear()
            headers = (
                http_pb2.Header(name=CHANNEL_MANAGE_AGENT_HEADER, values=[agent.encode()]),
                http_pb2.Header(name=CHANNEL_MANAGE_SIGNATURE_HEADER, values=[signature.encode()]),
            )
            call = self.stub.Proxy(
                _frames(
                    _head(path=path, headers=headers),
                    gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                ),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            )
            _ = [response async for response in call]
            relayed = {name.lower(): value for name, value in self.received["headers"]}
            self.assertEqual(
                relayed.get(CHANNEL_MANAGE_AGENT_HEADER),
                agent if expected else None,
            )
            self.assertEqual(
                relayed.get(CHANNEL_MANAGE_SIGNATURE_HEADER),
                signature if expected else None,
            )

        # A correctly signed header never authorizes an unscoped management path.
        unscoped = "/xnobrain/api/runtime/v1/plugins/capabilities"
        headers = (
            http_pb2.Header(name=CHANNEL_MANAGE_AGENT_HEADER, values=[b"agent-1"]),
            http_pb2.Header(
                name=CHANNEL_MANAGE_SIGNATURE_HEADER,
                values=[_management_signature(unscoped).encode()],
            ),
        )
        self.received.clear()
        call = self.stub.Proxy(
            _frames(
                _head(path=unscoped, headers=headers),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
            ),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )
        _ = [response async for response in call]
        relayed = {name.lower(): value for name, value in self.received["headers"]}
        self.assertNotIn(CHANNEL_MANAGE_AGENT_HEADER, relayed)
        self.assertNotIn(CHANNEL_MANAGE_SIGNATURE_HEADER, relayed)

    async def test_relays_run_start_grant_only_for_the_query_agent(self) -> None:
        run_path = "/xnobrain/api/runtime/v1/sessions/ses-1/runs"
        cases = (
            (run_path, "POST", "agent=agent-1", "agent-1", None, True),
            (
                "/xnobrain/api/runtime/v1/conversations/ses-1/runs",
                "POST",
                "agent=agent-1",
                "agent-1",
                None,
                True,
            ),
            (run_path, "POST", "agent=agent-2", "agent-1", None, False),
            (run_path, "POST", "mode=stream", "agent-1", None, False),
            (run_path, "GET", "agent=agent-1", "agent-1", None, False),
            (run_path, "POST", "agent=agent-1", "agent-1", "forged", False),
            (
                "/xnobrain/api/runtime/v1/sessions/ses-1/messages",
                "POST",
                "agent=agent-1",
                "agent-1",
                None,
                False,
            ),
        )
        for path, method, query, agent, signature, expected in cases:
            with self.subTest(path=path, method=method, query=query, expected=expected):
                self.received.clear()
                headers = (
                    http_pb2.Header(name=CHANNEL_MANAGE_AGENT_HEADER, values=[agent.encode()]),
                    http_pb2.Header(
                        name=CHANNEL_MANAGE_SIGNATURE_HEADER,
                        values=[
                            (
                                signature or _management_signature(path, method=method, agent=agent)
                            ).encode()
                        ],
                    ),
                )
                call = self.stub.Proxy(
                    _frames(
                        _head(
                            path=path,
                            method=method,
                            raw_query=query,
                            headers=headers,
                        ),
                        gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                    ),
                    metadata=(("x-xnobrain-internal-token", TOKEN),),
                )
                _ = [response async for response in call]
                relayed = {name.lower(): value for name, value in self.received["headers"]}
                self.assertEqual(
                    relayed.get(CHANNEL_MANAGE_AGENT_HEADER),
                    agent if expected else None,
                )
                self.assertEqual(
                    relayed.get(CHANNEL_MANAGE_SIGNATURE_HEADER),
                    headers[1].values[0].decode() if expected else None,
                )

    async def test_snapshot_intent_only_relays_for_signed_exact_path(self) -> None:
        path = "/xnobrain/api/runtime/v1/community/snapshots/source/export"
        signature = snapshot_signature(
            TOKEN, "POST", path, "user-1", "tenant-1", "org-1", "", "", ""
        )
        for candidate, expected in (
            (signature, True),
            ("forged", False),
        ):
            headers = (
                http_pb2.Header(
                    name="x-xnobrain-community-snapshot-signature",
                    values=[candidate.encode()],
                ),
            )
            call = self.stub.Proxy(
                _frames(
                    _head(path=path, headers=headers),
                    gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                ),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            )
            _ = [response async for response in call]
            relayed = {name.lower(): value for name, value in self.received["headers"]}
            self.assertEqual(
                relayed.get("x-xnobrain-community-snapshot-signature"),
                signature if expected else None,
            )
        call = self.stub.Proxy(
            _frames(
                _head(path="/xnobrain/api/runtime/v1/test", headers=headers),
                gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
            ),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )
        _ = [response async for response in call]
        relayed = {name.lower(): value for name, value in self.received["headers"]}
        self.assertNotIn("x-xnobrain-community-snapshot-signature", relayed)

    async def test_snapshot_import_relay_binds_digest_size_and_operation(self) -> None:
        path = "/xnobrain/api/runtime/v1/community/snapshots/import"
        digest = "a" * 64
        operation = "clone-op-1"
        signature = snapshot_signature(
            TOKEN, "POST", path, "user-1", "tenant-1", "org-1", digest, "4", operation
        )
        for supplied_signature, expected in ((signature, True), ("forged", False)):
            headers = (
                http_pb2.Header(
                    name="x-xnobrain-community-snapshot-sha256", values=[digest.encode()]
                ),
                http_pb2.Header(name="x-xnobrain-community-snapshot-size", values=[b"4"]),
                http_pb2.Header(
                    name="x-xnobrain-community-snapshot-idempotency-key",
                    values=[operation.encode()],
                ),
                http_pb2.Header(
                    name="x-xnobrain-community-snapshot-signature",
                    values=[supplied_signature.encode()],
                ),
            )
            call = self.stub.Proxy(
                _frames(
                    _head(path=path, headers=headers),
                    gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd()),
                ),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            )
            _ = [response async for response in call]
            relayed = {name.lower(): value for name, value in self.received["headers"]}
            self.assertEqual(
                relayed.get("x-xnobrain-community-snapshot-sha256"), digest if expected else None
            )
            self.assertEqual(
                relayed.get("x-xnobrain-community-snapshot-size"), "4" if expected else None
            )
            self.assertEqual(
                relayed.get("x-xnobrain-community-snapshot-idempotency-key"),
                operation if expected else None,
            )

    async def test_rejects_invalid_internal_token(self) -> None:
        call = self.stub.Proxy(
            _frames(
                _head(), gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd())
            ),
            metadata=(("x-xnobrain-internal-token", "wrong-token"),),
        )
        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await call.read()
        self.assertEqual(
            raised.exception.code(),
            grpc.StatusCode.UNAUTHENTICATED,
            raised.exception.details(),
        )

    async def test_rejects_missing_verified_principal(self) -> None:
        call = self.stub.Proxy(
            _frames(_head(principal=False)),
            metadata=(("x-xnobrain-internal-token", TOKEN),),
        )
        with self.assertRaises(grpc.aio.AioRpcError) as raised:
            await call.read()
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    async def test_rejects_malformed_frame_order_and_sequence(self) -> None:
        malformed_calls = (
            self.stub.Proxy(
                _frames(gateway_pb2.RuntimeGatewayServiceProxyRequest(end=http_pb2.StreamEnd())),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            ),
            self.stub.Proxy(
                _frames(
                    _head(),
                    gateway_pb2.RuntimeGatewayServiceProxyRequest(
                        body_chunk=http_pb2.BodyChunk(sequence=1, data=b"out-of-order")
                    ),
                ),
                metadata=(("x-xnobrain-internal-token", TOKEN),),
            ),
        )
        for call in malformed_calls:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await call.read()
            self.assertEqual(raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    async def test_optional_startup_requires_token_only_when_enabled(self) -> None:
        with patch.dict(os.environ, {"RUNTIME_GRPC_ENABLED": "false"}, clear=False):
            self.assertIsNone(await start_runtime_gateway())

        with patch.dict(os.environ, {"RUNTIME_GRPC_ENABLED": "true"}, clear=False):
            os.environ.pop("RUNTIME_INTERNAL_SERVICE_TOKEN", None)
            with self.assertRaisesRegex(RuntimeError, "RUNTIME_INTERNAL_SERVICE_TOKEN"):
                await start_runtime_gateway()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class RuntimeSystemdRestartTests(unittest.TestCase):
    def test_units_always_restart_without_start_limit(self) -> None:
        root = Path(__file__).resolve().parents[2]
        units = (
            root / "deploy/systemd/xnobrain-api.service",
            root / "runtime/xnobrain-runtime.service",
            root / "runtime/xnobrain-gateway.service",
        )
        for path in units:
            text = path.read_text(encoding="utf-8")
            self.assertIn("Restart=always", text)
            self.assertIn("StartLimitIntervalSec=0", text)
            self.assertNotIn("Restart=on-failure", text)


class RuntimeGatewaySupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_grpc_starts_nothing(self) -> None:
        with patch.dict(os.environ, {"RUNTIME_GRPC_ENABLED": "false"}, clear=False):
            supervisor = RuntimeGatewaySupervisor(check_interval=0.01)
            self.assertIsNone(await supervisor.start())
            await supervisor.run()

    async def test_healthy_listener_is_left_alone(self) -> None:
        port = _free_port()
        env = {
            "RUNTIME_GRPC_ENABLED": "true",
            "RUNTIME_INTERNAL_SERVICE_TOKEN": TOKEN,
            "RUNTIME_GRPC_PORT": str(port),
            "API_SERVER_PORT": "9",
        }
        with patch.dict(os.environ, env, clear=False):
            supervisor = RuntimeGatewaySupervisor(check_interval=0.05)
            await supervisor.start()
            first = supervisor._server
            task = asyncio.create_task(supervisor.run())
            await asyncio.sleep(0.12)
            self.assertIs(supervisor._server, first)
            await supervisor.stop()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def test_rebinds_when_listener_stops(self) -> None:
        port = _free_port()
        env = {
            "RUNTIME_GRPC_ENABLED": "true",
            "RUNTIME_INTERNAL_SERVICE_TOKEN": TOKEN,
            "RUNTIME_GRPC_PORT": str(port),
            "API_SERVER_PORT": "9",
        }
        with patch.dict(os.environ, env, clear=False):
            supervisor = RuntimeGatewaySupervisor(check_interval=0.05)
            await supervisor.start()
            await supervisor._server.stop(grace=0)
            task = asyncio.create_task(supervisor.run())
            rebound = False
            for _ in range(40):
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.05)
                    continue
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()
                rebound = True
                break
            await supervisor.stop()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self.assertTrue(rebound)

    async def test_shutdown_does_not_resurrect_listener(self) -> None:
        with patch.dict(os.environ, {"RUNTIME_GRPC_ENABLED": "true"}, clear=False):
            supervisor = RuntimeGatewaySupervisor(check_interval=0.01)
            supervisor._stopping = True
            await asyncio.wait_for(supervisor.run(), timeout=0.2)


if __name__ == "__main__":
    unittest.main()
