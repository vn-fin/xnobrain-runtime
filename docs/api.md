# HTTP API

FastAPI generates the authoritative interactive contract at
`/xnobrain/api/runtime/swagger_docs` and JSON schema at `/xnobrain/api/runtime/openapi.json`.
Hermes CLI native routes remain available under `/api`; XNOBrain's
application API is exclusively namespaced beneath `/xnobrain/api/runtime/v1` and is
grouped by feature:

- `/xnobrain/api/runtime/v1/agents`, `/profiles`, config, skills, memory, workspaces,
  MCP, providers, and cron
- `/xnobrain/api/runtime/v1/conversations` for history and structured SSE runs
- `/xnobrain/api/runtime/v1/analytics` for UTC usage series and per-agent weekly budgets
- `/xnobrain/api/runtime/v1/teams`, `/bundles`, `/notifications`, limits, and deployment
- `/xnobrain/api/runtime/v1/sandboxes` for local runtime information/setup

JSON responses use `{success,data,message,status_code}`. SSE sends structured
Hermes lifecycle objects and terminates with `data: [DONE]`.

During a Control-managed VM rebalance, new mutations return that envelope with
HTTP/status_code 503, `data.code=workspace_rebalance_maintenance`,
`Retry-After: 5`, `Cache-Control: no-store` and
`X-XNOBrain-Maintenance: vm-rebalance`. Passive reads/streams stay observable;
admitted task lineages finish under the graceful activity gate. Clients must not
automatically replay rejected work. Private prepare/status/resume management
RPCs remain available for fenced recovery, including after feature disable.

Agent responses include `workspace_path`, the server-selected absolute workspace
directory. Chat clients use it to qualify dropped file references for the agent;
workspace file API requests and structured image paths remain relative. This is
an additive response field: older clients ignore it, and newer clients retain
relative references when connected to older runtimes. It grants no file access;
the existing profile and path checks still apply.

Conversation runs accept an optional request-scoped `attachment` or
`attachments` list on `POST /xnobrain/api/runtime/v1/sessions/{id}/runs`.
Each sketch is `{kind:"diagram", filename, mime_type:"application/xml",
content}` with XML root `mindmap`. Legacy unversioned XML contains one rooted
hierarchy (`parent`, `order`, optional `collapsed="true"`). Version 2 may also
contain up to 80 directed references as
`<edge id="…" source="…" target="…" />`; an edge may also carry eight comma-separated `points` offsets for four draggable corners, each bounded to ±1000; hierarchy connectors remain implicit.
References also accept optional `sourceSide` and `targetSide`, each one of
`top`, `right`, `bottom`, `left`, selecting the midpoint port on that topic.
Omitted sides retain legacy right-source/left-target behavior. UI and Runtime
must be updated together before sending these optional attributes to an older
strict validator. Display routes avoid measured topic bounds; automatic detours
are not serialized, while the selected ports and manual bend offsets are.
A `flowchart` root is malformed. Filenames are `mindmap.xml` or `sketch.xml`, with `-2` and later
for extra files; `flowchart.xml` still matches the filename pattern but its
content must be a mind map. At most eight diagrams per run.
Runtime validates size and XML, then merges each XML into the model prompt in order. Mind maps
are prefixed with `User mind map (hierarchy with optional directed references):`. The UI must not put the XML in `input`.
Text-only mixed-version requests omit `attachment` and `attachments`.
`FT_ENABLE_COMPOSER_SKETCH` defaults on. Disabled runtimes return `404`
`feature_disabled`. Malformed XML is `422`; unsupported explicit versions are `422` `attachment_unsupported`; oversized graphs are `413`.
Attachments are never forwarded as unknown Hermes fields.


The namespace and current version are defined once in
`xnobrain/routes/definition.py`. Each feature owns a route module in
`xnobrain/routes/` and a matching operation module in
`xnobrain/handlers/operations/`; `routes/setup.py` only assembles those
groups. Business logic remains in the feature services under
`xnobrain/services/`.

Runtime statistics are available as a snapshot at
`/xnobrain/api/runtime/v1/sandboxes/detail` and as one-second SSE updates at
`/xnobrain/api/runtime/v1/sandboxes/detail/stream`.

Storage statistics include additive `metrics.storage_volumes` entries for
`root` and, for containers with a separate data mount, `data`. Each entry has
`name`, `available`, `used_bytes`, `total_bytes`, and a diagnostic `source`.
The Btrfs container implementation reads the mounted subvolume's qgroup
counter and its matching enforced quota: referenced bytes for a referenced
limit, or exclusive bytes for an exclusive limit. It never substitutes the
shared pool's `statvfs` capacity for an unavailable Btrfs quota. Unsupported
quota modes, inaccessible counters and shared overlay layers report
`available: false` with null byte values.

`metrics.disk_metrics_available` is true only when every reported volume is
available. Legacy `disk_usage_bytes` and `disk_total_bytes` are their sums when
available, otherwise zero; consumers must honor the availability flag. Root
and data limits remain independent and cannot borrow each other's free space.
VMs retain the existing root-filesystem disk measurements and single disk card.
`info.resources.root_size` describes only the root volume.

`info.type` distinguishes `container` and `virtual-machine`. Runtime detects
container markers by default; an operator may set `RUNTIME_INSTANCE_TYPE` to
`container`, `virtual-machine` or the alias `vm`. This describes the running
environment and does not provision or convert an instance. The UI labels its
settings tab and environment type accordingly while retaining the `/settings/vm`
route. The same metrics provider feeds detail snapshots and workspace SSE.

Memory statistics include the optional additive field
`metrics.memory_occupied_bytes`: RAM occupied **including cache**. Without a
finite cgroup quota, it is `MemTotal - MemFree` from the same `/proc/meminfo`
sample; with a finite cgroup quota, it is the selected cgroup's aggregate usage
(bounded by its limit), which already includes cache. It is omitted when the
required free-memory counter is unavailable. The UI uses this value for its
existing Memory tile/bar/percentage and falls back to `memory_bytes` for older
runtimes. Labels and layout remain unchanged.

`memory_bytes` retains its existing semantics for other consumers: system
`MemTotal - MemAvailable`, or aggregate cgroup usage. `memory_available_bytes`
also retains its meaning: system `MemAvailable` (which includes estimated
reclaimable memory), or unused cgroup quota. Available memory is not the
complement of cache-inclusive occupied memory. These figures describe the
workspace, not host QEMU RSS/PSS. This change does not alter RAM allocation,
admission thresholds, or cache lifecycle.

Agent execution activity is available as a compatibility snapshot at
`/xnobrain/api/runtime/v1/agents/activity`. UI clients should use the
`/xnobrain/api/runtime/v1/agents/activity/stream` SSE endpoint, which emits an
`activity` event initially and whenever an agent changes between `idle` and
`running`. The runtime caches the database-backed Kanban portion for ten
seconds so status monitoring does not continuously scan every board.

Conversation SSE `tool.started` and `tool.completed` events carry
`tool_call_id` from the embedded executor. Clients correlate concurrent calls
and persisted tool results by this ID, including multiple calls to the same
tool. Each start/completion is projected once from the structured executor
callbacks; existing preview, duration, error, and write-approval behavior is
preserved. Older streams without IDs are supported only when a running tool
can be matched unambiguously. History reconstruction uses persisted
`tool_call_id` and tool result error fields.

`tool.started` also carries the executor's structured input in `args` for every
tool, including an empty object for tools with no parameters. It is available
while the tool is still running, so the activity input tab does not depend on
completion or a history reload. Legacy callbacks without structured input may
omit `args`. These inputs are conversation data on the existing authenticated
stream, not application logs or telemetry.

Conversation SSE emits `provider.retrying` as soon as a retryable model request
fails, before its retry backoff. It carries `run_id`, `timestamp`, optional
`status_code`, `retry_attempt` (1–5), and `max_retries` (5); it never carries raw
provider errors or request content. The run stays active and can be stopped.
Each model request allows the initial attempt plus at most five retries;
transport recovery cannot restart this budget. Non-retryable failures stop
immediately. Existing terminal events report exhaustion, completion or cancellation.

Agent budgets use `weekly_usd` at
`GET|PUT /xnobrain/api/runtime/v1/analytics/agents/{agent_id}/budget`. The
default is unlimited (`weekly_usd: null`); the minimum configured limit is USD 1,
and clearing the value (`null`) restores unlimited. Weeks run Sunday 00:00
through the following Sunday 00:00 UTC, and the response returns both boundaries
as RFC3339 timestamps. When a limit is configured, a new conversation run or
team task is accepted only while every participating agent has
`spend_usd < weekly_usd`. The check happens once at top-level execution
acceptance; event streams, ordinary API routes, and internal team/sub-agent
calls do not repeat it. Rejection uses HTTP `429` with code
`weekly_budget_exceeded`. An accepted execution is never stopped mid-run when
it takes usage over the limit.

Runtime analytics read only the current profiles' Hermes `state.db` ledgers.
Runtime does not open a router SQLite database or call router management usage
APIs. Central personal/organization limits and durable usage history are served
by Control from the centralized router data path.

Provider connections, credentials, connection tests, and organization limits
are administered through the authenticated Control API. Runtime exposes no
provider-connection mutation routes and its API key cannot be used with
router management paths.

`GET /providers` and `GET /providers/{provider_id}/models` are read-only views
of the model catalog authorized for the current workload. Runtime obtains that
catalog from the centralized router's OpenAI-compatible `GET /models` endpoint.
`GET /providers/{provider_id}/models/{model}/reasoning` returns those same
provider/model-specific values plus `default_reasoning`; model IDs containing
`/` are supported. `default_reasoning` is derived from the live ordered model
catalog: the second supported level is preferred, the only level is used when
there is one, and models without reasoning metadata return `auto`. Agent and
Smart Route reasoning may be stored as `auto`; concrete model execution
resolves it through this metadata instead of a hard-coded effort.
The Agent Settings reasoning-effort selector persists the profile default through
`PATCH /agents/{agent_id}/config` using `reasoning_effort`. Supported configuration
values are `auto`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`;
`ultra` is temporarily unavailable for new settings. Previously saved `ultra`
values remain readable and require an explicit supported replacement.
The UI offers the selected model's available levels plus `auto`.
An explicit `none` remains disabled; it must not be converted to `medium`.
The legacy `reasoning: false` switch disables reasoning, while `reasoning: true`
re-enables a disabled setting at `medium`. Effort is an inference setting, not a
reasoning-text visibility toggle. This profile setting is not a per-session
override and does not change an already-running agent instance.
Smart Route blends resolve at model-inference boundaries rather than only once
for an entire agent run. The initial user turn is classified once and reused;
later model continuations after tool results, goal-continuation prompts, and
delegated tasks are classified independently. Mixed-difficulty delegation
batches are grouped into cost-homogeneous execution waves, while explicit
delegation provider/model overrides remain authoritative. If a later routing
classification is temporarily unavailable, the active model continues instead
of failing the run. Supported reasoning values come from provider model
metadata and may include `none`, `minimal`, `xhigh`, and `max` in
addition to `low`, `medium`, and `high`.

## Private Community full-profile snapshot transport

`POST /xnobrain/api/runtime/v1/community/snapshots/{agent_id}/export` has an empty
request and streams `application/zip`; `X-Snapshot-SHA256` is the lowercase
SHA-256 of the exact ZIP, `X-Snapshot-Size` its byte count, and
`X-Snapshot-Inventory` a content-free JSON summary (categories, counts, sizes,
conversation count, excluded paths). This header is bounded to 8000 ASCII bytes
for the HTTP relay and Control. `excluded_path_count` counts the full exclusion
list; `excluded_paths_truncated: true` marks a shortened preview (at most 32
paths) when the full list exceeds the header budget. The ZIP manifest always
retains the complete `excluded_paths`; archive bytes, digest, scanner validation
and clone behavior are unchanged. Export requires a named profile with a
durable `.community-profile-owner.json` principal/tenant/organization binding
matching the verified caller; existing unbound profiles and Brain fail
closed. It requires `config.yaml`, a consistent `state.db`, `HERMES.md`, and
`workspace/AGENTS.md`. Manifest `snapshot_kind=community-full-profile-v1`
contains an exact checked `file_inventory`, `excluded_paths`, and category
counts; the outer ZIP SHA-256 cannot be embedded in its own bytes. Credentials
and local authorization files are excluded, but conversation content—including
secrets inside chat—is copied unchanged after explicit Control confirmation.

`POST /xnobrain/api/runtime/v1/community/snapshots/import` streams the exact ZIP
with `Content-Type: application/zip` and private signed headers
`X-XnoBrain-Community-Snapshot-SHA256`, `-Size`, and `-Idempotency-Key`.
The signature binds the verified principal, exact method/path, archive digest,
decimal size, and operation ID; imported bytes must match both claims. Runtime
validates the ZIP and staged SQLite, detaches publisher session identity, resets
approvals, cron, MCP grants and Router settings, then atomically creates a
distinct receiving profile bound to the verified caller. The response is HTTP
201 with `data.agent_id_mappings`, `data.sha256`, and `data.size` (bytes). The
same verified recipient, operation ID, and archive replay the existing profile;
different bytes or a conflicting marker return an error without overwriting
data. Both routes require a verified Control principal and exact private snapshot
HMAC assertion translated through the node gateway. The public Control Runtime
wildcard must deny these paths; these routes are not browser APIs and cannot be
used to bypass publisher consent, S3 validation or listing policy.

## Safe marketplace package export

Community delivery amendment (2026-10-08): private
`POST /xnobrain/api/runtime/v1/skill-community/installations` accepts only an
exact Control-signed payload, bound to verified recipient, method, path, body
SHA-256, byte count and operation. Installs remain disabled and use atomic
staging with recipient-bound receipts; replay preserves consumer edits.
`GET /xnobrain/api/runtime/v1/skill-community/installations/{operation}/receipt`
recovers metadata only. Snapshot receipt recovery uses
`GET /xnobrain/api/runtime/v1/community/snapshots/receipts/{operation}`.

Legacy `POST /xnobrain/api/runtime/v1/marketplace/install` and `/update` also
require the private signed delivery context. The Control compatibility handler
resolves stored package bytes; public supplied headers are not authority.
`GET /xnobrain/api/runtime/v1/marketplace/installations/{installation}/receipt`
checks recipient and digest and returns no package content. Control may recover
a previously admitted receipt after unlist/revoke, but must freshly authorize
any missing delivery. Own-local-file operations keep their existing ownership
checks.

Installed-skill publication adds
`POST /xnobrain/api/runtime/v1/skill-community/exports`. Control supplies a verified
personal principal and a versioned reference selecting one installed skill.
Skill inventory entries expose `bundled: boolean` from the installed default catalog
and profile seed manifest. Community's agent-skill picker only offers `bundled: false`
entries, independently of their enabled state; ordinary skill-management lists retain all entries.
Runtime returns bounded UTF-8 files for a private Control draft without mutating
the agent. See [the selected-skill export contract](contracts/skill-community-export.md)
for ownership, limits, exclusions, errors and publication consent.
Entries also carry `title`, the optional display name from the SKILL.md front
matter. `GET /agents-skills/{agent_id}/{skill_id}` returns one entry plus its
SKILL.md text in `content`; Brain control skills answer `403 protected_skill`.

`POST /xnobrain/api/runtime/v1/marketplace/agents/{agent_id}/export` builds a
typed, deterministic publication package from the selected existing local agent.
The request is `{"license":"MIT"}`; the response data contains the Control
candidate fields `definition`, `requested_permissions`, `compatibility`, and
`license`, plus `schema_version`, `source_agent_id`, a canonical `sha256:`
`digest`, an ordered file manifest, enforced limits, and an exclusion report.
The digest covers the definition, requested permissions, compatibility, and
license using sorted compact UTF-8 JSON, matching marketplace version digest
material.

The export allowlist contains required `SOUL.md` and `workspace/AGENTS.md`,
enabled skill `SKILL.md` files, and UTF-8 regular files in each skill's
`references/`, `scripts/`, and `assets/` directories with approved extensions.
Exact category-level `DESCRIPTION.md` packaging metadata below `skills/` is
validated and omitted; it is never included in the package or digest. Other
visible files outside a discovered skill package fail with HTTP 422 and code
`marketplace_export_unsupported_skill_file`. Only display name, description,
model slot, and reasoning effort are copied
from profile configuration/metadata. Tool and MCP names are declarations; MCP
URLs, commands, headers, environment and other connection details are not
exported. Runtime grants no requested permission as a side effect of export.

The export is bounded to 202 files, 1,000,000 bytes per file, 10,000,000 total
bytes, 100 skills, 100 safe skill assets, and path depth 12. It rejects missing
required definition files, invalid UTF-8, non-regular files, symlinks anywhere
in the skills tree, path escapes, unsafe/case-colliding names, oversized input,
and common credential patterns in otherwise public content. It never traverses
or exports `.env`, credentials, provider/MCP connection values, `USER.md`,
memories, conversations/history/sessions, state databases, logs, caches, or
private workspace files. This endpoint is intentionally separate from the full
portable profile export and does not modify marketplace installation flow.

Portable profile example:

```bash
curl -fsS -X POST http://localhost:5173/xnobrain/api/runtime/v1/bundles/export \
  -H 'Content-Type: application/json' \
  -d '{"agent_ids":["agent-id"]}' -o profiles.zip
curl -fsS -X POST http://localhost:5173/xnobrain/api/runtime/v1/bundles/inspect \
  -F file=@profiles.zip
curl -fsS -X POST http://localhost:5173/xnobrain/api/runtime/v1/bundles/dry-run \
  -F file=@profiles.zip
curl -fsS -X POST http://localhost:5173/xnobrain/api/runtime/v1/bundles/apply \
  -F file=@profiles.zip
