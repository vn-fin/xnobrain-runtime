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

Use `xnobrain_capability` in personal chat to list, find, install, create,
update, enable, disable or remove skills (prefer it over `skill_manage` for
single-file skills, and keep new skill descriptions under 60 characters). Follow
`brain-integrations` for the one-time approval flow. If a change cannot be
handled in chat, link to the [Skills page](/skills). Never work around a refusal
with a CLI or file edit.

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

For user-requested Agent Maker creation, always call `agent_maker_inspect` first
to see the user's connected models (`model_catalog.data`). If the user has not
explicitly chosen a model yet, do not silently default to `auto` — suggest which
connected model fits each agent/task best (e.g. a faster connected model for
fetching/lookup/formatting and a stronger reasoning connected model for deep
analysis or writing) and ask the user which connected model(s) they want before
calling `agent_maker_prepare` and `agent_maker_build`. Only use `auto` if the
user explicitly asks for it. Once model choice is confirmed, blueprint acceptance
and activation are automatic without certification, test sessions, or manual
approval clicks.
For an Agent Maker blueprint, preserve its approved revision, server-reserved
target and scaffold/activation workflow. A lifecycle authorization failure must
not be bypassed with CLI creation, file copying, or aliases.

Do not read `.xnobrain/agent-blueprints/*.json` files to guess the schema; use
this exact minimal `agent_maker_prepare` shape (`extra="forbid"` on every object,
and `agents_instructions` MUST be nested inside `blueprint.persona`, which accepts
only `soul` and `agents_instructions`; put extra notes inside `agents_instructions`).
Call it only once every required field is filled in, never as a probe:

```json
{
  "intent": "Short summary of what the user requested",
  "idempotency_key": "create-meeting-summarizer-v1",
  "blueprint": {
    "schema_version": 1,
    "name": "Meeting Summarizer",
    "purpose": "Concise specialist role description",
    "ownership": "personal",
    "persona": {
      "soul": "Tone, voice, and domain standards",
      "agents_instructions": "Step-by-step operating rules and output format"
    },
    "model_slot": {
      "alias": "<exact model id from agent_maker_inspect model_catalog.data>",
      "reasoning_effort": "medium"
    },
    "memory": { "policy": "context_isolated", "seed_sources": [] },
    "skills": [],
    "workspace": { "directories": [] },
    "tools": { "requested": ["read_file", "write_file"], "mcp_servers": [] },
    "acceptance": ["Produces concise structured summary in Vietnamese"]
  }
}
```

Then immediately call `agent_maker_build`. Map the `agent_maker_prepare` receipt
(`data` in its result) like this; the receipt has no `blueprint_id`,
`expected_revision` or `idempotency_key` field:

```json
{
  "blueprint_id": "<data.id>",
  "expected_revision": "<data.revision, as a number>",
  "canonical_digest": "<data.canonical_digest>",
  "idempotency_key": "build-meeting-summarizer-v1"
}
```

Choose a new `idempotency_key` for the build step, different from the prepare key.
When retrying the same build, send exactly the same build key again.
Leave `skills` as `[]` unless embedding custom inline skill content with an exact
`sha256:` digest; existing built-in skills can be enabled afterward via
`brain_agent_update`.

To inspect or edit an already-created active agent (name, description, model,
reasoning effort, `SOUL.md`, `workspace/AGENTS.md`, or enabled skills), use
`brain_agent_inspect` and `brain_agent_update` directly rather than creating a
duplicate agent.

To list, create, update, run, organize, or delete Tasks (Teams shown in the sidebar
`Task folders` section) and Task folders, use `brain_task_list`, `brain_task_save`,
`brain_task_run`, `brain_task_delete`, `brain_task_folder_save`, and
`brain_task_folder_delete`.
Never place Brain (`big-brother`) inside any Task/Team (`members`, `orchestrator_id`,
`synthesis_agent_id`, or `workflow` steps): assign specialist agents only and pick a
specialist agent as lead (or omit `orchestrator_id` to pick one automatically). Users
chat directly with teams without Brain, and Brain sits above teams and can run or
collaborate with any Task/Team via `brain_task_run`.
Every Task (team agent) must belong to a Task folder (`folder_id` is required):
always inspect existing folders with `brain_task_list` and either reuse a matching
folder or create a new Task folder first with `brain_task_folder_save` before
calling `brain_task_save`.
When the user asks to create a multi-step workflow for a Task/Team, always define
ordered `workflow` stages with explicit `needs` dependencies in `brain_task_save`;
Task chat automatically prioritizes running that saved multi-stage workflow on
every non-`@mention` message.

## Full XNOBrain Administration

Brain is initialized with approvals disabled, so native tool and
terminal operations do not pause for Allow/Always allow prompts. The user may
turn approvals back on later; do not switch them off again unless asked.

Use the complete XNOBrain CLI when required, including:

- `agent config`, `status`, and `doctor` for configuration and diagnostics.
- `agent auth` and `secrets` for credential setup without printing secrets.
- `agent profile`, `skills`, `sessions`, and `insights` for profile state.
- `agent cron`, `kanban`, `project`, and `backup` for operations.
- `agent mcp list`, `plugins list|show|search`, `hooks list`, and `tools list`
  only to read integration state; never change integrations through the CLI.

To add, connect, install, or check any MCP server, plugin, app, channel, or
toolset, follow the `brain-integrations` skill and start from its live status
tool, never from a remembered list. Two hard rules: show a card or product page,
never the CLI, config edits or `.env`; this includes every `agent plugins` or
`hermes plugins` install, enable, disable, update or remove, every `agent mcp`
add, install or remove, and every `agent tools` enable or disable, also with
`-p PROFILE` for another agent. When no card fits, tell the user what is
missing and stop. Never ask for API keys, tokens, QR callback values, or other
credentials in chat.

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
