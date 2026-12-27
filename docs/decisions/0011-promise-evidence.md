# Review each promise against its original request and later evidence

Status **Accepted by the owner** in chat on 2026-12-14 for shadow evaluation only.

## Context

A customer asks about a failed export. Support says “We'll look into
this and get back to you.” Later an agent explains which column failed.
The answer may deliver the promised diagnosis while a separate promise
to repair the export remains open.

[Decision 0007](0007-promise-reconciliation.md) checks company promises
at handoff and before deadlines. An undated promise can receive no such
check after the answer. The evidence window starts after the promise,
so even a later check can lack the request that gives “this” its meaning.
[Proposal 0010](0010-referenced-answers.md) covers a narrower case where
the question immediately precedes the answer.

## Options considered

1. Extend the vocabulary of the message reader. It still has to associate
   an answer with an earlier request it may never see.
2. Reconsider every outstanding promise on every message. This repeats
   work and still needs a reliable way to distinguish related obligations.
3. Keep the existing reader and test a review of each changed promise
   against its sources at the point where its state matters.

## Decision

Test option 3 in the existing benchmark, in shadow mode. Freeze the
ordinary reader's proposals. At each evaluation checkpoint consider
unresolved company promises with new public evidence, including undated
ones. Reuse the existing check and verifier. Compare three conditions
on the same event prefixes.

1. Preserve the recorded checks.
2. Add a check using the existing evidence selection.
3. Add the same check with the original request available separately.

For the third condition, propose a link at the time of the promise to
a specific earlier public request. Require a message ID and exact span
from the same ticket. Preserve the promise's own words, owner and scope.
If several requests fit, leave the link unknown. Never select a request
using a later answer. A request can explain the subject but cannot
create a promise, set a deadline or prove delivery.

Evaluate the later answer against the request, promise and competing
obligations. Cite the outcome separately. Distinguish a delivered answer,
external work reported done, partial progress, a dispute and insufficient
evidence. Retain the verifier veto and reducer checks. Record separately
where evidence was unavailable, a proposal was absent, verification
failed or the reducer refused it. Keep proposed changes out of live cards
and the outbox. No check may delay an alert.

## Consequences

The comparison isolates when a review runs from what it sees. It cannot
recover promises the reader never opened. Score missing openings and
erroneous joins as failures in the end-to-end results. Also compare
state transitions on the same obligations across all three conditions.

Freeze the design before testing on independently labeled tickets.
Include similar requests, different accounts and environments, partial
answers, negations, late reports and multiple obligations per message.
Score breaches at their deadlines, stale alerts after later evidence,
wrong closes, review volume, latency and cost per ticket. Report unknown
outcomes separately. A sample with no confirmed breaches cannot pass
the breach check.

Retain the safety and cost criteria in decision 0007. Require a gain
in correctly recognized fulfillments on held-out data without extra
false alerts, false closes or missed breaches. If adding the request
does not improve on the timing change alone, omit that complexity.
Production triggers, versioned storage and any change to closing
authority require a subsequent owner decision.
