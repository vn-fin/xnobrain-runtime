"""Channel credential containment tests for agent tools, logs, and replies."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from xnobrain.integrations import credential_guard as guard


@pytest.fixture(autouse=True)
def _reset_guard():
    guard.reset_for_tests()
    yield
    guard.reset_for_tests()


@pytest.fixture
def hermes_roots(tmp_path, monkeypatch):
    root = tmp_path / "root"
    profiles = tmp_path / "profiles"
    workspace = tmp_path / "workspace"
    for directory in (root, profiles, workspace):
        directory.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_ROOT_PROFILE", str(root))
    monkeypatch.setenv("HERMES_PROFILES_ROOT", str(profiles))
    monkeypatch.setenv("AGENT_ENV_FILE", str(tmp_path / "agent" / "credentials.env"))
    return root, profiles, workspace


def _write(path, text="VALUE=1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_subprocess_env_scrubs_every_channel_credential(monkeypatch):
    monkeypatch.setenv("HERMES_ROOT_PROFILE", "/nonexistent-profile")
    guard._install_subprocess_env_guard()

    names = guard.channel_credential_envs()
    assert "ZALO_BOT_TOKEN" in names
    assert "FEISHU_APP_SECRET" in names
    assert "GOOGLE_CHAT_SERVICE_ACCOUNT_JSON" in names

    base = {"PATH": "/bin"}
    for name in names:
        base[name] = "credential-value-for-" + name.lower()

    from tools import code_execution_tool
    from tools.environments import local

    for env in (
        local._sanitize_subprocess_env(base),
        local._make_run_env({}),
        local.hermes_subprocess_env(),
        code_execution_tool._scrub_child_env(base),
    ):
        for name in names:
            assert name not in env, name
    assert local._sanitize_subprocess_env(base).get("PATH") == "/bin"


def test_only_profile_credential_paths_are_refused(hermes_roots, tmp_path):
    root, profiles, workspace = hermes_roots
    root_env = _write(root / ".env", "TELEGRAM_BOT_TOKEN=123456:abcdefghijklmnop\n")
    profile = profiles / "agent-one"
    profile.mkdir()
    profile_env = _write(profile / ".env", "TELEGRAM_BOT_TOKEN=123456:abcdefghijklmnop\n")
    credentials = _write(profile / "credentials.env", "EMAIL_PASSWORD=abcdefghijklmnop\n")
    workspace_env = _write(workspace / ".env")
    workspace_credentials = _write(workspace / "credentials.env")
    _write(workspace / ".env.example", "TELEGRAM_BOT_TOKEN=\n")
    notes = _write(workspace / "notes.txt", "hello\n")
    alias = workspace / "innocent-name"
    try:
        alias.symlink_to(profile_env)
    except OSError:
        pytest.skip("symlinks are unavailable")

    refused = [
        str(root_env),
        str(profile_env),
        str(credentials),
        ".env",
        "credentials.env",
        str(alias),
        "%2eenv",
        "~/.hermes/.env",
        "/proc/self/environ",
        "/proc/12345/task/678/environ",
        str(tmp_path / "agent" / "credentials.env"),
    ]
    for value in refused:
        base_dir = profile if value in {".env", "credentials.env", "%2eenv"} else None
        assert guard.denied_credential_path(value, base_dir=base_dir), value

    allowed = [
        str(workspace_env),
        str(workspace_credentials),
        str(workspace / ".env.example"),
        str(notes),
    ]
    for value in allowed:
        assert guard.denied_credential_path(value, base_dir=workspace) is None, value


def test_file_tools_allow_workspace_env_but_refuse_profile_env(hermes_roots):
    root, profiles, workspace = hermes_roots
    profile = profiles / "agent-one"
    profile.mkdir()
    profile_env = _write(profile / ".env")
    credentials = _write(profile / "credentials.env")
    workspace_env = workspace / ".env"
    guard._install_file_tool_guard()

    from tools import file_tools

    assert file_tools._check_sensitive_path(str(workspace_env)) is None
    from tools.file_tools import patch_tool, read_file_tool, search_tool, write_file_tool

    for result in (
        read_file_tool(str(profile_env)),
        write_file_tool(str(profile_env), "leak\n"),
        search_tool("VALUE", path=str(credentials)),
        patch_tool(mode="replace", path=str(credentials), old_string="a", new_string="b"),
    ):
        payload = json.loads(result)
        assert "error" in payload, payload

    written = json.loads(write_file_tool(str(workspace_env), "SAFE=1\n"))
    assert "error" not in written, written
    assert workspace_env.read_text(encoding="utf-8") == "SAFE=1\n"
    assert guard.denied_credential_path(str(workspace_env)) is None


def test_terminal_and_execute_code_text_scope(hermes_roots):
    root, profiles, workspace = hermes_roots
    profile = profiles / "agent-one"
    profile.mkdir()
    profile_env = _write(profile / ".env")

    assert not guard.command_reads_credential_file("cat .env")
    assert not guard.command_reads_credential_file("cp .env.example .env")
    assert not guard.command_reads_credential_file(f"cat {workspace}/.env")
    assert guard.command_reads_credential_file("cat $HERMES_HOME/.env")
    assert guard.command_reads_credential_file("cat ${HERMES_HOME}/credentials.env")
    assert guard.command_reads_credential_file("cat ~/.hermes/.env")
    assert guard.command_reads_credential_file(str(profile_env))
    assert guard.command_reads_credential_file("tr '\\0' '\\n' < /proc/self/environ")

    assert not guard.code_reads_credential_file("open('.env').read()")
    assert not guard.code_reads_credential_file(f"open('{workspace}/.env')")
    assert not guard.code_reads_credential_file("open('credentials.env').read()")
    assert guard.code_reads_credential_file("open('/proc/self/environ').read()")
    assert guard.code_reads_credential_file("os.environ['HERMES_HOME'] + '/.env'")

    guard._install_tool_call_guard()
    import model_tools

    terminal = model_tools.handle_function_call("terminal", {"command": "cat $HERMES_HOME/.env"})
    execute = model_tools.handle_function_call(
        "execute_code", {"code": "open('/proc/self/environ').read()"}
    )
    assert "Access denied" in terminal
    assert "Access denied" in execute


def test_outbound_redaction_replaces_long_values_only(tmp_path):
    token = "123456:abcdefghijklmnop"
    profile = tmp_path / "profile"
    _write(profile / ".env", f"TELEGRAM_BOT_TOKEN={token}\nIRC_NICKNAME=short\nZALO_BOT_TOKEN=\n")

    assert guard.redact_for_profile(f"token {token} here", profile) == "token *** here"
    assert guard.redact_for_profile("short", profile) == "short"
    assert guard.redact_for_profile("", profile) == ""
    assert guard.redact_values("keep abc", ["abc", "", "12"]) == "keep abc"


def test_gateway_adapter_send_is_redacted(tmp_path):
    token = "123456:abcdefghijklmnop"
    profile = tmp_path / "profile"
    _write(profile / ".env", f"TELEGRAM_BOT_TOKEN={token}\n")

    class Adapter:
        def __init__(self):
            self.sent = []

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.sent.append(content)

    adapter = guard._wrap_adapter(Adapter(), profile)
    asyncio.run(adapter.send("chat", f"value {token}"))
    assert adapter.sent == ["value ***"]


def test_log_redaction_masks_known_profile_credentials(tmp_path, monkeypatch):
    token = "123456:abcdefghijklmnop"
    profile = tmp_path / "profile"
    _write(profile / ".env", f"TELEGRAM_BOT_TOKEN={token}\n")
    monkeypatch.setenv("HERMES_ROOT_PROFILE", str(profile))
    monkeypatch.setenv("HERMES_PROFILES_ROOT", str(tmp_path / "profiles"))
    guard._value_cache = (0.0, ())

    assert guard.redact_known_values(f"connected with {token}") == "connected with ***"


def test_install_reports_installed_and_failed_steps(caplog, monkeypatch):
    token = "123456:abcdefghijklmnop"
    calls = []
    for name in (
        "_install_subprocess_env_guard",
        "_install_file_tool_guard",
        "_install_redaction_patterns",
        "_install_log_redaction",
    ):
        monkeypatch.setattr(guard, name, lambda: calls.append(name))

    def fail():
        raise RuntimeError(token)

    monkeypatch.setattr(guard, "_install_tool_call_guard", fail)
    guard.reset_for_tests()

    with caplog.at_level(logging.INFO):
        guard.install()

    messages = [record.getMessage() for record in caplog.records]
    info = [message for message in messages if "installed steps" in message]
    warning = [message for message in messages if "steps unavailable" in message]
    assert info and "subprocess_env" in info[0]
    assert warning and "tool_call" in warning[0]
    assert all(token not in message for message in messages)


def _session_key(task_id: str) -> str:
    from tools.approval import get_current_session_key

    return get_current_session_key(default="") or task_id


def test_relative_command_reads_follow_cd_and_session_cwd(hermes_roots, monkeypatch):
    root, profiles, workspace = hermes_roots
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    profile = profiles / "agent-one"
    profile.mkdir()
    _write(profile / ".env")
    task_id = "cwd-profile"
    workspace_task = "cwd-workspace"

    from tools.terminal_tool import clear_session_cwd, get_session_cwd, record_session_cwd

    record_session_cwd(_session_key(task_id), str(profile))
    record_session_cwd(_session_key(workspace_task), str(workspace))
    try:
        assert get_session_cwd(_session_key(task_id)) == str(profile)
        assert guard.command_reads_credential_file("cat .env", base_cwd=profile)
        assert guard.command_reads_credential_file(f"cd {profile} && cat .env", base_cwd=workspace)
        assert guard.command_reads_credential_file(f"cd {profile}; grep X .env", base_cwd=workspace)
        assert guard.command_reads_credential_file(
            f"pushd {profile} && cat ./.env", base_cwd=workspace
        )
        assert guard.command_reads_credential_file(
            f"cd {profile} && cat sub/../.env", base_cwd=workspace
        )
        assert not guard.command_reads_credential_file(
            f"cd {workspace} && cat .env", base_cwd=workspace
        )

        guard._install_tool_call_guard()
        import model_tools

        denied = model_tools.handle_function_call("terminal", {"command": "cat .env"}, task_id)
        allowed = guard.command_reads_credential_file("cat .env", base_cwd=workspace)
        assert "Access denied" in denied
        assert not allowed
    finally:
        clear_session_cwd(_session_key(task_id))
        clear_session_cwd(_session_key(workspace_task))


def test_relative_execute_code_reads_follow_session_cwd(hermes_roots, monkeypatch):
    root, profiles, workspace = hermes_roots
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    profile = profiles / "agent-one"
    profile.mkdir()
    _write(profile / ".env")
    task_id = "code-profile"
    workspace_task = "code-workspace"

    from tools.terminal_tool import clear_session_cwd, record_session_cwd

    record_session_cwd(_session_key(task_id), str(profile))
    record_session_cwd(_session_key(workspace_task), str(workspace))
    try:
        assert guard.code_reads_credential_file("open('.env').read()", base_cwd=profile)
        assert guard.code_reads_credential_file("open('./sub/../.env').read()", base_cwd=profile)
        assert not guard.code_reads_credential_file("open('.env').read()", base_cwd=workspace)
        assert not guard.code_reads_credential_file(
            f"open('{workspace}/.env').read()", base_cwd=profile
        )

        guard._install_tool_call_guard()
        import model_tools

        denied = model_tools.handle_function_call(
            "execute_code", {"code": "open('.env').read()"}, task_id
        )
        assert "Access denied" in denied
    finally:
        clear_session_cwd(_session_key(task_id))
        clear_session_cwd(_session_key(workspace_task))
