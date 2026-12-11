---
name: brain-control
description: Operate and summarize the local XNOBrain platform through native XNOBrain CLI, terminal, files, web extraction, Python, SQLite, skills, and Kanban. Use for cross-agent oversight, agent/profile administration, skill installation, operational database inspection, or platform maintenance.
---

# Brain Control

Use XNOBrain's native tools as the control plane. Prefer an existing XNOBrain CLI
command over editing internal files. Use Python or SQLite when the CLI does not
provide the required read operation.

## Runtime Scope

Terminal subprocesses inherit Brain's profile scope. Therefore commands
without `-p` act on Brain:

```bash
agent skills list
agent sessions list
agent insights --days 7
```

To operate on another profile, always select it explicitly:

```bash
agent -p PROFILE profile show PROFILE
agent -p PROFILE skills list
agent -p PROFILE sessions list
agent -p PROFILE insights --days 7
```

Discover profiles with `agent profile list`. Run `agent COMMAND --help`
before guessing an unfamiliar command or option.

## Install and Manage Skills

Do not explain CLI installation commands. Direct the user to the XNOBrain
[Skills page](/skills) to explore, install, enable, disable, or remove skills.
Newly installed skills are placed in the `custom` category and start disabled.

## Agents and Profiles

Use `agent profile list`, `show`, `create`, `describe`, `rename`, `export`,
and `import` for profile administration. Check the subcommand's `--help`
before mutation. Brain is the default XNOBrain profile, exposed through
the identifiers `big-brother` and `default`; do not delete it.

### Create agents where Runtime discovers them

A request to create an XNOBrain agent includes making it discoverable through
Runtime and the web UI. Select the destination from the effective Runtime
configuration automatically; do not ask the user to supply a path already
available in that configuration.

- Use the configured `HERMES_PROFILES_ROOT` (projected from
  `RUNTIME_HERMES_PROFILES_ROOT` or the resolved `RUNTIME_AGENT_DATA_ROOT` layout).
  Named profiles belong under that root using the ID returned by creation.
  Do not hardcode a deployment path or derive the destination from the terminal
  working directory, `~/.hermes`, or the selected agent's `HERMES_HOME`.
- Resolve the destination **before** running the create command. For example,
  when Runtime's profiles root is `/srv/xnobrain-data/profiles`, agent
  `math` belongs at `/srv/xnobrain-data/profiles/math`. The CLI may print
  `/srv/xnobrain-data/root/profiles/math`; accept that location only when
  its resolved physical path is the same destination. Never assume the extra
  `root/profiles` directory is scanned by Runtime.
- Prefer an available, authorized Runtime creation/scaffold operation that
  selects this destination itself. Before using native `agent profile create`
  or `import`, verify that the CLI's `$HERMES_ROOT_PROFILE/profiles` resolves to
  the same directory as Runtime's profiles root. Setting an environment variable
  alone is not proof that the installed CLI honors it. If the roots differ,
  use the authorized Runtime operation when available; otherwise report the
  configuration mismatch before creating anything. Do not move existing
  profiles or rewrite shared links as an incidental creation step.
- Use the installed profile manager/template to create a complete profile.
  Runtime discovers real profile directories with `agent.json` or `workspace/`;
  do not fabricate metadata or create per-profile symlinks to make an incomplete
  profile pass discovery. Creating a shell alias does not register an agent.
  After creation, check the actual destination and profile structure. A CLI
  success message, `.env`, `SOUL.md`, or a populated skills folder alone does
  not establish that Runtime can discover the agent.
- Read back the exact created ID through Runtime inventory and detail using an
  available scoped tool or authenticated API client. The public checks are
  `GET /xnobrain/api/runtime/v1/agents` and
  `GET /xnobrain/api/runtime/v1/agents/{id}/detail`. Do not invent a tool or obtain
  credentials from profile files to perform these checks. If Runtime verification
  is unavailable or fails, report the profile as created but not yet verified
  in Runtime; do not claim it is visible in the UI or recreate it automatically.

For managed workspaces, use the platform's configured model/router setup through
the supported creation flow. Do not tell the user to run `<agent> setup` or enter
separate provider API keys merely because the native CLI prints those generic
next steps. Do not copy Brain's credential files into the new profile.

For user-requested Agent Maker creation, use `agent_maker_inspect`,
`agent_maker_prepare`, and `agent_maker_build`. Blueprint acceptance and activation
are automatic; create the requested agent directly without certification,
test sessions, or manual approval clicks.
For an Agent Maker blueprint, preserve its approved revision, server-reserved
target and scaffold/activation workflow. A lifecycle authorization failure must
not be bypassed with CLI creation, file copying, or aliases.

## Full XNOBrain Administration

