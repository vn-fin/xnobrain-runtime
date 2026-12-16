# Agent extensions

This is the current contract replacing the historical plan 007 implementation
sketches. Runtime owns profile-local executable extensions and persistence;
`xnobrain-ui` owns the browser interface; authenticated Control selects the
personal workspace. XNORouter remains a separate service.

## Exposure and authority

`FT_ENABLE_AGENT_EXTENSIONS` defaults to true; malformed values disable the new
routes. The UI consumes `VITE_FT_ENABLE_AGENT_EXTENSIONS`. In an organization
workspace, Control accepts extension management only for an organization
administrator, and only for the exact organization agent named by
`x-xnobrain-channel-manage-agent` with a matching
`x-xnobrain-channel-manage-signature`. Runtime verifies that signature again and
requires the agent in the header to equal the agent in the route. Personal
workspaces keep the existing Control-verified subject and tenant rule. A
feature switch grants no ownership. All profile and operation calls require a
Control-verified subject and tenant; an imported profile's durable owner marker
must match, and organization profiles record the organization (never `""`) in
that marker.

The Plugins destination is `/plugins?agent=<id>&tab=catalog|installed|hooks`.
`panel=tools` opens per-agent capabilities on the existing agent route. Source
and UI are in separate repositories; no React source belongs in Runtime.

## Private plugin artifact authority

Control owns plugin egress connections and credentials. Before storing one, it
calls the private, hidden Runtime route
`POST /xnobrain/api/runtime/v1/internal/plugin-artifact/authority` with only
`{agent_id, plugin, platform, artifact_digest}` and the verified personal actor
on the private transport. Runtime proves the target agent ownership, the actual
approved artifact, and the optional `plugin-egress-v1` manifest declaration; it
never accepts hosts, paths, rules, tenant/owner/workspace values, or secrets
from the request.

Standalone plugins must be installed, enabled, explicitly approved, and backed
by a `COMPLETED`, non-dangerous scan. Both the inventory/scan record digest and
the approval digest must equal the current bounded tree digest; this prevents a
stale scan record from authorizing newer bytes. `caution` findings remain
allowed exactly as in execution admission, while dangerous/incomplete scans,
pending publication/MCP recovery, and tool-override entries fail closed. The
optional `egress` declaration is validated by package admission/scan before
approval. The built-in Zalo Bot is proven from the actual engine-bundled platform
path and manifest, with Control retaining its fixed rule set and no fabricated
per-agent approval. The route is read-only: it never executes plugin code,
cleans caches, writes approval/owner state, or returns paths, file content, or
credentials. `ChannelState.plugin_artifact` exposes the same read-only built-in
digest as display metadata, not authority. See
[`api.md`](api.md#private-plugin-artifact-authority).

## Catalog compatibility

The independent catalog covers all 31 referenced Openbot entries. Openbot is a
coverage reference only, not a runtime dependency or a source of copied code,
text, icons, or manifests; see [catalog provenance](plugin-catalog.md).

A recipe's `installability` describes its transport/auth requirements. Runtime
additionally returns `engine_capabilities`, per-entry `capability`, and
`managed_provider_packages: {"schema_versions": [1]}`. Clients must honor both.
Runtime does not report a `native_packages` fallback; all Sapo, SePay and
KiotViet packages come from Control. Native `mcp_servers` discovery in the pinned
engine still
registers process-global tools (the A/B test in `test_extension_engine.py`
records this), so catalog servers never go through it. They are stored under
the separate `xnobrain_managed_mcp_servers` config key and run through
`integrations/managed_mcp.py`:

- `ManagedMCPServerTask` subclasses the native `MCPServerTask` and registers
  every tool with the profile's registry scope, so another profile cannot see
  or dispatch it. Refresh and disconnect restore only that profile's entries.
- Server IDs are an HMAC of profile path, profile generation and logical name,
  so same-named servers in two profiles get separate sessions and a recreated
  profile cannot reuse an old session.
- Catalog API keys and OAuth tokens live in Control. Runtime stores only a Control connection ID
  and connects through Control's private MCP proxy with an in-memory grant bound
  to the active conversation run on each request; management calls use a
  10-minute fallback grant. The key never enters the profile. Header placeholders
  for other managed servers resolve only from the profile's own secret scope.
  Direct public HTTPS transport uses the pinned Hermes SSRF-safe client.
- Before each native conversation run, `refresh_profile_mcp` reconciles the
  profile's sessions, then `managed_mcp.install_tools` adds the connected
  tools to that agent. Native runs never call Hermes `discover_mcp_tools()`.

The profile's own `mcp_servers` use the same adapter in native runs, whether
they were written by the MCP settings page, `agent -p PROFILE mcp add`, or an
import. Each entry runs under the logical name `custom:<name>`, so a custom
server and a catalog server with the same name both stay connected. Entries
recorded as legacy catalog servers in the profile state are skipped. A
profile with custom servers and no generation gets one on first use.

Custom HTTP servers follow the catalog transport rules: public HTTPS only, no
query string, no OAuth, and placeholders resolved only from the profile's
secrets. A custom server with a `command` runs as a local stdio process
instead, with the same `${VAR}` resolution. Stdio servers run as the Runtime
user with no sandbox and no command allowlist, because each workspace is the
user's own server. Their keys are literal values in the server's `env`, which
the API masks as `***`. An entry that has both `command` and `url`, or
`command` and a Control connection, is rejected, as is OAuth.

A stdio server stops after 600 seconds without a tool call unless its entry
sets `idle_timeout_seconds` (or `lifecycle.idle_timeout_seconds`); the next
tool call starts it again, and it stays registered while stopped. Remote HTTP
and catalog servers have no idle stop. Each stdio server writes its stderr to
its own profile's `logs/mcp-stderr.log` (Hermes opens one process-wide log, so
the Runtime routes it per profile while a task runs, without editing Hermes).
Deleting an agent stops its MCP sessions, including stdio processes, before
the profile directory is removed; a failure there is logged without detail and
does not block the deletion.

