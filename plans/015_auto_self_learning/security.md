# Security and privacy review — design

**Not security-verified.** Complete these gates before Automatic. Require Approval
also cannot bypass isolation, staging, safety or snapshots. Scope:
[specification](README.md) and
[contract](../../docs/contracts/agent-learning-v1.md).

## Assets and trust boundaries

Assets include persistent knowledge influencing future prompts, private
conversations, candidates/backups, policy grants, Router workload identity, usage
and review authority. Actors include authorized owners/managers, revoked users,
external customers, malicious tool/web/file content and models/background workers
using stale snapshots. Review models and all transcript/tool output are untrusted;
browser approval payloads are not authority. Boundaries include browser → Control
→ Runtime; foreground → worker; profile/context A → B; staged candidate → live
store; Runtime → Router/telemetry/export.

## Mandatory code gates

Run checks before staging sensitive content and before every commit. Sanitized
`blocked` metadata may be retained; never retain a secret payload merely to show
its diff.

| Gate | Reuse / extension | Failure behavior |
| --- | --- | --- |
| Scope/source | Verified owner, immutable context, internal audience and current access | Missing provenance or external-customer source blocks |
| Target/path | Hermes format/limits plus Runtime allowlist/canonical confinement | Traversal, symlink, hardlink alias or unexpected target blocks |
| Injection | Hermes `threat_patterns.py` for memory and corresponding skill checks | Match/checker error prevents commit |
| Skill content | Hermes `skills_guard.py` through a mandatory wrapper | Native disabled/fail-open never counts as pass; errors mean unavailable/block |
| Secrets | Extend deterministic scanning without another LLM | API key/token/password/private-key/credential patterns block |
| Ownership | Native provenance plus XNO global/packaged/protected/custom rules | Missing or self-declared management markers block |
| Version | Baseline/candidate/source/check/policy digests and CAS | Stale state conflicts; no automatic merge |
| Snapshot | Durable manifest/checkpoint/recovery receipt | Write failure/full disk prevents mutation |
| Budget/authority | Current grant, payer, lease and mutation fence | Revoked/expired/unknown state pauses or blocks |

Reusing a library does not mean reusing its default policy. Verify signatures,
coverage, failure modes and licenses during implementation. Foundation findings
do not cover every scanner branch. Version every checker in records and include
negative fixtures. Pattern matching cannot prove detection of every injection or
secret; server-side tool/target restrictions remain mandatory.

Secret-scanner fixtures must cover vendor prefixes, PEM/private keys, authorization
bearers, password/token assignments, credential-bearing URLs and bounded entropy
heuristics. Keep placeholder allowlists narrow, such as `YOUR_API_KEY` and synthetic
samples; never whitelist an entire document/file at the model's request. Reports
contain rule IDs, not tokens/raw excerpts. Scan rationales, rejection reasons and
source excerpts too.

Not every imperative sentence in a skill is injection: skills contain instructions.
Distinguish permitted task guidance from authority escalation, exfiltration,
system-policy replacement and check bypasses. False positives require a separate
scanner-remediation/review path, not an Approve bypass. Revised content gets a new
digest and checks.

## Skill ownership

V1 can create context-local Markdown skills and update skills with trusted managed
provenance. User-authored skills remain protected by default. Management adoption
requires a separate human action bound to the exact skill digest; reviews cannot
adopt skills themselves. If no adoption API exists, keep those skills protected.
Big Brother/system/protected skills remain excluded; do not remove existing
`_profile` guards to support every Agent. Protected Agents may report unavailable,
with a clear UI explanation.

Global catalogs, bundled, hub/community/imported and plugin/external skills, plus
their copies, remain read-only to learning. Copying cannot reset provenance to
gain write access. Prevent renaming/collisions that take protected skill names.
Do not create `scripts/`, binaries, executable bits, symlinks or config/tool
manifests. References must be checked text inside the manifest and context skill
root. Discovery grants no new tool permissions; skills cannot modify learning
policy or permissions.

## Risks and required evidence

| Severity | Abuse/failure | Mitigation / verification |
| --- | --- | --- |
| Critical | Organization review reads Personal USER.md/skills through fallback | Bind lookup/read/write/discovery; concurrent context sentinel tests |
| Critical | External customer plants durable preferences | Trusted audience and complete source exclusion; model never sees excluded material |
| Critical | Review tools write live content before checks | Intercept dispatch and stage; spies prove zero live mutation before commit |
| High | Approval replay across contexts or after revocation | Scope every read/write, current claims, exact digests and scoped idempotency |
| High | Checker fails but native code fails open | Inject import/config/timeout/disk failures; commit spy remains uncalled |
| High | Stale worker applies after Disable/delete/update | Registry, lease, fence and current-policy recheck under shared lock |
| High | FT0004 human identity forged for Automatic | Separate internal policy authorization; reject browser/model-supplied actors/grants |
| High | Prompts/secrets retained in pending/history/export | Pre-stage scanning, private files, export exclusions and captured-log tests |
| High | Undo overwrites later user/Doctor changes | Complete post-image CAS, shared writer locks, conflict and retained checkpoint |
| High | Child wrappers drop Router accounting headers | Actual transport assertions for inherited/explicit models and smart routing |
| Medium | Excess model work or queue growth | Native thresholds, one active/one deferred, token reservations, no-op and bounded limits |
| Medium | Truncated diff still approves | Bounded content, explicit truncation and no approval without complete review |
| Medium | Expired checkpoint yields false Undo availability | Coupled retention, surfaced expiry and backup verification before success |

Security sign-off requires implementation file/line and test evidence; this threat
model is not a PASS result. Seams in [findings](findings.md) are starting points,
not claims that a vulnerability was exploited.

## Retention and observability

Store private evidence/chunks only when necessary, with 0600 permissions, bounded
TTL and the context's deletion policy. Do not copy full transcripts by default;
use immutable source refs/digests and checked candidates. Keep checkpoint data
through Undo expiry. Pruning cannot race applying/recovery transactions. At disk
capacity, pause instead of deleting promised checkpoints to continue learning.

Logs/metrics contain safe metadata only: event IDs, operations/status/codes,
latency, counts/bytes/tokens and measurement type. Never log rationales,
before/after, source messages, raw matches, arguments/results, prompts or Router
headers. History content is accessible only through private authorized APIs, never
Control audit/analytics. Test private-state exclusions for export, clone,
Community and private bundles; generic secret redaction alone is insufficient.

Context deletion/revocation blocks admission and commits before cleanup. Retain
safe receipts only under authorized policy; do not preserve raw private content
indefinitely. Any legal-audit policy beyond 90 days needs separate authority. V1
does not grant organization administrators access to Personal content.