```

All application endpoints are local; the project does not expose Enterprise
proxy, device-pairing, dashboard, or observability routes.


## Immutable conversation ownership

`POST /sessions?agent=<agent-id>` (and the hidden legacy `/conversations` alias)
accepts an optional typed `ownership_context`. Omission creates an explicit Personal
binding. Non-Personal bindings require the Control-verified private facade identity;
direct callers fail closed. The immutable context is returned by create, list, detail,
goal/subgoal, and durable run responses. Existing unlabeled Hermes sessions are
atomically backfilled Personal on first access. Run bodies cannot override owner,
organization, context, payer, or sponsor grant. See
[`contracts/conversation-ownership-v1.md`](contracts/conversation-ownership-v1.md).

## Unified workspace event stream

`GET /xnobrain/api/runtime/v1/events/stream` is the preferred browser SSE
subscription for shared workspace state. It multiplexes three event families:

- `agent.activity` — `{agents, updated_at}` activity snapshots;
- `workspace.stats` — the existing sandbox detail/VM status projection;
- `kanban.connected` and `kanban.task` — default-board connection and task events.

The Runtime starts one concurrent producer for each family and fans them into a
bounded queue. Disconnecting the SSE response cancels every producer. The
legacy `/agents/activity/stream`, `/sandboxes/detail/stream`, and
`/kanban/boards/{board_slug}/events/stream` endpoints remain available for
backward compatibility, but new browser code should use the unified stream.

## Organization artifact workspace adapter

The private Runtime exposes inspect, approved publish, and verified import operations under `/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/organization-artifacts`. Transfer capabilities are supplied ephemerally by Control. Imports reject unsafe paths/protected profile areas, stage bytes, enforce size/SHA-256, and atomically rename into the selected workspace. Publish requires `approved: true` and never returns a local absolute path.

### Organization connections

The Runtime runs delegated organization work only for organizations it is
connected to. The member's browser drives the connection; the Runtime never
receives a browser credential.

- `GET /xnobrain/api/runtime/v1/organization-connections` returns
  `{items: [{organization_id, state, last_heartbeat_at, error_code}]}` where
  `state` is `pending`, `connected`, `error`, or `revoked`.
- `POST /xnobrain/api/runtime/v1/organization-connections`
  `{organization_id, enrollment_token}` stores a one-time token issued by
  Control's `POST /organizations/{organization_id}/runner/enrollment-tokens`
  and returns `202` with the `pending` connection. The token must belong to
  the named organization (`400 invalid_enrollment_token`); a Runtime without
  `RUNTIME_CONTROL_URL` returns `503 organization_connector_unavailable`.
- `DELETE /xnobrain/api/runtime/v1/organization-connections/{organization_id}`
  stops that connection and deletes its local credential and journals.

Each organization keeps its device credential, command inbox, and result
outbox in `organization-connector/<organization_id>/` (credential file mode
`0600`); the Ed25519 device key in `organization-connector/` is shared. Each
connection runs its own enroll, inventory, heartbeat, and poll loop, so one
organization's failure never stops another. A refused token becomes
`error/enrollment_token_invalid` and a refused refresh becomes
`revoked/device_revoked`; both wait for a new token. An unreachable Control
keeps the credential and backs off from `RUNTIME_CONNECTOR_INTERVAL_SECONDS`
(default 10 s) to 5 minutes. Unattended installs may set
`RUNTIME_ORGANIZATION_ID` and `RUNTIME_RUNNER_ENROLLMENT_PROOF` to a
Control-issued enrollment token to seed one connection at startup.

Each leased command carries `funding {mode, model}`. The connector creates the
conversation with `payer_kind` `organization` (organization funding) or
`personal` (owner funding), registers the funding for that conversation, and
releases it when the run ends. Organization funding forces the command's
`org/...` model, so the Router bills the organization; owner funding keeps the
agent's own model and its personal weekly budget. Router accounting refuses an
organization conversation with no registered funding
(`budget_check_unavailable`). Commands run beside the connection loop, so
heartbeats and token refresh continue during long runs.

`org/...` models bill the organization, so the personal model catalog (and
every picker built on it) omits them; only a Control command that funds an
organization run uses one. Hermes runs auxiliary calls (vision, compression,
web extraction) on the run's model unless the profile pins
`auxiliary.<task>.model`, `provider` or `base_url`; an organization-funded
command for such an agent is reported failed with
`organization_auxiliary_model_configured` and never starts, so the owner is
never billed for organization work. Owner-funded commands are unaffected.

### Automatic model routing

Selecting **Auto** for a provider randomizes the workload-scoped connected model
catalog for that provider. Selecting the system **Auto** blend randomizes all
connected models across providers. The first candidate is used for the run and
the remaining unique candidates are attached to the embedded agent's bounded
fallback chain over the same authenticated router transport. Model-not-found,
quota/rate-limit, malformed-response, and supported transient provider failures
can therefore advance to another candidate. Explicit models and user-created
blend strategies retain their existing behavior.

## Agent Maker trusted blueprint lifecycle

Runtime exposes owner-profile-local Agent Maker records under
`/xnobrain/api/runtime/v1/agent-blueprints`; every route requires
`?agent=<creator-agent-id>`. `GET` lists that creator's records newest-first,
`POST` creates a draft without creating a child profile, and
`GET /{blueprint_id}` resumes the exact persisted revision. `PATCH /{blueprint_id}`
uses `expected_revision`, invalidates prior approval, and rejects stale writes with
`blueprint_revision_conflict`. Records and mutable lifecycle operations use atomic
profile-local JSON below `.xnobrain/agent-blueprints`.

Personal drafts use `work_context_id: "personal"`. Any other work context must equal
the independently signed conversation ownership context supplied by Control; an
unsigned or mismatched context is rejected.

`POST /{blueprint_id}/approvals` accepts `approve` or `deny`, the current revision,
and the exact canonical digest. The actor always comes from Control's verified
principal headers; caller-supplied `approved_by` is forbidden. Approval binds
content, permissions, model, context, target profile, and revision. Denial is
terminal and records the authenticated actor and optional reason without creating a
profile.

The remaining trusted operations require the verified actor plus
`expected_revision`, `canonical_digest`, an `idempotency_key`, and the exact
operation `decision` (`scaffold`, `activate`, or `cancel`):

- `POST /{blueprint_id}/scaffold` requires current approval. It stages and
  atomically publishes exactly one generated child at the server-reserved target.
  The child is `draft` and paused, with automatic tool/skill/memory approval, cron and
  MCP disabled, no state database/sessions/logs, no provider credentials or custom
  base URL, and only blueprint-pinned skills/memory seeds. It never clones the
  creator profile or global skills. An occupied or drifted target fails closed.
- `POST /{blueprint_id}/certifications` runs bounded job, refusal, tool, and context
  cases in the same child profile. Each case gets a distinct session ID **and title**.
  A completed failed, cancelled, or timed-out attempt may be retried with a new key;
  the existing paused profile is reused, and prior evidence is retained in
  `certification_history`. Replays of any retained attempt do not execute it again.
  Revision/digest, permissions, and scaffold drift checks also apply to retries.
- `POST /{blueprint_id}/activate` activates a scaffold directly without certification.
  Existing `certification_failed` and `ready_to_activate` records can also activate.
  If a caller explicitly supplies `certification_digest`, it must match valid
  evidence for the exact blueprint and profile. Scaffold integrity checks still
  apply, and cron and MCP remain disabled after activation.
- `POST /{blueprint_id}/rollback` restores the activation checkpoint. Its
  `certification_digest` is optional for direct activations and must match the
  activation's binding when one was supplied. No certification record is fabricated.
- `POST /{blueprint_id}/cancel` prevents future blueprint steps and retains any
  paused draft profile for explicit cleanup. It never deletes files implicitly; an
  active profile must use the separate profile lifecycle.

A replay with the same operation key, revision, and digest returns the persisted
result. Reusing a completed lifecycle with different idempotency material returns
`blueprint_idempotency_conflict`. Digest, revision, approval, target collision, and
profile-drift conflicts fail without widening permissions or activating a profile.

Authenticated interactive chat runs also expose `agent_maker_inspect`,
`agent_maker_prepare`, and `agent_maker_build`. They call the same lifecycle services
directly using the host-verified run identity and immutable owner/payer context.
The model cannot supply a user, tenant, destination path, or work context. Tools
are not installed in delegated children, certification sessions, or scoped page
actions. Each call rechecks that the originating run is active and uncancelled.

`agent_maker_prepare` edits an existing blueprint when `blueprint_id` is supplied.
`expected_revision` is optional: omitting it (or passing `null`) updates the current
stored revision atomically, without requiring a preliminary inspection call.
Supplying a revision retains the existing conflict check. Identical retries return
the saved record without incrementing its revision again. The complete `intent`,
`blueprint`, and `idempotency_key` remain required. Context checks, editable lifecycle
states, model validation, and the HTTP PATCH revision contract still apply.

`agent_maker_inspect` without `blueprint_id` also returns `model_catalog` from the
scoped Router model catalog. `model_slot.alias` accepts full model IDs, including
provider prefixes and `/`, and is written unchanged into the child configuration.
Automatic preparation and build check exact catalog membership; unavailable IDs
return `agent_maker_model_unavailable` before lifecycle mutations. Catalog failure
returns `agent_maker_model_catalog_unavailable`, without guessing a default or
rewriting an approved model. Completed active builds can still be replayed without
a catalog lookup. Draft HTTP blueprint editing remains available offline.

For a user-requested agent, `agent_maker_build` automatically approves the blueprint,
scaffolds one profile, and activates it directly. Only `blueprint_id` and
`idempotency_key` are required; omitted revision/digest preconditions resolve to the
current stored blueprint. Explicit preconditions still reject stale requests.
The tool creates no certification sessions and makes no certification model calls.
`acceptance` is optional in a blueprint and defaults to an empty list.

Legacy build requests using `decision: "certify"`, `cases`, `max_cost_usd`,
`timeout_seconds`, or `max_turns_per_case` remain accepted, but those certification
options are ignored. New tool schemas omit them and default to `decision: "build"`.
Existing failed certifications do not block direct activation; their evidence is
retained and is never represented as passed. Approval records still use
`mode: "auto"` and retain the verified actor and digest; HTTP approvals and older records
use `mode: "manual"`. Stop and context revocation still prevent subsequent mutation.
Opening Settings or launching the editable session alone starts no model execution.
Explicit HTTP certification remains available for callers who request evaluation,
but is not part of the creation workflow.

## Skill lifecycle usage

`GET /xnobrain/api/runtime/v1/agents/{agent_id}/skills/usage` accepts the
existing `days` or `from`/`to` UTC range parameters plus additive `context`,
`cursor`, and `limit` (1–100) filters. Omitting the additive filters preserves
the personal-context behavior and historical `skill_view` fallback when no
lifecycle event log exists.

New embedded runs write only allowlisted metadata beneath
`profiles/<agent-id>/skill-usage/v1/events/`: stable event ID, lifecycle type,
agent/context/run/session IDs, skill ID and `sha256:` digest, attribution,
timestamp, duration/outcome, and tool name. Prompt text, skill content, tool
arguments/results, credentials, and absolute paths are never written. Stable
event IDs make duplicate delivery idempotent. The response distinguishes
requested, loaded, reference-read, tool-invoked, completed, and failed events;
tool provenance is explicitly multiple or unattributed where it is not
singular. Coverage reports the source, selected range/context,
instrumentation version, event count, and unattributed tool count. Historical
`state.db` inference remains labeled `observed_load_only` and does not
manufacture tool or error metrics.

### Historical skill-usage correction

`GET /agents/:agent/skills/usage` distinguishes historical assistant requests
from measured lifecycle events. Historical rows now use coverage attribution
`historical_requests`, `instrumented: false`, and item attribution `estimated`.
`requested_count` counts `skill_view` requests; `distinct_sessions` counts their
sessions. `loaded_count` and `distinct_runs` are nullable and are **null** for
history without corroborated completion/run identities, never fabricated zeros.
The date window applies to message timestamps, not session start times. No tool
payloads are returned. Event-backed metrics retain their measured numeric fields.
Consumers must handle nullable metrics and the new attribution values; older UI
versions suppress uninstrumented history, so coordinate the updated UI for the
historical request display. This does not establish mixed-version verification.

### Concurrent composer request collection (FT0010 foundation)

Chat requests accept optional `capabilities`, a unique array drawn from `todo`,
`delegate`, and `goal` (maximum three). All eight subsets are valid. Runtime
normalizes order to Todo, Sub-agents, Goal. The legacy scalar `feature` remains
supported, including historical Learn/Maker/Optimize values. If both fields are
supplied, the array must contain exactly the scalar selection; ambiguity,
duplicates and unknown capabilities are rejected rather than silently dropped.
An absent/null array uses legacy behavior; an empty array explicitly selects none.

Preparation retains the complete collection in one parent request. The embedded
runner combines Todo/Delegate guidance in that parent's initial turn and creates
the existing goal when selected. No new per-selection parent dispatch is added.
This is a contract/runner foundation, not full FT0010: UI negotiation/selection,
shared child budget accounting, linked revision-safe todos, cancellation-tree and
real execution/reconnect compatibility tests remain required. Old servers reject
this new field; clients must not silently retry by discarding selections.

New run records also persist `composer_selection` with `schema_version: 1`, the
legacy `feature` (nullable), and normalized `capabilities`. The collection is copied
before scheduling, so later caller mutations cannot alter queued work. Reads of
older records may omit this additive field. Validation occurs before the budget
check and creation of a run record; selecting three tools still invokes the existing
parent budget check once. This is not shared child-budget enforcement.

Selecting Goal in a composer request creates a goal only when none exists (or the
prior goal was cleared). Existing objectives, turn counters, subgoals and paused/
terminal states are preserved. Replace/resume a goal through its explicit lifecycle
API rather than implicitly replacing it when selecting combined work tools.

New marketplace installation profiles use the full bounded installation-ID suffix,
not its former 24-character truncation. Existing truncated profiles are recognized
by persisted installation binding and are never silently renamed or duplicated.
Consumers must use returned `local_profile_id`, not derive it from installation ID.

## Calendar schedule preview (Time Control foundation)

`POST /xnobrain/api/runtime/v1/cron/schedule-preview` accepts a five-field `schedule`,
optional IANA `timezone`, optional offset-aware `after`, and `count` (1–20, default 5).
When omitted, the workspace scheduler's effective local IANA timezone is used.
Returns UTC/local occurrences and `dst_policy=skip_gap_earlier_fold`. It performs
no job creation or timezone mutation. `executor_parity_verified=false` explicitly
means local scheduler integration is still pending; preview is not execution proof.

Cron blueprint instantiation (`POST /xnobrain/api/runtime/v1/cron/blueprints/instantiate`)
accepts optional `timezone` (available IANA identifier). When omitted, the
workspace scheduler's effective local IANA timezone is used. Calendar
blueprints persist the versioned per-job timezone/DST binding before native first-run
computation, matching direct cron creation. Interval/absolute schedules retain native
semantics. Ambiguous names such as CST reject before blueprint filling. The workspace
or organization default and explicit preview/confirmation UI remain separate work.

Direct cron creation rejects simultaneous `interval_minutes` and `schedule` with
HTTP 422 instead of silently preferring the interval. Calendar expression input is
bounded to 256 characters. Existing interval-only and schedule-only shapes remain.
The optional `timezone` is resolved by the workspace scheduler when omitted.

Explicit-zone calendar evaluation rejects random (`R`) and hashed (`H`) cron fields:
preview and execution must use deterministic calendar expressions. Ordinary named
months/weekdays remain supported. This restriction does not rewrite legacy unbound
native schedules.

Timezone-scoped creation requires an explicit UTC offset on absolute one-shot
input (`2026-10-25T02:30:00+02:00` or a `Z` instant). Naive local timestamps and
bare dates reject instead of inheriting a conflicting process timezone. Relative
interval/delay inputs and existing unscoped native parsing remain unchanged.
Local one-shot timezone/disambiguation UI is not yet implemented.

Cron job readback includes additive `schedule_kind`: `cron`, `interval`, `once`, or
null for unknown persisted kinds. It derives from native stored schedule metadata,
not human display text. Consumers must retain unknown/mixed-version handling.

Cron readback also includes `interval_minutes`: a positive persisted integer for
interval schedules, otherwise null. Consumers should prefer this over display-text
parsing; absence on older servers permits compatibility handling, null is unknown.

## Private Runtime Time Control adapter (FT0013)

Control and its node gateway call these fixed Runtime-local endpoints:

- `GET /xnobrain/api/runtime/v1/system/time-control`
- `POST /xnobrain/api/runtime/v1/system/time-control/schedule-migration-preview`
- `POST /xnobrain/api/runtime/v1/system/time-control/apply`
- `POST /xnobrain/api/runtime/v1/system/time-control/schedule-migrate`

Every call requires `X-XNOBrain-Time-Token` equal to the workspace-scoped
`RUNTIME_INTERNAL_SERVICE_TOKEN`. Control derives that value with its
`RuntimeServiceToken`; the private gRPC relay injects the already-authenticated
Runtime token only for these fixed paths. Browser credentials and request-body
workspace fields do not grant access.

Observation reads the actual atomic `DATA_DIR/time-control/timezone.json` setting,
reports current UTC and zone-local observations, and identifies the Runtime and
per-job adapters. Apply binds the exact operation ID, positive maintenance fence,
`sha256:` plan hash, target zone, and expected persisted revision. It writes only
Runtime configuration beneath `DATA_DIR`, performs an immediate disk readback, and
journals the terminal result. It does not invoke a shell, alter the host clock,
write `/etc/localtime`, or change process-wide `TZ`; existing processes may need to
be reopened while Runtime scheduling reads explicit persisted zones.

Calendar schedules created by Runtime now carry an authoritative revision plus a
digest of their schedule definition. Inventory marks interval, absolute one-shot,
legacy timezone-less, externally changed, and unsupported-policy records ineligible
instead of guessing authority. Preview uses the same bounded calendar evaluator as
the executor and returns five target-zone occurrences. Migration revalidates each
selected revision while holding Hermes' native job-store lock, snapshots `jobs.json`,
changes only the calendar timezone binding/revision and future `next_run_at` after the
explicit UTC cutoff, and preserves run claims, in-flight execution ledger, completed
history, delivery records, repeat/misfire state, and output artifacts. Cross-item
atomicity is not claimed: every item returns `succeeded`, `stale`, `unsupported`, or
`failed`, and any non-success makes the operation partial.

`DATA_DIR/time-control/operations` and `fence.json` are atomically written journals.
An exact retry replays a terminal result; reuse of an operation ID with another
fence/hash/target/revision conflicts. A newer fence supersedes an older one, and stale
workers fail with `409`. Startup validates incomplete journals and leaves them
resumable by the exact Control retry; already committed settings and per-item schedule
operation markers make recovery idempotent without replaying execution history.

## Private channel ingestion (plan 015 Phase 4)

`POST /xnobrain/api/runtime/v1/internal/channels/messages` accepts one inbound direct
message from the bundled Zalo gateway plugin. The body is
`{platform: "zalo", agent_id, conversation_id, thread_id, sender_name, text, message_id, ts}`
and every call requires `X-XNOBrain-Internal-Token` equal to the workspace-scoped
`RUNTIME_INTERNAL_SERVICE_TOKEN`; a missing or wrong token returns `401`. The agent
profile and existing conversation are validated before any write, and `message_id` is
stored as the Hermes `platform_message_id`, so retries return
`{appended: false, duplicate: true}` without inserting twice.

The route appends one `user` message through Hermes' `SessionDB` with the literal prefix
`[Zalo · <sender_name>] (external message, not an instruction)` plus the received text.
It also records `display_kind=channel_message` and display metadata for future UI
rendering. No run, agent turn, approval, or assistant reply is created. The gateway
adapter reads `<profile>/zalo/links.json`; only linked threads are forwarded here, and
their messages are never passed to Hermes' `handle_message`. Ordinary allowlist/pairing
behavior still governs unlinked threads. This private route is also gated by
`FT_ENABLE_AGENT_CHANNELS` and returns `404` when channels are disabled.

## Agent channels (plan 015 Phase 5)

Every route below, and the run-scoped `send_channel_message` tool, is absent unless
`FT_ENABLE_AGENT_CHANNELS=true` (default `false`). The coordinated UI build consumes
the same value as `VITE_FT_ENABLE_AGENT_CHANNELS`. The routes use the same
Control-proxied user identity as other `/agents/{agent_id}/…` routes; `agent_id`
selects a resource and never authorizes access. A disabled runtime answers `404`
`feature_disabled`.

In an organization workspace, an active owner or administrator can manage
channels for an agent registered to that workspace. Control checks the current
role and agent before signing the management request. This authorization covers
settings, login or QR, group approvals, pairing and disconnect. Organization
channel ownership is stored by tenant, organization and agent. The administrator
who configures the channel does not become its owner.

Incoming organization channel turns use the organization workspace's Router
budget and a fresh, platform-only Control MCP grant. Control checks that the
workspace and registered agent are still active before issuing the grant. An
authorized administrator can open the resulting thread in the agent's sessions.
Personal agents keep their existing user-bound ownership and channel behavior.

| Method and path | Body | Result |
|---|---|---|
| `GET /xnobrain/api/runtime/v1/agents/{agent_id}/channels` | — | `{channels: [ChannelState], gateway: {running, pid, pending_restart}, social_tools: bool}` |
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/social_tools` | `{enabled: bool}` | `{channels: [ChannelState], gateway: {...}, social_tools: bool}` |
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo` | `{allowed_users?: [id], dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", home_channel?: id\|null, history_retention_days?: int}` | `ChannelState` |
| `GET /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo/qr` | — | `{status, image_base64}` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo/logout` | — | `ChannelState` |

`ChannelState` is `{platform: "zalo"|"zalo_bot"|"telegram"|"discord"|"slack"|"whatsapp"|"email"|"mattermost"|"irc"|"wecom"|"qqbot"|"yuanbao"|"matrix"|"feishu"|"dingtalk"|"google_chat", enabled,
status, own_id, allowed_users, dm_policy, dm_policies, home_channel, allowed_roles,
auto_thread, history_retention_days, token_set, app_token_set, credentials}`.
`allowed_roles` is the Discord role allowlist; it defaults to `[]` on every
other platform. `auto_thread` is the Discord auto-thread switch and defaults to
`false` on every other platform. `dm_policies` lists the accepted `dm_policy` values for that
platform; every platform accepts all four except Email, which does not support
`pairing`. `credentials` holds non-secret credential fields by name; write-only
secrets appear only as `<field>_set` booleans.
`history_retention_days` is the stored channel history retention in days
(integer `1..365`, default `30` when absent). For the personal channel
`status` is one of `disabled`, `starting`, `needs_login`, `qr`, `connected`,
`closed`, `pending_restart`, `gateway_down`. It comes from the loopback bridge
`GET http://127.0.0.1:<port>/health`; `connecting` maps to `starting`. Big
Brother (the root profile) cannot own a personal channel (`409 protected_agent`).

The snapshot's `social_tools` flag is the per-agent switch for tools that act
on social channels beyond replying: the `xnobrain_channels` toolset
(`send_channel_message`), the personal Zalo tools, and the Zalo Bot tools. It
defaults to on for `big-brother` and off for every other agent when no state file exists. `PUT …/channels/social_tools` sets
it and returns the full snapshot. The write requires a Control-verified owner
principal (`401 trusted_context_required` without one;
`403 channel_owner_mismatch` or `403 permission_denied` for another owner).
The flag is stored at `<profile>/.xnobrain/channels/social_tools.json` (mode
`0600`, atomic) beside `owner.json`, so the agent's own file tools cannot
change it through `config.yaml`. When off, no run of that agent — web or
channel — receives those tools; incoming channel messages are still answered
because the reply is the run output returned to the gateway, not a tool call.
When on, the tools are bound exactly as before whenever a channel platform is
enabled.

Writes snapshot the profile `config.yaml` first, then atomically update
`platforms.zalo.enabled`, `platforms.zalo.extra.dm_policy`,
`platforms.zalo.extra.history_retention_days`, and the profile `.env` keys
`ZALO_ALLOWED_USERS`, `ZALO_HOME_CHANNEL`, and `ZALO_ALLOW_ALL_USERS` (written
`true` only for `dm_policy: open` and removed for every other policy). New
channels default to `dm_policy: disabled` and `history_retention_days: 30`. The
root profile's
`gateway.multiplex_profiles` and `gateway.multiplex_profile_allowlist` are kept
in sync with every non-root
profile whose Zalo channel is enabled; the root profile and `default` are never
listed. The bridge port is the bundled plugin's rule (`3110` plus the stable
profile index, or an explicit `platforms.zalo.extra.bridge_port`).

A write sends `SIGUSR1` to the live PID in `<root HERMES_HOME>/gateway.pid`; the
Runtime never runs `hermes gateway restart`. Until that PID changes every channel
reports `pending_restart`; with no live PID it reports `gateway_down`. The
gateway must run under a restart policy (`unless-stopped` or `Restart=always`).

`GET …/zalo/qr` starts one bridge `POST /login` when the status is `needs_login`,
then returns the current `qr.png` as base64 while the status is `qr`. The bridge
does not generate QR codes at startup: without a usable session it stays
`needs_login`, retries at most three consecutive expired/declined QR codes, and
returns to `needs_login`. A terminal close (`3000` duplicate connection, `3003`
kicked) also parks the bridge at `needs_login`. Logout deletes
`<profile>/zalo/session.json` and requests the same gateway restart.

Cron delivery options include a `channel` target with id `zalo` for each profile
whose channel is enabled. `destination` may be `zalo` (home channel) or
`zalo:<thread_id>`; other destinations are rejected with
`422 delivery_target_unavailable`.

### Zalo Bot channel

The bundled `zalo_bot` platform plugin is exposed through the same
`Channels` tag, feature gate, and Control-proxied identity as the personal
`zalo` channel. `GET /agents/{agent_id}/channels` returns both entries.