Custom servers fail open per server, unlike catalog servers:

- An invalid entry is skipped as `rejected`.
- An unreachable entry is skipped as `unavailable`.
- Entries with `enabled: false` are ignored.
- An unavailable server is retried after 30 seconds. The wait doubles after
  each failure, up to 10 minutes, and resets when the server config changes.
  One dead server therefore never blocks or slows every turn.

Deleting an agent stops its MCP sessions before the profile directory is
removed; a failure there is logged without detail and does not block the
deletion.

`GET` and `PUT /agents-mcp/{agent_id}` return `chat_status`, which maps each
profile-defined server to one of these states:

- `connected`, `unavailable` or `rejected`: reported by the last native turn
  for the same saved config.
- `pending`: no native turn has loaded this config yet.
- `disabled`: the entry has `enabled: false`.

Control can use `PATCH /agents-mcp/{agent_id}` with the signed organization
management grant for that exact agent. The body names one case-sensitive
server and specifies an action:

| Action | Fields besides `name` and `action` | Behavior |
| --- | --- | --- |
| `create` | `server` with an HTTPS `url` and optional `xnobrain_connection_id` | Creates the custom entry. An occupied name returns `409 mcp_server_exists`. |
| `set_enabled` | Boolean `enabled` | Changes only the enabled state and keeps connection metadata. A missing entry returns `404 mcp_server_not_found`. |
| `remove` | None | Removes the entry. Repeating removal of an absent entry succeeds. |

PATCH returns the same redacted projection as GET. Each mutation uses the
profile lifecycle gate and a single atomic `config.yaml` replacement.
`config.yaml` is the source for both execution and inventory. The legacy
`mcp.json` output of PUT remains available to existing PUT clients. Catalog
and plugin-managed entries have their own operations.

Mixed `command`+`url`, `http://`, query-string and OAuth entries report `rejected` right away,
without waiting for a turn. Private addresses need DNS, so they report
`rejected` only after a native turn has loaded them. Statuses live in memory,
so a Runtime restart resets them to `pending`. The MCP settings page shows the
state next to each saved server. Logs name
only the server, never its URL, headers or secrets. The model sees the tools
as `mcp__xnb_<id>__<tool>` with the server's descriptions. OAuth and
private-network servers still work only in the one-shot CLI path described below.

`mcp_profile_isolation_supported()` returns true when the engine exposes the
scoped registry API and task hooks this adapter needs, and fails closed
otherwise. `test_managed_mcp.py` is the conformance suite: concurrent A/B
profiles with distinct credentials, dispatch, refresh, unload of A while B
keeps working, initial registration through the real native `start()` path,
and agent tool injection.

Limits: catalog MCP tools are available only in native conversation runs.
The one-shot `chat` endpoint (team runs and delegated executions) and Kanban
workers run the Hermes CLI as a separate per-profile subprocess. That
subprocess runs native discovery over `mcp_servers` only, including stdio and OAuth entries.
Catalog tools are absent there, not leaked. Catalog API keys are
stored by Control and never copied to Runtime profile files; shareable exports
and imports therefore contain no catalog key. An import keeps each managed
catalog install's recipe record but not its endpoint, headers or Control
connection, because an archive must not choose where the agent connects. The
install returns disabled with `auth_configured: false`; enabling it from the
Library or the Brain connect card re-resolves the endpoint from Control's
catalog recipe like a fresh install.

Eighteen OAuth recipes are installable alongside seven non-OAuth remote recipes.
Cobrain remains unsupported, four desktop integrations are unsupported, and the
unpinned Brave Search stdio recipe remains `needs_review`.

Catalog OAuth credentials live in Control. The UI creates a pending Control
connection, installs its proxy URL in Runtime with an empty `fields` object,
then calls Control's `POST /xnobrain/api/control/v1/mcp/connections/{id}/oauth/start`.
The browser posts `{state, code}` (or `{state, error}` when authorization is
denied) to Control's `/xnobrain/api/control/v1/mcp/oauth/callback`, then calls
Runtime `POST /agents-plugins/{agent_id}/mcp/reconnect` so servers parked on
`needs_sign_in` reconnect with the fresh grant Control attaches. Reconnect
prepares and swaps only the named catalog server under the agent lifecycle
gate: an in-flight turn returns `status: "pending"` (and `reconnected: false`)
without stopping the live session, and unrelated servers are never restarted.
A successful reconnect clears that server's retry backoff and advances its
connection generation, without waiting for the next chat turn. Runtime has
no OAuth start or callback routes and stores no catalog OAuth tokens or DCR
client data. Runtime startup removes legacy `xnobrain-*` token files and catalog
MCP entries that contain plaintext headers or `auth: oauth`; users reconnect
those integrations through the UI. Control connection status is authoritative
for sign-in state, while Runtime reports whether the proxy session is available.

