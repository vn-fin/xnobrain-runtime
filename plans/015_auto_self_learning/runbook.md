# Operations, rollout and recovery

**Target runbook; Learning administration commands are not implemented.** Use APIs/
operator hooks only after source implementation and acceptance. Do not manually
edit pending/checkpoint files or substitute native curator rollback for Learning Undo.

## Enablement and disablement

Before rollout, verify engine pin, capabilities, storage permissions/disk budget,
context resolver, source audience, Router accounting and recovery probes. Deploy
compatible consumers before advertising capability. Every Agent/context defaults
disabled; never backfill opt-in. Preview offers Require Approval only after safety
gates. Stable enables Automatic as the first-opt-in default only after A18 and
preserves existing policies.

User disablement stops admission, cancels/fences workers and blocks pending commits.
It preserves history/checkpoints and allows authorized Reject/Undo. Availability
flag off blocks admission/crafted apply; internal lifecycle/recovery must remain
operational for safe cleanup. Emergency pause cannot discard journals or release
leases while workers may still write. Version rollback does not Undo knowledge.

## Triage

| Symptom | Metadata checks / action |
| --- | --- |
| No new knowledge | Check enabled/subsystem/capability/context eligibility, trigger units and no-op/skip/budget outcomes; do not force classifier calls |
| Pending cannot approve | Check current authority, enabled policy, checks/digests, source availability, baseline and active writers |
| Automatic escalates to pending | Inspect risk/quality reasons; never bypass safety or silently increase budget |
| Review outlives chat | Inspect independent registry/lease and cancellation; chat completion is not review completion |
| Usage missing after chat | Inspect independent receipt/reconciliation, parent DB lifetime and Router receipt; never fill unknown cost with zero |
| Undo conflicts | Post-image changed; retain checkpoint and review later edits, without force restore |
| Full disk/snapshot failure | Pause mutation, preserve active journals/checkpoints, prune only expired data under policy, then retry |
| Recovery required | Fence scope, reconcile journal/manifest with tested idempotent recovery; do not repeat the LLM call |
| Revoked membership/grant | Stop work and invalidate commit authority; do not expose content through another context for convenience |

Logs contain only safe IDs/status/check codes/counts. Private diffs require an
authorized API. Never enable prompt/provider-body logging for debugging or copy
raw candidates/memory into tickets/Control audit. Distinguish actual and estimated
cost in reports.

## Restart, maintenance and deletion

On restart, inspect journals before admitting reads/writes in interrupted scopes.
Recover or finish the exact manifest. Previously queued/running reviews become
terminal with an explicit reason; do not automatically repeat model calls or apply
pending proposals. Reconcile usage by receipt ID without duplicate local charges.

Maintenance/rebalance/update uses existing activity leases and gates. Do not stop
workers merely to satisfy a drain deadline; admitted work and authorized
descendants follow the Runtime activity contract. A workspace is not idle while
review runs or a commit needs recovery. Agent/context deletion proceeds fence →
cancel/drain → recover/confirm terminal → authorized cleanup of knowledge, pending,
history and backups. Never delete a profile while a worker can republish files.

## Retention, backups and restoration

The default design retains details for 90 days, not unlimited Undo. Pruning cannot
remove backups for pending/Undo-valid/recovering proposals. After expiry, API/UI
must report it; old receipts cannot become new operations. Learning integrity
snapshots are mandatory and independent of workspace file-restore-point opt-in.

Private operational backups follow workspace policy; export/Community/clone are
not Learning backups. Full Runtime-data restoration must preserve compatible
settings, generations/journals, usage receipts and manifests. Verify scope/owner
and current authority before admission. Never restore enabled state/grants into a
clone or new tenant. Manual MEMORY.md edits cannot be reported as successful Undo.

## Rollout completion evidence

Record version/pin, affected context classes, capability states, A01–A18 evidence,
unavailable features and safe metrics. Mark deployed only after separately
requested deployment and actual live checks. The 2026-11-27 documentation package
performs no rollout, paid evaluation or Agent-data mutation.