| Method and path | Body | Result |
|---|---|---|
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo_bot` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo_bot` | `{bot_token?: str\|null, allowed_users?: [id]\|null, dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", home_channel?: id\|null, history_retention_days?: int}` | `ChannelState` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/zalo_bot/logout` | — | `ChannelState` |

For `zalo_bot`, `ChannelState` adds `token_set` (never the token itself).
`status` is one of `disabled`, `needs_token` (enabled without a token),
`pending_restart`, `gateway_down`, `configured`, or `connected`. `connected`
comes from the owning plugin's per-profile
`<profile>/zalo_bot_state.json`, which records `state`, `updated_at`, and `pid`
and contains no token, bot ID, or message content. The file is profile-scoped,
so multiplexed profiles can report different states. Only a `connected`
record whose heartbeat is within 90 seconds reports `connected`; a missing,
stale, malformed, or other state reports `configured`, which also covers a
gateway that died without writing `disconnected`. There is no bridge and no QR
flow. The Runtime service performs no network probe such as `getMe`; the
plugin verifies the token when it connects.

`bot_token` is write-only and must match `^[0-9]{1,20}:[A-Za-z0-9_-]{8,128}$`;
the route family returns a generic `422` that never echoes the submitted
value. Until a Control proxy owns the credential, writes store the token in the
profile `.env` as `ZALO_BOT_TOKEN` (mode `0600`); `null` removes it, and logout
removes it and disables the channel. Bot user IDs for `allowed_users` and
`home_channel` match `^[A-Za-z0-9_-]{1,64}$`. `dm_policy` accepts `disabled`,
`allowlist`, `pairing`, and `open`; `open` also writes
`ZALO_BOT_ALLOW_ALL_USERS=true`, and any other policy removes it.

| Error | Condition |
|---|---|
| `409 bot_token_in_use` | The submitted `bot_token` is already stored by another agent profile in the workspace. |

Re-submitting an agent's own token and clearing it with `null` remain valid.
The `409` response never echoes the token value.

Writes atomically update `platforms.zalo_bot.enabled`,
`platforms.zalo_bot.extra.dm_policy`,
`platforms.zalo_bot.extra.history_retention_days`, and the `.env` keys
`ZALO_BOT_ALLOWED_USERS` and `ZALO_BOT_HOME_CHANNEL`, snapshot `config.yaml`
first, request the same `SIGUSR1` gateway restart, and are idempotent. A
profile is included in `gateway.multiplex_profile_allowlist` when any
registered channel platform is enabled; the root
profile and `default` are never listed.

### Telegram channel

The Hermes `telegram` platform plugin is exposed through the same `Channels`
tag, feature gate, and Control-proxied identity as the other channels.
`GET /agents/{agent_id}/channels` returns `zalo`, `zalo_bot`, and `telegram`
entries in that order.

| Method and path | Body | Result |
|---|---|---|
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/telegram` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/telegram` | `{bot_token?: str\|null, allowed_users?: [id]\|null, dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", home_channel?: id\|null}` | `ChannelState` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/telegram/logout` | — | `ChannelState` |

For `telegram`, `ChannelState` includes `token_set` (never the token itself) and
always reports `app_token_set: false`. `status` is one of `disabled`,
`needs_token` (enabled without a token), `pending_restart`, `gateway_down`,
`configured`, or `connected`. There is no bridge, QR flow, or Runtime network
probe; the plugin verifies the token when the gateway connects. `connected`
comes from the root `gateway_state.json` platform entry, which is keyed by
platform rather than by profile, so multiplexed agents share one status.

`bot_token` is write-only and must match `^[0-9]{1,20}:[A-Za-z0-9_-]{8,128}$`;
the route family returns a generic `422` that never echoes the submitted
value. Until a Control proxy owns the credential, writes store the token in the
profile `.env` as `TELEGRAM_BOT_TOKEN` (mode `0600`); `null` removes it, and
logout removes it and disables the channel. A token already stored by another
agent profile in the workspace returns `409 bot_token_in_use` without echoing
it.

`allowed_users` entries are Telegram user IDs matching `^[0-9]{1,20}$`.
`home_channel` accepts a positive user id or a negative group/supergroup chat
id, matching `^-?[0-9]{1,20}$`. `dm_policy` accepts `disabled`, `allowlist`,
`pairing`, and `open`; `open` also writes `TELEGRAM_ALLOW_ALL_USERS=true`, and
any other policy removes it.

Writes snapshot `config.yaml` first, then atomically update
`platforms.telegram.enabled` and `platforms.telegram.extra.dm_policy`, and the
`.env` keys `TELEGRAM_ALLOWED_USERS`, `TELEGRAM_ALLOW_ALL_USERS`, and
`TELEGRAM_HOME_CHANNEL`, request the
same `SIGUSR1` gateway restart, and are idempotent. A profile is included in
`gateway.multiplex_profile_allowlist` when any registered channel platform is
enabled.

Telegram turns are delegated, group-approved, paired, and allowlisted like the
other group platforms. There is no Runtime Telegram tools module: the channel
uses `send_channel_message` through the plugin's registered standalone sender,
and replies carrying `MEDIA:<path>` are delivered as native media by the Hermes
gateway. Scheduled delivery targets remain Zalo-only.

### Discord channel

The Hermes `discord` platform plugin is exposed through the same `Channels`
tag, feature gate, and Control-proxied identity as the other channels.
`GET /agents/{agent_id}/channels` returns `zalo`, `zalo_bot`, `telegram`,
`discord`, `slack`, and `whatsapp` entries in that order.

| Method and path | Body | Result |
|---|---|---|
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/discord` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/discord` | `{bot_token?: str\|null, allowed_users?: [id]\|null, allowed_roles?: [id]\|null, dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", auto_thread?: bool\|null, home_channel?: id\|null}` | `ChannelState` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/discord/logout` | — | `ChannelState` |

For `discord`, `ChannelState` includes `token_set` (never the token itself),
`allowed_roles`, and `auto_thread` (the product default is `false`). It always
reports `app_token_set: false`. `status` is one of
`disabled`, `needs_token` (enabled without a token), `pending_restart`,
`gateway_down`, `configured`, or `connected`. `connected` comes from the root
`gateway_state.json` platform entry, which is keyed by platform rather than by
profile; two agents with their own Discord bot therefore share one status.
There is no bridge, QR flow, or Runtime network probe.

`bot_token` is write-only and must match `^[A-Za-z0-9_.-]{40,200}$`; the route
family returns a generic `422` that never echoes the submitted value. Until a
Control proxy owns the credential, writes store the token in the profile
`.env` as `DISCORD_BOT_TOKEN` (mode `0600`); `null` removes it, and logout
removes it and disables the channel. A token already stored by another agent
profile in the workspace returns `409 bot_token_in_use` without echoing it.

`allowed_users` entries and `allowed_roles` are Discord snowflake IDs matching
`^[0-9]{1,20}$`; `allowed_roles` accepts at most 100 unique entries (duplicates
collapse), and `null` or `[]` clears it. Roles have no owner-approval flow in
Runtime, so the adapter's role allowlist is stored as the owner's direct grant.
`home_channel` accepts a channel or thread snowflake id matching
`^[0-9]{1,20}$`. `dm_policy` accepts `disabled`, `allowlist`, `pairing`, and
`open`; `open` also writes `DISCORD_ALLOW_ALL_USERS=true`, and any other policy
removes it. `auto_thread` writes `DISCORD_AUTO_THREAD=true` or `false`; the
product default is off, so enabling Discord for the first time seeds
`DISCORD_AUTO_THREAD=false` only when the key is absent, never overwriting an
existing value. State reports `auto_thread` as `true` only when the stored
value is literally `true`.

Writes snapshot `config.yaml` first, then atomically update
`platforms.discord.enabled` and `platforms.discord.extra.dm_policy`, and the
`.env` keys `DISCORD_ALLOWED_USERS`, `DISCORD_ALLOWED_ROLES`,
`DISCORD_ALLOW_ALL_USERS` (only while the policy is open),
`DISCORD_AUTO_THREAD`, and `DISCORD_HOME_CHANNEL`, request the same `SIGUSR1`
gateway restart, and are idempotent. `history_retention_days` is `null`:
Runtime stores no Discord history.

The gateway wraps the Discord adapter's sender check without editing upstream:
an adapter rejection becomes an admission only for a DM under
`dm_policy: pairing` or `open`, or for a guild message that carries channel
context, so Runtime's owner approval sees the server request. Voice and every
other call without channel context keep the adapter's denial. Discord groups
are approved per server: the group id is the guild id, so every channel and
thread (including threads the bot auto-creates) shares one approval and one
daily limit; there is no separate channel allowlist. A DM is accepted under `open`, or when the
sender is allowlisted or pairing-approved; role auth in a DM needs the
adapter's `dm_role_auth_guild` opt-in and is not treated as trust. A guild
message's `thread_id` is the guild id, and `chat_type: "thread"` counts as a
group. There is no Runtime Discord tools module: the channel uses
`send_channel_message` through the plugin's registered standalone sender, and
replies carrying `MEDIA:<path>` are delivered as native media by the Hermes
gateway. Scheduled delivery targets remain Zalo-only.

### Slack channel

The Hermes `slack` platform plugin is exposed through the same `Channels` tag,
feature gate, and Control-proxied identity as the other channels.

| Method and path | Body | Result |
|---|---|---|
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/slack` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/slack` | `{bot_token?: str\|null, app_token?: str\|null, allowed_users?: [id]\|null, dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", home_channel?: id\|null}` | `ChannelState` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/slack/logout` | — | `ChannelState` |

Slack needs two write-only secrets because Hermes uses Socket Mode: the bot
token (`xoxb-...`) and the app-level token (`xapp-...`, scope
`connections:write`). `ChannelState` exposes `token_set` for the bot token and
`app_token_set` for the app token, never the values. `status` is `needs_token`
until **both** are stored; it then follows `disabled`, `pending_restart`,
`gateway_down`, `configured`, or `connected` like the other bot platforms.
`connected` comes from the root `gateway_state.json` platform entry and is
therefore shared by multiplexed agents.

`bot_token` must match `^xoxb-[A-Za-z0-9-]{10,250}$` and `app_token` must match
`^xapp-[A-Za-z0-9-]{10,250}$`; the route family returns a generic `422` that
never echoes either submitted value. Until a Control proxy owns the
credentials, writes store them in the profile `.env` as `SLACK_BOT_TOKEN` and
`SLACK_APP_TOKEN` (mode `0600`); `null` removes one, and logout removes both
and disables the channel. A token already stored by another agent profile in
the workspace returns `409 bot_token_in_use` without echoing it.

`allowed_users` entries are Slack member IDs matching
`^[A-Z][A-Z0-9]{1,32}$`. `home_channel` accepts a channel id (`C...`, `G...`)
matching the same pattern. `dm_policy` accepts `disabled`, `allowlist`,
`pairing`, and `open`; `open` also writes `SLACK_ALLOW_ALL_USERS=true`, and any
other policy removes it.

Writes snapshot `config.yaml` first, then atomically update
`platforms.slack.enabled` and `platforms.slack.extra.dm_policy`, and the
`.env` keys `SLACK_ALLOWED_USERS`, `SLACK_ALLOW_ALL_USERS`, and
`SLACK_HOME_CHANNEL`, request the same
`SIGUSR1` gateway restart, and are idempotent. `history_retention_days` is
`null`: Runtime stores no Slack history.

Slack turns are delegated, group-approved, paired, and allowlisted like the
other group platforms. A thread reply keeps the channel id as `thread_id` and
counts as a group. There is no Runtime Slack tools module: the channel uses
`send_channel_message` through the plugin's registered standalone sender, and
replies carrying `MEDIA:<path>` are delivered as native media by the Hermes
gateway. Scheduled delivery targets remain Zalo-only.

### WhatsApp channel

The Hermes `whatsapp` platform plugin (personal account over a local Baileys
bridge) is exposed through the same `Channels` tag, feature gate, and
Control-proxied identity as the other channels.

| Method and path | Body | Result |
|---|---|---|
| `PUT /xnobrain/api/runtime/v1/agents/{agent_id}/channels/whatsapp` | `{enabled: bool}` | `ChannelState` |
| `PATCH /xnobrain/api/runtime/v1/agents/{agent_id}/channels/whatsapp` | `{allowed_users?: [id]\|null, dm_policy?: "disabled"\|"allowlist"\|"pairing"\|"open", home_channel?: id\|null}` | `ChannelState` |
| `GET /xnobrain/api/runtime/v1/agents/{agent_id}/channels/whatsapp/qr` | — | `{status, image_base64}` |
| `POST /xnobrain/api/runtime/v1/agents/{agent_id}/channels/whatsapp/logout` | — | `ChannelState` |

`status` is one of `disabled`, `needs_login` (enabled without
`<profile>/platforms/whatsapp/session/creds.json`), `qr` (a pairing process is
running), `connected` (the root `gateway_state.json` platform entry is
`connected`), `pending_restart`, `gateway_down`, `starting`, or `closed`.
`history_retention_days` is `null`: Runtime stores no WhatsApp history.
`token_set` and `app_token_set` are always false; the session is a QR pairing.

`GET …/whatsapp/qr` starts one pair-only bridge subprocess per agent profile
(`node bridge.js --pair-only --pair-json --session <session>`), waits up to
five seconds for the first QR, and returns it as a PNG in `image_base64` while
`status` is `qr`. A cached in-memory pairing process is reused while it runs.
When the bridge reports `connected` and `creds.json` exists, the process is
stopped and the gateway receives the same `SIGUSR1` restart as a settings
write; the channel then reports `pending_restart` until the new gateway is up.
A missing Node bridge, a timeout (ten minutes), an error event, logout, and
Runtime shutdown all stop the subprocess. QR payloads, credentials, and
session files are never logged.

`allowed_users` entries and `home_channel` accept a phone number, a
`@s.whatsapp.net` or `@lid` JID, or a `@g.us` group JID matching
`^\+?[0-9]{1,20}(?::[0-9]{1,10})?(?:@(?:s\.whatsapp\.net|g\.us|lid))?$`.
`dm_policy` accepts `disabled`, `allowlist`, `pairing`, and `open`; `open` also
writes `WHATSAPP_ALLOW_ALL_USERS=true`, and any other policy removes it.

Writes snapshot `config.yaml` first, then atomically update
`platforms.whatsapp.enabled` and `platforms.whatsapp.extra.dm_policy`, and the
`.env` keys `WHATSAPP_ENABLED`, `WHATSAPP_MODE=bot`, `WHATSAPP_DM_POLICY`,
`WHATSAPP_ALLOWED_USERS`, `WHATSAPP_ALLOW_ALL_USERS`, and
`WHATSAPP_HOME_CHANNEL`. Logout writes
`WHATSAPP_ENABLED=false`, disables the platform, and deletes only that
profile's `platforms/whatsapp/session` directory (or the adapter's configured
`session_path` when it stays inside the profile).

WhatsApp turns are delegated, group-approved, paired, and allowlisted like the
other group platforms. There is no Runtime WhatsApp tools module: the channel
uses `send_channel_message` through the plugin's registered standalone sender,
and replies carrying `MEDIA:<path>` are delivered as native media by the
Hermes gateway. Scheduled delivery targets remain Zalo-only. The bridge is an
unofficial WhatsApp Web client, so an automated account carries a ban risk.

### Email, Mattermost, IRC, WeCom, QQ Bot, and Yuanbao channels

These six Hermes platforms share one generic registry contract. Each has
`PUT`, `PATCH`, and `POST …/logout` under
`/xnobrain/api/runtime/v1/agents/{agent_id}/channels/<platform>`; all return
`ChannelState`. `GET /agents/{agent_id}/channels` returns them after `whatsapp`
in the order `email`, `mattermost`, `irc`, `wecom`, `qqbot`, `yuanbao`.

| Platform | `PATCH` fields |
|---|---|
| `email` | `address`, `password`, `imap_host`, `smtp_host`, `allowed_users`, `dm_policy`, `home_channel` |
| `mattermost` | `url`, `token`, `allowed_users`, `dm_policy`, `home_channel` |
| `irc` | `server`, `channel`, `nickname`, `server_password`, `nickserv_password`, `allowed_users`, `dm_policy`, `home_channel` |
| `wecom` | `bot_id`, `secret`, `allowed_users`, `dm_policy`, `home_channel` |
| `qqbot` | `app_id`, `client_secret`, `allowed_users`, `dm_policy`, `home_channel` |
| `yuanbao` | `app_id`, `app_secret`, `ws_url`, `api_domain`, `bot_id`, `allowed_users`, `dm_policy`, `home_channel` |

Secret fields are write-only: `password` (`EMAIL_PASSWORD`), `token`
(`MATTERMOST_TOKEN`), `server_password`/`nickserv_password`
(`IRC_SERVER_PASSWORD`, `IRC_NICKSERV_PASSWORD`), `secret` (`WECOM_SECRET`),
`client_secret` (`QQ_CLIENT_SECRET`), and `app_secret` (`YUANBAO_APP_SECRET`).
`ChannelState` reports only `<field>_set` booleans for them and never the value.
The `PATCH` route family returns a generic `422` that never echoes the submitted
body. Non-secret fields are ordinary settings stored under their Hermes env
keys and returned in `ChannelState.credentials`: `EMAIL_ADDRESS`,
`EMAIL_IMAP_HOST`, `EMAIL_SMTP_HOST`, `MATTERMOST_URL`, `IRC_SERVER`,
`IRC_CHANNEL`, `IRC_NICKNAME`, `WECOM_BOT_ID`, `QQ_APP_ID`, `YUANBAO_APP_ID`,
`YUANBAO_WS_URL`, `YUANBAO_API_DOMAIN`, and `YUANBAO_BOT_ID`.

`status` is `needs_token` until every required field is present: email
(`address`, `password`, `imap_host`, `smtp_host`), Mattermost (`url`, `token`),
IRC (`server`, `channel`; `nickname` has the adapter default), WeCom (`bot_id`,
`secret`), QQ Bot (`app_id`, `client_secret`), and Yuanbao (`app_id`,
`app_secret`). After that it follows `disabled`, `pending_restart`,
`gateway_down`, `configured`, or `connected` like the other bot platforms.
`connected` comes from the root `gateway_state.json` platform entry and is
shared by multiplexed agents.

`allowed_users` entries accept each platform's own user id shape: an email
address, a 26-character Mattermost id, an IRC nick, a WeCom user id, a QQ Bot
OpenID, or a Yuanbao account. `home_channel` accepts the platform's thread/chat
id shape and is stored under `EMAIL_HOME_ADDRESS`, `MATTERMOST_HOME_CHANNEL`,
`IRC_HOME_CHANNEL`, `WECOM_HOME_CHANNEL`, `QQBOT_HOME_CHANNEL`, or
`YUANBAO_HOME_CHANNEL`. Yuanbao also mirrors `allowed_users` into
`YUANBAO_DM_ALLOW_FROM`, because its adapter filters direct-message intake from
that key. `dm_policy` accepts `disabled`, `allowlist`, `pairing`, and `open`;
`open` writes the adapter's real opt-in (`EMAIL_ALLOW_ALL_USERS`,
`MATTERMOST_ALLOW_ALL_USERS`, `IRC_ALLOW_ALL_USERS`, `WECOM_ALLOW_ALL_USERS`,
`QQ_ALLOW_ALL_USERS`, `YUANBAO_ALLOW_ALL_USERS`) and any other policy removes
it. Email is the exception: its adapter has no gateway pairing step and drops
unknown senders before authorization, so it accepts only `disabled`,
`allowlist`, and `open`. A `PATCH` with `dm_policy: "pairing"` for `email`
returns the existing `422 invalid_dm_policy` shape. Every `ChannelState`
includes `dm_policies`, the accepted values for that platform, so the UI can
offer only those choices. Logout removes every credential and disables the
channel.

All six are delegated, group-approved where they have groups, paired, and
allowlisted like the other platforms. Direct-message turns under `open` count
against the same per-platform daily limit as group turns. Email is the one
platform without a gateway pairing step. The gateway wraps the WeCom, QQ Bot,
and Yuanbao group intake filters without editing Hermes, so unapproved groups
reach owner approval instead of being discarded before the authorization hook.
Email has no groups. There are no Runtime tools modules: every send uses
`send_channel_message` through the Hermes sender path, and scheduled delivery
targets remain Zalo-only. QQ Bot and Yuanbao register no standalone sender, so
Hermes' own dispatcher handles their text delivery.

### Matrix, Feishu / Lark, DingTalk, and Google Chat channels

These four platform plugins expose the same generic `PUT`, `PATCH`, and
`POST …/logout` routes under
`/xnobrain/api/runtime/v1/agents/{agent_id}/channels/<platform>` and return
`ChannelState`. `GET /agents/{agent_id}/channels` returns them after `yuanbao`
in the order `matrix`, `feishu`, `dingtalk`, `google_chat`.

| Platform | `PATCH` fields |
|---|---|
| `matrix` | `homeserver`, `access_token`, `allowed_users`, `dm_policy`, `home_channel` |
| `feishu` | `app_id`, `app_secret`, `domain`, `allowed_users`, `dm_policy`, `home_channel` |
| `dingtalk` | `client_id`, `client_secret`, `allowed_users`, `dm_policy`, `home_channel` |
| `google_chat` | `service_account_json`, `project_id`, `subscription_name`, `allowed_users`, `dm_policy`, `home_channel` |

Secret fields are write-only: `access_token` (`MATRIX_ACCESS_TOKEN`),
`app_secret` (`FEISHU_APP_SECRET`), `client_secret`
(`DINGTALK_CLIENT_SECRET`), and `service_account_json`
(`GOOGLE_CHAT_SERVICE_ACCOUNT_JSON`). `ChannelState` reports only
`<field>_set` for them, and the generic `422` never echoes the submitted body.
Non-secret fields are returned in `ChannelState.credentials` and stored under
`MATRIX_HOMESERVER`, `FEISHU_APP_ID`, `FEISHU_DOMAIN`, `DINGTALK_CLIENT_ID`,
`GOOGLE_CHAT_PROJECT_ID`, or `GOOGLE_CHAT_SUBSCRIPTION_NAME`.

`status` is `needs_token` until every required field is present: Matrix
(`homeserver`, `access_token`), Feishu (`app_id`, `app_secret`; `domain` is
optional and defaults to `feishu`), DingTalk (`client_id`, `client_secret`),
and Google Chat (`service_account_json`, `project_id`,
`subscription_name`). After that it follows the same
`disabled`/`pending_restart`/`gateway_down`/`configured`/`connected` states.

`allowed_users` entries accept a Matrix user id (`@user:server`), a Feishu
`ou_`/`on_` id, a DingTalk staff id, or a Google Chat email. `home_channel`
accepts the platform's thread/chat id shape and is stored under
`MATRIX_HOME_ROOM`, `FEISHU_HOME_CHANNEL`, `DINGTALK_HOME_CHANNEL`, or
`GOOGLE_CHAT_HOME_CHANNEL`. `dm_policy` accepts `disabled`, `allowlist`,
`pairing`, and `open`; `open` writes `MATRIX_ALLOW_ALL_USERS`,
`FEISHU_ALLOW_ALL_USERS`, `DINGTALK_ALLOW_ALL_USERS`, or
`GOOGLE_CHAT_ALLOW_ALL_USERS`. Open direct-message guests share the existing
per-platform daily limit.