When a portable plugin with MCP is enabled, Runtime writes disabled
`xnobrain_plugin_shadow` entries in profile `config.yaml`; Hermes skips these
entries in one-shot `agent -p` discovery. Runtime removes them when the plugin
is disabled, updated, or removed. Profile-owned MCP servers continue to use
Hermes' native one-shot path.

## Executable plugin lifecycle

Public HTTPS Git installation is staged outside Hermes discovery, records the
resolved commit, scans every supported text file without honoring a supplied
`.skillignore`, and publishes the plugin disabled. Optional `ref` selects a branch
or tag. The review includes the scanned file count and any unsupported paths.
High or critical findings and incomplete coverage block approval and execution.
Policy failures also block publication, including unsupported executable kinds,
invalid package declarations, private MCP endpoints, and unsafe artifact files.
The scanner helps with review and does not sandbox Python.

Before the digest and scan, the clone drops top-level content the plugin loader
never reads: `.github/`, `.gitlab/`, `.circleci/`, `tests/`, `test/`, `docs/`,
`bench/`, `benchmarks/`, `benchmarking/`, README/CHANGELOG/CONTRIBUTING/
SECURITY/CODE_OF_CONDUCT/ROADMAP/AGENTS/CLAUDE markdown, `conftest.py`,
`pytest.ini`, `tox.ini`, `.pre-commit-config.yaml`, `.editorconfig`, and
`.gitattributes`. Documentation examples and CI scripts therefore no longer
block a plugin, and those files are absent from the installed artifact. After
pruning, relative symlinks in a cloned Git tree that resolve strictly inside the
selected plugin directory (for example `.cursor/skills -> ../skills`) are
materialized into regular files or directories before `tree_digest` runs, so the
final installed tree contains no symlinks. Absolute or escaping symlinks,
missing targets, cycles, special files, and expansions beyond the node/file/byte
limits fail closed with `plugin_unsafe` or `plugin_scan_incomplete`. ZIP archive
uploads continue to reject symlinks during archive header inspection.

Approval binds the exact artifact digest and record revision. Enable and native
or CLI execution check that approval and current bytes still match. Mutations
use the same lifecycle inode as agent execution. Native plugin managers reload
changed generations before a subsequent turn, not halfway through an active
turn. Updates revoke approval and leave the new artifact disabled. Required
XNOBrain plugins are protected and trusted only when their bytes match the
packaged reference, never merely because their name matches.

### Generated bytecode and stale scans

Plugin artifacts are source-only. At every managed scan, approval, enable,
execution, backup and recovery boundary, Runtime removes `__pycache__`
directories that contain only source-backed CPython `.pyc` files before it
computes or compares a digest. Symlinks, special files, bare bytecode,
source-less bytecode and any other `__pycache__` layout fail closed with
`plugin_unsafe`, so unreviewed bytecode can never sit inside an approved
artifact. The tree digest stays strict and still covers every remaining file.

A scan or approval recorded while bytecode was present, or any source edit,
therefore becomes stale instead of being accepted. Recovery is explicit:
rescan the plugin, review the scan, approve the new artifact digest, then
enable it. Runtime never auto-approves, and startup validation stays
fail-closed for the whole profile. The image environment, container entrypoint
and source `server.py` entrypoint set `PYTHONDONTWRITEBYTECODE=1`, but the
process that wrote the original cache was not identified, so existing
workspace caches still need this recovery once.

### Control-owned native provider packages

Sapo, SePay and KiotViet are installed from Control-owned packages rather than
Runtime source. Control exposes `native_package` metadata on each native catalog
entry and serves exact package bytes from its authenticated internal endpoint.
The install/update request must use `source: bundled:<provider>` and must arrive
on the exact extension-operations route with Control's signed intent headers.
Runtime verifies the signature with the private Runtime token over the verified
principal, method, path and encoded intent, then rechecks provider, agent, kind,
path, expiry, package version, definition revision and SHA-256. Only allowlisted
skill/reference Markdown is copied; Runtime generates `plugin.yaml`, a constant
`__init__.py` bootstrap and the installed `provider.json`. No package Python,
scripts, credentials or arbitrary paths are accepted.

The verified bytes are downloaded with the request's scoped MCP grant and cached
before the operation is queued. The worker consumes only the pinned digest and
never resolves the latest Control package. Installed inventory exposes
`native_package: {schema_version, definition_revision, package_sha256}`.
Idempotency compares stable provider/source/profile-generation identity rather
than the expiring intent. Approval, scanning, disable-first publication,
update/reset and removal behavior are unchanged. Old dev installs of the removed
Runtime packages have no compatible tools or connection form and must be
reinstalled from Control; Runtime does not delete profile data automatically.
The wire contract is in
[native provider packages](contracts/native-provider-packages-v1.md).

### Native plugin kinds and error codes

Native `kind: standalone` plugins are the only kind this API installs. Their
tools, hooks, commands and skills use the reviewed scan, approval and enable
lifecycle above. Portable and Claude-format packages continue through their own
format checks.

The manifest loader also recognizes `backend`, `exclusive`, `model-provider` and `platform`, but
these are not installable through this API. They require code and wiring that
ships with the Runtime image:

