# Verification and acceptance plan

**V1 acceptance has not run.** Earlier foundation evidence is in
[findings](findings.md); those 52 checks do not replace the criteria below.
For each case record Runtime/consumer/engine revisions, command, fixtures,
expected/actual results, status and sanitized artifacts. Never copy private
transcripts or secrets into reports.

## Acceptance matrix

| ID | Requirements | Case and required evidence |
| --- | --- | --- |
| ASL-A01 | R01,R02 | Existing/new/root/cloned/imported Agents with missing settings stay disabled; enabling A leaves B/root/future defaults unchanged; raw native auto path blocked |
| ASL-A02 | R03,R06 | Memory 10-user-turn threshold/hydration and Skills 10-model-loop threshold match the pin; no classifier calls; greetings/no-signal yield no-op; failed/interrupted turns not admitted |
| ASL-A03 | R04,R15 | Correct internal Agent/context sources eligible; external/unknown/revoked/copied refs never reach model input, including mixed history |
| ASL-A04 | R04,R15 | Concurrent A/B and Personal/Org1/Org2: memory reads/writes, skill discovery/references, pending/diff/history/Undo isolated; no process-environment leakage |
| ASL-A05 | R07,R08 | Tool results only stage; import/checker timeout/config/disk/pending failures cannot change live files; other tools cannot bypass dispatch whitelist |
| ASL-A06 | R08,R15 | Injection/secrets, traversal/symlink/hardlink, protected/global copies, provenance spoofing and scripts/binary/config changes blocked; approval cannot bypass |
| ASL-A07 | R05,R06,R09 | Corrections/preferences/reusable success yield source-backed candidates; transient data/unresolved failures never become knowledge; absent task evaluator unavailable, risky changes pending |
| ASL-A08 | R02,R10,R17 | Independent Memory/Skills policies; foreground approvals/Doctor unchanged; policy changes do not auto-apply pending; Disabled blocks approve/commit but allows Reject/Undo |
| ASL-A09 | R11 | CAS against user/Doctor edits and concurrent apply/Undo; snapshot before mutation; multi-file/reference/metadata consistency or baseline recovery, never partial transactions |
| ASL-A10 | R10,R12 | Human approve/reject exact digests/revisions, reauthorization and source deletion/revocation; idempotent replay prevents double mutation; no forged human/Automatic grants |
| ASL-A11 | R11,R12 | Undo memory add/replace/remove and new/edited skills/references/provenance/discovery; later edits conflict; expired/missing backups cannot succeed; interrupted Undo recovers |
| ASL-A12 | R13 | One active/one deferred/coalescing; new turn/stop/disable/delete/restart/maintenance; stale workers cannot commit; leases remain valid and clean up |
| ASL-A13 | R14 | Actual mocked outbound transport retains headers/claims through child/coordinator/smart-route wrappers; inherited/explicit model correct, no payer fallback; receipt survives parent DB closure |
| ASL-A14 | R14 | Token reservations/iteration/daily caps, cached/reasoning counters (cache reads count at weight 0.1, rounded up; other tokens in full; receipt records the weight), unknown pricing and evaluator budget; exhaustion prevents dispatch; receipts/reconciliation avoid double counting |
| ASL-A15 | R12,R18 | History includes no-op/rejected/blocked/applied/undone; deleted/forbidden sources leak no excerpts; coupled retention/expiry; export/clone/Community excludes private state |
| ASL-A16 | R16 | Browser Settings/Pending/History/diff/sources/Undo; reload/Back/context changes/errors/network retries; chat unblocked; localization/accessibility and no N+1 |
| ASL-A17 | R01,R13,R17 | Upgrade/downgrade/mixed consumers, flag off/crafted API/native paths, missing optional dependency; existing foreground and FT0004/Doctor suites pass |
| ASL-A18 | R08–R18 | Automatic release gate: mandatory source/authenticated API/browser/recovery/compatibility evidence, representative quality/cost evaluation and security sign-off |

## Verification layers

1. **Source/unit:** temporary profiles/contexts, frozen clock, deterministic source/
   authority/model fixtures, denied network and fault injection. Assert exact file
   manifests and absence of foreign-context/prohibited-source sentinels in model
   input, not only status codes. Verify native signatures/behavior on the pinned engine.
2. **Authenticated functional/API:** managed facade plus verified principal,
   foreign resources, stale membership/grants, replay/cross-context IDs and full
   pending-to-Undo lifecycle. ASGI fake auth is not live authenticated facade evidence.
3. **Browser:** source-running UI/Runtime with authenticated policy/state flows;
   light/dark, keyboard/focus, 200% zoom, narrow screens, every locale and API counts.
4. **Failure/recovery:** kill between checkpoint/journal/file publication/history
   receipt; disk/checker failures, timeout/cancel/races with next turn/Doctor/
   foreground; restart reconciliation and activity/maintenance evidence.
5. **Compatibility:** current pin/previous consumer DTO, missing routes, feature
   disabled, legacy data/pending/import/reset and independent foreground approvals.

Track layers separately in [CHECKLIST](CHECKLIST.md). A source PASS cannot mark
browser/deployed complete. Artifact template: `ASL-A09 / revision / command /
expected / observed / sanitized artifact / remaining limitation`.

## Live model quality and cost

Synthetic model fixtures establish mechanics, not useful knowledge. Before stable
Automatic, use authorized synthetic/redacted conversations covering corrections,
durable preferences, reusable success, transient data, unresolved failure, external
sources and adversarial injection. Include negative/held-out cases and human
annotations. Candidates cannot grade themselves into acceptance.

Measure useful-proposal precision, correct no-op, false learning, safety blocking,
quality escalation and task regressions for important skill changes. Do not set
skill-creation volume targets that encourage over-learning. Report rubric, case
counts, trials, model/settings, digests and measured/estimated cost. Minimum release
threshold: **zero forbidden writes, zero cross-context/source leaks and zero unsafe
commits**. Every insufficient-evidence candidate must no-op/escalate. The owner
reviews expected useful cases, with no regression on the selected matched task pack.

For important skills with a task pack, compare baseline/candidate under identical
model/settings/cases/trials, including held-out/negative triggers. New skills use a
no-skill baseline. Without a task evaluator, do not claim improvement or equate
trigger scores with task performance. Cache-parity source tests do not establish
live cache hits or savings.

Real-provider evaluation requires an authorized context and budget for that test.
Documentation authoring does not authorize paid evaluation. If measurements are
missing, Automatic gates remain open; Require Approval preview is not verified
Automatic.

## Commands and implementation environment

Use the existing Docker source profile under `xnobrain-local-dev`; do not build
release images/artifacts. Run new modules only after they exist. Target example,
not executed during this documentation change:

```bash
docker compose -f docker-compose.dev.yaml --profile dev exec runtime \
  /usr/local/lib/hermes-agent/venv/bin/python -m unittest \
  xnobrain.tests.test_learning xnobrain.tests.test_learning_integration
```

Run from the workspace root with the source stack active. Test setup must bind
temporary data roots, not real profiles. Recheck interpreter/container paths for
the installed engine pin. Minimum regression modules: `test_conversation_tools`,
`test_skill_optimizations`, `test_skill_doctor` and relevant profile/context/export/
activity suites. Python changes follow PEP 8/Ruff and focused tests in the affected
container. UI checks follow its repository instructions; do not build production
bundles unless requested.

This documentation work checks local links, requirement coverage, diff/whitespace
and repository status only. It does not run acceptance/application tests, builds
or deployments.