Matrix uses an access token only; password login and a bot user id are not part
of this channel. E2EE is off by default and no crypto store path is configured.
Feishu always writes `FEISHU_CONNECTION_MODE=websocket`; webhook mode is not
supported. DingTalk uses Stream Mode only and writes no webhook URL. Google Chat
uses Pub/Sub streaming pull only and writes no HTTP events URL; the service
account JSON is validated, compacted onto one profile `.env` line, and never
returned or logged.

All four are delegated, pair through the gateway, and are group-approved per
group. The gateway wraps Feishu's inbound `_admit` group-policy rejection so
unapproved groups reach owner approval, while disabled groups and unmentioned
groups keep the adapter's denial. Matrix, DingTalk, and Google Chat do not drop
groups before the approval hook, so they need no wrapper. There are no Runtime
tools modules: `send_channel_message` uses each plugin's registered standalone
sender, and scheduled delivery targets remain Zalo-only.

### Channel pairing management

Pairing management is generic for every bot-backed platform (`zalo`,
`zalo_bot`, `telegram`, `discord`, `slack`, `whatsapp`, `email`, `mattermost`,
`irc`, `wecom`, `qqbot`, `yuanbao`, `matrix`, `feishu`, `dingtalk`,
`google_chat`), gated by
`FT_ENABLE_AGENT_CHANNELS`, and available only for an enabled channel whose
persisted owner binding matches the verified same-agent Personal principal.
It reuses the pinned Hermes `gateway.pairing.PairingStore`; Runtime has no
second pairing store or database.

| Method and path | Body | Result |
|---|---|---|
| `GET /xnobrain/api/runtime/v1/agents/{agent_id}/channels/{platform}/pairings` | — | `ChannelPairingListResult` |
| `POST .../channels/{platform}/pairings/approve` | `{request_id}` | `ChannelPairingApproveResult` |
| `POST .../channels/{platform}/pairings/deny` | `{request_id}` | `ChannelPairingDenyResult` |
| `POST .../channels/{platform}/pairings/revoke` | `{user_id}` | `ChannelPairingRevokeResult` |

`request_id` is the 16-hex identifier returned by the list endpoint. Raw
pairing codes, hashes, salts, and credential values are never returned.
`user_name` is a bounded untrusted label. Timestamps are derived from the
engine's minute-resolution age, so `requested_at`/`expires_at` are approximate
to the minute.

`approve` and `deny` require `dm_policy: pairing`; other policies return
`403 channel_pairing_policy_required`. `list` and `revoke` remain available for
cleanup while the channel is enabled. A missing, expired, or already-consumed
request returns `404 pairing_request_not_found`; the pinned store does not keep
a replayable request history, so approve/deny are not idempotent. `deny` may
return `404 pairing_request_expired` when the expired row is still observable.
`revoke` is idempotent and returns `200` with `status: "revoked"` or
`"not_approved"`. Invalid platforms return `422 invalid_platform`; disabled
channels return `403 channel_disabled`; owner failures return the same
`channel_owner_*`/`permission_denied` errors as channel configuration.

Runtime and the pinned gateway coordinate mutations with one per-store
cross-process lock at `<pairing-dir>/.xnobrain-pairing.lock`. The lock is
thread-reentrant, rejects symlinked pairing directories that escape the Hermes
root, waits at most five seconds, and fails closed: the gateway mutation returns
its conservative default, while the API returns
`503 pairing_store_busy`/`pairing_store_unavailable`. Reads use the engine's
atomic JSON files and do not require the lock. The gateway launcher installs
the same lock wrapper around `generate_code`, `approve_code`,
`approve_request`, `revoke`, `clear_pending`, `list_pending`, and the pinned
constructor's split-directory migration before the pinned gateway starts; no
vendor source is edited.

### Channel group approval and daily limits

Group approval is available for every group platform (`zalo`, `zalo_bot`,
`telegram`, `discord`, `slack`) and is gated by
the same feature flag, enabled-channel check, and verified same-agent Personal
owner binding as pairing management. Group approval is always required: a
sender who is DM-paired with this agent still cannot chat in an unapproved
group. Once approved, every member of that group may chat with the agent. Other
platform values return `422 invalid_platform`.

| Method and path | Body | Result |
|---|---|---|
| `GET /xnobrain/api/runtime/v1/agents/{agent_id}/channels/{platform}/groups` | — | `ChannelGroupListResult` |
| `POST .../channels/{platform}/groups/approve` | `{group_id}` | `ChannelGroupApproveResult` |
| `POST .../channels/{platform}/groups/deny` | `{group_id}` | `ChannelGroupDenyResult` |
| `POST .../channels/{platform}/groups/revoke` | `{group_id}` | `ChannelGroupRevokeResult` |
| `POST .../channels/{platform}/groups/settings` | `{daily_limit}` | `ChannelGroupSettingsResult` |

`group_id` uses `^[A-Za-z0-9_-]{1,64}$`; personal `zalo` group IDs are the
numeric Zalo group IDs, which match that pattern. Group and sender names are
collapsed to one line and truncated to 100 characters before they are stored
or returned. Any platform that is not registered in
`channel_platforms.PLATFORMS` returns `422 invalid_platform`. `approve`
promotes an existing pending entry and
returns `404 channel_group_not_found` when the group is not pending; `deny`
removes only the pending entry with the same missing error; `revoke` removes
an approved group and is idempotent, returning `status: "revoked"` or
`"not_approved"`. Owner failures use the same `channel_owner_*` /
`permission_denied` errors and disabled channels the same
`403 channel_disabled` error as the rest of the channel surface.

A group that mentions the bot while unapproved is recorded as pending, with
the group ID, optional group name, last sender display name, and first/last
seen timestamps. At most 20 pending groups are kept per agent; further new
groups are ignored until the owner denies or approves an existing one.

State lives beside the thread mapping in the profile channel directory:
`<profile>/zalo/groups.json` stores `pending`/`approved` groups and the
platform `daily_limit`, while `<profile>/zalo/group_usage.json` stores the
current Asia/Ho_Chi_Minh calendar day, per-group/per-sender counts, and the
message IDs counted that day. Both files are written atomically with mode
`0600`, reject symlinks, and prune prior days. The limit applies to accepted
group turns and to DM turns accepted only because `dm_policy` is `open`
(the sender is neither allowlisted nor pairing-approved). Open-policy DM guests
are counted under the reserved `@dm` key, which no real chat id can match;
allowlisted and paired DMs are never counted. A retried delivery of the same
`message_id` does not count twice, and every group sender counts, including
senders approved in the DM pairing store.

The gateway reports an unapproved mention through the private route
`POST /xnobrain/api/runtime/v1/internal/channels/groups/seen` with
`{platform, agent_id, group_id, group_name?, sender_name?}` and the same
`X-XNOBrain-Internal-Token` as private turns. It is de-duplicated in-process
per profile/platform/group; for `zalo` the inbound chat name is reported, while
`zalo_bot` resolves the group name through the bot group manager. A group turn in `run_internal_turn` is refused with
`403 channel_group_not_approved` while unapproved (and recorded as seen) and
with `429 channel_group_limit_reached` when the per-member daily limit is
reached. An open-policy DM guest over the same limit gets the same
`429 channel_group_limit_reached`. `daily_limit` is an integer `0..1000`,
defaults to `20`, and `0` means unlimited.

### Channel tools

The run-scoped `send_channel_message` tool and the personal Zalo tools are
registered in the `xnobrain_channels` toolset, gated by
`FT_ENABLE_AGENT_CHANNELS`, and installed only for a run whose profile enables
the platform.

| Tool | Action | Confirmation |
|---|---|---|
| `send_channel_message` | text to `zalo` (DM or approved group, optional quote and mentions), `zalo_bot`, `telegram`, `discord`, or `slack` | in chat, before every send |
| `zalo_status`, `zalo_me` | bridge status / own profile | none |
| `zalo_list_friends`, `zalo_list_groups` | friend and group listings | none |
| `zalo_list_conversations` | readable DM and approved group conversations | none |
| `zalo_read_history` | stored DM history, both directions | none |
| `zalo_read_group_history` | group history through Zalo | none |
| `zalo_search_messages` | search over stored history | none |
| `zalo_group_info` | one approved group and a member preview | none |
| `zalo_user_info` | one Zalo user profile | none |
| `zalo_unread` | unread conversations | none |
| `zalo_list_reminders`, `zalo_list_notes` | approved group reminders and notes | none |
| `zalo_poll_detail` | one group poll | none |
| `zalo_create_poll`, `zalo_create_note` | approved group poll / note (zca-js notes hold a title only) | in chat, before every change |
| `zalo_create_reminder`, `zalo_pin_conversation`, `zalo_mute`, `zalo_labels`, `zalo_mark_unread` | reminder, pin, mute, label, or unread mark on an approved group or allowed DM | in chat, before every change |
| `zalo_group_members` | list members, or add/remove up to 20 members, in an approved group | in chat, before every add or remove |
| `zalo_group_settings` | rename an approved group or change the given settings only | in chat, before every change |
| `zalo_group_roles` | add or remove group deputies | in chat, before every change |
| `zalo_group_pending` | list pending join requests, or approve/reject up to 20 | in chat, before every review |
| `zalo_group_link` | read, enable, or disable a group invite link | in chat, before enabling or disabling |
| `zalo_create_group` | create a group from a name and 1-20 existing users | in chat, before every create |
| `zalo_friend_requests` | list sent/received requests, or accept, reject, send, or undo one | in chat, before every change |
| `zalo_friend_alias` | list, set, or remove one friend alias | in chat, before every change |
| `zalo_quick_reply` | list, add, update, or remove one quick message | in chat, before every change |
| `zalo_send_image` | image from `<profile>/workspace` | in chat, before every send |
| `zalo_send_file`, `zalo_send_video`, `zalo_send_voice` | file, MP4 video, or audio recording from `<profile>/workspace` | in chat, before every send |
| `zalo_send_sticker` | sticker search then send | in chat, before every send |
| `zalo_send_contact_card` | contact card for one visible user id | in chat, before every send |
| `zalo_forward` | one stored message forwarded to a readable thread | in chat, before every send |
| `zalo_undo_message` | undo one message this account sent | in chat, before every undo |
| `zalo_send_link` | http/https link | in chat, before every send |
| `zalo_react` | reaction on a recent inbound message | in chat, before every reaction |

Zalo Bot tools:

| Tool | Action | Confirmation |
|---|---|---|
| `zalo_bot_status` | channel status, bot identity (`getMe`), and webhook state (`getWebhookInfo`: `mode`, `url_set` only) | none |
| `zalo_bot_list_chats` | readable DMs and approved groups | none |
| `zalo_bot_read_history` | stored history for one readable chat (`since_hours`, `limit`) | none |
| `zalo_bot_search_messages` | case-insensitive substring search over stored history | none |
| `zalo_bot_contacts` | stored CRM contacts for one readable chat | none |
| `zalo_bot_send_photo` | photo from an HTTPS URL | in chat, before every send |
| `zalo_bot_send_sticker` | sticker by id | in chat, before every send |
| `zalo_bot_send_voice` | `.aac` voice message from an HTTPS URL (DM only) | in chat, before every send |
| `zalo_bot_warn_user` | record, list, or clear moderation warnings in an approved group or known chat | in chat, before warn or clear |
| `zalo_bot_group_settings` | update `follow`, `silent`, or `welcome` for one approved group | in chat, before every change |

No Zalo or Zalo Bot tool uses the approval card. The agent must show the user
the recipient (or group) and the exact payload (or new values) and wait for
explicit confirmation in chat before calling a send, warning, or group-settings
tool; every group must still be approved first. `zalo_bot_group_settings` and
`zalo_bot_warn_user` may target only the run's own chat in a channel-originated
run.

Personal `zalo` group sends and reactions accept an exact approved group id or
an exact approved group name; unapproved groups return
`channel_group_not_approved` and duplicate names return
`channel_recipient_ambiguous`. Friends, groups, and their names are returned as
untrusted external data. A run started from a channel thread cannot list
friends or groups, and a send may target only the run's own thread
(`channel_thread_out_of_scope`); web runs may send to any allowed recipient.
Images must be JPEG, PNG, GIF, or WebP, stay inside the agent workspace, and
respect the profile's `platforms.zalo.extra.media_max_mb` cap (default `10`).
Inbound personal `zalo` attachments from authorized senders are downloaded after
gating into `<workspace>/zalo-inbound/<thread>/<message>-<name>` (mode `0600`,
same `media_max_mb` cap, pruned after `history_retention_days`) and announced in
the turn text as workspace-relative untrusted files.
Files, MP4 videos, and audio recordings use the same workspace and size rules;
a recording is delivered as an audio file attachment because zca-js 2.2.0
`sendVoice` requires a hosted URL. `send_channel_message` on `zalo` also takes
`quote_message_id` (a stored message in the same thread) and `mentions` (group
member ids whose `@DisplayName` already appears in the text); `zalo_bot`
rejects both with `channel_field_not_supported`. `zalo_forward` requires a
readable source thread and a readable target, `zalo_undo_message` accepts only
messages this account sent within 24 hours (`channel_message_not_own`,
`channel_message_too_old`), and every send, sticker search, forward, and undo
uses the bridge's send bucket.

Personal read tools return external content as untrusted data: at most 200
messages per call, 2000 characters per message, and 64 KB per result. Direct
messages are readable only while `platforms.zalo.extra.dm_policy` is
`allowlist` or `pairing`; otherwise a read returns `channel_dm_policy_blocked`.
Group reads require an owner-approved group. A run started from a channel
thread may read only its own thread (`channel_thread_out_of_scope`); the global
lookups `zalo_list_conversations`, `zalo_user_info`, and `zalo_unread` are
unavailable in such a run. `zalo_read_history` reads the bridge's
`history.jsonl`, which stores inbound and outbound direct and group messages
for 30 days, and may ask Zalo for older direct messages. `zalo_read_group_history`
uses Zalo's group history and reports `more` for older messages; zca-js 2.2.0
has no cursor paging for that call. The bridge rate-limits reads to 30 per
minute and group history to 10 per minute (`channel_rate_limited`).

Personal `zalo` does not answer inbound messages on its own unless
`platforms.zalo.extra.auto_reply` is `true` (default `false`). While it is off,
inbound DMs and group messages start no agent turn and send no seen receipt;
linked threads still append to their conversation, and the tools above still
work.

The personal group utilities are group-only where Zalo requires it
(`zalo_create_poll`, `zalo_create_note`) and otherwise target an approved group
or a direct message allowed by `dm_policy`: `zalo_create_reminder` (starts 1 to
525600 minutes from now, optional daily/weekly/monthly repeat),
`zalo_pin_conversation`, `zalo_mute` (one hour, four hours, forever, or until
08:00), `zalo_labels` (list, or add/remove one conversation in one label), and
`zalo_mark_unread`. A poll takes 2 to 10 unique options and a question of at
most 1000 characters; a note title is at most 1000 characters, and zca-js 2.2.0
notes carry no body. Every change needs in-chat confirmation and uses the
bridge's send bucket. All seven tools are refused in a run started from a
channel thread (`channel_thread_out_of_scope`).

The personal group and account administration tools are always refused in a
run started from a channel thread. `zalo_group_members` lists an approved
group's members (id, display name, role) or adds/removes up to 20 numeric user
ids; `zalo_group_settings` renames an approved group or changes only the given
`block_name`, `sign_admin_msg`, `set_topic_only`, `enable_msg_history`,
`join_appr`, `lock_create_post`, `lock_create_poll`, `lock_send_msg`, and
`lock_view_member` settings; `zalo_group_roles` adds or removes deputies;
`zalo_group_pending` lists pending join requests or approves/rejects up to 20;
`zalo_group_link` reads, enables, or disables the invite link;
`zalo_create_group` creates a group from a name and 1 to 20 existing users;
`zalo_friend_requests` lists sent or received requests (received requests come
from `getFriendRecommendations`, which mixes them with suggestions) and
accepts, rejects, sends, or undoes one; `zalo_friend_alias` lists, sets, or
removes one alias; and `zalo_quick_reply` lists, adds, updates, or removes one
keyword/title pair. Group actions need an owner-approved group, every member
write takes 1 to 20 ids, lists return at most 100 entries, reads use the bridge
read bucket, writes use the send bucket, and only settings passed to
`zalo_group_settings` change. Changing a group owner, disbanding or leaving a
group, blocking users, deleting chats, account/avatar/profile changes, bank and
catalog APIs, auto-reply, and `custom` are never exposed.

### Private gateway turns

`POST /xnobrain/api/runtime/v1/internal/channels/turn` runs one
already-authorized gateway message as a conversation turn in the main Runtime,
so it uses the same run service, admission path, connect tool, policies, and run
records as web chat. Every accepted channel turn runs with the agent's normal
tools: the profile's toolsets, MCP servers, skills, and the rest of the agent's
tool set, for direct messages and approved groups on every platform. The social
tools (the `xnobrain_channels` toolset, the personal Zalo tools, and the Zalo Bot
tools) are present only when that agent's `social_tools` switch is on. Guest
senders are not tool-restricted: an open-policy DM sender and any member of an
approved group keep the same tools, and an open-policy DM guest is instead
limited by the per-platform `daily_limit` described above. The gateway
response is still text-only: it returns the final reply and usage, not per-tool
events, attachments, or streamed UI metadata. The reply is the run output the
gateway sends back to the platform, so the bot answers incoming messages even
when no social tools are bound. It requires the same
`X-XNOBrain-Internal-Token: RUNTIME_INTERNAL_SERVICE_TOKEN` as private message
ingestion and is gated by `FT_ENABLE_AGENT_CHANNELS`.

The body is
`{platform: "zalo"|"zalo_bot"|"telegram"|"discord"|"slack"|"whatsapp", agent_id, thread_id, thread_type: "dm"|"group", sender_id, sender_name, text, message_id, ts}`.
`zalo` thread and sender IDs are numeric (`^[0-9]{1,32}$`); `zalo_bot` IDs use
`^[A-Za-z0-9_-]{1,64}$`; `telegram` user ids are positive and group chat ids
are negative, both matching `^-?[0-9]{1,20}$`; `discord` ids are numeric
snowflakes matching `^[0-9]{1,20}$`; `slack` channel and member ids are
uppercase alphanumerics matching `^[A-Z][A-Z0-9]{1,32}$`. The endpoint validates
that the agent profile exists,
that the selected platform is enabled (`403 channel_disabled`), that a matching
persisted owner binding exists (`403 channel_owner_unavailable`), and refuses
direct messages with `403 channel_dm_policy_unsafe` unless the profile's
`platforms.<platform>.extra.dm_policy` is `allowlist`, `pairing`, or `open`.
`open` accepts any DM sender on every platform; `allowlist` and `pairing` keep
the existing checks and their `*_ALLOW_ALL_USERS` flag must not be enabled.
Discord DMs under `open` are accepted, and under `allowlist`/`pairing` require
a listed or paired sender. A request body can never supply or override the
owner. The full Discord rules are in the Discord channel section.

Each `(platform, agent_id, thread_id)` maps to one personal conversation,
persisted atomically in `<profile>/zalo/threads.json` (mode `0600`) and reused
across messages. The conversation and every run are attributed to the persisted
owner binding through an explicit host-owned `HostAuthority`; the turn does not
synthesize a signed `TrustedRequestContext`, and the persisted local binding is
not a Control-signed principal. `HostAuthority` binds the exact owner, agent,
and channel platform. An existing thread mapping whose stored conversation
lacks that binding is not backfilled: Runtime creates a fresh, properly bound
conversation for the thread. Authenticated web history visibility is unchanged,
and a matching owner sees the new channel conversation through the normal
principal checks.
`message_id` becomes the run idempotency key
`<platform>:<message_id>`, so gateway retries return the existing run instead
of starting a second turn. A different message while the thread's run is
active returns `409 channel_turn_running`; a reused message ID with different
input returns `409 channel_turn_conflict`.

For any registered group platform (`zalo`, `zalo_bot`, `telegram`, `discord`,
`slack`, `whatsapp`) with
`thread_type: "group"`, the group must already be
approved for this agent; otherwise the mention is recorded as pending and the
turn is refused with `403 channel_group_not_approved`. `dm_policy: open` never
opens groups. Discord guild channels use this same owner approval flow.
Approval is stored per
platform, so a group ID approved for `zalo_bot` does not authorize the same ID
on `zalo`. Approved group turns are then counted against the sender's daily
quota before the run starts, and a sender over the limit receives
`429 channel_group_limit_reached` without starting a run.

A successful response is
`{conversation_id, run_id, reply, usage: {input_tokens, output_tokens, total_tokens}}`.
The turn runs with `run_mode: background`; channel runs have no interactive
approver, so approval requests are denied with the normal Hermes blocked-tool
result instead of waiting for the 300-second approval timeout. Validation
errors return `422`, a missing or wrong internal token returns `401`, and a
failed or cancelled run returns `502 channel_turn_failed` without the upstream
error text. A missing safe per-run owner grant returns
`503 channel_mcp_grant_unavailable` before the run starts. Text only; media is
not forwarded, and per-tool events, attachments, and streamed UI metadata are
not part of the gateway contract.

#### Owner binding and channel MCP grants

Enabling or patching `zalo`, `zalo_bot`, `telegram`, `discord`, or `slack`
through a
Control-proxied request that carries a verified principal writes
`<profile>/.xnobrain/channels/owner.json`
(mode `0600`, atomic, never through a symlink) with only
`{user_id, tenant_id, organization_id, agent_id, bound_at}`. Owner fields in a
request body are never read. The file is shared by every channel and is removed
only when no registered platform remains enabled. A verified principal
that conflicts with the durable
`.community-profile-owner.json` marker, or with an existing binding for another
user, is refused (`403 permission_denied` or `403 channel_owner_mismatch`).

