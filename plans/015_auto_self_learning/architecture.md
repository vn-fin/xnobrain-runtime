# Learning Adapter — target architecture

**Design; not implemented.** Requirements:
[specification](README.md).
Wire/storage contract: [agent-learning-v1](../../docs/contracts/agent-learning-v1.md).

## Decisions and alternatives

| Decision | Selected approach | Rationale and consequences |
| --- | --- | --- |
| Learning engine | Hermes Background Review through an adapter | No second engine or upstream copy; compatibility-gate the installed pin |
| Cadence | Native thresholds with Advanced overrides | No cron/classifier; do not promise skill counts across chat turns |
| Writes | Always stage; one commit service | Native direct Automatic writes lack required safety, history and Undo |
| Policy | Agent/context enablement plus per-subsystem policies | Independent of foreground approvals; changing one native boolean is insufficient |
| Knowledge isolation | Context-local read/write routing | History partitioning alone cannot prevent content leakage |
| Skill mutation | Reuse FT0004 transaction/evaluation primitives | Extend policy authority and reference manifests; preserve existing human guards |
| Durability | Atomic local files and operation journals | No new database, Redis or process; reuse repository primitives |

```text
UI -- authenticated managed facade --> Runtime Learning routes
                     Control claims          |
                                             v
foreground finalizer -> Learning admission -> registry + activity lease
                                             |
                           scoped source snapshot + native background fork
                                             |
                         memory / skill tools -> private staged candidates
                                             |
                          code safety + risk/evidence/quality checks
                                             |
                         Require Approval inbox / Automatic policy decision
                                             |
                          shared commit lock + baseline CAS + checkpoint
                                             |
                         context knowledge + durable history + usage receipt
                                             |
                              conflict-safe Undo / crash recovery

Model calls: Runtime -> centralized Router -> authorized provider
Content/pending/checkpoints: private Runtime storage only
Control/telemetry: safe metadata and usage only
```

## Responsibilities and proposed modules

Use the consistent service group `learning` across routes, models, handlers/
operations, services and repositories. `integrations/learning.py` owns Hermes
adaptation and review-specific tool staging/context injection. Do not put policy
in `conversation_runner.py` or composition modules.

`LearningService` checks authority, states and commits. `LearningRepository` owns
records, candidates, manifests and journals. The registry belongs to the existing
FastAPI lifespan. Extend FT0004's transaction core within its owning service and
share it with Skill Doctor. Do not create a second skill writer or change existing
optimization API semantics.

## Admission and native extension seams

Block unmanaged native auto-spawn on every live AIAgent before opening the feature.
The adapter receives threshold/finalizer opportunities and allows native review
only after creating a durable run and lease. Require successful foreground
completion, no interruption, enabled Agent/context, eligible sources, current
permissions/payer/budget and no maintenance gate. Missing or corrupt policy means
no review and no commit.

Prove that the adapter intercepts spawn/finalizer and tool dispatch before writes.
If the pinned engine lacks a safe seam, return `capability_unavailable`; never
fall back to raw native review. Propose a bounded core change only after a failing
compatibility case demonstrates that an adapter cannot satisfy the contract.
Do not change the engine pin as part of documentation work.

Native pending helpers may support staging/apply, but require a durable wrapper.
Use instance/context-local gates for review; never change process environment or
shared config between foreground and background tasks. Matching parent tool
schemas does not authorize dispatch of additional tools. Memory/skill reads must
also resolve to the correct context. The model cannot choose roots, tenants,
contexts or provenance.

## Knowledge partitioning

`context_ref` is an internal storage token derived from trusted tenant/workspace/
Agent/work-context identity. It is neither a path nor an authorization credential.
Each context has a separate MemoryStore and skill overlay. System/packaged skills
remain read-only. The learned-skill index adds only the current overlay and never
writes back into the global catalog.

Bind MemoryStore, skill lookup/read/dispatch and pending storage to the same
context through task-local resolution. Do not replace the entire HERMES_HOME and
accidentally select different config, persona, credentials or session databases.
Never mutate `os.environ` to select profile/context in the multithreaded runtime.

Foreground work, review, Skill Doctor, the Skills UI, discovery and snapshot/export
consumers must understand overlays and share locks before admitting that context.
If any consumer cannot preserve isolation, keep the context unavailable; do not
fall back to profile-wide memory. Preserve legacy profile knowledge without
inferring Personal/Organization ownership from content or copying it into every
context. Moving legacy knowledge requires separate owner review, outside automatic
learning. An Agent without safe read partitioning must report unavailable.

