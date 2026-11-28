# Auto Self-learning V1 — delivery checklist

Date: 2026-11-27. **Documentation complete; implementation/acceptance open.**
`[x]` applies only to the scope/layer supported by evidence. Source-tested does not
mean deployed. Acceptance: [validation](validation.md).
Tasks: [implementation](implementation.md).

## Documentation and foundation

- [x] User specification mapped to R01–R18; latest policy explicitly supersedes the earlier recommendation.
- [x] Indexed requirements/architecture/contract/security/UI/implementation/validation/runbook package.
- [x] Findings record verified engine pin/native primitives, 52 passing foundation checks and explicit limitations.
- [x] Documentation checks: valid local links, R01–R18 acceptance mapping, clean `git diff --check`; no application tests run.
- [ ] Relevant probes promoted into maintained Runtime source tests on the current pin (T01).
- [ ] Runtime adapter, APIs and context-local knowledge implemented.
- [ ] UI/Control/Router consumer compatibility demonstrated.
- [ ] Automatic safety/quality gates signed off; Automatic enabled as first-opt-in default.
- [ ] Remote deployment explicitly requested and separately evidenced, outside this documentation task.

## Acceptance by layer

`Open` means not accepted. `N/A` requires a reason and reviewer; never omit a column.

| Acceptance | Task | Source/unit | Authenticated functional/API | Browser | Failure/recovery | Compatibility |
| --- | --- | --- | --- | --- | --- | --- |
| A01 defaults/opt-in | T01,T02 | Open | Open | Open | Open | Open |
| A02 cadence/no-op | T01,T04,T05 | Partial: T04 no-op/coalescing registry unit-tested; threshold/finalizer cadence (T01/T05) open | Open | Open | Open | Open |
| A03 source eligibility | T03,T05 | Partial: T05 unit-tested (external/unknown audience, incomplete chain, non-completed run excluded before and after review); trusted audience producer (T03) open | Open | Open | Open | Open |
| A04 Agent/context isolation | T03,T07 | Open | Open | Open | Open | Open |
| A05 staging/fail-closed | T05,T07 | Partial: T05 unit-tested (review runs on staging copy, live files untouched, fence mid-review publishes nothing, missing runner fails closed); apply/recovery (T07) open | Open | Open | Open | Open |
| A06 safety/protected targets | T03,T05 | Partial: T05 unit-tested (secret, injection, protected targets, scanner-unavailable -> human review, skills blocked) | Open | Open | Open | Open |
| A07 evidence/risk/quality | T05,T10 | Partial: T05 unit-tested (risk low/medium/high, checks, quality unavailable); T10 escalation open | Open | Open | Open | Open |
| A08 independent policies | T02,T08,T10 | Open | Open | Open | Open | Open |
| A09 transactions/CAS | T07 | Partial: T07 unit-tested (baseline CAS conflict without write, snapshot before write, atomic replace, applied manifest + digest, shared Hermes MemoryStore flock + FT0004 writer lock, crash mid-publication rolled back / completed at startup, protected/global/user skills rejected at commit, unavailable/failed safety blocks even a human, Automatic needs fence); real skill staging (T05 still rejects skills), mixed foreground+Doctor races beyond the lock stack and APIs (T08) open | Open | Open | Open | Open |
| A10 review authorization | T08,T10 | Partial: T08 HTTP-unit-tested (only the verified owner of that Agent and context can read/approve/reject/undo; stranger, unsigned and other-context denied; stale revision/digest 409; idempotent replay without double apply; failed check 403 persisted blocked, unavailable 503); Automatic-policy authorization (T10) open | Open | Open | Open | Open |
| A11 Undo | T07,T08 | Partial: T07 service primitive unit-tested (CAS on applied manifest digest, conflict when live changed, pre-Undo snapshot, interrupted Undo recovered, expiry); T08 HTTP-unit-tested (Undo route, conflict persisted and retryable, expired 410, idempotent replay, history events) | Open | Open | Open | Open |
| A12 lifecycle | T04 | Partial: unit-tested (stop/new turn/disable/delete/restart/maintenance, fence, lease); no review worker exists yet | Open | Open | Open | Open |
| A13 routing/usage | T06 | Partial: T06 unit-tested with stub transport (Agent model, Router key/payer and X-GoRouter headers as a foreground run, no payer fallback, one durable receipt outside the conversation DB, written/settled on success, failure and cancel); child/coordinator/smart-route wrappers, blend model names and real Router transport open | Open | Open | Open | Open |
| A14 budget | T06,T10 | Partial: T06 unit-tested (reservation vs per-review/daily caps, iteration bound, budget_exhausted, budget_enforcement_unavailable for unknown bounds/price/payer, settle replaces reservation without double counting; cache reads weighted 0.1 rounded up with the weight on the receipt; organization contexts require an organization-owned Runtime with `organization_workspace_required` otherwise and a verified `owner`/`admin` role); USD caps, evaluator budget and cached/reasoning reconciliation against Router open | Open | Open | Open | Open |
| A15 history/privacy/retention | T08 | Partial: T08 unit-tested (history events and cursor pagination, no content in lists, source availability deleted/forbidden/unavailable, pending expiry and payload/record pruning at startup and lazily, export/clone/import exclusion of `.xnobrain/learning`, Agent delete); real bundle export/import round trip and backup verification open | Open | Open | Open | Open |
| A16 Learning UI | T09 | Open | Open | Open | Open | Open |
| A17 rollout/regression | T01–T11 | Open | Open | Open | Open | Open |
| A18 Automatic release gate | T11 | Open | Open | Open | Open | Open |

## Release blockers and dependency gates

- [ ] T01: safe native spawn/staging/dispatch/source-filter seams enforced without a core fork.
- [ ] T03: context-local reads/discovery/writes across foreground/review/Doctor; no leaking legacy fallback.
- [ ] T03: trusted internal/external audience classification from the correct authority, not role/platform inference.
- [ ] T05: mandatory secret/injection/skill-scanner coverage, versions and fail-closed behavior.
- [ ] T06: child-wrapper composition, Router outbound accounting, independent durable usage and enforceable caps.
- [ ] T07: FT0004 Memory/reference manifests, shared writer locks and crash-safe recovery.
- [ ] T08: export/import/clone/delete/retention exclusions implemented and unit-tested; end-to-end bundle round trip and backup verification still open.
- [ ] T10: internal Automatic authorization without bypassing FT0004 human APIs.
- [ ] T11: representative quality/cost evidence; missing task evaluators reflected as pending/unavailable.

## Open dependencies, not blockers to documentation completion

| Dependency | Owner / resolution |
| --- | --- |
| Javis repository/commit/license not supplied | No V1 dependency on Javis; inspect/reuse only after source and license verification |
| Native context-injection/spawn seams not fully compatibility-tested | Runtime T01/T03; capability unavailable if safe enforcement is impossible |
| Trusted audience producer not finalized in code | Control/channel adapter plus Runtime T03; unknown remains ineligible |
| Context overlays and FT0004 extensions absent | Runtime T03/T07; isolation/Undo cannot be marked complete |
| Initial token ceilings not benchmarked | Runtime T06/T11; reduce caps during preview and measure before stable |

Completing Runtime documentation does not require allocating a new feature ID or
changing the canonical workspace registry. At cross-repository delivery, update
that registry/master checklist under a separately allocated ID; do not collide
with FT0015.