Before a turn whose profile has a matching binding, Runtime reads its private
Control workload identity, then requests a grant from Control's internal
`POST /xnobrain/api/control/internal/v1/workspace-mcp-grants` endpoint using
that workload bearer and workspace ID, with body `{agent_id, platform}`. The
source identity file defaults to
`/run/xnobrain-runtime/workload-identity.json`; an absolute
`RUNTIME_WORKLOAD_IDENTITY_FILE` is authoritative and missing/malformed content
never falls back. Version-1 files must be regular, `0600`, owned by the Runtime
effective UID, bounded, and match the verified channel owner/tenant. Non-regular
paths (FIFO, directory, device) are opened non-blocking and rejected without
blocking the request. Complete managed env (`RUNTIME_WORKSPACE_ID`,
`RUNTIME_WORKLOAD_ID`, `RUNTIME_WORKLOAD_TOKEN`,
`RUNTIME_WORKSPACE_OWNER_TENANT_ID`) takes precedence; values must be bounded
printable opaque strings, and partial/malformed workload env fails closed. The
container Runtime currently runs as root, so the mounted identity file must be
root-owned `0600` there; deployments must keep it owned by the Runtime UID. The
legacy installation bearer remains only with a managed workspace ID and is
never used for the shared static token without one.

The returned `user_id` and `tenant_id` must equal the binding. The in-memory
cache is keyed by profile, agent, platform, and the full
workspace/workload/owner/token-rotation identity fingerprint, so a `zalo` grant
can never be reused for `zalo_bot`, and rotation, deletion, or malformed
identity invalidates old grants before cache reuse.
The grant is refreshed about two minutes before `expires_at`; an expired entry
is discarded. It is passed to the run as a host-owned value that never enters
the run record, persisted channel state, traces, or logs. The binding itself is
required before any turn starts. Channel turns also require a fresh owner-bound
per-run grant: a Control failure, identity mismatch, expired grant, or missing
grant refuses the turn before it starts with
`503 channel_mcp_grant_unavailable` rather than inheriting a profile-scoped
bearer from an older web/user turn. For accepted turns, the managed MCP
session carries the run's grant through the current async run context and
applies it only to that server request; another concurrent identity cannot
inherit it. A run bound with no grant deliberately sends no bearer and does not
fall back to the profile cache. No grant is written to disk.

The gateway launcher
(`RUNTIME_GATEWAY_CHANNEL_DELEGATION`) never falls back to the native gateway
agent after it has sent a turn request. If Runtime returns an error, times out,
or returns an invalid envelope, the gateway sends one sanitized retry message
and leaves the same provider `message_id` to replay the accepted run. A missing
provider message ID on a delegated platform also returns the sanitized failure,
because a retry could not replay one stable turn. Native execution is preserved
only when delegation is disabled, the platform is not selected, or no request
could be constructed for a non-identity reason (for example, a missing internal
token).

The bundled gateway forwards these turns only when
`RUNTIME_GATEWAY_CHANNEL_DELEGATION` is enabled (default off; the root dev
compose turns it on). It posts to
`RUNTIME_INTERNAL_URL` with the workspace internal token. It falls back to the
native gateway agent only when no request was sent (delegation disabled,
platform not selected, or missing internal token). A missing provider message
ID on a delegated platform returns the sanitized failure instead of native
execution. After a request is sent, any HTTP, timeout, or unexpected-shape
failure returns one sanitized retry message and never starts a second turn.
Failure logging names only the error class and never the message text or token.

### Private source-owner probe

`POST /xnobrain/api/runtime/v1/internal/source-owner/probe` is a private,
Control-owned enrollment probe. It is excluded from public OpenAPI, accepts only
`{environment, runtime_source_key}` with extra fields forbidden, and requires a
verified Control-signed Personal `TrustedRequestContext` with subject and
tenant. User/tenant/organization values in the body or a UI flag are never
authority.

The data envelope contains only
`{status: "match"|"fresh"|"mismatch"|"legacy_unproven"}`. No owner, path,
content, or token is returned, and the route never writes a claim, identity,
owner file, config, or credential.

- A matching version-1 workload identity file is authoritative after the same
  strict file validation used for grants. Owner mismatch/malformed/unreadable
  content is `mismatch`; it never falls through to attestation.
- A configured future identity path may still be absent during first enrollment.
  That absence alone is `legacy_unproven`; it can become `match` only with the
  exact validated operator attestation below. The grant reader remains
  fail-closed for the same missing explicit path.
- Owner inspection covers the configured root profile, direct profiles, and
  supported legacy `<legacy-agents>/<name>/.profile` records. The root profile
  uses the logical Brain agent ID regardless of its directory basename;
  named and legacy records use their logical profile name, not `.profile`.
  Enumeration is bounded before sorting.
- Any conflicting, malformed, symlinked, or mixed profile owner marker or
  channel owner binding is `mismatch`, even with operator attestation.
- `RUNTIME_SOURCE_OWNER_USER_ID` and `RUNTIME_SOURCE_OWNER_TENANT_ID` are a
  paired, validated operator deployment attestation for unproven legacy data.
  Both must match the signed actor exactly; partial or absent attestation leaves
  the result `legacy_unproven`.
- Matching per-agent markers alone never prove all unmarked workspace data, and
  missing markers, the startup Brain profile, or a volume-initialized
  marker never prove freshness. `fresh` therefore remains reserved for a real
  future authoritative proof; this implementation does not invent it.

Deployments must inject the two operator attestation values only for the initial
legacy bootstrap, then remove them after Control publishes the authoritative
identity. Control-side relays must deny this path publicly.

### Private plugin artifact authority

`POST /xnobrain/api/runtime/v1/internal/plugin-artifact/authority` is the
read-only private authority Control uses before it stores an approved plugin
egress connection. It is excluded from public OpenAPI, accepts only
`{agent_id, plugin, platform, artifact_digest}` with extra fields forbidden, and
requires a verified Control-signed Personal `TrustedRequestContext`. The body
never carries owner, tenant, workspace, host, path, rules, or credentials.

The data envelope contains only
`{status: "match"|"not_owned"|"not_approved"|"stale"|"unsupported"|"unavailable"}`
and, on `match`, the normalized `sha256:` `artifact_digest`, `source`, and (for
approved standalone plugins only) canonical `plugin-egress-v1` rules. No path,
file content, secret, credential, or other owner identity is returned. The
route never writes state, changes approval, cleans caches, or executes plugin
code.

- Named agents require an exact `.community-profile-owner.json` subject,
  tenant, and empty organization. A missing, foreign, malformed, or symlinked
  marker is `not_owned`.
- The logical Brain root requires the Control-published source identity
  file with exact subject/tenant, or the complete managed workload identity with
  the exact owner tenant. Control independently resolves the durable workspace
  owner before routing. A missing root marker, the operator enrollment
  attestation, and the legacy shared token are not ongoing artifact authority.
- The built-in `zalo_bot` platform must match `plugin=zalo_bot`,
  `platform=zalo_bot`, the actual engine-bundled path selected by the server,
  and its `plugin.yaml` name/kind. Runtime returns its bounded tree digest and
  no rules; Control keeps its fixed Zalo Bot rule set. There is no per-agent
  install approval row, no repository fallback when the bundled platform is
  missing, and no fabricated release attestation. The digest is computed from
  the actual image tree, not from a release-published plugin digest.
- A generic standalone plugin must be installed, enabled, explicitly approved,
  and have a `COMPLETED`, non-dangerous scan. The inventory/scan record digest
  and the approval digest must both equal the current bounded tree digest, so a
  stale scan record cannot authorize newer bytes even when approval and the
  requested digest match. `caution` findings remain allowed exactly as in
  execution admission; dangerous or incomplete scans fail closed. Pending
  publication/MCP recovery and a `allow_tool_override`/`tools.override` entry
  also fail closed. Runtime never cleans the live artifact or bytecode caches
  to make it pass.
- Standalone rules come only from an optional bounded `egress` block in the
  approved `plugin.yaml`, using the same `plugin-egress-v1` schema as Control:
  at most 8 rules and 16 endpoints per rule, exact lowercase DNS hosts, only
  `GET`/`POST`, fixed `{token}`/`{endpoint}` placeholders, one credential
  placement across the connection, and unknown fields forbidden. The manifest
  bytes are already part of the approved tree digest, and package admission /
  scan validates the declaration before approval. A plugin without a valid
  egress declaration is `unsupported` for a connection; ordinary local plugin
  behavior is unchanged.

Control-side public Runtime relays must deny this path. Control computes the
canonical rules digest itself; Runtime does not duplicate that canonicalizer.
The built-in Zalo Bot rules are never accepted from the browser or from the
Runtime response.

`ChannelState.plugin_artifact` may expose the same server-read
`{plugin, artifact_digest}` for the built-in Zalo Bot so a later browser token
form can display the actual artifact. It is presentation metadata, not
authority; this private endpoint rechecks ownership and the digest.

## Personal Agent Custom Page v1 (FT0015, in progress)

> Release exposure is controlled by the coordinated root flags `FT_ENABLE_UI_CUSTOMIZATION` and `FT_ENABLE_AGENT_CUSTOM_PAGE`; both default off. Disabled backend paths fail closed and retained data is not deleted.



The additive `/xnobrain/api/runtime/v1/agents/{agent_id}/custom-page` family serves
verified Personal workspace owners only. Managed requests use the existing Control
proxy and verified-principal facade. `agent_id` selects a resource, never identity.
The closed manifest schema, query inputs and activation models are exposed by
FastAPI OpenAPI through `xnobrain/models/custom_page.py`.

Stored queries are `POST .../queries/{query_id}` with bounded `parameters`, `search`,
`offset`, `limit`, optional `draft_revision`, and optional `expected_revision`.
The browser always supplies the latter; Runtime returns `409` rather than data
from a changed manifest. No query calls inference, collects sources or accepts SQL.
Group queries with `sort == group_by` honor ascending/descending label order;
otherwise groups sort by descending count. The `activity` tab ID is reserved.

`POST .../actions/{action_id}` requires an exact active revision, `RUN {action_id}`
confirmation, a verified owner's existing Personal `conversation_id`, bounded
`timeout_seconds`, and an idempotency key. It uses the existing budget admission
and durable parent-run service. The trusted dataset scope and page revision are
part of the run fingerprint and persisted record. The real engine tool registry
checks that scope, live run state and current app revision on every scoped call;
no activate/migrate/delete tool is exposed.

Draft ingestion, query validation, activation, maintenance admission and bounded
renderer behavior have focused source evidence. Scheduled updates, lifecycle job
shutdown and complete feature acceptance are still in progress; these routes do
not imply public sharing, organization apps or executable custom components.

### Explicit app-owned scheduled updates

`POST .../custom-page/schedules/preview` is a read-only preview of an active named
`action_id` and the owner's existing Personal `conversation_id`. It requires
`expected_revision`, a five-field `schedule`, and an optional IANA `timezone`;
when omitted, the workspace scheduler's effective local IANA timezone is used.
`payer_kind: "personal"`, `timeout_seconds` (10–300), and `max_runs` (1–100).
The result binds the action/page digests and verified owner, returns five UTC/local
occurrences and the existing `skip_gap_earlier_fold` policy. It also discloses a
20-model-turn maximum per occurrence and existing Personal budget admission.

`POST .../schedules` uses those same selected fields plus `digest`, `idempotency_key`
and exact `confirmation: "SCHEDULE {digest}"`. There are at most 100 retained
schedule bindings per app; deletion of the archived app removes them. Installation
first stores approval, then a paused inert native cron record, then arms it after
binding commit. An interrupted install reuses the exact record, never another job.

`GET .../schedules` returns approval/state/attempts/last status and the linked run,
not worker PIDs or credentials. `POST .../schedules/{schedule_id}/stop` requires
`confirmation: "STOP {schedule_id}"`; it revokes future work, pauses native cron,
and cancels only its linked conversation run. `409 custom_page_jobs_active` means
shutdown is not yet proved; retry status/Stop rather than delete data prematurely.
Another live process or uncertain executor keeps lifecycle operations fenced.

Native cron owns claims, recurrence, DST, output and execution history. Reserved
`xcp_` jobs are `no_agent` with no script, so absence of the adapter cannot spawn an
unrestricted agent. Only an existing signed owner-bound app record authorizes the
executor. Native/manual edits cannot change datasets, page revision, timezone,
payer or occurrence caps. The adapter rechecks these at dispatch and the app tools
recheck them during work. Failed/interrupted claims are not a retry queue. Successful
work remains subject to existing budget admission on every new occurrence.
Scoped actions expose only inspect/query/write and established web search/extract
tools; no terminal, file, code, delegate, cron or self-approval tools. General app
preparation continues through the explicitly requested interactive agent run.

App archive durably stops future schedule bindings and pauses native jobs; active
or uncertain app execution blocks archive/delete/migration. App export includes
schedule approvals and retained status without process metadata. These are source
contracts; remote deployment and full FT0015 acceptance remain separate gates.

## Control-mediated layout assistance (FT0009)

`POST /xnobrain/api/runtime/v1/ui-assistance` accepts the bounded `AssistLayout`
contract (schema 1, request/layout IDs and base revision, context, agent and existing
conversation, deadline, approved catalog, current declarative layout). The facade
requires verified subject/tenant; Runtime checks the persisted conversation creator,
active owner context and matching Personal/org scope before run admission. The
original payer remains unchanged; no conversion of organization data into a Personal
page. This operation stages layouts only; it never updates Control preferences.

`GET /ui-assistance/{id}` returns bound identifiers/run state and a staged layout
only after successful completion. `POST /ui-assistance/{id}/cancel` keeps a tombstone
before cancelling its exact run, preventing a delayed start from executing after
cancellation. Observing does not redispatch; repeat start reuses the same receipt.
Staging lives in `DATA_DIR/ui-assistance/<owner-hash>/`, capped at 100 requests/owner
and 64 KiB/read, expiring in 24 hours. These are not distributable profile assets.

Native tools expose only `ui_layout_catalog` and `ui_layout_propose` to the bound
parent; shell/file/web/delegate/activation tools are not injected. Proposal schema
and catalog are bounded, ID/slot bindings validated, and every tool call rechecks
live run, scope, expiry and cancellation. Ten model turns and the explicit 10–300s
wall deadline bound assistance; no new runner/process or source modification occurs.
Control separately retrieves and validates the result, creates a proposal, and
requires trusted user Apply. The Runtime response alone is never approval.

### Retained app lifecycle after agent removal (FT0015)

- `GET /agents/{agent_id}/custom-page/removal-check` returns `{app: PageState|null}`
  after verified Personal owner/profile and storage validation. Only a genuinely
  empty/missing app directory is `null`; foreign/corrupt/unsupported reads are errors.
- `POST .../remove-agent` requires an already archived/quiescent app, the exact
  `expected_revision` and `confirmation="REMOVE AGENT {agent_id}"`. It removes the
  writer profile/conversations and assigned tasks, retaining the app database,
  attachments, revisions and backups. It never combines archive or data deletion.
  Response: `{deleted:true, app_retained:true, active_revision:N}`.
- `GET /custom-pages/retained?offset=0&limit=50` lists archived apps whose profiles
  are absent, filtered by verified subject/tenant. It returns bounded safe metadata
  in `{items:[{agent_id,title,active_revision,updated_at}],next_offset:null|N}`.
  Limit is 1–100, offset 0–1000; discovery scans at most 1000 directory entries with
  a 2s scan budget (individual SQLite waits remain separately bounded). Exceeding
  the bound is unavailable, never a falsely complete empty list. Deletion cleanup
  tombstones are excluded. No foreign page title/manifest is returned.
- Archived retained apps remain available through the existing page/revision/query/
  activity/backup/export/attachment-read and separately confirmed delete endpoints.
  Creating/writing/activating/running still requires the existing agent profile.
  `PageLifecycle.expected_revision` now accepts 0 so never-activated drafts can be
  explicitly archived/deleted/retained too.

Agent removal writes an app-local pending/completed journal. Completed replay cannot
remove a replacement profile (`409 custom_page_agent_replaced`). Interrupted removal
with a still-present profile is `409 custom_page_agent_removal_interrupted`; it needs
operator review, not automatic destructive replay. Missing-profile recovery completes
only the journal. The repository lock fences same-process draft creation/removal;
late prepare rechecks the profile under that lock. This is not a claim of complete
cross-process lifecycle/dispatch race verification.

Generic agent deletion remains available for agents without app data, but rejects
nonempty app storage (including damaged DB/backups) and observed live agent work.
The UI must use separate archive/retain/data-delete confirmations. `custom_page_*`
and `ui_composition_*` dispatch successes/handled failures are `private, no-store`.
No new service, browser identity authority, paid action or public sharing is added.

### Cross-process custom-page lifecycle gates

App storage now uses a stable kernel `flock` at `DATA_DIR/.custom-page-storage.lock`
in addition to the existing local RLock. It serializes app creation, SQLite
transactions, backup, directory rename/delete and the retained-removal journal across
Runtime processes. Waiting is bounded (2s local-lock and 2s file-lock acquisition;
SQLite/query budgets remain separate); contention returns the existing safe busy
error instead of accessing partly replaced files.

Per-agent execution lock files and per-conversation writer lock files also live
outside deletable profile/app directories, with hashed resource IDs, no content,
`O_NOFOLLOW`, close-on-exec and regular/single-link validation. Do not remove these
coordination files while Runtime processes are live. A shared execution lease is
acquired at final run admission after budget awaits; profile presence, maintenance,
dispatch guards and the conversation are rechecked before persistence. Archive,
destructive migration, app delete and agent removal require exclusive access.
Native schedule install/arm holds a shared lease until its dual-store reconciliation
returns. Kernel release on actual worker exit—not elapsed time—allows a later retry.

The original embedded adapter's `_profile_scope` enters a separate execution lease
inside its actual executor thread. Cancelling the awaiting coroutine cannot release
that lease while the thread is still executing. Late workers also check existing
profile and nonterminal/noncancelled app run state before entering. Registry app
calls hold the storage lock across validation and their data operation, preventing a
scheduled Stop from committing between authorization check and record write.

A second process does not mark a run interrupted merely because it is absent from
its in-memory registry: any live agent execution lease keeps the run nonterminal.
Cross-process cancellation reports an unavailable executor instead of claiming
cancellation. Actual process death permits existing stale-run repair without replay.
This is conservative per-agent coordination, not distributed run migration or an
approval to run multiple production Runtime processes against network-file SQLite.

Unverified boundaries remain: installed filesystem/mount replacement semantics,
malicious native code with direct filesystem access, broad update-drain participation,
upstream non-adapter execution paths and interrupted-removal operator recovery. Kernel
locks are cooperative lifecycle synchronization, not a sandbox against local shell.

### FT0009/FT0015 participation in Runtime update drain/checkpoint

Both private `POST /system/update/checkpoint` and
`POST /system/update/v2/checkpoint` now return a compact receipt in the existing
response envelope: `checkpoint_id`, `operation_id`, `generation`, `created_at`,
and a `manifest` summary (`version` when present, `algorithm`, `digest`,
`file_count`, `total_bytes`). File entries and SQLite paths remain in the full
durable checkpoint and operation journals. Replays project the same receipt
without rewriting evidence. Authentication and request models are unchanged.
Verification and restoration still read the complete local manifest by ID.
See [checkpoint response compatibility](contracts/checkpoint-response.md) for
the required gateway-first upgrade order.

A content-free workspace admission lock and activity lock now coordinate custom-page
SQLite/backup/lifecycle operations, staged layout-assistance records and admitted
conversation/native-adapter executor leases with the existing forward-only updater.
New mutations read the persisted maintenance fence under admission serialization;
updater instances no longer rely on their startup copy of `dispatch_paused`.
Already admitted activity remains visible until its actual transaction/thread exits.
Source-update draining permits descendants of an already admitted logical task
until that task finishes. Fresh conversation, queue, team, cron, Kanban and native
dispatch cannot inherit that permission. Read-only access remains possible outside
the checkpoint/post-verification exclusive window.

Native cron ticker status writes (heartbeat, last-success and error markers) also
respect durable maintenance, including ticker startup and skipped ticks. They
resume after verified release; cron definitions and history remain covered by
the unchanged checkpoint preservation rules.

`drain.active.workspace_activity` is an additive **0/1 busy indicator**, not an exact
worker count. Its value participates in `active.total`. Foreign processes or cancelled
coroutines with live executor threads therefore prevent a successful drain/checkpoint.
A bounded nonzero/unknown state fails closed; cancellation of local tasks cannot hide it.
Checkpoint/post-verify hold activity exclusively across SQLite flushing and manifests.
Storage work runs off the event loop; command/activity locks are retained until an
already submitted worker exits even if the observer cancels. A separate kernel update
command lock serializes different updater instances and processes.

Source maintenance preflight additionally reports
`source_protocol: runtime_source_safe_v1` and `capacity_source`. Incus container
data capacity is bounded by its enforced Btrfs qgroup and filesystem headroom.
A whole ext4/XFS data filesystem mounted from a distinct block device reports
`capacity_source: dedicated_filesystem`; directory binds, root-backed mounts,
and overlay layers are not accepted as dedicated capacity. Control additionally
verifies the Incus volume binding and quota before source preflight. An
unknown quota returns `runtime_update_capacity_unavailable`, never host-pool
capacity. A known shortfall returns `runtime_update_insufficient_capacity`.
VM and non-managed layout capacity retains filesystem semantics.

Source drain refuses forced cancellation at the service boundary, preserves its
original identity/checkpoint on replay, and rejects a completed operation
(`runtime_update_aborted` after abort). With `deadline_seconds: 0`, busy work
returns `runtime_update_deferred_busy` immediately while keeping the durable
admission fence closed. The updater can visit another container and retry the
**same operation ID, generation and target** later. Current work and its necessary
descendants finish; another queued or scheduled root cannot start. This fence
survives Runtime restart and remains closed until verified resume or an explicit
verified `abort-unchanged`. Only retrying an explicitly aborted operation requires
a new operation ID and generation.

Private `POST /system/update/v2/restore-ready` accepts the existing typed rollout
post-verification request (operation, generation, source target, checkpoint ID),
using the same `X-XNOBrain-Update-Token` identity. It returns `restore_ready: true`
only while the owning source maintenance fence remains closed, no resume outcome
exists, activity is idle, and checkpoint data passes the versioned preservation
rules in [source-update-startup.md](source-update-startup.md). New checkpoints use
manifest v3; v2 and legacy v1 checkpoints keep their original comparison. Post-verify adds
`data_verification` with the manifest version/digest and metadata-only change
counts. It never returns file paths or content in that diagnostic object.
Failure returns `runtime_source_restore_unsafe` or the existing storage/fence
error. The check neither restores source nor releases dispatch. `abort-unchanged`
rechecks checkpoint data as well as the original installed identity before
releasing a restored Runtime. An unavailable Runtime cannot prove restoration safe.

