# Implementation plan

**All tasks below remain unimplemented**, except foundation verification recorded
in [findings](findings.md). Proposed documents/APIs are not existing source.
Read [AGENTS.md](../../AGENTS.md), applicable rules and layer-specific skills before
coding. Do not use OpenCode, following the user's current instruction.

## Order and delivery gates

| Task | Required output | Dependencies / exit gate |
| --- | --- | --- |
| ASL-T01 | Pinned compatibility probes and unmanaged native auto-review suppression | Actual spawn/tool/context/usage seams work on the installed pin |
| ASL-T02 | Learning settings/models/authority/capabilities and storage migration | R01/R02; missing/import/clone disabled; foreground approval unchanged |
| ASL-T03 | Context knowledge resolver, source eligibility and discovery isolation | No cross-context reads/writes; no inferred legacy ownership; external sources excluded |
| ASL-T04 | Registry/leases/fences/admission/cancel and bounded trigger coalescing | Stop/delete/new turn/restart/maintenance leave no orphan writer |
| ASL-T05 | Review staging adapter, source refs, code safety and risk checks | No mutation before durable candidate; all errors fail closed |
| ASL-T06 | Model routing/token reservation/independent usage receipts | Correct transport headers/payer, independent of parent DB |
| ASL-T07 | FT0004-based commit core extended for Memory/reference manifests | Shared locks/CAS/snapshots/recovery; existing human API guards preserved |
| ASL-T08 | History/source APIs, Require Approval, Reject, Undo/retention/export | Durable receipts, scoped diffs, conflict-safe Undo, no secret leaks |
| ASL-T09 | Learning UI in sibling UI repository against the contract | Settings/Pending/History, locales, accessible routes/states and capability gates |
| ASL-T10 | Automatic policy authorization and quality escalation | T01–T08 accepted; no forged human approvals; correct risk fallback |
| ASL-T11 | Complete acceptance and mixed-version/operations handoff | A01–A18 evidence before enabling Automatic as the first-opt-in default |

T07 may be prepared before T06, but do not enable production mutations before
routing, budget and lifecycle gates pass. Preview Require Approval also requires
safety, isolation and transaction gates; it cannot bypass them. Expensive quality
evaluators are not required for every candidate. Unsupported evaluation reports
unavailable and escalates to human review if safety passes.

## Proposed new Runtime files

```text
xnobrain/models/learning.py
xnobrain/routes/learning.py
xnobrain/handlers/operations/learning.py
xnobrain/services/learning.py
xnobrain/repositories/learning.py
xnobrain/integrations/learning.py
xnobrain/tests/test_learning.py
xnobrain/tests/test_learning_integration.py
```

Split helpers only when actual workflows require them. Keep the `learning` service
group, not a generic framework. Tests may split by repository/policy/transaction
as needed; never move business rules into composition modules.

## Existing seams to inspect and update narrowly

| Area | Existing source | Required work |
| --- | --- | --- |
| Route composition | `xnobrain/routes/setup.py`, definitions/models exports | Additive registration, typed DTOs, existing envelope |
| Service/repository composition | `xnobrain/services/platform.py`, repository facade | Inject owning services/stores without rules |
| Feature availability | `xnobrain/feature_flags.py` | Stable flag default on; per-Agent opt-in remains false; gate crafted calls |
| Agent lifecycle/settings | `integrations/agent_profiles.py`, `services/agents.py`, `models/agents.py` | Disabled defaults, clone/import/reset, scoped settings and deletion |
| Conversation source/context | `models/conversations.py`, context service, `docs/contracts/conversation-ownership-v1.md` | Source IDs/immutable binding, current grants and trusted audience classification |
| Native parent/children | `integrations/conversation_runner.py`, `conversation_stream.py` | Admission seam, dispatch gates and context/header composition; preserve foreground |
| Activity/maintenance | Conversation-run service and Runtime update/rebalance admission | Review leases and mutation fences use existing mechanisms |
| Skills/discovery | `integrations/agent_skills.py` | Context overlay, managed provenance and protection of global copies |
| Apply/evaluation/Undo | `services/skill_optimizations.py`, related repository/models | Reuse core; extend memory/reference manifests and separate policy authority |
| Skill Doctor | `services/skill_doctor.py` | Consume shared core without changing UX/approval/evaluation semantics |
| Bundles/snapshots | Existing export/clone/community serializers | Exclude private learning state and prevent enabled/grant inheritance |
| Analytics/usage | Existing usage adapter/Router accounting | Independent durable task receipts without double counting |

Trace actual module names before edits; this table is not an API list to invoke
blindly. Do not copy upstream engine code into Runtime or change pins to avoid tests.

## Consumer handoff, outside this documentation change

- **UI:** typed client, mappers, hook/state; Agent Learning tab following
  [UI layout](ui-layout.md), capability negotiation and every existing locale.
- **Control/private facade:** management/read authority, current membership/context/
  audience/payer claims and correct Agent routing. No content storage in Control.
- **Router:** retain the existing protocol; verify accounting and explicit/inherited
  models. Propose a new contract only if tests demonstrate a gap.
- **Release:** update compatibility only after versions/pins are known, under an
  explicit release task. This package does not authorize deployment.

## Mutation ordering and FT0004

Extract reusable commit/checkpoint/recovery primitives from human-only orchestration
where needed. Existing `approve()`/`apply()` continue requiring verified humans.
The Learning Adapter receives an internal `automatic_policy` authorization decision
with service-generated scope/digest/policy grant. Never introduce public
`skip_approval=true` or forge a `subject`.

Define a native-pending materialization adapter; never replay substring edits after
baseline drift. FT0004's current custom-skill/SKILL.md support does not establish
multi-file reference/memory support: add tests, manifests and crash recovery first.
Native curator backups do not replace Learning Undo. Shared locks cover Doctor and
foreground writes to the same knowledge namespace. If any writer is outside that
coordination, keep the capability closed.

## Definition of Done and rollout

1. Stable contracts/models/tests agree with documentation and all consumers are ready.
2. [Validation](validation.md) includes source, authenticated API, browser,
   failure/recovery and compatibility evidence. Measure quality/cost separately;
   unit passes do not establish improvement.
3. Update `docs/api.md`, architecture/development and checklists to actual status.
   Do not mark deployed when only source-tested.
4. Preview: Require Approval only, for Agents explicitly selected by the user.
   Stable after gates: Automatic defaults on first opt-in, without upgrading
   existing policies or enabling any Agent automatically.
5. Operators can pause admission, inspect active leases/recovery and resolve
   conflicts without private content in logs. No force apply/Undo.

Run focused source tests in development containers under the workspace workflow.
Do not build release binaries/images or production UI bundles during ordinary
development. Do not add tests merely mirroring document text. During implementation,
select meaningful cases from [validation](validation.md) and report actual commands
and results.
