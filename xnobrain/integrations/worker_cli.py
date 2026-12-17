"""Private CLI bootstrap for accounted one-shot and native Kanban workers.

Runs the pinned engine unchanged. Credentials are supplied only in this child's
process and scoped to its configured Router, never in argv or a profile file.
"""

import logging
import os
import sys
import threading

from ..models.project_documents import DocumentAccessError
from .accounting_context import accounting_binding, accounting_enabled, inference_accounting
from .brain_task_handoff import guard_brain_handoff
from .conversation_runner import ConversationRunnerMixin
from .project_document_access import (
    ENV_PROJECT_DOCUMENT_CONTEXT,
    deserialize_worker_context,
)
from .project_document_tools import (
    ENV_PROJECT_DOCUMENT_IPC,
    WorkerReportCollector,
    parse_worker_ipc_config,
    set_worker_collector,
    write_worker_ipc_report,
)
from .workflow_delivery_guard import (
    ENV_WORKFLOW_INVOCATION_IPC,
    ENV_WORKFLOW_INVOCATION_POLICY,
    WorkflowInvocationGuardError,
    bind_invocation_gate,
    deserialize_worker_invocation_policy,
    enforce_agent_tool_policy,
    install_handle_function_call_guard,
    parse_worker_invocation_ipc_config,
    set_process_invocation_gate,
    write_worker_invocation_ipc_report,
)
from .workflow_mcp_tools import (
    ENV_WORKFLOW_MCP_IPC,
    ENV_WORKFLOW_MCP_SCOPE,
    WorkerWorkflowMCPCollector,
    deserialize_worker_mcp_scope,
    parse_worker_mcp_ipc_config,
    set_worker_mcp_collector,
    write_worker_mcp_ipc_report,
)


def _is_auxiliary_or_mismatched_agent(agent, init_kwargs, expected_agent_id: str) -> bool:
    """Return True when an AIAgent is an auxiliary/subagent or carries another agent identity."""
    if init_kwargs.get("side_agent") or getattr(agent, "side_agent", False):
        return True
    platform = str(init_kwargs.get("platform") or getattr(agent, "platform", "") or "").strip()
    if platform.lower() == "subagent":
        return True
    if init_kwargs.get("parent_session_id") or getattr(agent, "parent_session_id", None):
        return True
    if int(getattr(agent, "_delegate_depth", 0) or 0) > 0:
        return True
    if getattr(agent, "_subagent_id", None):
        return True
    explicit_id = (
        getattr(agent, "agent_id", None)
        or getattr(agent, "_agent_id", None)
        or init_kwargs.get("agent_id")
        or getattr(agent, "_profile_name", None)
        or init_kwargs.get("profile_name")
    )
    if explicit_id is not None and str(explicit_id).strip():
        normalized = str(explicit_id).strip()
        if normalized == "default" and expected_agent_id == "big-brother":
            normalized = "big-brother"
        if normalized != expected_agent_id:
            return True
    return False


