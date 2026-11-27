# Foundation verification — 2026-11-27

**Evidence from the verification preceding this documentation package; tests were
not rerun while authoring it.** Auto Self-learning V1 is not implemented. Source
line numbers can change; recheck the installed pin and signatures before coding.

## Observed environment and results

- Dev container `xnobrain-runtime-1` contains the engine at
  `/usr/local/lib/hermes-agent`. The host lacks the `.tools/hermes-agent` checkout
  described by some older guides.
- Engine HEAD: `df4b65147d7ddd74dd449f9067aabbca5aef0ec7`, matching
  [Dockerfile.backend](../../Dockerfile.backend) and
  [scripts/install-linux.sh](../../scripts/install-linux.sh) during verification.
  The recipe names `v2026.8.16`; mutable tag `latest` is not deployment evidence.
- 34 native test functions through a unittest harness plus four synthetic checks
  yielded 38 passes. Another 14 existing Runtime tests passed: **52 total**.
  These are not 52 V1 acceptance tests.
- Standard native pytest could not run because the interpreter lacked `pytest`.
  No dependency was installed; that suite was not reported as passed.

## Engine facts and gaps

Paths starting with `agent/`, `tools/`, `run_agent.py` and `hermes_state.py` below
refer to the engine checkout inside the container, not new Runtime source files.

| Capability | Inspected evidence | V1 implication |
| --- | --- | --- |
| Memory cadence | `agent/agent_init.py:1744,1759`; `agent/turn_context.py:654,705` | Default 10 user turns; history hydrates the counter for new AIAgent instances |
| Skill cadence | `agent/agent_init.py:1860`; `agent/conversation_loop.py:1897` | Default 10 model loops; cross-instance hydration was not found |
| Finalizer | `agent/turn_finalizer.py:770-803` | Spawns after final response; a synthetic check confirmed native spawning can occur with `failed=True` |
| Automatic gate | `agent/background_review.py:72-123`; `run_agent.py:1803-1858` | Native default enabled/fail-open; explicit focus can bypass the automatic gate |
| Review budget/model | `agent/background_review.py:48,125-196,245-405` | 16 iterations, inherited or auxiliary model, no preliminary classifier |
| Child/tool dispatch | `agent/background_review.py:1021-1189` | Memory/skills whitelist; uses parent MemoryStore, not external memory plugins |
| Context propagation | `tools/thread_context.py:65-135` | Profile/accounting ContextVars cross threads; no automatic work-context isolation |
| Usage | `agent/background_review.py:750-813,1193-1205`; `hermes_state.py:7678` | Auxiliary usage primitive exists, but a closed parent DB can lose the receipt |
| Pending | `tools/write_approval.py:74-153,207-309` | Stage/apply/discard exist; source/run/context/baseline are missing, with some best-effort/fail-open paths |
| Skill protection | `tools/skill_manager_tool.py:300-430` | Protects bundled/global/external/user-owned skills; adoption needs explicit ownership |
| Native rollback | `agent/curator.py:1552`; `hermes_cli/curator.py:512-600` | Curator backup/rollback exists; it is not V1 Memory-plus-skill transaction Undo |

## Runtime seams requiring work

- [conversation_runner.py](../../xnobrain/integrations/conversation_runner.py),
  `970-1081`, `1482-1546`, `1699-1713`, `1786-1794`: constructs/scopes the parent,
  calls native execution, then cleans up and closes the DB. Review can outlive
  its parent and needs an independent registry/lease.
- The same file at `671-739`, `817-859`, `1072-1081`: child wrappers risk replacing
  earlier append behavior. This is a source-level concern, not proof of missing
  outbound Router headers. Verify routing with transport tests.
- [conversation_stream.py](../../xnobrain/integrations/conversation_stream.py),
  `552-665`: connects foreground pending approval; it is not a background Learning
  Inbox.
- [Profile template](../../runtime/profile-templates/config.yaml) and
  [agent_profiles.py](../../xnobrain/integrations/agent_profiles.py): approval defaults
  are false and there is no self-learning disabled gate. Individual user config
  was not inspected; this does not establish that all Agents learn or have written.
- [agent_skills.py](../../xnobrain/integrations/agent_skills.py): global catalog copies
  and native provenance require alignment. A profile-local copy is not inherently
  writable by learning.
- [skill_optimizations.py](../../xnobrain/services/skill_optimizations.py): `_profile`,
  `_skill`, `approve`, `apply` and `rollback` provide custom-only guards, human
  approval, digests, checkpoints and recovery. They do not currently provide
  Automatic, context-local overlays or arbitrary reference manifests unchanged.
- [skill_doctor.py](../../xnobrain/services/skill_doctor.py) reuses FT0004. Preserve
  that engine. [FT0004](../../../docs/features/FT0004_skill_intelligence.md) is a
  workspace reference; this package does not edit its external authority documents.

## Checks already executed

Verification harness: `/tmp/hermes_learning_verification.py`, a temporary artifact,
not a version-controlled dependency. It used temporary HOME/HERMES_HOME, removed
credentials/service environment from subprocesses, blocked socket connections and
cleaned test data.

```bash
docker exec -i -w /usr/local/lib/hermes-agent xnobrain-runtime-1 \
  /usr/local/lib/hermes-agent/venv/bin/python - < /tmp/hermes_learning_verification.py
```

38 tests passed in 1.368s: 34 native functions covering background review, cost
controls, toolset restrictions, summaries and cache parity, plus profile pending/
apply isolation, SQLite auxiliary usage/closed-DB best effort, thread context
propagation and native failed-turn spawning. “stop after capturing …” warnings
were intentional stubs preventing model calls.

14 tests passed in 3.638s from `xnobrain.tests.test_conversation_tools`,
`xnobrain.tests.test_skill_optimizations` and `xnobrain.tests.test_skill_doctor`,
inside the container with temporary HOME/HERMES_HOME/DATA_DIR and blocked sockets.
They cover existing authorization, consent, evaluation/approval/apply/rollback and
idempotency behavior.

The temporary harness is not a maintained suite. The first delivery task must
promote relevant probes into reviewed source tests. Earlier subset runs are not
counted again.

## Limitations and conclusion

Live providers, knowledge quality, cache hits/cost, end-to-end Router billing,
browser flows, crash/restart and concurrent Agent/context isolation remain
unverified. No full suite or `make check`, build, deployment, restart or Agent-data
mutation was performed. Javis OS source/commit/license has not been verified;
checker names in the input specification do not establish existing integration.

The native engine is reusable. Available evidence does not require a core fork.
The adapter and gates still need implementation; 52 foundation checks do not make
V1 production-ready. The earlier “Supervised on first enablement” recommendation
is superseded by the [latest input decisions](README.md#input-decisions): Automatic
becomes the default only after safety gates pass.
