# Learning tab — UI requirements and handoff

**Design; no UI implementation yet.** UI source belongs in `xnobrain-ui`. This
Runtime package defines behavior/contracts without React source. Do not add another
Learn/Optimize composer entry or change Skill Doctor placement/engine.

## Entry and route state

Add **Learning** within each Agent, with **Settings**, **Pending Reviews** and
**Learning History**. Always show the selected Agent and work context. Every
list/cache/query key includes both. Clear old selections before fetching a new
context. Never fetch an unrestricted pending list and filter permissions in the UI.

Route intent: Agent detail → learning → settings/pending/history. Selected proposal,
filters and history cursor support deep links, reload and Back. Follow the existing
UI router when choosing exact URL syntax; this documentation step changes no public
routes. Never put memory, rationale, excerpts or diffs in URLs/localStorage/analytics.

```text
Agent: Research Assistant                   Context: Personal
Learning
[ Settings ] [ Pending Reviews (3) ] [ Learning History ]

Self-learning                                 [ Off / On ]
Learn reusable knowledge from permitted work in this context.

Memory            [On]    [Automatic v]
Skills            [On]    [Require Approval v]
Model                     [Same as conversation v]

Advanced settings >
  Memory: 10 user turns     Skills: 10 model iterations
  Token/day limits         Optional cost cap
  Retention: 90 days

[Save settings]
```

## Settings

- Off by default. Rendering, opening a tab or loading the model picker cannot mutate.
- Explicit enablement plus Save grants consent to the displayed policy. Explain that
  Automatic may apply scoped changes and that changes have history/Undo within
  retention. Do not add repeated confirmation modals for the same Save action.
- Automatic is selectable only when backend capability is ready. Preview explains
  why only Require Approval is available; do not save Automatic then silently
  supervise it.
- Memory/Skills switches and policies are independent. Mixed policies may display
  Custom in summaries. Avoid conflicting persisted three-mode/per-type settings.
- Model picker shows only Router-authorized models and defaults to the conversation
  model. No API-key/base-URL entry. Preserve unavailable saved selections and offer
  model selection as recovery; never silently switch model/payer.
- Advanced explains activity thresholds, not minutes/hours. Skills counts model
  iterations within a run, not ten chat turns. Show effective values and budget
  usage/UTC reset using local date formatting. Unknown cost is not free.
- Save has pending/success/error states. Revision conflict preserves drafts and
  requests reload/difference review. Disable stops admission/commit; pending and
  history remain accessible.

## Pending Reviews and diff

```text
Pending Reviews                   [Memory / Skills / All] [Refresh]
Write concise incident reports     Skill      Needs approval
Preferred response language        Memory     Needs approval

Proposal detail
Rationale / reusable evidence / source links
Checks: Safety passed · Quality: insufficient evidence
Policy: Automatic → human review required for this change

[Before]                                  [After]
... bounded authorized diff ...

[Reject]                                  [Approve change]
```

Detail shows targets, additions/updates/deletions, before/after, source links,
risk/checks, policy decision, model/usage and timestamps. Safe summaries exclude
secret matches. Hide implementation internals such as Hermes paths, pending helpers
and policy grants.

Approve exactly one previewed proposal/transaction; no bulk approval in V1. Safety-
blocked proposals have no Approve button. Truncated/incomplete previews cannot be
approved. Content over limits needs a smaller candidate, not a bypass button.
Rejection retains outcome and optional reason instead of deleting the history row.

While learning is disabled, Approve guides users to enable settings; Reject remains
available. Every action carries exact digests/revision/idempotency key. Network
retries reuse the same key to prevent double apply. Busy/conflict reloads current
state without automatically retrying commit or losing selection. Deleted or
unauthorized sources show explicit states, never stale cached excerpts or links
across contexts.

## History and Undo

Filter history by Memory/Skills, outcome and time range. Each row represents an
actual event, including no-op, review failed/budget exhausted, rejected/blocked,
applied and undone. Do not count completed reviews as learned knowledge. Reviews
with several proposals show grouped links with independent outcomes.

Applied detail shows before/after, sources, checks, human/Automatic decision,
observed/estimated/unknown usage, apply time and “Undo available until …”. Undo
opens the exact manifest preview and scope confirmation before a human request.
Conflicts explain that later changes prevented Undo; there is no Force. Expired
checkpoints explain loss of Undo availability. Successful Undo appends an event and
refreshes knowledge/history without deleting the apply row or modifying transcripts.

## Error and empty states

| State | UI behavior |
| --- | --- |
| Disabled/no data | Explanation and Settings action; no endless spinner |
| Capability unavailable/old Runtime | Preserve preferences, explain reasons and update when available |
| No pending proposals | No proposals need review; do not encourage unnecessary learning runs |
| No-op | No reusable knowledge found; not an error |
| Running/cancelling | Background status and Cancel without blocking chat |
| Safety blocked | Safe explanation, no sensitive content or approval bypass |
| Budget exhausted | Usage/reset information; budget increases only through authorized settings |
| Stale/revoked membership | Stop actions, clear sensitive cache and show a safe error |
| Snapshot/recovery failure | Never report apply success; explain retry after recovery |
| Offline/network loss | Preserve selection/drafts; retry without duplicate mutation |
| Expired history | Retention label, not fabricated zero counts or available Undo |

Lazy-fetch tabs/details/sources. Avoid per-row N+1 calls and polling hidden tabs or
terminal work. While visible with active review, refresh at bounded intervals and
stop at completion. Do not couple approval to foreground SSE or chat-blocking
modals. Pending counts also respect scope.

Localize all strings/counts/dates/errors across every existing UI locale. Support
light/dark themes, narrow screens, 200% zoom and reduced motion. Use semantic tabs/
buttons, keyboard navigation/focus return and live-region action announcements.
Before/after diffs must work with screen readers and cannot rely solely on color.
