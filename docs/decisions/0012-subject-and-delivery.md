# Verify the subject and the kind of delivery separately

Status **Accepted by the owner** in chat on 2026-12-14 for shadow evaluation only.

## Context

A customer asks about a copper frame, then a wooden one. “The second
weighs three kilograms” shares a word with the promise of a weight.
An answer about a different subject can pass the current checks. In the
opposite direction, “Fourteen days” can answer a storage question with
no shared words. A later checkpoint cannot repair a promise already
closed on the wrong subject.

A separate subject comparison recognized these cases in the
[synthetic evaluation](../results.md). It also accepted reports of
external work as delivery. A second call to the same model can repeat
the first call's mistake.

## Options considered

1. Keep the current policy and show questionable matches for review.
2. Let a positive model verdict override the word checks. Historical
   replay introduced missed breaches.
3. Test separate decisions on the subject and the nature of the evidence
   before an answer affects a promise. Preserve all production checks
   while evaluating the candidate.

## Decision

Test option 3 in shadow mode. At opening, distinguish a promised answer
or artifact from a promise to perform work elsewhere. Preserve uncertainty.
When a reply arrives, compare the proposed subject with intervening
questions, changes of scope and competing targets. Require explicit
source spans for the promised outcome and later answer. The evidence
reviewer must separately confirm that the message itself provides the
promised information or artifact.

A candidate may suggest fulfillment despite missing shared words only
when both checks agree, exactly one company promise fits and the sources
are valid. Keep the original target check, ownership, public chronology,
identifier conflicts and dispute protections. A changed subject, missing
proof or disagreement must not suppress a breach or silently demote it
to a claim review. An actual report about external work remains governed
by decisions 0006 and 0008.

## Consequences

Test on mixed, independently labelled conversations, including multiple
live obligations, before considering a rule change. Count a breach
downgraded to review as a miss. Track stale alerts, false closes, missed
openings, evidence accuracy and additional calls. Retain decision 0007's
safety and cost criteria. Deployment and replay versioning require a
separate decision.