- `platform`: gateway messaging adapter; requires packaged channel support.
- `model-provider`: model provider; requires managed provider support.
- `backend`: pluggable backend for a core tool; requires packaged engine support.
- `exclusive`: single-provider category such as memory; requires packaged engine
  support.

An install or scan operation that encounters one reports the stable
`plugin_kind_unsupported` code, a fixed explanation, and ends `BLOCKED`. A
manifest the pinned loader cannot parse, or an unrecognized kind, remains
`plugin_manifest_invalid`. These checks classify manifests; they do not sandbox
plugin Python, so the scanner remains a review aid.

### Forbidden native registrations

Third-party user and project plugins may not call these pinned Hermes context
methods:

- `register_middleware`
- `register_approval_transport`
- `register_redaction_patterns`
- `register_secret_source`
- `register_dashboard_auth_provider`

For an otherwise complete native package, the scan performs a bounded,
non-executing AST review of `.py` files for explicit `ctx.<method>(...)` calls
and reports `plugin_capability_forbidden` with the fixed message `Plugin uses a
forbidden registration capability`. No plugin module is imported and no
`register()` is called during scan. The scan never needs execution authority,
and an unapproved artifact cannot cause import/register side effects.

The enforcing policy runs when an approved plugin is loaded: a per-manager
module facade removes those five methods from the plugin's context before its
`register()` runs. The same facade is used by native turns, the one-shot
`capacity_cli` and `worker_cli` launchers, and the gateway launcher. The
Runtime-owned shell agent launcher routes both managed and source/native
branches through `capacity_cli` before native discovery; its admission hook is
a no-op when no workspace is configured. `capacity_cli` imports the pinned main
first so its own `-p`/`--profile`/sticky-active-profile selector determines
`HERMES_HOME`, then bootstraps that selected manager before the first discovery.
A violation unloads the plugin and reports `plugin_capability_forbidden`; the
artifact digest and approval checks still run first. Normal `register_tool`, `register_hook`, `register_command`
and `register_skill` plugins are unchanged. Bundled plugins and byte-verified
required XNOBrain plugins are exempt; an entry-point, project, unknown-source,
or same-named-but-different-bytes plugin is not.

The AST review is a review aid, not completeness. Aliased contexts, dynamically
computed calls, and forbidden calls hidden in imported helpers are only known at
approved load time, where the mediated context guard enforces them. Invoking the
raw pinned engine directly, outside every Runtime launcher above, is outside
this policy. This is also not isolation: native plugin Python is still
executable and can import modules, open sockets, or reach engine internals
without using `ctx`. The network and filesystem boundary remains plan 017
Phase 2.

Shell hooks are created inert. Approval and enable are separate actions. The
engine's valid shell events and maximum timeout (300 seconds) are authoritative.
Lists expose a command label/digest, not full shell commands. Native consent
records and Runtime approval must agree; auto-accept settings cannot bypass the
preflight check. Plugin/gateway hook metadata is read-only.

Hooks written directly into `config.yaml` before managed hooks existed are
adopted into `.xnobrain/extensions/state.json` on the next load or validation.
The adopted record is disabled and unapproved, keeps its event, command,
matcher and timeout, and the entry is removed from `config.yaml`, so it never
runs until the user approves and enables it in the Hooks screen. Migration runs
under the same profile lifecycle lock as other extension state writes.

Hooks that share one command are independent. Disabling, revoking or deleting
one hook removes only its own event/matcher/command config entry; native consent
for the `(event, command)` pair is revoked only when no other enabled and
approved hook still uses it.

Tools report enabled, available, ready and missing requirements separately.
Persistent disabled toolsets remain an upper bound on per-run selections.

## Storage and operations

Profile state is below `.xnobrain/extensions/state.json`; actual Hermes plugin
artifacts remain under `plugins/<id>`. Mutable records are atomic and private.
Import removes executable approval state and native shell-hook consent; imported
plugin files remain inert until the receiving Runtime reviews them. An import
also removes the publisher's profile-owned `mcp_servers` from `config.yaml` and
keeps them quarantined in `.xnobrain/extensions/imported-mcp-servers.json`
(name, config and digest), because a stdio entry runs a local command. Nothing
quarantined ever launches. Saving a server through the destination's MCP
configuration API is the approval: Runtime records the exact saved digest in the
extension state, and a later config change no longer matches it, so the server
stays inactive until it is saved again.

The durable queue is `DATA_DIR/extension-operations/<agent-hash>.json`, with one
pending/running operation per agent. Operations return 202 and expose sanitized
status through owner-checked list/detail/cancel endpoints. Lifecycle workers do
blocking work off the event loop; Git staging and scan precede the short locked
publication step. Terminal history expires after seven days. No credentials or
raw subprocess output are included in operation records or responses.

Each accepted operation captures a random profile generation. The worker checks
it again under the profile lifecycle lock before mutation, so deleting and
recreating a profile under the same agent ID cannot receive stale queued work.
Publication writes a private, atomic `publication.json` intent before moving
plugin trees. Startup recovery validates the phase and artifact digests, restores
or retains only a matching tree, disables it, and revokes scan and approval
state; invalid or ambiguous intents block extension use for operator recovery.

States are `PENDING`, `PROCESSING`, `COMPLETED`, `FAILED`, `CANCELLED`, `BLOCKED`.
Restart reconciles interrupted work rather than replaying an unknown mutation.
UI polling survives navigation, recovers through the list API after reload, and
never automatically retries a mutation.