def install_project_document_worker(
    doc_context,
    *,
    client=None,
    content_transport=None,
    collector: WorkerReportCollector | None = None,
):
    """Bind verified R3 project document context only onto the actual primary Hermes AIAgent."""
    from contextlib import ExitStack

    from run_agent import AIAgent

    from . import project_document_tools

    active_collector = collector if collector is not None else WorkerReportCollector()
    set_worker_collector(active_collector)
    project_document_tools.register_tools()
    original_init = AIAgent.__init__
    original_run = AIAgent.run_conversation
    primary_lock = threading.Lock()
    primary_agent_ref: dict[str, object] = {"agent": None}

    def initialize(agent, *args, **kwargs):
        original_init(agent, *args, **kwargs)
        with primary_lock:
            already_bound_other = (
                primary_agent_ref["agent"] is not None and primary_agent_ref["agent"] is not agent
            )
            is_auxiliary = already_bound_other or _is_auxiliary_or_mismatched_agent(
                agent, kwargs, doc_context.agent_id
            )
            if not is_auxiliary:
                primary_agent_ref["agent"] = agent
        if is_auxiliary:
            agent._xnobrain_project_doc_context = None
            agent._xnobrain_project_doc_session_id = ""
            project_document_tools.strip_tools(agent)
            return
        actual_session = str(getattr(agent, "session_id", "") or doc_context.session_id).strip()
        if not actual_session:
            actual_session = doc_context.session_id or f"worker:{doc_context.run_id}"
        bound_ctx = doc_context.model_copy(update={"session_id": actual_session})
        agent._xnobrain_project_doc_context = bound_ctx
        agent._xnobrain_project_doc_session_id = actual_session
        # Attach read-only schemas immediately while a temporary scope registers them,
        # then keep the live binding active for the entire run_conversation call.
        with project_document_tools.bind_run(
            bound_ctx,
            client=client,
            content_transport=content_transport,
            register_with_engine=True,
            collector=active_collector,
        ):
            project_document_tools.install_tools(agent, actual_session)

    def run(agent, *args, **kwargs):
        bound_ctx = getattr(agent, "_xnobrain_project_doc_context", None)
        with primary_lock:
            is_primary = primary_agent_ref["agent"] is agent
        if (
            bound_ctx is None
            or not is_primary
            or _is_auxiliary_or_mismatched_agent(agent, {}, doc_context.agent_id)
        ):
            project_document_tools.strip_tools(agent)
            return original_run(agent, *args, **kwargs)
        actual_session = str(
            getattr(agent, "session_id", "")
            or getattr(agent, "_xnobrain_project_doc_session_id", "")
            or bound_ctx.session_id
        ).strip()
        if not actual_session:
            actual_session = bound_ctx.session_id or f"worker:{bound_ctx.run_id}"
        if bound_ctx.session_id != actual_session:
            bound_ctx = bound_ctx.model_copy(update={"session_id": actual_session})
        with ExitStack() as stack:
            stack.enter_context(
                project_document_tools.bind_run(
                    bound_ctx,
                    client=client,
                    content_transport=content_transport,
                    register_with_engine=True,
                    collector=active_collector,
                )
            )
            project_document_tools.install_tools(agent, actual_session)
            return original_run(agent, *args, **kwargs)

    AIAgent.__init__ = initialize
    AIAgent.run_conversation = run
    return doc_context


def install_workflow_mcp_worker(scope, *, collector: WorkerWorkflowMCPCollector | None = None):
    """Bind step-scoped read-only XNO Data MCP tools only onto the primary AIAgent."""
    from contextlib import ExitStack

    from run_agent import AIAgent

    from . import workflow_mcp_tools

    active_collector = collector if collector is not None else WorkerWorkflowMCPCollector()
    set_worker_mcp_collector(active_collector)
    workflow_mcp_tools.register_tools(scope.allowed_tools)
    original_init = AIAgent.__init__
    original_run = AIAgent.run_conversation
    primary_lock = threading.Lock()
    primary_agent_ref: dict[str, object] = {"agent": None}

    def initialize(agent, *args, **kwargs):
        original_init(agent, *args, **kwargs)
        with primary_lock:
            already_bound_other = (
                primary_agent_ref["agent"] is not None and primary_agent_ref["agent"] is not agent
            )
            is_auxiliary = already_bound_other or (
                bool(scope.agent_id)
                and _is_auxiliary_or_mismatched_agent(agent, kwargs, scope.agent_id)
            )
            if not is_auxiliary:
                primary_agent_ref["agent"] = agent
        if is_auxiliary:
            agent._xnobrain_wf_mcp_scope = None
            agent._xnobrain_wf_mcp_session_id = ""
            workflow_mcp_tools.strip_tools(agent)
            return
        actual_session = str(getattr(agent, "session_id", "") or scope.session_id).strip()
        if not actual_session:
            actual_session = scope.session_id or f"worker:{scope.run_id}:{scope.step_id}"
        bound_scope = scope.model_copy(update={"session_id": actual_session})
        agent._xnobrain_wf_mcp_scope = bound_scope
        agent._xnobrain_wf_mcp_session_id = actual_session
        with workflow_mcp_tools.bind_run(
            bound_scope,
            session_id=actual_session,
            register_with_engine=True,
            collector=active_collector,
        ):
            workflow_mcp_tools.install_tools(agent, actual_session)

    def run(agent, *args, **kwargs):
        bound_scope = getattr(agent, "_xnobrain_wf_mcp_scope", None)
        with primary_lock:
            is_primary = primary_agent_ref["agent"] is agent
        if bound_scope is None or not is_primary:
            workflow_mcp_tools.strip_tools(agent)
            return original_run(agent, *args, **kwargs)
        actual_session = str(
            getattr(agent, "session_id", "")
            or getattr(agent, "_xnobrain_wf_mcp_session_id", "")
            or bound_scope.session_id
        ).strip()
        if not actual_session:
            actual_session = (
                bound_scope.session_id or f"worker:{bound_scope.run_id}:{bound_scope.step_id}"
            )
        with ExitStack() as stack:
            stack.enter_context(
                workflow_mcp_tools.bind_run(
                    bound_scope,
                    session_id=actual_session,
                    register_with_engine=True,
                    collector=active_collector,
                )
            )
            workflow_mcp_tools.install_tools(agent, actual_session)
            return original_run(agent, *args, **kwargs)

    AIAgent.__init__ = initialize
    AIAgent.run_conversation = run
    return scope


