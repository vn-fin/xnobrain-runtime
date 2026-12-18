# Brain capability management

Interactive personal Brain runs reuse the Agent Extensions switch
(`FT_ENABLE_AGENT_EXTENSIONS`) and the authenticated integration context.
The tool accepts an optional personal agent ID. Runtime resolves the profile
and checks ownership before proposing a change and again after approval.
Managed connections continue through their existing connection cards.
Organization grants do not authorize this personal package installer.

## Discovery and changes

`xnobrain_capability` accepts `kind` of `mcp` or `skill`. The read actions are
`list`, `search` with public keywords or a repository, and `inspect` with a
specific source. Public metadata requests go to GitHub and npm without user
credentials. Results may be incomplete, untrusted or rate limited. A lookup
failure must not be interpreted as proof that a skill does not exist.

- MCP install and update resolve a single npm executable to an exact
  package version or a GitHub repository to a full commit. A GitHub source
  needs a root package manifest and a runnable binary or a matching npm
  release. Runtime saves an npx stdio entry with install scripts disabled.
  On startup the server runs as the Runtime user, without a sandbox.
  Transitive dependencies are not pinned by this flow. The result
  `configured` does not establish connectivity. Read `chat_status` again
  before relying on the server. Removal deletes the profile entry and
  does not purge the shared npm cache.
- MCP install and update accept optional `args` (at most 16 strings of 1 to
  512 characters, no control characters) and `env` (at most 16 unique
  variable names matching `^[A-Za-z_][A-Za-z0-9_]{0,127}$`). Both are
  rejected for any other kind or action (`invalid_mcp_args`,
  `invalid_mcp_env`). Names such as `PATH`, `HOME`, `NODE_OPTIONS`,
  `LD_*`, `NPM_CONFIG_*` are refused. Args are non-secret and always follow
  the package: `["--yes","--ignore-scripts","--",package,*args]`. The
  approval command lists them as JSON, then the env names. Values never pass
  through the model or chat: Runtime writes each declared name into the
  entry's `env` map with the empty string, the existing "not yet set" form,
  and the user fills them in Settings, MCP (the ordinary env editor, masked
  as `***` on read). An update keeps the stored value of names still
  declared and drops the others. The install result is
  `{"status","chat_status","missing_env":[names]}`; a server with missing
  values will not connect. `list` for mcp returns, for Brain-installed
  servers only, `"args": [...]` and `"env": {"NAME": "set"|"missing"}`.
  `inspect` for mcp adds `untrusted_readme` (package README, first 6000
  characters, data only). An env value stays readable by file tools in the
  profile configuration, as for any MCP server.
- Direct UI package install: `POST /xnobrain/api/runtime/v1/agents-mcp/{agent_id}/packages`
  accepts `{source, name?, args?, env?}` in personal workspaces when
  `FT_ENABLE_AGENT_EXTENSIONS` is enabled. It resolves `source` through
  `capability_sources.resolve_mcp`, auto-derives a unique server name when
  `name` is omitted, validates args/env with the same rules as
  `xnobrain_capability`, and saves via `apply_brain_package` so the server
  stays managed by Brain. If resolution or installation fails, the UI surfaces
  the error inline and offers an opt-in button to hand the source and error to
  Brain.
- The optional `brain_mcp_packages` map in profile extension state records
  Brain package digests. Missing entries default to unmanaged. The digest
  (`brain_package_digest`) covers the command, the full args list and the
  sorted env names, but not env values or `enabled`; without env it equals
  the import digest. Entering a value in Settings therefore keeps the server
  managed, while editing args or adding or removing an env name by hand
  makes it unmanaged (removal stays allowed). Only a package whose entry is `npx` with
  `--yes --ignore-scripts --`, a pinned package and a matching digest can be
  replaced (`mcp_server_managed` otherwise). Changing its enabled state
  preserves provenance. Catalog, plugin, platform and
  quarantined entries are excluded from these writes.
- Run mode: a chat with Brain whose `run_mode` is `auto` (or absent) is always
  `interactive`, so it keeps its approver; the word guess that turns other agents'
  long tasks into background runs does not apply to Brain (a skill named
  `weekly-report` used to match "report" and lose every approval card). Only an
  explicit `run_mode: "background"`, a team run or an isolated room run has no
  approver, and those still cannot write.
