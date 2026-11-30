# Agent Learning v1 — proposed contract

**Proposed · 2026-11-27 · these endpoints/DTOs are not implemented.**
Do not describe this as a released API. Companion documents:
[specification](../../plans/015_auto_self_learning/README.md) and
[architecture](../../plans/015_auto_self_learning/architecture.md).
Implementation must generate OpenAPI through Pydantic/FastAPI, not a static file.

## Authority and transport

Proposed prefix: `/xnobrain/api/runtime/v1/agents/{agent_id}/learning`.
Use the existing `{success,data,message,status_code}` envelope, RFC3339 UTC times,
`sha256:<64 lowercase hex>` digests and server-generated opaque IDs.
Reject unknown request fields with `422`. Bodies cannot supply tenant, workspace
paths, provider keys, payer overrides or internal approval identities.

The managed facade forwards verified principals/contexts under existing contracts.
Runtime derives scope from principal, Agent ownership and verified context.
Query `context_id` is only an authorized selector, never authority. Source runs use
the persisted immutable conversation ownership context, not a browser/model copy.
Approval/Undo require a verified human authorized to manage that Agent/context at
execution time. Source reads also require conversation-read permission. Return
`404` for out-of-scope resource IDs to avoid disclosing existence.

Do not infer internal audience from the `user` role, platform or content. Require
trusted classification `internal | external_customer | unknown`; missing/unknown
sources are ineligible. Filter the entire snapshot, including history and
tool-derived evidence, before passing it to the review model. Models have no API
for assigning their own audience classification.

## Proposed APIs

All paths below are relative to the prefix. Read queries accept an authorized
`context_id`.

| Method/path | Data / behavior |
| --- | --- |
| GET `/settings` | Effective settings, revision, capabilities and unavailable reasons for the context, plus `usage: {tokens_used_today, resets_at}` (UTC day, from durable usage receipts; the cap is `settings.limits.max_tokens_per_day`; GET only) |
| PATCH `/settings` | Partial settings plus `expected_revision`, `idempotency_key`; snapshot before persistence |
| GET `/reviews` | Review-run metadata; filters `status`, `from`, `to`, `cursor`, `limit` |
| GET `/reviews/{review_id}` | Run, source refs, counters, usage, proposal IDs and safe failure code |
| POST `/reviews/{review_id}/cancel` | Idempotent cancellation; does not Undo applied proposals |
| GET `/proposals` | Subsystem/status/time/cursor filters; Pending Reviews selects `pending_review` |
| GET `/proposals/{proposal_id}` | Safe metadata/checks/decision/manifest summary, without raw excerpts |
| GET `/proposals/{proposal_id}/diff` | Authorized, bounded before/after for allowlisted target refs |
| GET `/proposals/{proposal_id}/sources` | Authorized source links/message refs and unavailable/redacted states |
| POST `/proposals/{proposal_id}/approve` | Approve exact revision/digests; recheck and commit the transaction |
| POST `/proposals/{proposal_id}/reject` | Record human rejection; remove staged payload according to retention |
| POST `/proposals/{proposal_id}/undo` | CAS against applied manifest plus pre-Undo snapshot; no force option |
| GET `/history` | Durable cursor-paginated events, filtered by subsystem/outcome/time, including no-op and Undo (`outcome=no_op` also matches events whose action is `no_op`) |

V1 has no public arbitrary create/apply or “Run now” endpoint. Admission is internal
and only the adapter can create source-backed candidates. Agents cannot approve.
Approve performs a bounded synchronous local transaction, without paid LLM calls
inside the HTTP request. If further evaluation is necessary, retain pending state
and return conflict. Success requires a durable terminal receipt. If the response
is lost after commit, replaying the same idempotency key returns the original receipt.

## Settings

Persist settings in an XNOBrain-owned profile namespace. **Do not directly map**
them to `memory.write_approval` / `skills.write_approval`, which also affect
foreground writes. Settings are context-specific; root defaults cannot opt in all
Agents.

Target example, illustrating enablement in a release that has passed its gates:

```json
{
  "schema_version": 1,
  "revision": 2,
  "enabled": true,
  "memory": {"enabled": true, "policy": "automatic"},
  "skills": {"enabled": true, "policy": "require_approval"},
  "model": {"strategy": "inherit", "model_id": null},
  "cadence": {
    "strategy": "native",
    "memory_user_turn_interval": 10,
    "skills_model_iteration_interval": 10
  },
  "limits": {
    "max_review_iterations": 16,
    "max_tokens_per_review": 100000,
    "max_tokens_per_day": 200000,
    "max_cost_usd_per_day": null
  },
  "retention_days": 90
}
```