## HTTP surface

All paths below are relative to `/xnobrain/api/runtime/v1`; the existing JSON
envelope and stable error mapping apply. FastAPI generates OpenAPI at runtime.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/plugins/capabilities` | Runtime engine capabilities and `managed_provider_packages` schema versions |
| GET | `/agents-plugins/{agent_id}` | Plugin and managed MCP inventory |
| POST | `/agents-plugins/{agent_id}/install-catalog` | Control-resolved trusted recipe configuration; compatibility-gated |
| POST | `/agents-plugins/{agent_id}/{plugin_id}/approval` | Digest/revision-bound decision |
| POST | `/agents-plugins/{agent_id}/{plugin_id}/enable` | Enable reviewed artifact |
| POST | `/agents-plugins/{agent_id}/{plugin_id}/disable` | Disable on subsequent turns |
| PATCH | `/agents-plugins/{agent_id}/{plugin_id}/visibility` | Hidden preference |
| POST | `/agents-plugins/{agent_id}/{plugin_id}/probe` | Start read-only MCP probe |
| POST | `/agents-plugins/{agent_id}/{plugin_id}/disconnect` | Remove owned MCP configuration |
| POST | `/agents-extension-operations/{agent_id}` | Start install/scan/update/remove |
| GET | `/agents-extension-operations/{agent_id}` | Recover operation history |
| GET | `/agents-extension-operations/{agent_id}/{operation_id}` | Observe operation |
| POST | `/agents-extension-operations/{agent_id}/{operation_id}/cancel` | Request cancellation |
| GET | `/agents-tools/{agent_id}` | Effective toolsets and readiness |
| PATCH | `/agents-tools/{agent_id}/{toolset}` | Set persistent enabled state |
| GET | `/agents-hooks/{agent_id}` | Shell and read-only plugin/gateway metadata |
| POST | `/agents-hooks/{agent_id}` | Create inert shell hook |
| POST | `/agents-hooks/{agent_id}/{hook_id}/approval` | Approve exact hook digest |
| POST | `/agents-hooks/{agent_id}/{hook_id}/enable` | Enable approved hook |
| POST | `/agents-hooks/{agent_id}/{hook_id}/disable` | Disable hook |
| DELETE | `/agents-hooks/{agent_id}/{hook_id}` | Remove hook and revoke approval |

The catalog is owned by Control and served at
`GET /xnobrain/api/control/v1/plugins/catalog`; Runtime exposes only
`/plugins/capabilities`. For `install-catalog`, Control resolves `catalog_id`
and forwards the recipe through the signed trusted channel. Runtime rejects a
missing or forged recipe with `403 catalog_recipe_unavailable` and a recipe
whose ID does not match the body with `422 invalid_catalog_recipe`.

Operation creation accepts `kind`, `plugin_id`, optional public `source` and
`ref`, and a client-generated `idempotency_key`. Reusing a key with a different
payload is a conflict, except that an accepted native package operation returns
its existing record even if Control has published a newer package. A
`source: bundled:<provider>` install/update requires the signed Control package
intent and is rejected with `403 native_provider_intent_required` or
`403 native_provider_intent_invalid` without it. Download, digest and schema
failures occur before enqueue. Approval accepts `artifact_digest`, `approved`,
and `expected_revision`; hook approval uses `command_digest`. A toolset patch
accepts `enabled` and `expected_revision`. Secret recipe fields are write-only
and never used as background-operation inputs.

Operation responses include `plugin_id`. A failed or blocked operation keeps the
fixed public reason of an expected error in `error.message` (for example
`Plugin exceeds scan limits`); unexpected errors stay `Operation failed`.
`progress` is cleared when an operation fails. A `remove` operation for a
catalog integration (an id in the profile's catalog records with no plugin
artifact) stops its managed MCP connection and deletes the record; `remove` for
an id with neither an artifact nor a record fails with `plugin_not_found`
instead of reporting success.

Plugin inventory rows expose `kind: "native"` and managed MCP rows expose
`kind: "mcp"`, so Control can route a catalog entry to the plugin or MCP
lifecycle. `POST /agents-plugins/{agent_id}/{catalog_id}/disconnect` accepts a
native entry too: without `remove` it disables the installed plugin, and with
`remove=true` it removes the plugin artifact and its records, so an acknowledged
disconnect never leaves a native connection running. The response reports the
same `kind`. An id with neither a catalog record nor a plugin artifact still
returns `404 not_found`.

## Source verification

Run focused source tests in the existing Docker development images, including
`test_extension_engine`, `test_extensions_service`, operation-store tests,
`test_extension_imports`, `test_plugin_catalog`, and profile-template tests.
Engine tests must use the exact pinned artifact; skipped engine tests are not
proof of compatibility. UI requires route, feature flag, catalog, Tools and
operation-tracker tests plus no-emit TypeScript checking. Control requires
feature-gate, personal-context, environment propagation and navigation tests.
No production bundle/image or deployment is needed for source verification.

### Implementation evidence (2026-11-03)

Source work is on local branch `codex/plugins-hooks-catalog` in the workspace,
Runtime, UI and Control repositories. The final focused Runtime command ran
55 tests successfully across engine, API, service, operation recovery, import,
catalog, feature-flag and profile-template modules, against the existing
`xnobrain-runtime:dev` image. Ruff check and format-check passed for all 17 new
extension Python files. The root wiring, release-script and development-stack
suites passed 45 tests. These are source checks, not deployment evidence.
UI verification passed 111 tests across seven focused files and
`tsc --noEmit`, including dangerous-scan activation controls and sanitized
scan details in the explicit approval dialog.
Control source checks passed for `internal/config`,
`internal/domain/uicomposition`, `internal/remote`,
`internal/services/workspace`, `internal/v1/handlers/gateway`,
`internal/v1/routes` and `internal/nodegateway` in its existing development image.

Broader Runtime verification also exposed four existing skill-catalog/bootstrap
failures. Running those same four cases against an archive of the unchanged
Runtime HEAD with the same image reproduced them; they are outside this change.
The broader Control handlers package has six failing groups involving auth,
route order and workspace proxy responses. The exact six groups also fail on
an unchanged Control HEAD archive in the same development image.
No application-stack browser smoke test or image build is claimed here.

### Follow-up verification (2026-11-03)

Catalog MCP activation was completed after the summary above. Commands run in
the existing `xnobrain-runtime-1` dev container (with
`RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT` unset so temporary test profiles are
allowed):

- 63 Runtime tests across managed MCP, isolation, engine, imports, operations,
  API, service, catalog, feature-flag and profile-template modules: all pass.
- Ruff check and format-check pass on every changed Runtime Python file.
- UI: 108 tests in seven focused files and `tsc --noEmit` pass, after
  restricting the app to en, vi and zh (es/fr/de/ja locale files removed).
- Control: `go test` passes for the changed config, domain, nodegateway,
  remote, services, gateway and routes packages.
- Root: 45 wiring/release/dev-stack tests pass.

Also fixed: worker validation errors (for example `plugin_manifest_invalid`)
were reported as a generic 503 because the worker exit code hid the code. The
worker now reports a code, and the parent maps only allowlisted codes.

Not done: no live MCP provider was contacted, no browser smoke test was run,
and no image was built or deployed.
# Installing plugins from Git and ZIP uploads

Git installs accept an optional `path` subdirectory (up to 512 characters) to
select a plugin folder inside a repository. A 40-character commit SHA in `ref`
pins the fetched revision; installed inventory reports `commit`, `pinned`, and
the selected `path`.

`POST /agents-plugins/{agent_id}/upload` accepts multipart fields `plugin_id`,
`file`, and optional `idempotency_key`. The filename must end in `.zip` or
`.plugin`; archives are limited to 3 MiB compressed. ZIP extraction allows at
most 2,000 entries and 32 MiB uncompressed, rejects symlinks, traversal,
absolute/drive paths, duplicate names, and compression ratios above 100 for
files over 1 MiB, and ignores `__MACOSX/` and `.DS_Store`. A common top-level
folder is stripped. Uploaded plugins follow the same scan, approval, and enable
flow as Git installs. Their reported commit is `upload:` plus the extracted
tree digest, and `pinned` is false. Updating an uploaded plugin requires a new
upload.

## Personal workspace plugin marketplaces

Personal workspace owners can register up to 20 public Git marketplaces. Runtime
clones each repository synchronously, reads a bounded Claude or Codex marketplace
manifest (up to 1 MiB), and stores its parsed entries below
`DATA_DIR/extensions/marketplaces.json`. Each marketplace is capped at 1,000
manifest entries; any excess entries are recorded in `skipped` with reason
`entry_limit` (preserving each entry's name when present). Unsupported package
managers (`npm`, command sources), invalid names, and invalid Git sources appear
in `skipped` with a reason code. Relative and `local` entries are installed from
the marketplace repository at the exact commit that was read, with their
validated subdirectory passed as `path`; `github`, `url`, and `git-subdir`
source objects preserve any declared `path` subdirectory.

- `GET /plugins/marketplaces` returns `{ "marketplaces": [...] }`.
- `POST /plugins/marketplaces` accepts `{ "source": "owner/repo[#ref]" }` and returns
  a marketplace with HTTP 201.
- `POST /plugins/marketplaces/{marketplace_id}/refresh` reclones and reparses it.
- `DELETE /plugins/marketplaces/{marketplace_id}` removes only the marketplace record.

Marketplace discovery does not install code. The UI submits a selected entry to the
existing extension install operation with its source, path, and pinned ref. It therefore
uses the same scan, approval, and enable lifecycle as any other Git install.

When converting a Claude Code plugin (`.claude-plugin/plugin.json`), Runtime
normalizes custom `skills` paths declared in the manifest when they resolve
safely inside the package root, and accepts both wrapped
`{"mcpServers": {"name": {...}}}` and direct `{"name": {...}}` shapes in
`.mcp.json`. Remote HTTP transports (`http`, `streamable-http`,
`streamable_http`, `streamablehttp`, or URL entries without a `command`) are
normalized to `streamable-http` and may include public HTTPS query strings (for
example `https://mcp.context7.com/mcp?client=claude-code-plugin`). Unsupported
entries (such as `stdio`/`sse` MCP servers, hooks, agents, commands, or invalid
skill paths) are dropped and listed in `dropped_components`. A package with no
supported skills or remote HTTPS MCP servers is rejected.

