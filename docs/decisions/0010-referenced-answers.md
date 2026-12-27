# A question can identify the subject of a delivered answer

Status **Proposed**.

## Context

An agent promises a repair price. The customer asks “Repair price?” and
the agent answers “£27.” The answer supplies the price without repeating
the subject. Decision 0008 requires delivery in the message. Decision 0001
currently allows a contextual close only for a confirmation from the other
side. A wrong close can silence a real breach.

## Options considered

1. Keep no-overlap answers open for review. This preserves alerts even
   after the answer was supplied.
2. Trust a positive verdict or the presence of only one open promise.
   An answer about a different item could suppress the wrong alert.
3. Require both the literal question and the delivered answer, and check
   the question against the promise and its rivals.

## Proposal

Allow a public answer to an explicit information promise to borrow its
subject from the immediately preceding public question from the other
side after the promise. Require a single question, matching subject,
no conflicting qualifiers or competing targets, and a positive verifier
quoting the concrete answer and question. Keep both sources. A report of
external work, an acknowledgement, partial progress or a guess cannot
use this path. Preserve the existing rules for direct evidence.

## Consequences

Use a new closing-rule version for new events only. Older events retain
their recorded rules. Ambiguous or more distant references stay open.