def install_workflow_invocation_worker(gate, *, expected_session_id: str = "") -> bool:
    """Install and bind the verified invocation-level gate onto Hermes in this worker."""
    from run_agent import AIAgent

    handle_installed = install_handle_function_call_guard()
    if not handle_installed:
        return False

    original_init = AIAgent.__init__
    original_run = AIAgent.run_conversation

    def initialize(agent, *args, **kwargs):
        original_init(agent, *args, **kwargs)
        enforce_agent_tool_policy(agent, gate)

    def run(agent, *args, **kwargs):
        actual_session = (
            str(getattr(agent, "session_id", "") or expected_session_id or "").strip() or None
        )
        enforce_agent_tool_policy(agent, gate)
        with bind_invocation_gate(gate, session_id=actual_session):
            return original_run(agent, *args, **kwargs)

    AIAgent.__init__ = initialize
    AIAgent.run_conversation = run
    return True


def install_worker_agent(binding, run_id, parent_run_id="", *, wait_for_mcp=False):
    """Attach correlation to every native agent, including auxiliary clients."""
    from run_agent import AIAgent

    outcome = {"completed": False}
    original_init = AIAgent.__init__
    original_run = AIAgent.run_conversation

    def initialize(agent, *args, **kwargs):
        # This entrypoint is private and only executes against the managed URL.
        kwargs.update(
            api_key=binding["user_key"],
            base_url=os.environ["RUNTIME_LLM_ROUTER_URL"],
            provider="custom:xnobrain",
        )
        if wait_for_mcp:
            # The agent snapshots its tools when built and this child has one
            # turn, so connected servers must register first.
            from hermes_cli.mcp_startup import ensure_mcp_discovery_before_agent_build

            ensure_mcp_discovery_before_agent_build(
                logger=logging.getLogger(__name__), single_query=True
            )
        original_init(agent, *args, **kwargs)
        from hermes_constants import get_hermes_home

        from .image_tools import install_image_tools

        profile = get_hermes_home()
        install_image_tools(agent, profile / "workspace", [profile / "cache"])
        conversation = str(agent.session_id or run_id)
        headers = {
            "X-GoRouter-Agent-Id": binding["agent_id"],
            "X-GoRouter-Conversation-Id": conversation,
            "X-GoRouter-Run-Id": run_id,
        }
        if parent_run_id:
            headers["X-GoRouter-Parent-Run-Id"] = parent_run_id
        for client in (getattr(agent, "client", None), getattr(agent, "async_client", None)):
            if client is not None and hasattr(client, "_custom_headers"):
                client._custom_headers = {**(client._custom_headers or {}), **headers}
        ConversationRunnerMixin._install_provider_runtime_request_guard(agent)
        build = agent._build_api_kwargs

        def attributed_request(messages):
            with inference_accounting(binding, conversation, run_id, parent_run_id):
                return build(messages)

        agent._build_api_kwargs = attributed_request

    def run(agent, *args, **kwargs):
        with inference_accounting(binding, str(agent.session_id or run_id), run_id, parent_run_id):
            result = original_run(agent, *args, **kwargs)
        if result.get("failed") or result.get("interrupted"):
            raise RuntimeError("worker inference did not complete")
        outcome["completed"] = True
        return result

    AIAgent.__init__ = initialize
    AIAgent.run_conversation = run
    return outcome