## MCP credentials for plugins and custom servers

Portable plugin MCP servers that declare OAuth or header placeholders are
never connected directly with credentials. Inventory rows include the declared
HTTPS URL, auth kind, the declared key header (`auth_header`, the first header
whose value is empty or a `${...}` placeholder) and installed plugin `commit`
revision (uploaded archives use `upload:<digest>`). The UI obtains host
approval, creates a Control connection, and stores its ID through `PUT
/agents-plugins/{agent_id}/plugins/{plugin_id}/mcp/{server_name}/connection`.
`connection_id` must be a UUID and is stored in canonical lowercase form.
`DELETE` on that path clears the mapping. Runtime uses a mapping only while its
revision matches the installed commit; otherwise the server remains
`needs_sign_in`. Plugin updates change the revision and removal clears mappings.

Custom HTTP MCP entries may store `xnobrain_connection_id`. The settings UI
moves literal header values to Control before saving that ID. Runtime keeps the
displayed upstream URL and ID, rebuilds the proxy URL for chat, and drops
headers during sync. Stdio entries remain unchanged.

## Connect card from Brain chat

Brain signed runs expose the read-only `xnobrain_integration_connect` tool
(toolset `xnobrain_integration_connect`). It accepts `kind` (`catalog_mcp`,
`plugin_mcp`, `custom_mcp`, `manage_mcp`, `channel`, `toolset`, or
`library_plugin`), an optional target `agent_id` (default `big-brother`), the
matching `catalog_id` or `plugin_id` + `server_name`, an optional public HTTPS
`url` for `custom_mcp`, a `toolset` id plus `enabled` for `toolset`, and an
optional `reason`. For `channel`, it also accepts `platform` (`zalo` or
`zalo_bot`) and no MCP fields. It has no field for headers, keys, tokens,
environment, QR callback values, or other secrets, and it never installs,
enables a channel, reads or saves channel credentials, or changes settings. It
validates the target agent, the catalog entry or installed plugin MCP server,
the custom URL, the mutable/available toolset, the catalog-or-installed Library
plugin, or the owned Personal channel target, then returns the connect request
plus an instruction to finish credentials in the card. For `catalog_mcp`, Runtime
fetches the plugin catalog from Control's internal
`/xnobrain/api/control/internal/v1/plugins/catalog` endpoint using the run's
scoped MCP grant and checks Runtime's own `ExtensionsService.capabilities()` for
engine MCP isolation support. If Control's catalog cannot be reached or the
grant is missing, the tool fails closed with `catalog_unavailable` without
leaking the grant.

