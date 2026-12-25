# Test whether a customer contradicts a specific report

Status **Accepted by the owner** on 2026-12-16 for shadow evaluation only. No change to production or historical replay.

## Context

In [MX09](../review/answer-mix.json), support reports moving a locker.
The customer says it is still in the original wing and nothing was
moved. Both the reader and the verifier recognize the dispute. The
reducer rejects the denial because the wording falls outside the
recognized negative forms. The overdue promise produces a claim review
instead of a breach. In [OH10](../review/answer-holdout.json), the
verifier quotes the denial of a move without the identifying details
in the preceding sentence. The same safeguard rejects it.
[Decision 0012](0012-subject-and-delivery.md)
evaluates company replies and cannot settle a customer's dispute.

## Options considered

1. Add more negative phrases. That can fix this sentence while still
   missing another paraphrase or a contradiction expressed positively.
2. Accept any proposed dispute with a positive verifier verdict. A
   complaint about another item could reopen a valid claim.
3. Test whether a later customer observation contradicts the exact
   outcome claimed. Compare it with the original promise, the report
   and other live obligations before judging the evidence.

## Decision

Test option 3 in the benchmark only. Start with a claim the current
rules admitted. Require a later public customer message on the same
ticket and verbatim spans from all three messages. Compare the
strongest alternative subject, including earlier attempts and other
members of a pair. Independently ask whether the reported outcome
and the customer's observation can both be true at the relevant time.
Require agreement on a unique claim. Retain the current decision
on uncertainty, conflicting identifiers, missing evidence, verifier
failure or an explicit veto. Never reopen the other member of a pair
by inference.

## Consequences

Score newly recovered breaches at their deadlines, erroneous reopenings,
claim reviews, sources and cost. Include partial success, delayed
visibility, different recipients, later failures after initial success
and paired claims. Keep the existing denial controls and reserve
independently labelled tickets before testing. A live closing rule
would require separate approval and replay versioning.