Missing settings mean `enabled=false`. Both subsystem switches default enabled but
cannot execute while overall learning is disabled. Default policy `automatic` has
no effect until capabilities permit it and does not constitute consent. Preview
allows saving enabled settings only with `require_approval`; never silently rewrite
Automatic. Enabling learning with both subsystems disabled is a validation error.

`model.strategy=explicit` requires an authorized catalog `model_id`; `inherit`
requires null. Do not accept base URLs/provider credentials. Native cadence uses
pinned defaults 10/10. `strategy=custom` allows integer intervals 1..10000, not
minutes/hours. Null intervals under native use pinned defaults. Responses report
effective values, units and counter scope. Do not accept zero as an enable/disable
workaround.

The token ceilings above are **proposed V1 guardrails**, not benchmarked values.
Count provider-reported billable input/output/reasoning tokens, not output alone. Budget weighting: input, cache-write and output tokens count in full; cache-read tokens count at a fixed weight of 0.1, rounded up (`ceil`), because cache reads bill at about a tenth of input and are never free. Receipts keep the raw counters and record `weights: {"cache_read_tokens": 0.1}` so `counted_tokens` can be reconciled.
Iterations are 1..16; token caps are positive integers and daily caps cannot be
smaller than per-review caps. Runtime policy owns upper bounds; clients cannot
exceed them. Daily usage resets at UTC midnight for the same Agent/context/payer
bucket; settings/model changes do not reset it. Accept optional USD caps only
with reliable pricing/reservation support. If configured enforcement becomes
unavailable, pause; unknown price is not zero. Insufficient provider token bounds
for reservation yield `budget_enforcement_unavailable`.

PATCH requires `expected_revision>=1` and a safe-character `idempotency_key` of
1..128 characters. Same scope/key/body returns the original response; a different
body returns `409 idempotency_conflict`. Initial GET returns default revision 1
without writing settings or enabling policy. Settings changes create snapshots
and metadata audit records; never change SOUL/AGENTS/tools. Changing policy/model
does not elevate authority or resolve old pending proposals automatically.

Return capabilities separately from saved settings:

```json
{
  "available": true,
  "automatic_available": false,
  "context_isolation_available": true,
  "reasons": ["automatic_safety_gates_pending"],
  "settings_revision": 2
}
```

Organization learning requires an organization-owned Runtime (`owns_organization_context`); when the Runtime does not own that organization, capabilities report `available=false` with reason `organization_workspace_required`. Organization management, review, and approval routes require a verified `organization_role` of `owner` or `admin` (`403 learning_forbidden` otherwise), and `personal` context is rejected (`403 learning_forbidden`) in an organization-owned Runtime. An organization-owned conversation is a learning source only for a verified owner or admin, with payer `organization` or a personal payer the owner/admin confirmed; sponsor-funded runs never are. The review uses the same Router binding as the source run.

`available=false` preserves saved preferences but blocks admission/commit. A
backend-disabled feature returns `404 feature_disabled`. Older Runtimes may return
plain 404; consumers must not infer Automatic availability.

## Review and proposal records

A review contains `id=lr_*`, `revision`, `schema_version`, `agent_id`, opaque
`context_id`, `source_session_id`, `source_run_id`, bounded `source_message_ids`,
snapshot digest, source high-water mark, eligibility/policy revision, trigger
(`memory|skills|both`), model-resolution metadata, timestamps, status, safe reason
code, usage and proposal IDs. Internal records also retain verified scope/payer
bindings and fencing generation. APIs never return credentials, headers, raw
prompts or full transcripts.

Review states:

```text
queued -> running -> completed | no_op | cancelled | failed | budget_exhausted
queued -> cancelled | skipped
running -> cancelling -> cancelled
```

`completed` means review finished and produced proposals, not that they applied.
`skipped` covers ineligible source/disabled Agent when evaluating a trigger; do not
create a history record for every ordinary chat turn. No-op stores a short reason
and needs no diff. After a crash, reconcile queued/running records to cancelled/
failed with `runtime_restarted`; do not automatically repeat model work.