Toolset and Library plugin cards follow the same read-only rule. `kind='toolset'`
validates `toolset` through `ExtensionsService.list_toolsets(read_only=True)` and
fails with `toolset_unknown`, `toolset_not_mutable`, or `toolset_unavailable`
before returning the current and desired state plus the toolset revision. The
agent's social channel tools are not a toolset; naming them returns
`social_tools_use_channel` and must be handled through `kind='channel'`.
`kind='library_plugin'` resolves the identifier against installed plugins and
Control's executable (`kind: native`, installable) catalog entries, returning
`library_plugin_unknown` or `library_plugin_unavailable` otherwise. The returned
request carries `plugin_id`, `source` (`bundled:<id>` when not yet installed),
and the current installed, approval, and scan state. When present, `source` must
equal `bundled:` + `plugin_id`; the card rebuilds it from the plugin id rather
than trusting the event text. Neither kind installs,
scans, approves, enables, or toggles anything; the card performs every step and
the user confirms it. Neither kind carries credentials in its arguments or
events.

The first web channel connect does not require an existing `owner.json` or an
already-enabled channel. A verified signed Personal principal is checked
read-only against the durable profile marker and any existing channel owner;
Runtime returns the agent profile without creating an owner binding, enabling a
channel, or writing config/`.env`. Foreign subject/tenant/org values fail
closed. Later configuration still writes the verified owner on enable/patch.

Zalo-hosted Brain runs use an explicit typed read-only `HostAuthority`
tied to the persisted channel owner, exact agent, and source platform; it can
request only the same owner's channel connect target and cannot authorize
MCP/extension management. Arbitrary mappings, duck-typed objects, and
caller-provided `_channel_host_authority` payloads are rejected; the internal
authority is injected only by the verified channel-turn service and is not
persisted in the run record. Verified web runs still require a genuine signed
`TrustedRequestContext`. The channel payload derives display name and
`auth_kind` on the server (`qr` for Zalo Personal, `api_key` for Zalo Bot);
model-provided URLs and MCP fields are rejected.

The tool result becomes a live event after a successful `tool.completed`:

```json
{
  "event": "integration.connect_requested",
  "run_id": "run_...",
  "timestamp": 1793950000.0,
  "tool_call_id": "call_...",
  "request": {
    "id": "6f1c...",
    "kind": "catalog_mcp",
    "agent_id": "big-brother",
    "display_name": "Notion",
    "auth_kind": "oauth",
    "catalog_id": "notion",
    "recipe_revision": 2,
    "reason": "You asked to connect Notion."
  }
}
```

A channel request uses a reduced, secret-free shape:

```json
{
  "event": "integration.connect_requested",
  "request": {
    "id": "6f1c...",
    "kind": "channel",
    "agent_id": "big-brother",
    "display_name": "Zalo Bot",
    "auth_kind": "api_key",
    "platform": "zalo_bot",
    "reason": "Connect this channel."
  }
}
```

A toolset request carries no auth kind and no MCP fields:

