# A single report covering two obligations

Status **Proposed**

## Context

In E06 the agent promised separate March and April statements in one
message, then reported sending both. The recipient confirmed one without
identifying it. Neither individual claim passed verification. Under 0001
and 0007 both promises stay open and both raise breach notices.

## Options considered

1. Keep both breaches whenever the report names neither item individually.
2. Treat a plural reference as completion. This could hide a missing item.
3. Verify the pair together and retain a separate claim review for each.

## Proposal

Choose option 3 only when two open obligations from the same message and
owing party form the only possible pair. Require an explicit report about
both, literal source spans for each and a positive verifier verdict covering
the whole pair. Preserve any individual veto or dispute. If any check fails,
keep the current behavior.

Record the evidence for each claim under a new replay version. Only a
specific confirmation can close an individual promise. An unidentified
receipt leaves both reviews due under 0006.

## Consequences

An incorrect pairing could downgrade a genuine breach to a review. Before
adoption, test competing pairs, a third item, partial delivery, denials and
ambiguous receipts against independently labeled cases. This proposal
changes no runtime behavior.