A proposal contains `id=lp_*`, `review_id`, `revision`, `subsystem`, status,
timestamps, settings/policy/checker revisions, `candidate_digest`,
`baseline_manifest_digest`, `checks_digest`, source refs/digest, bounded rationale,
risk, checks and decision. Proposals and history list items may also carry an
optional `summary` and `summary_kind`. `summary` is only a content fragment (at
most 120 characters): the added or removed Memory entry, or a skill
`<name>: <description>` / `<name>`. It carries no English prose, so the UI can
localize. `summary_kind` is one of `memory_added`, `memory_removed`,
`skill_created`, `skill_updated`. Both are deterministic, derived from the staged
candidate only after the mandatory safety check passes, and never written to
history event files or logs; history listings resolve them from the proposal
record at read time and omit them when that record no longer exists. Items may also carry an optional
`description`: one plain-language sentence (at most 140 characters, in the language
of the user's conversation) saying how the Agent's behavior will change, written by
the review model as a final `MEMORY_NOTE:` / `SKILL_NOTE:` line. It is untrusted
model text: control characters and markup are stripped, the length is capped, it is
dropped when it contains a credential, URL or anything the mandatory safety scan
rejects, and it is stored only when the proposal's mandatory safety check passed. It
follows the same private rules as `summary` (resolved at read time, never in history
files or logs); clients show it first and fall back to `summary`. It belongs to one subsystem/context. Reviews also require `MEMORY_EVIDENCE:` / `SKILL_EVIDENCE:` lines quoting exact words from a new user message (at or after the subsystem's source watermark); these lines are untrusted, checked deterministically against new user messages before staging, and the evidence text is never stored or logged. A
skill manifest may contain multiple files; metadata/provenance/discovery are in
the same transaction. Never combine Automatic Memory and Require Approval Skills in one
commit.

Each check contains `check_id`, `checker_version`, `result=pass|fail|unavailable`,
safe `reason_code`, `checked_at` and evidence digest. Quality also permits
`not_required`. Every mandatory safety check must pass; unavailable also blocks.
Never return secret matches/excerpts or retain raw secrets in staging.

```text
staged -> checking -> pending_review | ready | blocked | no_op | failed
ready -> applying -> applied | conflict | failed | recovery_required
pending_review -> applying | rejected | expired | conflict | blocked
applied -> undoing -> undone | conflict | recovery_required
```

`ready` means Automatic policy passed. `pending_review` includes Require Approval
and Automatic escalations due to risk/quality. `blocked` means safety/authority
failure and cannot be approved. Temporary validation failure still prevents writes;
reassessment requires a new checks revision. Disabled freezes pending apply but
allows Reject and authorized Undo. Source deletion/revocation before commit expires
or blocks proposals. Cancellation before commit fences publication; cancellation
after durable apply does not automatically roll back.
Pending expires `retention_days` after creation; it cannot retain disk indefinitely.
Undo expiry starts at apply. Skills Undo is file-level: every live file must still match the applied manifest. Memory Undo is entry-level (entries are separated by lines containing only `§`): it computes the entries the proposal added and removed from its baseline and applied content, then on the current live file removes each added entry (exact match) and re-adds each removed entry not already present, keeping all other entries and their order, so later foreground memory writes survive. `expected_applied_manifest_digest` is still checked against the stored applied receipt, never the live file. Memory Undo conflicts, leaving the files untouched, only when an added entry is no longer present exactly (edited or removed) or there is nothing left to reverse. A live-file change that makes Undo conflict persists `conflict` (`reason_code=undo_conflict`, Undo still available until expiry) and the same Undo may be retried after the user restores the files; there is still no force option. Retention changes must not silently shorten previously
presented/committed Undo windows.

Approve body: `expected_revision`, `candidate_digest`, `checks_digest`,
`baseline_manifest_digest`, `idempotency_key`. Reject requires revision, candidate
digest and idempotency key, plus an optional secret-scanned reason up to 2000
characters. Undo requires `expected_revision`,
`expected_applied_manifest_digest`, `idempotency_key`. A digest/revision different
from the preview returns `409` and requires reload/review. Recheck safety/authority
even with matching digests; stale approval never bypasses them.

A decision records `kind=human|automatic_policy`, a verified actor or policy-grant
ID, exact candidate/check/source digests, settings revision and expiry/fence.
Automatic grants are internal records derived from authorized user configuration,
not forged human identities. Existing FT0004 APIs continue to require verified
human approval. Undo is always human-initiated in V1; models cannot reverse an
applied change themselves.

## Manifests, storage and recovery

Proposed storage under `DATA_DIR/profiles/<agent-id>/.xnobrain/learning/v1/`:

```text
contexts/<context-ref>/
  settings.json
  knowledge/memories/{MEMORY.md,USER.md}
  knowledge/skills/custom/<skill-id>/{SKILL.md,references/...}
  reviews/<review-id>/record.json
  proposals/<proposal-id>/{record.json,candidate/,checkpoint/,journal.json}
  history/<UTC-date>/<event-id>.json
  usage/<UTC-date>/<receipt-id>.json
```

This is a new additive namespace. Do not rename native profile files or change
Hermes state.db schemas. Runtime owns context lookup; browsers never supply
filesystem `context-ref` values. Validate profile/path components; use 0700 for
directories and 0600 for content. Opaque IDs cannot contain separators/traversal.

Manifest entries include relative target ref, existence before/after, byte counts,
content digests and relevant provenance/discovery metadata. Materialize native
memory substring actions into exact before/after candidates before approval; do
not replay replace/remove against a changed live baseline. Reuse
`apply_memory_pending()` / `apply_skill_pending()` only within a transaction
wrapper enforcing confinement and CAS. A native pending ID is neither approval
nor a commit receipt.

Manifest digests use canonical UTF-8 JSON, sorted keys, stable array ordering and
no volatile timestamps. Content digests cover exact bytes. Validate complete file
sets and symlinks before snapshot and publication; derive roots server-side.
Defaults: 10 proposals/review, 20 files/proposal, 200 KiB/file and 1 MiB candidates/
review. Stricter native memory/skill limits still apply. Never truncate content
silently for application.

Snapshot failure prevents mutation. Reconcile journals before new reads/writes in
a scope with interrupted transactions; synchronize history with commit receipts
after crashes. Never report success while retaining a partially updated reference
tree. Undo of a new skill removes only proposal-created files still matching their
post-image; it cannot delete later user additions.

Admission idempotency binds scope, source run, trigger and high-water mark. Pending expiry and proposal payload/snapshot pruning follow `retention_days`; history events and idempotency receipts are kept for `max(retention_days, 90)` days. Retain
terminal commit/Undo receipts with history for at least the 90-day retention and
through any recovery window. Expired payloads must not turn old retries into new
applications. After retention, return `410 operation_expired` instead of recreating
an operation.

## History, sources and read limits

Events contain ID, time, review/proposal reference, revision, subsystem,
action/outcome, decision kind, safe reason/check summary, usage reference,
`undo_available` and `undo_expires_at`. Lists contain no memory/skill content
except the optional `summary`/`summary_kind` defined above, which is attached to items at read
time from the proposal record and never persisted in history event files or logs.
Diffs expose private content only to the correct scope, capped at 256 KiB with
`truncated` and total-byte metadata. Truncated previews cannot be approved until a
complete authorized bounded review/diff is available.

`/sources` returns local session/run/message links, not full transcripts. Deleted
or unauthorized sources report `availability=deleted|forbidden|unavailable`, with
no excerpt. Never link into another Agent/context. History retains safe summaries
after source deletion and invalidates pending proposals; applied knowledge changes
only through explicit actions.

List limit is 1..100, default 20. Use opaque context-bound cursors and stable
time-plus-ID ordering; time filters span at most 366 days. The Learning UI refreshes
or polls slowly only while visible with active work. Do not couple it to foreground
SSE or poll per row.

## Usage and errors

Usage records provider-available input/output/cached/reasoning tokens, nullable
USD cost, `measurement=observed|estimated|unknown`, model ID, task, internal payer
binding, receipt ID and reconciliation state. Do not double-count cached/reasoning
tokens or assign all foreground cost to learning. Reviews finishing after chat
must persist through independent handles. Receipts exclude credentials and billing
headers.

| HTTP | Code / behavior |
| --- | --- |
| 401 | `trusted_subject_required` / missing authentication |
| 403 | `learning_forbidden`, `protected_target`, `source_ineligible`, `safety_blocked` |
| 404 | `feature_disabled`, `learning_not_found` or out-of-scope resource |
| 409 | `revision_conflict`, `baseline_conflict`, `policy_changed`, `agent_busy`, `idempotency_conflict`, `recovery_required` |
| 410 | `operation_expired`, `undo_expired` |
| 413 | `learning_payload_too_large` |
| 422 | `invalid_learning_settings`, malformed fields/digests/filters |
| 429 | `learning_budget_exhausted`, `learning_capacity_exhausted`; no automatic model retry |
| 503 | `learning_capability_unavailable`, `safety_check_unavailable`, `budget_enforcement_unavailable` |

Preserve existing typed maintenance/update/rebalance errors and Retry-After; do
not replace them with generic learning errors. Sanitize all errors: no raw checker
stderr, secrets, provider payloads or internal paths. Missing model/provider access
never triggers payer fallback or direct provider calls outside Router.

## Migration and consumer compatibility

Do not import native pending records without evidence, fabricate history backfills
or reclassify legacy knowledge. Clone/import resets enabled state and excludes
private learning state/grants. Runtime must issue fresh ownership/provenance.
Export filters must exclude `.xnobrain/learning` before advertising capability.

Availability, per-Agent opt-in and policy are separate layers. Register feature
flags, routes and agent-capability admission together during implementation.
UI/Control send this contract only after capability discovery. Older Runtime 404
responses mean unavailable, never fallback to raw native APIs. This documentation
step adds no required environment variable and changes no release pin, managed
public route or existing foreground DTO.