```json
{
  "event": "integration.connect_requested",
  "request": {
    "id": "7a2d...",
    "kind": "toolset",
    "agent_id": "big-brother",
    "display_name": "Web",
    "toolset": "web",
    "enabled": true,
    "current_enabled": false,
    "revision": 3,
    "reason": "You asked to enable web."
  }
}
```

A Library plugin request carries install, approval, and scan state, never a
credential:

```json
{
  "event": "integration.connect_requested",
  "request": {
    "id": "8b3e...",
    "kind": "library_plugin",
    "agent_id": "big-brother",
    "display_name": "Figma",
    "plugin_id": "figma",
    "source": "bundled:figma",
    "installed": false,
    "enabled": false,
    "approval_required": false,
    "approved": false,
    "scan_status": "NOT_SCANNED",
    "reason": "You asked to install Figma."
  }
}
```

The same JSON is in the stored tool message so history replay rebuilds the
card without new persistence. Malformed or failed results emit nothing. Gateway
turns cannot render a React card: the Runtime drains this event and returns a
plain instruction to finish in the owned web conversation. It never uses
`RUNTIME_CONTROL_URL`, a model-provided URL, or an invented hostname, and it
never asks for a token or QR callback value in Zalo. When no authoritative
public UI origin is configured, no link is fabricated.

After a completed Brain reply, Runtime makes one small side model call
(bounded to 3 seconds) and may emit up to three suggested next user messages
just before `run.completed`:

```json
{
  "event": "run.suggestions",
  "run_id": "run_...",
  "timestamp": 1793950001.0,
  "suggestions": ["Connect Google Drive too", "Show my installed plugins"]
}
```

Suggestions are one line, at most 80 characters, deduplicated, and not
persisted. Timeout, error, or empty output emits nothing. The event is sent
just before `run.completed` because the durable-run relay stops appending
events after a terminal status; that ordering is what lets suggestions reach
the UI.

## Read-only integration status

The same signed runs expose `xnobrain_integration_status` (toolset
`xnobrain_integration_status`), installed together with the connect tool. It
takes an optional `agent_id` resolved and authorized by the connect tool's own
target helper, an optional `sections` subset (`channels`, `mcp`, `plugins`,
`toolsets`, `catalog`, `actions`), and an optional short `catalog_query`. It
returns compact JSON under `status`: the personal or organization authority and
target agent, per-registry channel state plus the social-tools owner switch,
managed catalog MCP servers and raw `mcp_servers` entries flagged `unmanaged`
with `chat_status`, installed plugins with approval and declared MCP state,
toolsets, Control catalog availability and up to five query matches, and the
connect kinds that currently apply plus the card to use for toolset and Library
plugin changes (the Tools-tab and Plugins-page paths remain only as a fallback
when those kinds are unavailable). URL query strings are stripped; headers, environment values, tokens, and
OAuth data are never returned. It authorizes the target once, before any
section, with a read-only profile check that applies the same owner-or-grant
rule as extension reads and never claims the owner marker; a missing extensions
service fails the whole call with `integration_status_authority_unavailable`.
It calls `list_plugins` with
`recover_publication=False` and a read-only profile resolution that never
claims the owner marker. A disabled feature reports `disabled` and each section
reports its own `error` without hiding the others. The bundled
`brain-integrations` skill is installed at startup for Brain only.

## XNO-hosted platform MCP

Catalog entries whose recipe declares `auth.kind = platform` and
`endpoint_mode = platform` (currently `xno-financial-statements`) install with
no fields and no `connection_id`; either is rejected with
`422 invalid_catalog_fields`. The stored server holds only `url` and
`xnobrain_platform_id` (a lowercase catalog ID, never combined with headers,
a command, or `xnobrain_connection_id`). For chat, Runtime always rebuilds the
URL as `RUNTIME_CONTROL_URL` +
`/xnobrain/api/control/internal/v1/mcp/platform/{xnobrain_platform_id}` and
sends only the current Control MCP grant; Control injects the hosted server's
credential, which never reaches Runtime. Without `RUNTIME_CONTROL_URL`, the
install fails with `503 mcp_unavailable`.

Organization workspaces (`RUNTIME_WORKSPACE_OWNER_KIND=organization`) install
catalog entries for the exact organization agent authorized by the signed
management header; the stored connection still belongs to the organization, so
it survives administrator changes while only that agent's runs can use it. With
`FT_ENABLE_XNO_MCP` on (the default) and a Control URL configured, Runtime also
adds `xnobrain-xno-financial-statements` to each profile's managed servers in
memory as an optional server. It is not written to the profile, and an installed
server of the same name wins. Like other Control-proxied servers, it reports
`needs_sign_in` until a chat run supplies a grant.

For signed personal Brain chat turns, Runtime also includes this optional
server in memory when both XNO Data and XNO MCP are enabled and the turn
has a Control MCP grant. Other personal profiles, isolated rooms and
channel turns do not inherit this automatic declaration. Explicit catalog
installations retain precedence. Control authorizes each upstream call.

### Brain workflow discovery

`xnobrain_workflow_list` retains personal `workflows` and `available_agents`.
For personal Brain chat from the dashboard it also queries Control for
read-only `organization_workflows` using the session filter. Optional `query`
matches names and `cursor` continues the organization list. A nonempty
`next_cursor` indicates more results. Only `organization_status=ok` means
Control verified that page. Neither `unavailable` nor `not_scoped` proves
absence. Organization IDs are not editable personal team IDs.