- `xnobrain_integration_status` reports a server Brain installed with
  `unmanaged: false, brain_installed: true` (same digest rule as `managed` in
  `list`); only other raw entries stay `unmanaged: true`. Brain removes or
  updates the former with `xnobrain_capability`, never with the manage card.
- A skill approval card carries the SKILL.md digest plus a bounded preview
  (description up to 200 characters, body up to 600) across both
  `xnobrain_capability` and native `skill_manage`.
- Skill install reads one GitHub SKILL.md at a resolved commit. Only the
  name, description and Markdown body are retained. Creation takes an
  inline SKILL.md. Install, create and update include enabling the skill
  and clearing Hermes's in-process skill prompt cache. The tool also supports
  explicit enable and disable. Update and removal work on any owned
  single-file non-system skill beneath `skills/` (including skills created via
  `skill_manage` in another category) while continuing to reject external,
  multi-file and ambiguous skills. System skills (`brain-control`,
  `brain-integrations`, `runtime-skill` and every bundled skill) can be
  neither removed nor disabled by Brain (`protected_skill`). Native Brain
  `skill_manage` edits use the same one-time decision mechanism, are
  matched to the calling conversation by the tool-call `session_id`, refuse
  background skill-review threads (`is_background_review()`), run Hermes's
  frontmatter/name/existence validators before raising an approval card,
  reject incomplete or placeholder requests (a name containing `placeholder`,
  `noop`, `dummy` or `probe`, a create or edit without a complete SKILL.md, a
  patch or file write without its payload) before any approval card is raised,
  and clear `skills.disabled` plus the skill prompt cache after an approved
  create or delete. A native delete of a system skill is refused.
- Names containing `placeholder`, `noop`, `dummy` or `probe` are refused
  for every mutation (`invalid_name`), and `content` is refused for MCP
  requests (`invalid_mcp_content`), so a probe never produces a card.
- `list` for mcp marks each server `managed` (installed through this tool
  and still unmodified) and adds `missing_env` names when required values
  are empty. Brain removes a `managed` server through `remove` directly;
  any other server is handled on the Connections page.

## Tool guard

For the Brain profile, the generic `write_file`, `patch`, `terminal` and
`execute_code` tools are registered in the profile's registry scope behind
a guard (`brain_tool_guard`). It refuses, with a message that points to
`xnobrain_capability`, any call that targets the profile's `skills/`,
`config.yaml` or `config.yml`, `mcp.json` or `.xnobrain/` (the agent
`mcp_servers` live in `config.yaml`). File and patch paths (including V4A
patch file headers) are resolved to real paths, relative to the task working
directory, so symlinks and `..` do not help. Shell and code calls are checked
on their text: named paths, `cd` followed by relative paths, `$HERMES_HOME`,
`~/.hermes`, globs that match a protected path and `hermes|agent
config|skills|mcp|plugins|tools` change subcommands are refused. This text
check is best effort; it cannot prove what an arbitrary program does, so
the skill instructions and the one-time approval remain the primary control.
Reads through the file tools are not affected.

## MCP status and required values

A server whose `env` still holds an empty value reports
`chat_status: needs_configuration` (never `connected`). `get` for MCP
returns `missing_env: {server: [NAMES]}` for such servers, and the status
tool shows the same names. Values are never returned.

## Approval contract

For each mutation Runtime emits `approval.request` with `subsystem` equal
to `capability` or `skills`, a unique `brain_` pending ID, the operation,
and choices `once` and `deny`. The chat client sends the exact pending ID
and choice to the existing authenticated endpoint
`POST /xnobrain/api/runtime/v1/sessions/{conversation_id}/runs/{run_id}/approval`.
The active run holds the operation in memory. Brain approvals are keyed by
the conversation that raised them (the tool call's `session_id`), never by a
shared run or process key, so an approval in one chat cannot authorize a
change in another. Each pending ID is held for one call, and the operation
text names the action, agent and target. Runtime re-reads the target's
revision after approval and refuses a changed server (`mcp_server_changed`).
If the page is closed or reloaded while a request is pending, the run is
interrupted, the request counts as denied, and Runtime persists the assistant
message "The approval request expired because the page was closed or reloaded.
It was not approved, so nothing was changed." Neither the model nor the
approval request supplies a replacement command. Bulk and persistent
approval are rejected. Cancellation, missing approval, timeout and stale
IDs do not authorize a change. Older clients that omit the ID cannot
approve a pending Brain change. A separate decision is required for the
next mutation.