def _read_grant():
    """Read the run's MCP grant, the first stdin line when the caller sent one."""
    if "--xnobrain-grant-stdin" not in sys.argv:
        return ""
    sys.argv.remove("--xnobrain-grant-stdin")
    line = sys.stdin.buffer.readline(8193)
    grant = line[:-1].decode("ascii")
    if not line.endswith(b"\n") or not grant or any(c.isspace() for c in grant):
        raise ValueError("invalid worker input")
    return grant


def main():
    grant = _read_grant()
    if "--xnobrain-input-stdin" in sys.argv:
        sys.argv.remove("--xnobrain-input-stdin")
        # Keep large Teams prompts out of OS argv (E2BIG) and process listings.
        message = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(message) > 1024 * 1024 or not message:
            raise ValueError("invalid worker input")
        # The caller ends argv with the flag that takes the message: -z for
        # one-shot runs, --query for `chat --quiet` conversation turns.
        if sys.argv[-1] not in ("-z", "--query"):
            raise ValueError("invalid worker input")
        sys.argv.append(message.decode("utf-8"))

    # Importing the pinned main applies any -p/--profile/sticky selector before
    # the worker creates a plugin manager.
    from hermes_cli.main import main as native_main
    from hermes_cli.plugins import get_plugin_manager

    from .extension_engine import install_worker_mcp_policy
    from .plugin_registration_policy import bootstrap, enforce

    manager = get_plugin_manager()
    bootstrap(manager)
    install_worker_mcp_policy(grant)
    from .code_tools import install_code_tools

    install_code_tools()

    from .run_admission import require_admitted

    require_admitted()

    # Pop the verified project document context and IPC config before agent/tool
    # code executes so child shell commands cannot inspect read_grant or IPC nonce.
    raw_project_doc_ctx = os.environ.pop(ENV_PROJECT_DOCUMENT_CONTEXT, "").strip()
    raw_project_doc_ipc = os.environ.pop(ENV_PROJECT_DOCUMENT_IPC, "").strip()
    raw_wf_mcp_scope = os.environ.pop(ENV_WORKFLOW_MCP_SCOPE, "").strip()
    raw_wf_mcp_ipc = os.environ.pop(ENV_WORKFLOW_MCP_IPC, "").strip()
    raw_wf_policy = os.environ.pop(ENV_WORKFLOW_INVOCATION_POLICY, "").strip()
    raw_wf_ipc = os.environ.pop(ENV_WORKFLOW_INVOCATION_IPC, "").strip()
    verified_doc_ctx = None
    doc_collector = None
    ipc_report_path = None
    ipc_nonce = None
    if raw_project_doc_ctx:
        verified_doc_ctx = deserialize_worker_context(raw_project_doc_ctx)
        if raw_project_doc_ipc:
            ipc_report_path, ipc_nonce = parse_worker_ipc_config(raw_project_doc_ipc)
        doc_collector = WorkerReportCollector()
        install_project_document_worker(verified_doc_ctx, collector=doc_collector)

    verified_wf_mcp_scope = None
    wf_mcp_collector = None
    wf_mcp_report_path = None
    wf_mcp_nonce = None
    if raw_wf_mcp_scope or raw_wf_mcp_ipc:
        if not raw_wf_mcp_scope or not raw_wf_mcp_ipc:
            raise WorkflowInvocationGuardError(
                "Workflow MCP scope and IPC configuration must both be provided",
                code="workflow_mcp_ipc_failed",
            )
        wf_mcp_report_path, wf_mcp_nonce = parse_worker_mcp_ipc_config(raw_wf_mcp_ipc)
        verified_wf_mcp_scope = deserialize_worker_mcp_scope(raw_wf_mcp_scope, nonce=wf_mcp_nonce)
        wf_mcp_collector = WorkerWorkflowMCPCollector()
        install_workflow_mcp_worker(verified_wf_mcp_scope, collector=wf_mcp_collector)

    verified_wf_gate = None
    wf_expected_session_id = ""
    wf_ipc_report_path = None
    wf_ipc_nonce = None
    wf_gate_verified = False
    if raw_wf_policy or raw_wf_ipc:
        if not raw_wf_policy or not raw_wf_ipc:
            raise WorkflowInvocationGuardError(
                "Workflow invocation policy and IPC configuration must both be provided",
                code="workflow_invocation_policy_invalid",
            )
        wf_ipc_report_path, wf_ipc_nonce = parse_worker_invocation_ipc_config(raw_wf_ipc)
        verified_wf_gate, wf_expected_session_id = deserialize_worker_invocation_policy(
            raw_wf_policy,
            nonce=wf_ipc_nonce,
        )

    outcome = None
    if accounting_enabled():
        binding = accounting_binding(os.environ["RUNTIME_EXECUTION_AGENT_ID"])
        # The native CLI validates credentials before constructing AIAgent.
        os.environ["RUNTIME_LLM_API_KEY"] = binding["user_key"]
        outcome = install_worker_agent(
            binding,
            os.environ["RUNTIME_EXECUTION_RUN_ID"],
            os.environ.get("RUNTIME_EXECUTION_PARENT_RUN_ID", ""),
            wait_for_mcp=bool(grant),
        )

    if verified_wf_gate is not None:
        wf_gate_verified = install_workflow_invocation_worker(
            verified_wf_gate,
            expected_session_id=wf_expected_session_id,
        )
        if not wf_gate_verified:
            raise WorkflowInvocationGuardError(
                "Failed to install workflow invocation guard on Hermes engine",
                code="workflow_invocation_gate_install_failed",
            )
        set_process_invocation_gate(verified_wf_gate)

    try:
        enforce(manager)
        with bind_invocation_gate(
            verified_wf_gate,
            session_id=wf_expected_session_id or None,
        ):
            with guard_brain_handoff():
                native_main()
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
    except DocumentAccessError as error:
        if doc_collector is not None:
            doc_collector.record_failure(error)
        raise
    except Exception as error:
        if getattr(error, "code", "") == "plugin_capability_forbidden":
            print("plugin_capability_forbidden", file=sys.stderr)
            raise SystemExit(1) from None
        raise
    finally:
        if (
            verified_doc_ctx is not None
            and doc_collector is not None
            and ipc_report_path is not None
            and ipc_nonce is not None
        ):
            write_worker_ipc_report(
                ipc_report_path,
                ipc_nonce,
                verified_doc_ctx,
                accessed_references=doc_collector.accessed_references(),
                authorization_failure=doc_collector.authorization_failure(),
            )
        if doc_collector is not None:
            set_worker_collector(None)
        if (
            verified_wf_mcp_scope is not None
            and wf_mcp_collector is not None
            and wf_mcp_report_path is not None
            and wf_mcp_nonce is not None
        ):
            write_worker_mcp_ipc_report(
                wf_mcp_report_path,
                wf_mcp_nonce,
                verified_wf_mcp_scope,
                wf_mcp_collector,
            )
        if wf_mcp_collector is not None:
            set_worker_mcp_collector(None)
        if (
            verified_wf_gate is not None
            and wf_ipc_report_path is not None
            and wf_ipc_nonce is not None
        ):
            write_worker_invocation_ipc_report(
                wf_ipc_report_path,
                wf_ipc_nonce,
                verified_wf_gate,
                gate_verified=wf_gate_verified,
            )
        if verified_wf_gate is not None:
            set_process_invocation_gate(None)
    if outcome is not None and not outcome["completed"]:
        raise RuntimeError("worker exited without completing inference")


def run():
    # Importable entry point: compiled packages cannot be started with `python -m`.
    try:
        from .rebalance_cli import cli_activity

        with cli_activity():
            main()
    except Exception as error:
        # Native/provider exceptions may contain request data. Do not echo them.
        print("Accounted worker execution failed: " + type(error).__name__, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    run()