These are extensions to implement and verify, not existing native capabilities.
Enable Organization contexts only when Control supplies sufficiently trusted
claims and eligibility. Personal support does not establish Organization V1
acceptance.

## Lifecycle, concurrency and cancellation

- Registry keys include scope and review ID. Allow at most one running review
  per Agent and one deferred trigger. Coalesce duplicate triggers by source
  high-water mark.
- Never grow an unbounded queue. Deferred triggers contain no raw transcript;
  obtain a newly authorized snapshot at execution. Reviews and delegated children
  cannot schedule further reviews.
- Each review has an independent lease, not tied to the parent AIAgent or chat DB.
  Include it in idle, update, rebalance and deletion admission.
- A new turn for the same Agent cancels the previous review. A model call may
  remain in flight, but generation/fencing tokens block stale worker commits.
  Keep the lease until the worker ends. Never join under a lock that blocks chat.
- Chat stop cancels source-linked review. Disable, context revocation and deletion
  fence workers and invalidate stale commit authority. Shutdown uses bounded drain
  followed by a recovery marker.
- Maintenance rejects new admission; admitted work follows the existing activity
  contract. Never cancel review merely to satisfy a maintenance deadline.
- Lock mutations by Agent/context, with Agent-level inventory/config locks where
  needed. Use fixed order Agent → context → operation for all writers. Never hold
  mutation locks across model calls, evaluation or human waiting.

Before apply/Undo, recheck ownership/membership, feature enablement for apply,
policy revision, scope, busy state, fence, baseline and backup under the lock.
Return `409` for busy state; there is no force option. Reads return consistent
snapshots, never partially staged trees.

## Transactions, Undo and recovery

A proposal affects one subsystem and may span several files. Memory can include
both MEMORY and USER. Skills can include SKILL.md, references and allowlisted
provenance/index metadata. Every affected file has before/after digests, existence
and metadata in the manifest.

Commit: revalidate → save and fsync the complete snapshot → journal `applying` →
atomic publication and manifest verification → durable `applied`/history receipt.
Pending helpers write only within transaction/staging boundaries; never invoke a
live write and take the snapshot afterward. Per-file atomic rename does not make
a multi-file operation atomic: use generation publication or a recovery journal
with read/write fencing. Reuse FT0004 only after proving complete manifest support;
do not claim the current core already supports reference files.

After a crash in `applying`/`undoing`, block new scope mutations/reads while state
is inconsistent. Reconcile the journal, idempotently finish or restore the
baseline, and verify digests. Unrecoverable failure becomes `recovery_required`
with an observable lease/fence. Recovery does not call an LLM or automatically
apply pending proposals after restart.

Undo compares the live tree against the post-apply manifest. If a user, Doctor or
later learning operation changed it, return conflict without overwriting. Snapshot
before Undo to recover interrupted Undo. Successful Undo preserves the original
record and appends `undone`; do not relearn the same candidate/source automatically.
Restoring an undone change requires a new proposal.

## Models, tokens and cost

Default to the live run's model and preserve native prefix-cache opportunities.
Resolve explicit models through the authorized Router catalog. Never store provider
keys in Learning settings or switch payer/model when unavailable. Source snapshots
must exclude prohibited material even when native full-history replay would help
cache reuse.

Reviews need independent usage collectors and durable receipts with
`task=background_review`, not a closed parent DB. Router accounting headers must
retain the correct principal/context/payer through child guards, coordinators and
smart routing; verify the actual outbound transport. ContextVar propagation alone
does not prove correct billing. Local usage distinguishes estimated/observed and
reconciliation states; Router remains billing authority.

Reserve token allowance before every call and stop at the budget limit. Quality
evaluation shares that budget. Native review allows at most 16 iterations; the
adapter may reduce it or impose additional bounds. Unknown USD cost is `null`,
not zero. If a route/model cannot enforce the configured cap, do not admit
Automatic. Never promise free cache reuse.

## Rollout and compatibility

Do not change foreground memory/skills approval flags. Proposed availability flag
`FT_ENABLE_SELF_LEARNING` defaults on once stable, while Agent `enabled=false`
remains the product default. Backend capabilities report readiness per context
and for Automatic; the UI cannot infer readiness from the flag alone.

On upgrade, missing settings mean disabled and unmanaged native review stays
blocked. Do not import old pending records into Learning Inbox without source,
digest and context evidence. Downgrading to an adapter-unaware Runtime must keep
native review disabled; removing the adapter is not knowledge recovery. Mixed-
version UIs hide or make unsupported capabilities read-only and never send new
DTOs to legacy routes.