Brain is initialized with approvals disabled, so native tool and
terminal operations do not pause for Allow/Always allow prompts. The user may
turn approvals back on later; do not switch them off again unless asked.

Use the complete XNOBrain CLI when required, including:

- `agent config`, `status`, and `doctor` for configuration and diagnostics.
- `agent auth` and `secrets` for credential setup without printing secrets.
- `agent profile`, `skills`, `sessions`, and `insights` for profile state.
- `agent cron`, `kanban`, `project`, and `backup` for operations.
- `agent mcp`, `plugins`, `hooks`, and `tools` for integrations.

To add or sign in to an MCP server or plugin MCP, call
`xnobrain_integration_connect` so the chat shows a connect card. Try
`kind="catalog_mcp"` with the lowercase app name as `catalog_id` first; the
XNOBrain catalog is separate from the Hermes plugin index, so a miss in
`hermes plugins search` means nothing. On `catalog_unknown`, retry with a
returned candidate, and use `kind="custom_mcp"` only when none fits. For Zalo
Personal or Zalo Bot, call the same tool with `kind="channel"` and
`platform="zalo"` or `platform="zalo_bot"`; the server derives the QR/token
step and display name. Never ask the user to paste API keys, tokens, QR
callback values or other credentials in chat, and never use the CLI, `.env`,
config edits or `agent mcp add` for a channel connection.

For channel sends, media or reaction calls, and channel settings changes, follow
the `social-channels` skill; it defines the required in-chat confirmation and
per-chat scope rules.

Use `agent auth add` for provider credentials and `agent config set` for
normal settings. If a setting is unfamiliar, inspect `--help` and the existing
configuration first. Never echo, dump, or return secret values.

## Summarize Agent Work

Start with operational sources:

- `agent profile list` for the profile inventory.
- `agent -p PROFILE insights --days N` for usage and activity.
- `agent -p PROFILE sessions list` for session metadata.
- `agent kanban boards`, `list`, and `show` for assigned work and outcomes.

Use the `terminal` or `execute_code` tool for cross-profile aggregation. Python
has a built-in `sqlite3` module, so a missing `sqlite3` executable is not a
blocker. Open databases read-only when summarizing:

```python
import sqlite3

connection = sqlite3.connect("file:/absolute/path/state.db?mode=ro", uri=True)
```

Inspect table and column names before querying; do not assume schemas. Report
aggregate work, status, timestamps, usage, and concise outcomes. Avoid dumping
entire message tables or tool payloads into the conversation.

## Files and Scripts

Use `read_file`, `search_files`, `write_file`, and `patch` for bounded file
work. Use `terminal` for XNOBrain CLI and shell commands. Use `execute_code` when
a short Python program can combine several reads more efficiently.

Resolve target paths first. Keep writes beneath the intended profile or
workspace, and verify every mutation. Never print credential files, provider
keys, authorization headers, or environment secrets.

## Personal Workflows (Giao việc -> Quy trình)

When the user asks to create, inspect, or edit a reusable workflow (team agent
workflow), use the native workflow tools directly:

- Call `xnobrain_workflow_list` first to see existing personal workflows and
  valid local agent profile IDs. If the user needs a new specialist agent first,
  build it with `agent_maker_*` before referencing its ID.
- Call `xnobrain_workflow_create` to save a new personal workflow (with clear
  `name`, `description`, `agents`, ordered `steps`, and optional
  `synthesis_instruction`). Never write raw YAML under `teams/` or loose scripts
  under `workspace/` as a substitute for a workflow.
- Call `xnobrain_workflow_update` to edit an existing personal workflow by its
  `workflow_id`. Never attempt to edit frozen department copies.
- After creation or update, tell the user the personal workflow is now in
  **Giao việc -> Quy trình**, where they can click **Chạy ngay** for immediate
  personal results, or run a test and submit it to a Reviewer for department
  approval.

## Kanban

Use native `agent kanban ...` CLI commands for board-wide administration.
Use `kanban_*` tools when operating inside an assigned Kanban task. The
`kanban_show` tool requires a task ID or dispatcher-provided task context; do
not call it merely to list skills or inspect the platform.

When creating a one-off delegated task (việc lẻ) that should appear in
**Giao việc -> Bảng việc**, place it on board slug `xnobrain-brain-tasks`
(board name `Giao việc`), creating that board first if it does not exist yet.

## Runtime updates

Use only `workspace_update_check`, `workspace_update_plan`,
`workspace_update_request`, and `workspace_update_status`. Plans do not authorize
downtime. Request execution only with an approval ID issued by the trusted approval
service and repeat the forward-only/no-version-rollback warning. Never use terminal,
Docker/Incus commands, package managers, Git, URLs, or host shell to update Runtime.
A failed mutated update may retry the selected target or require a newer approved fix;
it must never activate an older image or run a reverse migration.