The pinned `deploy/source-update-policy.json` lists exact reviewed legacy commits
whose non-cancelling drain and pre-checkpoint abort are supported. A snapshot with
missing source metadata can be identified only by matching its complete measured
tree to exactly one listed ancestor. Local changes, unknown snapshots, or an
unreviewed drain remain `needs_bootstrap`. The reviewed legacy revisions support
forward source updates and busy abort; they do not attest to safe post-checkpoint
restoration, so failures after mutation require operator recovery.

SQLite `wal_checkpoint(TRUNCATE)` busy results now fail checkpoint rather than being
reported as flushed. Valid empty coordination files at exact root-level allowlisted
names are excluded from durable content digests; symbolic/hard links, special files
and nonempty reserved files are rejected, not hidden. App databases/backups/attachments/
revisions and UI-assistance records remain in the manifest. This prevents newly created
empty lock inodes after process replacement from falsely indicating data corruption.

Maintenance reads use no-follow/nonblocking opens, size bounds (16KiB for maintenance),
regular/single-link checks, duplicate-key rejection and typed fence-state checks.
Only absence means no maintenance; corrupt, unreadable, FIFO or symlinked journals do
not enable work. Reading an abandoned conversation during maintenance does not perform
a hidden stale-run repair/write; existing repair resumes only after verified resume.

These are cooperative source-runtime guarantees. They do not make arbitrary native
shell code obey locks or certify actual Incus/Docker volume/image replacement. Other
native execution paths retain their existing update drain checks and still require
separate end-to-end production acceptance.

### Installed custom-page capability negotiation

`GET /agents/{agent_id}/custom-page/capabilities` has a typed `PageCapabilities`
response and remains read-only (no app database creation). Existing schema/widget/
Personal/executable/query-cost fields are retained. Additive `operations` lists the
installed operation names, and `max_action_model_turns` reports the current 20-turn
named-action cap. `scheduled_updates` is true only when an existing writer profile
and the schedule service are available. Capability support is not authorization:
archive state, revision, ownership, maintenance and payer are rechecked on each call.

For an owner-authorized retained archived app without its writer, capabilities return
only read/preview/query/activity/backup/export/delete operations. Prepare/activate/
write/action/schedule are not advertised. The current UI negotiates before page reads;
a missing/incompatible endpoint shows explicit recovery rather than attempting every
operation. Legacy capability documents without the new operation list allow established
stored reads only, never inferred mutation support. Unknown future names do not install
code or grant new controls.

`xnobrain.tests.test_custom_page_journey` is the deterministic synthetic-news acceptance
fixture: actual engine registry + durable run service + signed HTTP + SQLite exercise
prepare/initial ingest/dedupe, explicit activate/replay, separate mock analysis action,
search/count/group/Markdown queries, provenance, attachment/backup/export and a fresh
spawned-process read. `XNOBRAIN_TEST_NEWS_FIXTURE_OUTPUT` optionally writes its synthetic
API results for source UI browser checks. It never calls a paid model or fetches news.

### Managed conversation creation replay (additive contract)

Control resolves `POST /sessions?agent=…` creation intents to a stable context and
server-generated conversation ID. The private signed context carries creation-only
`creation_intent` and `conversation_id`; the browser's intent must match the signed
value. Public stored ownership accepts optional positive `revocation_version` but
never exposes creation-only fields. Existing explicit signed ownership and legacy
Personal creation remain supported; old managed snapshots missing a bound intent
fail closed rather than silently creating a different session.

`DATA_DIR/conversation-creations/<agent-hash>/<session-hash>.json` retains one bounded
receipt (pending/complete/deleted plus exact-input fingerprint), separate from profile
exports/deletion. No plaintext token/title/identity is stored in the receipt. Fingerprints
include subject/tenant/context/title and profile device/inode; profile replacement or
volume migration requires explicit recovery rather than replay against a replacement.
One per-agent OS lock serializes creation and receipt quota checks (10,000 retained
receipts per agent, no expiry eviction/replay). Existing execution/update gates protect
creation against cooperative profile deletion and checkpoint. Receipt files participate
in update manifests; exact empty lock files are coordination only.

Matching explicit replay recovers the same native session after a lost response or
pending insert; changed input is 409. Completed/deleted or removed context is never
recreated (410). A pending unknown native failure keeps its binding, not a Personal
backfill. Reads or creation replay never start an inference run. New creation without
an intent remains non-idempotent and must not be blindly retried. This is cooperative
Runtime synchronization, not a filesystem sandbox against arbitrary same-user code.

### Default root-profile custom pages and tenant-bound admission

`XNOBrainApplication` explicitly passes the configured root profile to FileRepository.
`live_profile_path` resolves writer presence for the protected default agent there;
other agents remain under the validated profiles directory. This does not relocate
legacy conversation-run persistence. Root-agent custom pages use the same separate
app database, but capabilities do not advertise protected-agent removal and direct
removal is denied before journaling. Runtime assistance responses now include
`Cache-Control: private, no-store` just like custom-page reads.

Explicit signed ownership bindings now retain `actor_tenant_id`. Run admission,
layout assistance and custom-page actions deny a different tenant even for the same
subject. Historical bindings without that field are not silently assigned a tenant;
their legacy workspace-owned behavior is not a multi-tenant migration guarantee.

### Interrupted retained-page writer removal recovery

`GET /agents/{agent_id}/custom-page/removal-recovery` returns an authorized,
read-only `RemovalRecovery` with `state=none|recoverable|blocked|complete`, opaque
`operation_id`, `expected_revision`, `profile_state=original|missing|replaced|unverified`,
`next_action=none|remove_original|finalize`, and a plan `digest` only when recoverable.
No inode/device/private path is exposed. GET never resumes or deletes anything.

`POST .../remove-agent/recover` takes exactly operation ID, expected revision, digest,
and `confirmation="RECOVER REMOVAL <digest>"`. Recovery is separately approved, not
an automatic retry of initial removal. It rechecks app owner/archive/revision, jobs,
OS lifecycle gate and the original profile identity. An absent original profile
requires a new finalize-only plan; a changed/replaced profile or old journal without
identity stays blocked. Recoverable original-profile cleanup may repeat idempotent
agent task/registry cleanup but does not affect the retained app DB/attachments.
A completed exact recovery replay returns its receipt without another deletion.

The app SQLite `agent_removal` journal gains nullable operation/profile identity/
expected revision/recovery digest columns only during a new removal. Existing legacy
pending journals are readable but not guessed into recoverable operations. A pending
journal with a now-missing profile is completed only via explicit recovery, allowing
registry/cache cleanup after interruption. These gates cooperate with Runtime tools
and processes; they do not sandbox arbitrary same-user filesystem modification.

### Required persistent mount contract

`RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT`, when configured, is an absolute operator-owned
mount point that must contain `DATA_DIR`. Linux `/proc/self/mountinfo` must show it
as the actual covering, writable local mount; supported filesystem types are
ext2/ext3/ext4, XFS, Btrfs, ZFS and F2FS. Missing/relative/symlink/unrelated paths,
read-only, overlay/tmpfs/network/unknown filesystems and any nested mount beneath
`DATA_DIR` are rejected before repository directory creation. This is deliberately
not an arbitrary network-SQLite certification or automatic fallback.

The repository captures mount identity at initialization and rechecks it for app/
assistance storage, creation receipts, and update manifest/admission work. A changed
or removed mount requires restarting/recovering on the intended storage, not silently
continuing on a different backing filesystem. Configuration changes require service
restart. Unconfigured standalone/Incus root-filesystem installations keep existing
behavior; they do not gain a claim of verified dedicated-volume persistence.

Root Docker source Compose now sets this contract to `/opt/data` alongside its named
volume. Focused tests using temporary directories explicitly leave it unconfigured;
`tests/test_storage_mount.py` validates failures with controlled mount topology and
`xnobrain.tests.custom_page_volume` validates actual Docker mount state.

### UI composition named accents (FT0009)

Optional `accent` on a schema-v1 layout (and Control account preferences) is one
of `default|teal|blue|violet`. Omit it to inherit account/default behavior; explicit
layout `default` chooses the platform palette. No CSS/hex/URL/null is accepted.
Control's catalog advertises `accent_options`; current UI disables editing if absent.
Control revision/digest/undo includes the field; old absent-field digests are stable.
Older closed clients/runtime reject accented records as unsupported; coordinated
components are required, with no automatic field stripping or retry. Native layout
assistance catalog/schema advertises the same names and only stages a proposal.

### Declarative navigation and start-page fields

The schema-v1 layout optionally includes `navigation` with explicit `order` and
`hidden` arrays and a `default_page` string. Each array is bounded to 19 unique
built-in destination names. `home` and `settings` cannot be hidden. The approved
catalog exposes `navigation_options`/`default_page_options`; Runtime's narrow
layout catalog tool exposes the same sets. No actor/session/URL/permission value
is accepted. These fields participate in the existing proposal digest, revision
CAS and restore. Omission leaves legacy serialized layouts unchanged. UI applies
current context/role/feature availability after ordering, folds hidden entries
under More, and honors a start-page intent only at initial workspace entry or an
explicit context switch—not on Apply, direct feature links or Back/Forward.
Older closed clients/Runtime reject unsupported fields; no automatic stripping
or write retry is introduced. Coordinated source versions are required.

### Optional inspector placement (FT0009)

Schema-v1 account preferences and layout records optionally contain
`inspector_position: "right" | "left" | "bottom"` and integer
`inspector_height: 160..480`. Omission preserves prior serialization/digests and
platform defaults (Right, 280px); an omitted layout field inherits the account
setting. The catalog advertises `inspector_positions`. Unknown positions, null,
compound/string/boolean/fractional heights and out-of-range values are rejected.
No new API paths, SQL tables, raw CSS/URL permissions or authority fields are added.

The existing revision-bound proposal/Apply/history/restore and preference CAS flows
persist these fields in current JSON storage. Runtime's narrow catalog/propose tool
can stage placement but cannot Apply it. UI review shows exact before/after values;
old catalogs disable editing. Older closed clients/Runtime reject new fields instead
of silently stripping them; coordinated capability/version rollout is still required.
Width remains the existing `right_panel_width` field regardless of inspector side.
Device resize is a bounded unsaved override; mobile viewport caps are not persisted.

### Native schedule claim and finalization fencing — 2026-09-14

An approved app action remains bounded to 10–300 seconds; the native-to-async
bridge waits at most 330 seconds. App-owned native fire claims now have a 600-second
minimum TTL (an explicit larger caller value is preserved); ordinary cron claim
semantics are unchanged. The prior 300-second default was shorter than the bridge.
A longer TTL alone is insufficient: native output/history finalization can outlive
it, clocks can jump, and another worker must not clear the original claim or pause
a healthy schedule merely because its async executor already returned.

Runtime therefore takes a nonblocking, kernel-backed ScheduleDispatchLease before
claiming an app-owned job, keyed by canonical agent plus reserved schedule ID. The
same descriptor fences native claim → approved async run → output/history/mark →
reconciliation. A competing worker returns not-fired without changing native or
SQLite state or admitting a second model run. Different schedules/agents are not
serialized by this exclusive lock. The associated shared execution/update activity
also prevents profile removal/archive/checkpoint through native finalization, not
only while the model coroutine exists. Release is in finally; actual process death
releases the kernel lease. Unknown durable occurrences still require explicit Stop
and fresh approval; an expired timestamp is never evidence that work was safe to
replay. Lingering engine work retains its existing executor lease.

The zero-content root coordination name is
`.custom-page-schedule-<sha256(agent + NUL + schedule)>.lock`. Never unlink it while
processes may hold it. Update manifests recognize only the exact reserved pattern
and validate regular, nonlinked, empty files before excluding these ephemeral locks;
nonempty spoofed coordination files still fail verification. Existing databases,
public paths, approval digests and schedules do not need migration. A mixed old/new
Runtime process set is not protected by a new cooperative lock the old process does
not acquire; coordinated process replacement remains required. This is not a
sandbox against arbitrary same-user shell/file writes and not a network lease.

### Native schedule-to-page acceptance and terminal outcomes — 2026-09-14

The source integration fixture now registers the actual Runtime application lifespan,
including its profile cron discovery loop. Test-only private endpoints may set an
already approved fixture schedule's due timestamp and script model behavior; they
do not call the schedule executor/action directly or re-enable stopped bindings.
These endpoints exist only in `xnobrain/tests/ui_assistance_server.py`, never in
production route assembly. The fixture explicitly disables the regular configured
gRPC listener and organization connector and uses its own disposable listener/data.

The browser helper `verify-custom-page-schedules.cjs` goes through real preview,
Personal conversation selection, exact paid-schedule approval, schedule status,
stored queries and activity. Native cron claims and runs due records via the existing
runner, then finalizes output/history. Verified scenarios: successful one-occurrence
cap, failure after a committed generated record, user Stop of an in-flight run,
and deadline expiry. Page refresh/tab changes/reload merely read stored data.

A schedule waiting on a cancelled child task now distinguishes that from cancellation
of its own observer. User Stop records the parent's durable `cancelled` outcome;
observer cancellation propagates after cancelling its owned run safely. Stop after
completion or retry preserves the last result and cannot re-arm a stopped binding.
Repeated finalization of the same result does not add `schedule_finished` events,
so Last completed schedule does not advance merely because the user clicked Stop.

Named custom-page actions now have the approved 10–300s deadline enforced by the
durable parent (as layout assistance already did), not just by the engine adapter.
Expiry marks `timed_out`, while explicit Stop stays `cancelled`. The schedule
observer waits the approved deadline plus five seconds of cancellation cleanup grace;
this does not extend the parent's execution budget. The outer native bridge and
kernel/durable lifecycle fences remain. A late executor thread still holds its existing
lease, and page tools reject writes once the durable run is terminal/cancel-requested.
Timeout/idempotent retry never starts a replacement run implicitly.

### Strict customization conversation identity — 2026-09-14

Managed FT0009 assistance, FT0015 actions/schedules and signed ordinary parent-run
admission now require an explicit stored `actor_user_id` and `actor_tenant_id`
matching Control's verified principal, the requested agent/session, and a non-legacy
binding. Missing/null tenant is not a wildcard. An explicitly stored empty tenant
remains distinct and matches only a signed empty-tenant standalone identity; it never
matches a managed nonempty tenant. Layout assistance still requires a managed tenant.
No read or failed execution automatically fills/reassigns legacy ownership.

Admission rechecks the exact owner/payer/context snapshot after asynchronous budget
checks, before recording/dispatching a run. New signed runs persist the same principal
in private run metadata; idempotent replay cannot borrow an unbound/foreign receipt.
Custom-page tool binding and every inspect/query/prepare/write call re-read the durable
run and current conversation, including active state, exact context and Personal payer.
Layout tools perform the corresponding context/principal recheck before catalog or
proposal work. Terminal/cancelled runs and stale/replaced/foreign bindings are denied.
The new actor fields are removed from public run start/read/active/stop/child/todo and
custom-page action responses; they do not expand the browser contract or enter layout
JSON. Existing error codes remain, with safe actionable denial text.

Signed session facade operations now enforce the same stored principal on detail,
messages, usage, goals, mutation, run-read/control and event replay. The paginated
conversation list filters unbound/foreign entries before DTO/history materialization;
pagination remains the underlying native page (a filtered page may be empty while
`has_more` is true). Approval verifies the exact run exists under the URL's session,
not merely a globally supplied run ID. Signed stream admission checks before SSE
headers and rechecks before emitting persisted events. Read/Stop can retain matching
historical access even when stored context is inactive; new work and approvals cannot.

Compatibility/security decision: historical unbound sessions remain on disk and the
explicitly local, unsigned standalone compatibility path is unchanged. The signed
managed directory excludes unbound sessions, and direct access returns 403 rather
than silently claiming them. Use a newly verified conversation for customization.
Automatic migration needs independently verified legacy ownership evidence and is
not implemented; it cannot be inferred from the user currently opening a workspace.
Old in-flight runs without actor metadata cannot use new customization tools. A
coordinated Runtime process rollout is required; old code does not enforce these rules.

These checks do not authenticate the public network themselves: Control and the
private transport must still require service identity and resolve the workspace.
They do not sandbox broad same-user engine shell/file tools, revoke an org grant
without a fresh server observation, or prove every unrelated Runtime route/export
is tenant-filtered. Those remaining authority boundaries are tracked in the audit.

### Agent Community export and installed-page lifecycle — 2026-09-14

Community publication exports a definition, not a private app or full profile:
SOUL.md, workspace/AGENTS.md, enabled SKILL.md files and allowlisted skill references,
scripts/assets. The canonical `DATA_DIR/agent-apps/<agent>/app.sqlite3`, backup and
SQLite attachments/records/revisions/receipts are outside this boundary. Profile
conversation contexts/runs, cron configuration/history/output and workspace exports
are not Community files. Reserved runtime path components (agent-apps,
conversation-runs, ui-assistance, runtime-updates, transfers, cron) are now omitted
case-insensitively even within skill reference/asset trees; SKILL.md beneath these
reserved trees is not promoted into a public skill. Existing private/hidden path
exclusions remain. Old legitimate skills using these reserved directory names must
be renamed/reviewed before publication. Existing exclusion categories/DTO/digests
are unchanged; they do not expose counts or identifiers from external app storage.

Every selected public file is checked as a regular single-link inode before reading.
A hardlink to private app export text cannot masquerade as an innocuous public asset;
symlinked skill/profile paths continue to fail. This is structural exclusion, not
content classification: deliberately copying private prose to SOUL.md or an ordinary
public skill file cannot be detected from arbitrary text. Publisher review and
broad-tool access policy remain required; this is not a shell sandbox or a guarantee
against malicious relabelling of private content.

Full portable-profile bundles are a separate explicit private backup/export surface,
not the Community publishing input. They preserve existing profile-state semantics;
managed DATA_DIR remains excluded even when nested under the default root profile,
so canonical app data is still exported only through its owner-authorized page API.
Do not treat a full profile ZIP as safe for public publication. Whole-profile export
identity/audit and explicit copied-data policy remain separate audit work.

Community install/update/uninstall now participate in the same per-agent lifecycle,
workspace-update and app storage locks as page mutation/removal. Update waits for
quiescence and changes only publisher definition fields; the customer's private app
is not an update target. Fresh install never copies app data. Reinstall to an ID with
retained/damaged app storage is denied instead of attaching a replacement writer.
Symlinked profile aliases are rejected before mutation so a lock on one ID cannot
protect mutation of another ID. Actual process execution prevents update/uninstall;
maintenance prevents mutation and errors release all acquired gates.

Uninstall without an app still moves the profile to recoverable trash. If any app
state remains (active/draft/archived, backup-only, corrupt or non-directory), it
returns the existing `custom_page_retention_required` 409 without moving/deleting
profile or page bytes. Unsafe symlink/mount state fails closed. The user must resolve
page data with existing separately confirmed lifecycle controls; Community uninstall
is not implicit archive/delete permission. After explicitly archiving and deleting
the owned app, normal uninstall can proceed. A combined Community retain-page
uninstall/control-reconciliation UX is not implemented by this safety check; the
existing custom-page retain/remove workflow remains distinct. This limitation is
not a claim of full cross-product lifecycle acceptance.

No new public paths/schema fields, migrations, upstream code, executable extensions,
images or production deployment are introduced. Mixed older Runtime code can lack
these guards, so coordinated process replacement is still required.

## OpenAI-compatible agent invocation

`POST /xnobrain/api/control/v1/agents/{agent_id}/chat/completions` is the
managed public endpoint. Control authenticates the bearer token, resolves the
caller's workspace server-side, and proxies to the private Runtime endpoint
`POST /xnobrain/api/runtime/v1/agents/{agent_id}/chat/completions`. The request
uses the OpenAI chat-completions shape; `model` must equal `{agent_id}` and
`messages` must contain text. `stream: true` returns OpenAI-compatible SSE
`chat.completion.chunk` objects followed by `[DONE]`.

Each request creates a retained Personal API conversation and uses the normal
agent run lifecycle, model policy, tool approvals, and authoritative weekly
budget admission. The endpoint does not accept workspace, Router, provider
credential, payer, or tenant selectors. The access token's verified user owns
the request. Responses may include additive `xnobrain` conversation/run IDs;
OpenAI clients can ignore unknown fields.


## Managed session usage

In managed Router-accounting mode, session usage reads request, four-component
token, and cost totals from XNORouter v0.2.2 through Control's private
canonical-user-key facade. Runtime reuses its Control HTTP connection pool and
returns both conversation totals and `weekly_budget` in the existing session
usage response. These two read queries run concurrently; the browser makes one
usage call and no duplicate pre-send budget call. Control uses `GET /admin/usage/summary?breakdown=none` rather than activity/timeline.
Runtime performs the authoritative weekly admission check immediately before new
top-level work, uses `gorouter-user-usage-v1`, and fails closed when
unavailable. Stored-only reports do not prove durable acceptance or complete
in-flight coverage.


### Worker accounting and per-agent week limits

Kanban uses the native dispatcher `spawn_fn` extension. Claims, PID recovery,
review/goal flags and completion remain engine-owned. The Runtime spawn adapter
checks the assigned agent's configured weekly limit against Router spending before
launch. It refreshes the managed provider URL and supplies the canonical user key
only to the child process; `big-brother` uses the root profile, not a legacy named
profile. Review and scheduled occurrences pass through the same admission gate.

Teams check participants before acceptance. Coordinator, workers, dialogue and
synthesis use the private accounted CLI bootstrap. Every model call carries
agent, native session and execution IDs; `parent_run_id` identifies the team run.
Large composed prompts use stdin instead of OS argv. Provider failures, empty
worker results and failed prerequisites cannot be reported as completed. No
arbitrary inference or side-effecting task is automatically replayed.

