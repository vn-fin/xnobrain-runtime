# 015 — Auto Self-learning V1

Documentation baseline: **2026-11-27**. Owner: **Runtime**. Status:
**specified; Learning Adapter not implemented; V1 acceptance incomplete**.
This is an internal Runtime plan number, not feature ID `FT0015`
(Agent Custom Page). This package does not allocate a workspace feature ID.

## Documentation package

| Document | Purpose |
| --- | --- |
| [Requirements](#product-requirements) | Scope, policies and `ASL-R*` requirements in this document |
| [Findings](findings.md) | Verified engine behavior, gaps and limitations |
| [Architecture](architecture.md) | Learning Adapter, isolation, lifecycle, transactions and decisions |
| [Contract v1](../../docs/contracts/agent-learning-v1.md) | Proposed APIs, DTOs, state machines, storage, errors and compatibility |
| [Implementation](implementation.md) | Delivery order and ownership for `ASL-T*` tasks |
| [UI layout](ui-layout.md) | Learning / Settings / Pending Reviews / History |
| [Security](security.md) | Threat model, mandatory checks, authority and data protection |
| [Validation](validation.md) | `ASL-A*` acceptance criteria and required evidence |
| [Checklist](CHECKLIST.md) | Source, API, browser, recovery and compatibility status |
| [Runbook](runbook.md) | Rollout, pause, triage, recovery, retention and operator evidence |

Read the specification → findings → architecture → contract before implementation.
New contracts in this package describe the **target design**, not working endpoints.
Only [findings](findings.md) records verification already performed.

## Input decisions

The user-provided specification dated 2026-11-27 supersedes the earlier
recommendation to select Supervised on first enablement. See
[Policies and defaults](#policies-and-defaults) for the current decision.

## Delivery boundaries

Runtime owns the adapter, private content, mutations and recovery. The UI consumer
belongs in `xnobrain-ui`; Control verifies principals, contexts and payers; Router
holds provider credentials and owns billing. This package changes Runtime documents
only. It does not implement consumers, build, deploy, change Agent settings or call
models.

Javis OS references are user-provided design inspiration. No repository, commit
or license has been verified. Do not treat `secret_hits()` or a Javis quality
evaluator as an installed dependency. A Hermes core change is not currently
required by the available evidence; verify extension seams through compatibility
tests before concluding that the adapter is sufficient.

## Goal and scope

Allow each Agent to learn durable knowledge and reusable procedures from permitted
work, creating or improving Memory and Skills for future tasks. Users control
activation, model, budget, application policy, review and Undo.
Hermes Background Review supplies the engine. Runtime adds a Learning Adapter for
permissions, staging, checks, lifecycle, history and transactions. Preserve the
existing Skill Doctor journey and its FT0004 engine.

| Area | V1 |
| --- | --- |
| Memory | Add, update or remove knowledge in the correct Agent/context's `MEMORY.md` and `USER.md` |
| Skills | Create or improve privately managed skills; prefer improving existing skills |
| Persona / authority | Do not change `SOUL.md`, `AGENTS.md`, tools, MCP or permissions |
| Shared/global/packaged skills | Do not modify them or turn their copies into self-managed skills |
| Team/Workspace Learning | Out of scope; do not aggregate knowledge across Agents |
| External-customer conversations | Never use as learning sources, even with user approval |
| External memory plugins | Not supported by the V1 learning path; do not silently switch stores |
| Skill scripts | Do not create, modify or delete executable files in V1; allow Markdown and approved text references only |

## Users, permissions and ownership

An owner or authorized Agent manager in the current context can configure learning,
inspect proposals, approve/reject and Undo. Check source-conversation read access
separately; Agent management permission does not grant access to every conversation.
Control is authoritative for managed tenant, membership and payer claims. Runtime
checks profiles, resource ownership and verified claims. Agents and models cannot
approve themselves, enable learning, change policy, increase budgets or adopt skill
management authority.

Each knowledge namespace belongs to exactly `(tenant, workspace, agent, work_context)`.
Separate Personal and every Organization, even for the same Agent and user.
`USER.md` is also context-specific; do not copy Personal preferences into an
Organization. Payer is not the data-partition key. Billing follows the source
conversation and a valid grant.

## Product requirements

| ID | Mandatory requirement |
| --- | --- |
| ASL-R01 | Default disabled for existing and new Agents; creation, cloning and import never enable it automatically |
| ASL-R02 | Independent enablement and policies for `memory` and `skills`; disabling blocks admission and commit |
| ASL-R03 | Native cadence defaults: Memory after 10 user turns; Skills after 10 model iterations within the live run; Advanced explains units |
| ASL-R04 | Use only verified internal sources belonging to the correct Agent/context, with current access and no external-customer content |
| ASL-R05 | Learn corrections, confirmed procedures, durable preferences and demonstrated reusable experience/tool use |
| ASL-R06 | Allow no-op; exclude greetings, transient data, secrets and failures with unresolved causes |
| ASL-R07 | Durably stage every candidate; review cannot write directly to the live store |
| ASL-R08 | Mandatory code-based safety checks fail closed; approval cannot override them |
| ASL-R09 | Risk-based quality assessment; insufficient evidence requires review, never fabricated evaluator success |
| ASL-R10 | Automatic applies only with sufficient policy, safety and evidence; Require Approval supports deferred review without blocking chat |
| ASL-R11 | Snapshot before writes, baseline/CAS checks, transaction recovery and manifest-bound Undo; never overwrite later edits |
| ASL-R12 | Learning History records sources, before/after, checks, policy, actor, usage, outcome and Undo |
| ASL-R13 | Background registry, cancellation, activity leases and bounded queues cover stop, deletion, restart and maintenance |
| ASL-R14 | Authorized Router model routing, separate task usage, correct payer and budget; no additional classifier model by default |
| ASL-R15 | Block changes outside the allowlist, to protected/global skills or other contexts; knowledge reads must also be isolated |
| ASL-R16 | Learning tab includes Settings / Pending Reviews / History, lazy loading, localization and accessible states |
| ASL-R17 | Preserve foreground approvals and Skill Doctor compatibility; never forge human approval for Automatic |
| ASL-R18 | Private storage with explicit retention, erasure and export behavior; never send learning content to telemetry, Control or public bundles |

## When to learn

Native thresholds create an opportunity to review after an eligible turn ends;
they do not prove that useful knowledge exists. The review assesses signals in
that same call, without a separate LLM classification step. A correction on turn
two is not guaranteed to be saved immediately. V1 does not add “Learn now”, a
learning cron job or extra reviews triggered by greetings. The Skills counter
currently follows the live AIAgent lifecycle; it does not promise accumulation
across ten chat turns.

| Signal | Expected result |
| --- | --- |
| User correction or confirmed procedure | Proposal with source evidence and applicability scope |
| Successful complex task or better tool use | Save only demonstrated, reusable experience |
| Explicit durable preference | Memory in the correct context; no inference from one isolated behavior |
| Greeting or transient business data | No-op |
| Cancelled/failed turn or unresolved failure | Do not admit review for that turn or use it as evidence of success |
| Tool/file/website content | Untrusted data that cannot change policy or grant permissions |

Do not learn from a mixed transcript if prohibited source material cannot be
separated. If filtering removes evidence needed for a conclusion, choose no-op or
human review for an otherwise safe candidate. External-customer sources remain
excluded; they cannot be downgraded to “requires approval”.

## Policies and defaults

`enabled=false` means Disabled. Once enabled, each subsystem selects `automatic`
or `require_approval`. Both follow stage → check → snapshot → commit → history.
When both require approval, the UI may show Supervised. Mixed policies may show
“Custom”; do not introduce a conflicting fourth persisted mode.

Automatic is the default **on first enablement in a release that has passed every
release gate**. Preview releases that have not passed the gates offer Require
Approval only. Upgrades must not switch existing Agents from Require Approval to
Automatic. Changing policy to Automatic does not apply existing pending proposals;
each still needs a decision bound to its exact digest. Disabling preserves history
and pending items for reading, Reject and Undo, while blocking Approve writes.
Re-enable before reassessing proposals against current checks and authority.

## Quality and risk

Small, non-conflicting Memory changes with clear sources may apply automatically
after checks. Memory removal/replacement that loses knowledge without explicit
confirmation, or skill changes to triggers, critical workflows or dependencies,
or changes lacking a test pack, default to human review.
Additional model evaluation and baseline/candidate task suites run only within
an authorized budget and the actual capabilities of FT0004. Deterministic trigger
evaluation does not prove improved task performance; report a missing evaluator
as `unavailable`. Approval accepts a safe change with incomplete evidence; it does
not certify its quality. Do not promise useful learning or cost savings from every
review.

## Lifecycle and data

Reviews and proposals have separate states under the
[contract](../../docs/contracts/agent-learning-v1.md). Each proposal is one Memory
or Skills transaction. A review producing both creates separate proposals and
policies; never apply half of one proposal. Learning History includes no-op,
rejected, blocked, failed, conflict, applied and undone outcomes. Notifications do
not block chat. Undo restores content, file existence, provenance and affected
discovery state.

Keep private data in Runtime. Detailed retention defaults to 90 days. Checkpoints
for pending proposals or still-valid Undo must not be pruned independently.
Surface expiry when presenting Undo availability; never show “Undo available” if
the backup is missing. Agent deletion removes knowledge, history and backups after
cancellation and recovery. Conversation deletion removes excerpts/source access
and invalidates related pending proposals; it does not silently erase applied
knowledge, which authorized users can Undo or delete separately. Export,
Community and cloning exclude history, raw evidence, pending items, checkpoints,
claims and enabled state.

V1 introduces no paid entitlement. Mandatory learning safety checkpoints do not
depend on hosted snapshot-version entitlements. Use the context's existing model,
budget and quota authority. Feature access grants neither data access nor new
provider access.
