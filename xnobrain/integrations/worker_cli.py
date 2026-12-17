"""Private CLI bootstrap for accounted one-shot and native Kanban workers.

Runs the pinned engine unchanged. Credentials are supplied only in this child's
process and scoped to its configured Router, never in argv or a profile file.
"""

import logging
import os
import sys

from .accounting_context import (
    accounting_binding,
    accounting_enabled,
    inference_accounting,
    sign_workspace_usage,
)
from .conversation_runner import ConversationRunnerMixin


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
        sign_workspace_usage(headers)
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
    try:
        enforce(manager)
        native_main()
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
    except Exception as error:
        if getattr(error, "code", "") == "plugin_capability_forbidden":
            print("plugin_capability_forbidden", file=sys.stderr)
            raise SystemExit(1) from None
        raise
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