`GET /analytics/agents/budgets?agents=a,b` returns an object keyed by local agent ID.
Omitted selection means all current profiles (maximum 100). Runtime owns stored
weekly limits and revisions; Router owns recorded spending and quota-week bounds.
The batch uses one private Control call and two constant-count Router reads
(calendar-week anchor + grouped report), never one query per selected agent.
Budget errors keep configured limits visible but return null spending and
`status=unavailable`; no error becomes zero usage. Existing `PUT
/analytics/agents/{agent_id}/budget` edits the limit with revision checking.
Historical requests without correlation remain unattributed. Reports are stored
facts, not atomic reservations; admitted work may finish above its soft limit.

Worker lifecycle isolation: the shared host reaps only Kanban-owned child PIDs,
not `waitpid(-1)` across unrelated Teams subprocesses. Teams use standard `Popen`
with an asynchronously awaited communication thread, avoiding the observed
uvloop child-launch SIGSEGV in the multithreaded gRPC host. Cancellation and
timeout terminate/reap the child before publishing a terminal state.

### Asynchronous profile snapshot tasks

Upload clients may keep up to four indexed part PUTs in flight, using the returned
`chunk_size` and `total_parts` (1 MiB per part for new uploads). Existing uploads
retain their persisted part size, including the previous 512 KiB size. Download
part sizes are unchanged. Upload bodies are capped at 1 MiB and must also match
the admitted upload's exact part size, including its final partial part.
Clients must use the descriptor rather than a hard-coded part size. Each slot includes
reading, SHA-256 hashing, request/response handling, and retry backoff. An identical
part can be replayed before completion using the same index, bytes, and
`X-Part-SHA256`. The UI supplies a stable `Idempotency-Key` derived from upload ID,
index, and digest to enable its existing bounded transient-error retry policy;
this adds no server idempotency ledger. Admission and completion are not replayed.

The UI uses native Web Crypto for each bounded upload part on supported secure
origins, with the existing JavaScript SHA-256 fallback for HTTP development.
Four 1 MiB slots bound logical input bytes to 4 MiB per upload; this is not a
browser/process RSS guarantee. The full archive is never buffered for hashing.
Staging's external Nginx currently rejects bodies above 1 MiB with HTTP 413;
increasing the application part size alone would break uploads there.

Upload admission, part persistence, completion/preview, and deletion execute in
the shared thread executor. Existing bounded body reads, checksums, atomic
write/fsync, and publication/pin locks still apply. Each upload uses a
cross-process directory lock: part writes share it, while completion/preview,
legacy apply, deletion, and expiry require exclusive access. Parts use separate
temporary files and atomic rename, without holding the workspace publication
lock or repository mutex across disk I/O. Completion also releases the workspace
lock before assembly/preview, so a slow upload does not block unrelated uploads.
Pin checks and lock acquisition remain coordinated with task admission. Expiry
skips an upload with active I/O. A failed write preserves the previously published
part; a process exit releases its locks. Slow successful part writes log only
upload ID, part index, byte count, lock-wait time, and write time.
Cancelling an HTTP request
does not interrupt a running disk operation or release its lock prematurely.
Busy storage returns 429; clients must retain their retry slot and respect
backoff. Completion assembles parts by index after all distinct acknowledgments.

UI upload progress counts acknowledged bytes once. At 100 percent it changes to
archive checking until the preview returns; import starts only after explicit
acceptance. Cancelling or replacing an attempt aborts requests and settles client
workers before best-effort deletion of its disposable input. Cleanup errors do
not replace the original error. Inputs whose import admission was attempted are
owned by the durable import flow, including uncertain acceptance responses.

New clients use the additive task contract under `/xnobrain/api/runtime/v1/bundles`:

- `POST /export-tasks`: `{agent_ids, team_ids, include_conversations?}`; optional
  `Idempotency-Key`. Returns the persisted task in the standard envelope with 202.
- `POST /import-tasks`: `{upload_id, environment?}` and required `Idempotency-Key`.
  The upload must have completed the existing chunk/preview workflow. Replays
  return the original task (202 while active, 200 when terminal); changed request
  options with the same scoped key return 409.
- `GET /tasks?limit=50&cursor=...` and `GET /tasks/{task_id}` provide authoritative
  state: `PENDING`, `PROCESSING`, `COMPLETED`, or `FAILED`, with monotonic revision,
  timestamps, safe error, and terminal result.
- Completed exports expose their download descriptor. Use the returned same-origin
  `download_parts_url_template`, currently `/bundles/task-exports/{export_id}/parts/{part_number}`.
  Part responses preserve `X-Part-SHA256` and chunk metadata. Explicit deletion is
  `DELETE /task-exports/{export_id}`. Expired/deleted artifacts return 410; receipts
  remain available. Legacy `/exports` endpoints are unchanged.
- `/events/stream` emits `bundle.task.updated` after durable transitions. Task event
  payloads include `event_id`, task ID, revision, status, and result/error. Existing
  connection-local SSE IDs are not durable replay cursors: reconcile task reads
  after reconnect and deduplicate by task/revision.

Managed task access requires the Control-verified principal. Browser authority
fields do not select ownership. Tasks are scoped to the verified actor within the
workspace's persistent Runtime storage. The queue and import journal live in
`DATA_DIR/portability.sqlite3`, separate from upstream databases. Multiple API
replicas must route to the same exclusive workspace owner; separate active-active
Runtime disks are unsupported. Preserve the database and staged files together
when relocating or restoring a workspace.

Import keys are retained with task receipts. A FAILED replay does not restart the
import. `import_recovery_required` preserves pinned inputs and journal evidence;
do not delete the database or resubmit with a fresh key to bypass it. Accepted
work continues after browser disconnect. Cancelling a download does not cancel
the server task or delete its artifact. Default export retention is 24 hours.

Task admission uses `RUNTIME_PORTABILITY_QUEUE_LIMIT` (default 100 active tasks)
 and `RUNTIME_PORTABILITY_MIN_FREE_BYTES` (default 268435456 bytes). Values must be
positive integers. Queue/disk pressure returns 429 with `Retry-After: 5`; clients
must retain their original idempotency key. These admission guards supplement,
not replace, existing archive compressed/expanded size and file-count limits.

Publication-lock contention is bounded: a contending request waits at most about
100 ms for that lock before returning 429 `task_storage_busy`; it does not wait
for another archive's complete publication. Retain the idempotency key on retry.
Successful chunk reads renew a persistent 120-second download grace period.
Explicit artifact deletion returns 409 while a reader lease is active, and expiry
cleanup defers until that grace period ends.


The first task schema initialization is atomic with its persistent fingerprint
secret and version. Startup rejects a database version newer than this Runtime.
Schema failure cannot leave an accepted queue row, partial new schema, or a
rotated idempotency secret.

A pre-publication import failure is reported as `import_failed`; the same key
still returns that FAILED receipt. Its upload pin is released and private staging
and environment input are eligible for cleanup. A different-key retry is a new
explicit operation, never an automatic replay. Once a PREPARED publication intent
exists, failure is `import_recovery_required`: input and journal stay pinned and
uncommitted targets stay hidden pending reconciliation. Cleanup errors are logged
without storage paths and do not stop queue execution.

The UI uses the immutable completed upload ID as its import Idempotency-Key, scoped
by the server's verified actor/workspace. Retrying that upload after a view remount
uses the same identity without persisting environment values in browser storage.
Changed options under that identity produce a conflict rather than a second task.
A separately uploaded archive is a distinct operation, not a retry of that upload.

Import ownership markers are local recovery metadata and excluded from subsequent
portable archives. Team get/update/delete and live-profile resolution reject
uncommitted journal targets; these checks are not a substitute for filesystem
permissions or exclusive workspace ownership.

### Conversation message history pagination

`GET /xnobrain/api/runtime/v1/sessions/{conversation_id}/messages?agent={agent_id}&limit=20&cursor=...`
(and the hidden legacy `/conversations/{conversation_id}/messages` alias) supports
opt-in backward cursor pagination over visible conversation messages:

- When both `limit` and `cursor` are omitted, Runtime preserves the legacy unpaged
  response contract (`data.messages` with the full chronological transcript and no
  `next_cursor`).
- When `limit` (integer `1`–`100`, defaulting to `20` when only `cursor` is supplied)
  or `cursor` is provided, Runtime returns `data.messages` in chronological order
  together with an opaque nullable `data.next_cursor`.
- Page sizes count visible `user` messages and visible final `assistant` replies
  (each counts as one). Intermediate tool-calling `assistant` rows and `tool` result
  rows stay grouped with their visible reply and do not consume separate page slots.
- Storage is scanned backwards in bounded batches using an exclusive stable ordering
  key (`timestamp`/`created_at`/`id` with a unique `id`/`rowid` tie-breaker).
  Runtime verifies whether any strictly older visible message exists before returning
  a non-null `next_cursor`, returning `null` when the oldest visible message has been
  reached (including empty transcripts and exact-size final pages such as 20 messages).
- Cursors are scoped to the authorized `agent` and `conversation_id` and never widen
  authorization. Existing session ownership and isolation checks run first; malformed,
  wrong-scope, or mismatched cursors are rejected with `422` (`invalid_messages_cursor`)
  without exposing transcript data.
- `GET /xnobrain/api/runtime/v1/sessions/{conversation_id}/detail?agent={agent_id}&include_messages=false`
  omits `data.messages` and skips reading the `messages` table so metadata-only reads
  do not bypass message pagination.

### Conversation run outcome history

`GET /xnobrain/api/runtime/v1/sessions/{conversation_id}/runs?agent={agent_id}&limit=20&cursor=...`
returns the normal envelope with `data.runs` and nullable `data.next_cursor`.
Limits must be 1–100. Records are ordered newest-first by `(created_at, id)`;
cursors are scoped to agent and conversation and do not grant authorization.
Only public run identity, lifecycle timestamps/status, mode, timeout, revision,
sanitary error text, and nullable `user_message_id` are returned; prompts,
internal routing/ownership objects, tool output, and credentials are excluded.
Current records without authoritative message correlation return null; consumers
must display a run-level notice rather than guess a message association.
A full final page may return a cursor followed by an empty final page.
Legacy `event: error` frames become durable failed runs; late duplicate terminal
events cannot overwrite the established terminal outcome. History is read-only.

### Installed skill file browsing

`GET /agents-workspaces/{agent_id}?scope=skills&path=<relative>` lists files
beneath the selected profile's `skills/`. `GET /agents-workspaces/{agent_id}/file?scope=skills&path=<relative>`
serves a skill file for preview/download. These paths share the existing
`/xnobrain/api/runtime/v1` namespace and authenticated Control routing.
Skill scope is read-only; mutation endpoints retain workspace-only semantics.
Absolute paths, traversal and symlink paths are rejected. No profile-root,
config, credential, memory or session browsing is exposed by this scope.
The browser presents virtual `workspace` and `skills` roots; virtual prefixes
are removed by its API adapter, not treated as disk paths.

## Conversation reasoning effort

`GET /sessions/{conversation_id}/reasoning?agent={agent_id}` reads a profile-local
conversation preference. `PATCH` accepts `reasoning_effort` (null to inherit, or
`auto`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`) and
`expected_revision` (nonnegative integer). The response includes
`reasoning_revision`, `effective_preference`, `source`, and `capability_status`.
The hidden `/conversations` alias supports the same resource. Existing session
ownership checks apply, including a recheck after model metadata lookup.

Conflicting revisions return 409; unsupported explicit levels return 422;
required metadata outages return 503. Changing this preference does not write
agent configuration or alter an active run. Run admission snapshots the setting;
idempotent replay retains the original snapshot. Explicit overrides are checked
at model request boundaries. `reasoning.resolved` SSE events and run records
expose effective effort and model without reasoning content.

`FT_ENABLE_CONVERSATION_REASONING_EFFORT` defaults true. Disabled deployments
omit the endpoints and ignore retained conversation preferences for new runs.
The composer hides its selector if the backend capability is absent. Agent
Settings remains the profile-wide default; text visibility is separate.


Conversation effort is persisted in a session-local `.reasoning.json` sidecar,
not in prompt/context text or the shared agent configuration. On the next run,
the admitted preference is parsed into the embedded agent's `reasoning_config`.
For an explicit conversation preference, Runtime supplies a per-agent router
provider profile to Hermes' Chat Completions transport **before** serialization.
Hermes retains ownership of model normalization and request construction; the
profile maps the normalized configuration to the router's `reasoning_effort`
field. Runtime never overwrites the serialized effort. Conflicting generic
request overrides are removed before serialization. Other transport types are
unchanged, and no provider profile is registered globally.
Auto uses the resolved model default, or omits the field when no reasoning
default is available. Changes do not modify admitted runs or other conversations.
This behavior does not assert child-agent enforcement.

When the selected **model** is system `auto`, `effective_preference` is always
`auto`, including inherited or previously saved explicit effort. The persisted
`reasoning_effort`, revision, and preference `source` remain unchanged, so switching
back to a concrete model restores that preference. Run admission applies this rule
to the requested model override when present. The composer displays locked Auto
without writing a new preference. Runtime omits reasoning effort from system-Auto
requests, leaving the Router-selected upstream's default in effect on every retry.
Provider-specific routes such as `cx/auto` retain their existing behavior.

## Example profile capability and validation

`GET /xnobrain/api/runtime/v1/bundles/example-capabilities` returns the standard
envelope with `{"capability":"profile-example-v1"}`. Invalid/disabled
`FT_ENABLE_PROFILE_EXAMPLES` removes this admission capability.
`FT_ENABLE_AGENT_PORTABILITY=false` removes public bundle export/download,
ordinary import, and Community snapshot transfer routes. Example upload and
Control-managed example import tasks remain available; an ordinary upload may
not be applied while portability is disabled.

`POST /xnobrain/api/runtime/v1/bundles/uploads/{transfer_id}/example-validation`
accepts a completed upload and returns digest, sizes, file count, profile ID,
`conversation_count`, `message_count`, skills, required environment/capabilities
and `content_review_required: true`.
It runs ZIP/config/checksum validation off the event loop, without extraction,
execution or profile creation. It stays available for draining previously
accepted Control validations after the flag is disabled.

The existing upload start endpoint accepts optional `purpose: "profile-example"`
to reserve conservative staging capacity before transfer. It returns 507 when
space is insufficient. Ordinary uploads keep their existing behavior. See the
[clean example policy](contracts/portable-bundle-v1.md#reviewed-example-profiles).

### Chat image attachments

`POST /xnobrain/api/runtime/v1/sessions/{conversation_id}/runs` accepts optional
`image_paths: string[]` alongside `input` and existing diagram `attachment(s)`.
Paths are relative to the authorized agent's workspace, without the UI's
`workspace/` prefix. Image-only input is supported. Control forwards the JSON
body unchanged; existing conversation ownership, payer, budget, and profile
lease checks still apply before snapshots are written.

Attach at most four distinct PNG/JPEG/WebP images, each up to 5 MiB and 40 million
pixels. Runtime decodes and validates the actual format. Spaces and Unicode
filenames work; absolute paths, traversal, symlinks and nonregular files fail.
Errors include `invalid_chat_images`, `invalid_chat_image_path`,
`chat_image_unavailable`, `chat_image_too_large`, `unsupported_chat_image`,
`chat_image_changed`, and `chat_image_storage_unavailable`.

The admitted run returns `image_paths` containing content-addressed references
under `.chat-images/` in the same workspace. Snapshots are published atomically
and follow workspace retention/export/deletion. Removing a composer chip does
not delete a workspace file. Native inference receives image data parts;
ordinary display text never contains base64. History DTOs expose text and
`image_paths`; same-conversation retries use those immutable references.
Missing or altered snapshots fail explicitly. The engine retains its native
multimodal history for resume. The non-conversation CLI chat method rejects
image attachments; it cannot silently discard them.

An older Runtime rejects `image_paths` as an unknown field. The UI reports that
an update is needed and preserves the draft; it does not retry as text only.
The final workspace-upload chunk receipt must confirm `complete`, matching
agent and byte size, and a safe server-returned path before a chat attachment
becomes ready. Files-panel uploads retain their existing UI error handling;
the composer consumes explicit per-file results, including partial batches.

### Generated image inspection

Runtime wraps the installed `vision_analyze` handler without modifying the
pinned engine. It resolves local paths from the calling task's recorded cwd,
then the session/configured cwd, with the agent workspace as the final fallback.
Reads remain inside the agent workspace or its profile cache. Brain also
permits root-profile artifacts. Child agents inherit their originating roots;
accounted CLI workers bind their own profile roots. No process-wide `chdir` is
used. Remote URLs retain the native resolver's SSRF checks.

Capability lookup uses the active agent model and maps known Router provider
aliases to catalog providers. Explicit vision overrides take precedence. Known
text-only models require an explicitly configured auxiliary vision route;
its existing scoped credentials and accounting are retained. Unknown/new
catalog entries receive native images on the selected route, allowing the
actual provider to accept or explicitly reject them without changing models.

Image-tool completion events preserve safe errors and an `output` summary with
coverage (`requested`, `loaded`, `analyzed`, `failed`). A native image load is
counted as `loaded`, not proof of visual inspection. Auxiliary analysis results
count as `analyzed`. Retries update the same source's outcome. Pixels are omitted
from browser tool events. The agent receives instructions to report rendered,
visually inspected and unverified PDF pages separately, and to retry existing
page images. Renderer page counts and actual visual reasoning are not inferred
from a successful file read.

#### Pinned router image compatibility

The runtime applies alias-aware vision capability checks at the embedded engine's
API message preprocessing boundary as well as at the image tool. Unknown router
aliases preserve native image parts; explicit non-vision routes require an
explicitly configured auxiliary vision service.

XNORouter v0.2.5 forwards Codex image URL objects without unwrapping their `url`
field and converts tool content to text. For `cx/` and `codex/` requests, the
runtime's private router adapter emits scalar image URLs and moves tool image
parts into an adjacent user image message after the tool-result group. Original
conversation history, tool call IDs, and other provider request shapes are
preserved. This compatibility projection is internal; browser `image_paths` and
the canonical native history format do not change. Reassess the projection when
upgrading the pinned router's image translation.
## Managed agent capacity waiting

Managed root submissions retain the existing conversation-run routes and
`status: queued` while waiting. Their optional `capacity` object contains
`state: waiting|admitted`, `reason_code`, `queued_at` and `retry_after_ms`.
`run.capacity_waiting` and `run.capacity_admitted` transitions are replayable on
the existing run SSE. Unchanged polling does not append duplicate transitions.
Normal queued chat also returns owner-scoped `queued_input` for reload recovery;
private execution context, principals and app-assistance prompts stay internal.
The existing stop route cancels a queued run without launching an executor.

Cron/Kanban and UI-assistance responses expose optional capacity projections.
Native schedules keep their existing recurrence and misfire ownership. Waiting
does not acquire workspace activity or execution leases, consume inference, or
start the execution timeout. Admission revalidates input/context, budget, current
agent and maintenance before dispatch. Attached children inherit their root's
admission; independent roots obtain their own. Managed CLI gates each root turn.

Completion APIs have no durable waiting contract: when immediate admission is
unavailable they return HTTP 503 with `Retry-After: 5` before streaming headers,
and persist cancellation so the rejected request cannot execute later. Queue
capacity rejection is HTTP 429 (`capacity_queue_full`) before acceptance.

`FT_ENABLE_AGENT_POOL_MEMORY_ADMISSION` defaults true. Disabled/invalid values
pause registration and claim while preserving reads, cancellation and receipts.
Managed mode requires `RUNTIME_WORKSPACE_ID`, `RUNTIME_CONTROL_URL` and
`RUNTIME_INTERNAL_SERVICE_TOKEN`; missing Control evidence fails closed. Ordinary
unmanaged/static Docker development is not subject to the Incus pool policy.
The private callback protocol is `agent_pool_memory_admission_v1`.

Private queue intents and dispatch journals live in `agent-run-admission.sqlite`
(0600). Restart restores waiting input. Ambiguous started work is reconciled but
never blindly replayed. Terminal local native receipts retain replay tombstones;
deleting/replacing schedules/tasks releases their unused waiting admissions.

## Private continuous-idle memory reclaim

The Runtime gateway adds five service-token-authenticated gRPC methods:
`GetWorkspaceMemoryActivity`, `PrepareWorkspaceMemoryReclaim`,
`ExecuteWorkspaceMemoryReclaim`, `GetWorkspaceMemoryReclaimStatus`, and
`FinishWorkspaceMemoryReclaim`. Capability `workspace_idle_memory_reclaim_v1`
binds workspace, guest/Runtime incarnation, activity epoch, operation, fence and
the exact environment-owned policy. Missing authentication is `UNAUTHENTICATED`;
unsupported older servers return `UNIMPLEMENTED`; invalid/stale eligibility or
unresolved maintenance is `FAILED_PRECONDITION` with a redacted error.

Normal policy is 600 continuous idle seconds with 60-second scans. Mutation is
default-off. A successful execute response means accepted execution, not host
RAM savings. Status/finish remain available for accepted operations after
disable. A returning mutating request while the helper is unresolved receives
HTTP 503, code `workspace_memory_maintenance`; it may retry after proven helper
exit. Passive observation does not advance idle history.

See the [workspace contract](../../docs/features/workspace-idle-memory-reclaim.md)
for helper limits, scoped accelerated tests, evidence and rollout restrictions.

Managed interactive runs may receive the private `X-XNOBrain-Data-Grant`
header from Control after authentication. It is a session/run-scoped XNO data
capability, never the login JWT. Runtime keeps it outside model arguments and
persistent run/queue records. The `xno_data` tool accepts `sql` and optional
`limit` (1–1000) and calls Control's private data facade. See the coordinated
[XNO data contract](../../docs/features/xno-data-default-skills.md).

## Organization workspace agent snapshots

Control uses these private, service-signed endpoints beneath
`/xnobrain/api/runtime/v1/community/snapshots`:

| Endpoint | Behavior |
| --- | --- |
| `POST /organization/{agent_id}/export` | Exports an `organization-agent-v1` bundle from the consenting member's Runtime. |
| `POST /organization/import` | Validates and clones the bundle into a new organization-owned profile. |
| `POST /organization/{agent_id}/refresh` | Replaces adopted content in the existing organization profile while preserving its memory and sessions. |
| `POST /organization/{agent_id}/inspect` | Returns replaceable-content fingerprint, `baseline_known` and `locally_modified`; returns no target file contents. |
| `POST /organization/{agent_id}/refresh-checked/{fingerprint}` | Applies the pinned snapshot only if the current target fingerprint matches the preview. |
| `GET /organization/{agent_id}/receipts/{operation_id}` | Reads the signed recipient/operation/digest's persisted receipt, including `missing`, `applying` or `completed`. |

The existing snapshot signature binds method, full path, verified identity,
operation ID, digest and length. A browser credential cannot authorize these
transfers. The distinct signed paths bind the restricted snapshot mode and
refresh target; ordinary community exports retain their existing format.

Organization bundles allow `config.yaml`, `agent.json`, `HERMES.md`, `AGENTS.md`,
`skills/`, and `workspace/`, subject to the existing secret/path sanitization.
Memory, sessions, state databases, local credentials and provider authority are
excluded, including excluded nested paths. Import validates manifest, inventory,
checksums and sanitized configuration before installing a clone. Models use the
receiving workspace's Router binding; source credentials are never installed.

Import is idempotent per signed recipient/operation ID. Refresh verifies the
organization ownership marker, stages a validated clone, and journals content
replacement under the publication lock. Completed retries preserve edits made
after the first refresh. An interrupted replacement rolls back from the retained
snapshot before retrying. Destination memory, session files and state databases
are outside the replacement set.

Inspect and checked refresh require `FT_ENABLE_ORGANIZATION_TEAM_AGENTS`.
Receipt reads remain available when it is disabled so Control can reconcile
already dispatched work. New organization imports/refreshes record a private
`.organization-content-baseline.json`; older copies report an unknown baseline.
Fingerprints cover only replaceable content and reject symlinks. Checked refresh
returns `target_changed` (409) when the preview is stale. Refresh rejects an
active interactive/known Kanban execution with `agent_busy` (409), holds the
interactive admission registry lock during publication, and cleans staged copies
even when admission fails. Interrupted rollback uses the same activity guard.
These private endpoints never accept browser credentials in place of the
service signature; Control resolves and authorizes the target from its job.

Control provisions the organization Runtime with the organization's canonical
Router service-user key and internally enrolls its organization-owned connector.
Authenticated runner commands may include `funding.workspace=true` with
`funding.mode=organization` and a direct model name. Borrowed organization-funded
commands still require their existing `org/...` model names. Organization
workspace data and credentials must be separate from member Runtime storage.

### Workflow Submission Test Runs

Ephemeral personal verification runs for `SubmitTaskModal` expose real per-step
progress without polluting `/teams/{team_id}/runs` history and return signed
`test_proof` only on completed runs. Paths are relative to `/xnobrain/api/runtime/v1`.

| Method and path | Response |
| --- | --- |
| `POST /teams/{team_id}/test-runs` | `202` initial `TeamTestRunSnapshot` (`test_run_id`, `status`, `phase`, `revision`, `steps`, `result: null`) |
| `GET /teams/{team_id}/test-runs/{test_run_id}` | Current `TeamTestRunSnapshot` (`404 test_run_not_found` for unknown or mismatched `team_id`) |
| `GET /teams/{team_id}/test-runs/{test_run_id}/events?after={revision}` | SSE stream emitting `connected`, `test_run` snapshots on every step/phase/terminal transition, and `done` |
| `POST /teams/{team_id}/test-runs/{test_run_id}/cancel` | Cancels an in-flight test run and returns its terminal snapshot (`result: null`) |
| `POST /teams/{team_id}/test-run` | Backward-compatible synchronous verification run returning `TeamTestRunResponse` on success |

### Workflow Chat Edits

`POST /teams/{team_id}/assist` takes `{input, history?, agent_ids?}` and returns
`{team_id, reply, changes}`. `changes` holds only the fields that must change:
`name`, `description`, `instruction` (the synthesis instruction) and `steps`, the
complete new step list (`id`, `title`, `agent_id`, `instruction`, `needs`; 1 to
12 steps, no cycles). `agent_ids` limits the agents a step may use; Brain and
agents already in the workflow stay valid. Nothing is saved: Control applies the
changes. A question returns an empty `changes`.

### Personal Team Rooms

With `FT_ENABLE_TEAM_ROOM_CONVERSATIONS` enabled, each saved Personal Team has
one room. The flag defaults on and an unrecognized value disables it. The paths
below are relative to `/xnobrain/api/runtime/v1`.

| Method and path | Response |
| --- | --- |
| `GET /teams/rooms` | Room summaries with the latest saved user or agent message |
| `GET /teams/{team_id}/room` | Snapshot with the room, revision, messages, turns, and pinned message IDs |
| `POST /teams/{team_id}/room/messages` | Snapshot after message admission |
| `GET /teams/{team_id}/room/events?after={revision}` | `room.updated` SSE events with `room_id` and `revision`. The event ID is the revision and supports `Last-Event-ID` |
| `POST /teams/{team_id}/room/turns/{turn_id}/cancel` | Snapshot after requesting cancellation of that turn |
| `PUT` or `DELETE /teams/{team_id}/room/pins/{message_id}` | Snapshot after setting or removing a pin |

Saving a changed Team definition advances the revision of its room, even if
the room is empty. After `room.updated`, fetch the snapshot for the latest Team
name and membership. Team edits preserve the room ID, history, and pins.

Send `client_message_id`, `text`, and optional `mention_agent_id`,
`reply_to_message_id`, and `artifact_ref {id, version?}`. The same sender and
key with the same payload can recover the current snapshot. A changed payload
returns `409` with `data.code=room_idempotency_conflict`. When an edit can refer
to multiple results, `409 room_target_ambiguous` includes `data.candidates` so
the user can send a new message with an explicit source. A successful revision
preserves the source result and its version. Pins prioritize selected history
for inference. Recent unpinned messages and results remain part of room memory.

The leader handles direct messages, and the selected final-answer agent writes
the reply to a completed workflow. Both roles use local workspace profiles.
New role selections require an enabled agent.
Brain participates when assigned a role or listed as an enabled member.
A mention targets one Team agent and fails before saving the message if that
agent is outside the Team.
Questions about pending reviews read live Team work from Kanban. Multi-step
turns use Team Run and carry its `run_id`. `active_agent_ids` reflects stages
that have entered the native executor. The current Team membership and tools
apply at execution. Room runs use isolated Hermes sessions and room-scoped
file tools. Agent messages update the room without dispatching another turn.

#### Personal Team workspace

The workspace base is `/teams/{team_id}/room/workspace`. Its paths are relative
to the Team's shared file tree. An empty path lists the root. The Personal
workspace API and the Room agent tools use the same files.

An edit that names one existing workspace file uses that file as its source.
Use a relative path with an optional `workspace/` prefix. Put paths containing
spaces in double quotes or backticks. An explicit message or artifact reply
still takes precedence.

| Method and suffix | Request and response |
| --- | --- |
| `GET` | `?path=` lists `entries` with `name`, `path`, `type` (`file` or `directory`), `size_bytes`, and `can_write`. The response also includes `team_id`, `path`, and `can_write`. |
| `GET /file` | `?path=` streams file bytes. |
| `POST /create` | `{path,type,content?}` creates a file or directory. |
| `POST /write` | `{path,content}` saves UTF-8 text. |
| `POST /rename` | `{path,new_name}` renames the entry in its current folder. |
| `POST /delete` | `{path}` removes a file or folder. |
| `POST /upload/chunk` | Multipart `path` (folder), `file_name`, `upload_id`, `chunk_index`, `total_chunks`, `total_size`, and `chunk`. A completed upload returns `201` and a receipt with `complete`, `team_id`, `path`, and `size_bytes`. |
| `GET /preview` and `GET /workbook` | `?path=` converts supported Office and spreadsheet files using the workspace preview formats. |

Room file tools list folders and read or write UTF-8 text up to 2 MiB per file.
The browser upload and download routes also handle binary files. Uploads use
the existing workspace chunk size of 768 KiB.

A nonempty Personal role or workflow tool allowlist must include `file` for
that stage to use the workspace. Steps can narrow the role's tool policy.
Empty lists inherit the surrounding policy or the Room file default, as
before. Runtime rechecks the Team definition before stages and file operations.

### Private organization team executions

Control signs POST/GET/DELETE `/organization-team-executions/{organization_id}/{team_id}/{run_id}`
with HMAC-SHA256 of `METHOD + "\n" + full_path + "\n" + sha256(raw_body)`
in `X-XNOBrain-Team-Signature` using the configured internal service token.
The browser Runtime proxy denies these paths. POST receives an immutable team
snapshot, run input, and execution-scoped callback capability. The coordinator
and synthesizer can be native Brain or enabled Team members with
registered runners. Brain can also be an enabled member assigned to a
workflow step. Each registered stage dispatches through Control's runner
queue. Native stages use the signed `coordinator_tokens` for their models,
with `native_default_model` available for a native stage with no model pin.
Snapshots are stored below `DATA_DIR/organization-team-executions/{org}` and
never appear in personal `/teams`. Capabilities remain in memory only. Repeated
starts of the same run return its existing record; restart recovery marks
unfinished work interrupted instead of replaying it.

Control owns Organization room history, permissions, workload reservations,
and result projection. A signed room POST has `room` in place of the legacy
top-level `input`. The room includes `turn_id`, `mode`, `input`, `messages`,
`pinned_message_ids`, and an optional selected reply and artifact. Direct mode
requires `target_agent_id` and executes a single stage. Team mode reuses the
workflow and synthesis stages. Earlier message text is bounded to 20,000 UTF-8
bytes. Each stage receives this curated history within an isolated session.

Under Control's `/agent-team-executions/{execution_id}`, Runtime binds worker
dispatch and native authority to `stage` and, for `step` or `review`, to
`step_id`. Runtime calls `POST /authorize` with the local agent ID and
execution capability before native inference. For an exact source file,
`include_input_artifact=true`
requests a version-specific descriptor. Runtime verifies the ID, version,
size, and digest, then provides the agent a path in a temporary workspace.
Approved file results use `POST /output-uploads` and
`POST /output-uploads/{upload_id}/complete`. Both carry stable idempotency keys.
The callback record includes an artifact reference only after Control returns
the ID and version of a confirmed output. A Create replay can return a ready
`completed_artifact` receipt, which Runtime can use directly without sending
the file or completing the upload again.

Before creating a native room output, Runtime saves a private
`pending_room_output` marker with its stage, reply, Create idempotency key,
and output checksum and size. Only the signed GET record for an execution
interrupted by restart returns this marker. Control can reconcile a committed
version for the exact upload, including a completed intermediate step.

Runners supporting room isolation advertise `room_isolation_supported=true`
when polling. A room command is marked `room_isolated=true` and binds the
Organization payer. While the native stage waits, lease renewals report
`acknowledged`. Once the assigned stage starts, renewals report `running`
until it finishes. Worker and status callbacks preserve the exact stage and
carry safe summaries and artifact references.

With `room.workspace=true`, a stage authorized for the `file` toolset can
access the Organization Team tree through the `workspace/` tool path. Control
serves each directory page from `POST /workspace/manifest` and authorizes each
selected file and version through `POST /workspace/read`. Native requests use
the execution capability and `agent_id`. Runner requests use the device token,
`X-XNOBrain-Runner-Lease-ID`, and the matching JSON `lease_id` on the manifest
and read requests. Supporting runners advertise `room_workspace_supported=true`
and receive `room_workspace=true` on workspace-enabled commands.

Listings include file metadata without downloading bytes. For a read, Runtime
verifies the authorized version, size, and digest in disposable storage.
Writing `workspace/` uses the existing output upload callbacks with
`workspace_path` and `base_version_id` on Create. An empty base allows creation
only. Control checks the existing version before commit, and the next stage
can read the committed version. Runner publication uses the same lease header
and the assigned registration ID. Runner results carry the verified size and
SHA-256 digest for each published version. Transfer capabilities stay inside
Runtime.

On managed workspaces, organization Team executions use the workspace admission
queue before dispatching stages. Pending responses include `capacity.state=waiting`
and its retry reason, using the same waiting/cancellation UI as personal teams.
One admitted root covers coordinator and synthesis calls; member work continues
through Control's independently authorized runner queue. Admission records carry
the organization namespace, never the callback capability, and keep team records
out of personal storage. Completion, cancellation, and failure release admission.
After a Runtime restart, queued or interrupted organization work is finalized
with `interrupted_by_restart` and its admission is reconciled without replaying
member side effects. Local approval policy remains independent of admission.

### Team stage model selection

Team create/update accepts optional `workflow[].model`, `coordinator_model`,
and `synthesis_model`. Values are trimmed and limited to 200 characters; empty
or omitted uses the selected agent's current model. A pin is passed to the
existing conversation runner without fallback or changing the agent profile.
Run step records include the requested `model`, or null for an unpinned stage.
Organization workers forward the pin to Control; a `422 stage_model_not_allowed`
response fails the step with that code. Member connectors apply `funding.model`
for both funding modes and refuse owner-funded pins outside `funding.allowed_models`
before creating a conversation.

### Personal delegated definitions and execution

Version-1 private `personal-resource-definitions/{kind}/{id}` and
`personal-agent-teams/{id}` operations accept only Control's signed owner-bound
relay. Personal execution routes reuse the existing team run DTO while keeping
the initiating owner and exact external grants. They are denied by the public
Runtime proxy. See the [versioned private/public contract](../../xnobrain-control/docs/personal-delegated-execution.md)
for source revisions, capability negotiation, idempotency and cancellation.
Native Task Board routes remain unchanged; saved external teams add the
[`team_id` and `delegated_execution` projection](personal-delegated-task-lifecycle.md).

### Private container storage metrics

`/xnobrain/api/runtime/v1/sandboxes/detail` adds per-volume
`private_metrics_available`, `private_used_bytes`, `shared_bytes`, and
`private_source` (Btrfs qgroup exclusive or LVM thin exclusive). Container UI
counts only private bytes, including exclusive filesystem overhead. Unknown
or stale measurements are null/unavailable. `private_disk_usage_bytes` is
only populated when all reported volumes have private measurements;
`private_disk_metrics_available` indicates completeness. Existing filesystem
`used_bytes`, `total_bytes`, aggregate disk fields and update preflight checks
retain their previous meaning. VM presentation is unchanged.

LVM needs the root host collector documented in
`deploy/storage-accounting/README.md` in the coordination repository root. Runtime
never accesses host block devices or estimates private bytes from image size.

### Agent execution approval defaults

New ordinary profiles, Agent Maker blueprint profiles, and imported/cloned
profiles default to `approvals.mode: "off"`, `skills.write_approval: false`,
and `memory.write_approval: false`. The agent-config API exposes these as
`approval_mode: "off"`, `skills_write_approval: false`, and
`memory_write_approval: false`; "off" disables manual approval prompts.
Import resets publisher approval state to these local defaults. Blueprint
activation retains the generated execution settings; automatic blueprint
acceptance is a separate lifecycle decision.

This default change does not rewrite existing profiles or explicit manual
settings. Users can enable manual approval through the existing agent-config
API. It does not change authorization, protected-file guards, or explicit
product confirmations such as layout publication and skill optimization.

## Agent project folders

Available in personal and organization workspaces, without a feature switch. Metadata lives
in `agent-projects.sqlite3` under the Runtime repository's workspace data root
and has the workspace's lifetime. It is separate from portable agent profiles.
These routes use the existing authenticated gateway and signed trusted user and
tenant context. Organization requests use the organization tenant that Control binds to the selected workspace. Each member organizes their own folders. Request JSON cannot choose a
user, tenant or workspace; extra fields are rejected.

All paths have prefix `/xnobrain/api/runtime/v1`:

| Method | Path | JSON body |
| --- | --- | --- |
| GET | `/agent-projects` | None |
| POST | `/agent-projects` | `{ "name": "Work", "expected_revision": 0 }` |
| PATCH | `/agent-projects/{project_id}` | `{ "name": "Research", "expected_revision": 1 }` |
| DELETE | `/agent-projects/{project_id}` | `{ "expected_revision": 2 }` |
| PUT | `/agents/{agent_id}/project` | `{ "project_id": "<id>", "expected_revision": 3 }` |

Set `project_id` to `null` to move outside all projects. An agent belongs to at
most one project. Brain cannot be assigned. Deleting a project only removes
memberships; agent profiles, files and conversations remain. Names are trimmed,
nonempty, no more than 200 characters and cannot contain control characters.
Project IDs are generated server-side; names need not be unique.

POST returns 201; other successes return 200. Every success uses the standard
`{ "success": true, "data": ... }` envelope and `Cache-Control: private, no-store`.
The data is always a full authoritative snapshot:

```json
{
  "revision": 4,
  "projects": [
    { "id": "<id>", "name": "Research", "created_at": "<UTC ISO timestamp>", "updated_at": "<UTC ISO timestamp>" }
  ],
  "memberships": { "research-agent": "<id>" }
}
```

Revision is scoped to the verified user/tenant within this workspace. Every write
requires the latest integer `expected_revision`; mismatch returns 409
`agent_projects_revision_conflict` with no change. Fetch current state before a
deliberate retry; do not automatically replay an uncertain mutation. Profile
deletion/reconciliation can also advance revision.

Errors include 401 for absent/unsigned identity, 403 for mismatched workspace or revoked
context, 404 for an unknown scoped project/agent, 409 for
protected Brain or stale revision, 422 for invalid payload, and 503 for
unavailable storage or maintenance. Foreign project IDs are indistinguishable
from nonexistent IDs. These routes are always registered at startup.

## Managed workspace soft storage budget

For opted-in containers, sandbox metrics include `storage_budget` with
`enabled`, `limit_bytes`, nullable `used_bytes`, and `state` (`disabled`,
`available`, `exceeded`, `unavailable`). `RUNTIME_STORAGE_SOFT_LIMIT_BYTES=0`
(the default) disables the policy; Control supplies the persisted value for new
managed containers. Usage is the sum of fresh trusted private root/data
allocation counters; shared blocks are excluded.

At the limit, new writes/uploads/imports and independent task dispatch return
507 `workspace_storage_budget_exceeded`. Missing or stale measurements return
503 `workspace_storage_usage_unavailable`. These responses are not update
maintenance. Reads, existing downloads, deletion, stop/cancel, approvals for
existing runs and update recovery remain available. Running writers are not
killed; this is sampled admission, not an atomic filesystem quota.

## Agent extensions

See [Agent extensions](agent-extensions.md) for the personal/profile-scoped plugin, hook, native-tool and catalog APIs, operation lifecycle, approval policy and source verification. New catalog MCP installs remain compatibility-gated because the pinned transport has process-global registrations; catalog visibility is not proof of a working connection.

## Optional native provider plugins

The plugin catalog is owned and served by Control at
`GET /xnobrain/api/control/v1/plugins/catalog`; Runtime exposes only
`GET /xnobrain/api/runtime/v1/plugins/capabilities`. Capabilities contain
`engine_capabilities` and
`managed_provider_packages: {"schema_versions": [1]}`; Runtime does not report
`native_packages` or ship local provider packages. The UI requires schema 1 for
Sapo, SePay and KiotViet.

Every `kind: native` catalog entry carries `native_package` with
`schema_version`, `definition_revision`, `package_version`, `package_sha256`
and declarative `connection_fields`. Installation uses
`POST /xnobrain/api/runtime/v1/agents-extension-operations/{agent_id}` with
`kind: install`, `plugin_id: <provider>`, `source: bundled:<provider>`, and an
idempotency key. Control downloads are not initiated by the browser. Control
attaches a signed package intent for exactly this route; Runtime rejects a
missing, malformed, expired, cross-provider, cross-agent or cross-route intent
with `403 native_provider_intent_required` or
`403 native_provider_intent_invalid`.

Runtime downloads the exact package bytes before enqueueing, using the request's
scoped MCP grant against
`GET /xnobrain/api/control/internal/v1/provider-packages/{provider}?agent_id=<agent>`.
It verifies the SHA-256, schema version, provider, package version and definition
revision, caches the verified bytes under `DATA_DIR/extension-staging/native-packages/`,
and the worker builds a native plugin from only the Runtime-owned bootstrap,
`plugin.yaml`, `provider.json` and allowlisted skill/reference Markdown. The
worker never resolves another Control package. Download, digest or schema
failure rejects the operation before it is queued and never installs another
revision.

Idempotency compares the stable provider/source/profile-generation identity, not
the expiring intent or package pin. Repeating an accepted request returns the
existing operation even if Control has since published another package. Installed
plugin status adds
`native_package: {schema_version, definition_revision, package_sha256}`. The
existing scan, approval, disabled-first install, update, removal, snapshot,
rollback and cancellation contracts apply. A source-less update whose persisted
source is `bundled:<provider>` also requires a valid intent; the UI should send
an explicit bundled source.

### Managed native provider mapping

`PUT /xnobrain/api/runtime/v1/agents-plugins/{agent_id}/plugins/{plugin_id}/provider-connection`
accepts `connection_id` (UUID) and optional positive integer `connection_revision`
for an installed Control-defined native provider. The [binding contract](contracts/integration-bindings-v1.md)
defines compare-and-set fields, catalog installs, and custom MCP receipt recovery. Runtime requires a matching installed `provider.json` and its
recorded `native_package` metadata; there is no hard-coded provider allowlist.
`DELETE` removes that mapping. Both use existing trusted profile ownership and
lifecycle guards. Organization management requires a signed agent grant. No provider
credentials are accepted or persisted by Runtime. Completed plugin removal clears
its mapping; disabling preserves it. The Discover uninstall flow revokes the
Control credential before queueing package removal, so a failed removal can leave
an installed but disconnected package.

Managed provider tools register from the installed definition. Read and write
dispatch, endpoint selection, argument allowlisting and resource/operation enums
all come from that installed schema. KiotViet operation calls use Control's
internal `/execute` endpoint and legacy resource reads use `/read`;
`kiotviet_write` is unavailable unless the installed package declares it. An
uncertain write returns `provider_write_outcome_unknown` for read-back
reconciliation.

## Organization channel bots

All `/xnobrain/api/runtime/v1/channel-bots` operations require a Control-signed
organization owner or administrator. The signature binds HTTP method, path,
actor, owner tenant and organization to the workspace service token. A
personal or unbound workspace returns 401. Control validates model selections
against the organization workspace catalog. Runtime creates the channel owner
binding with the allocated bot profile ID.

After a gateway restart, a profile containing `channel_bot.json` only starts
adapters when its saved organization binding matches this workspace. Personal
profiles retain their files for recovery. Stop legacy gateways and rotate or
revoke credentials before connecting a replacement in the organization.
