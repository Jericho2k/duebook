# Real-data evaluation

## Independent review at the deadline

Use the frozen masked bundle and a separate empty review file. Keep model
outputs, scores and draft labels hidden from the reviewer. To start the
local editor, run `python scripts/label.py "$p/bundle.json" "$p/independent-review.json"`.
The editor starts blank if that file does not exist. On a blank thread,
reveal one message at a time. Record the expected outcome before revealing
any response, then read the whole thread before marking it reviewed.
The full-thread button is for checking the complete record. This is a
review workflow, with no technical restriction on reading ahead.

For each promise, read the opening first. Record the minimum evidence that
would satisfy it in your own words. Use the same criterion even when you
know how the thread ended.

| What was promised | Evidence needed |
| --- | --- |
| Update | New, concrete status about the issue. The underlying work can remain open. |
| Answer | The actual fact or response requested, for the right object. |
| Finding | A conclusion from the investigation, even a negative one. |
| Artifact | The promised item itself in the specified channel. |
| External | Confirmation from the recipient or system of record. A work report alone is a claim. |
| Unsure | Explain the ambiguity and leave fulfillment unknown. |

A greeting, request for details or another promise alone does not deliver
an update. Cite a later message for a claim or fulfillment. When a customer
contradicts a report, distinguish an unchanged state from failure after an
initial success. Check each item in a collective report separately.
Legacy labels without a criterion remain readable. The editor requires a
criterion and outcome before marking a new review complete.

For each exact company deadline, record the final outcome separately
from what happened by the cutoff. Quote evidence of delivery by the
deadline for **met** or evidence at or after the cutoff that work was
still owed for **breached**. Leave **unknown** for silence, ambiguous
deadlines and reports that arrived late without establishing when work
was done. Review the obligation itself, including whether a closure
sentence announced future work or described the current state.

After review, compare the frozen and human labels without another model call.

```sh
python -m duebook.bench.experiment real report "$p/bundle.json" \
  --labels "$p/labels.json" --run "$p/run.json" \
  --reviewed-labels "$p/independent-review.json" --out "$p/rescored.md"
```

The offline report lists differences between the two sheets by opening
message and owing side, including missing actions, dates, status and
proof message. Check the actual actions and wording manually. Shared
openings and uncertain identity or ownership need separate adjudication.

Only single-action openings with explicit, reviewed timing evidence count
in this measure. The scorer reconstructs the notices from the last recorded
card available at the cutoff. Missing promises count against detection.
Missing traces are reported separately. An empty denominator establishes
no rate. This measures the notice state at that instant, without testing
delivery or catching earlier alerts that were subsequently withdrawn.

## Data search

- TWCS support threads were too short for the long-ticket study. [Intake code in PR #28](https://github.com/Jericho2k/duebook/pull/28)
- The Jira search went from 2,000 issues to 25 eligible cases to 4 selected bugs. The selected conversations were developer threads. [Jira intake code in PR #31](https://github.com/Jericho2k/duebook/pull/31)
- The public-data survey found two long, readable support tickets, Mendeley M1 and M2. [Survey code in PR #30](https://github.com/Jericho2k/duebook/pull/30)

## Short ticket checks

We drew 16 previously untested tickets from the publisher-masked
[Help Desk Tickets v3](https://doi.org/10.17632/btm76zndnt.3) release
(CC BY 4.0). We excluded M1 and M2, private comments and uncertain speakers.
We masked additional names, products and identifiers. The inputs and
draft annotations remain local.

We required type `Ticket`, 4–10 readable comments with known roles, both
customer and agent, successful reconstruction and matching visible counts.
An agent had to mention a future action or time such as “we will”,
“tomorrow” or “by next”. Of 89 eligible tickets, we prioritized the ten
with “tomorrow”, “by the end” or a weekday in a qualifying message. We
sorted each group by SHA-256 of the ticket ID and took the first 16.
This intentionally favours deadlines.

All 16 loaded offline with 109 comments. Of 29 draft commitments, four
had exact deadlines. We supplied each opening and its literal time phrase
separately, withholding subsequent resolutions to isolate scheduling.
All four resolved to the expected instant under the Asia/Amman calendar.
All three past their deadline raised a breach and the future item stayed
quiet. These checks cover parsing and scheduling only. The draft labels
need independent review and no comments from this draw went to a model.
There is no end-to-end breach score for this sample yet.

## Mendeley case study

The publisher-masked public [Help Desk Tickets v3 release](https://doi.org/10.17632/btm76zndnt.3) supplied two tickets. M1 had 142 visible comments and M2 had 134.
Withholding all `others` comments left 102 inputs for M1 (40 withheld) and 118 for M2 (16 withheld).
The run used default Guards (rule version 6) and a Sunday–Thursday `Asia/Amman` calendar. Both tickets had zero visible comments on Friday and Saturday in UTC+3.
CC BY 4.0 with additional masking. Inference used OpenRouter with ZDR and data collection denied, pinned to DeepInfra FP8.

## M1 · scanning failures

- At handoff (workflow `1049267.0`, after comment `1052058.0`), the card held one fact about the multi-branch error and an open request to fix it (`211718553.0`). The promise list was empty.
- Duebook recorded the first promise to report back (`1057814.0`) and opened three more on restatements (`1072867.0`, `1075412.0`, `1076270.0`).
  All four stayed open after support supplied a test fix and the customer responded (`1081194.0`, `1081201.0`). The draft treats the follow-up as fulfilled.
- The reducer rejected the workstation follow-up at `1081988.0` as a duplicate and admitted the later restatement at `1082599.0`.
  The reader treated the July 28 10:30 appointment as a question and missed the promise and its deadline (`1082616.0`, `1082629.0`).
  It also missed the commitment to postpone testing and use the new scan page (`1112421.0`).
- The draft marks three follow-ups or connections as claimed after support reported deployment or installation. The card kept them open
  (`1081665.0` → `1081904.0`, `1088227.0` → `1090536.0`, `1094402.0` → `1094693.0`). Duebook also opened a second connection promise at `1088835.0`.
- Duebook combined the customer's retest and reporting commitments (`1097773.0`) and left them open after the customer posted the scan error and support responded (`1098635.0`, `1099130.0`).
  All 11 commitments stayed open through the end. False closes totaled zero.
- The September 18 noon appointment (`1092403.0`) resolved to 09:00 UTC with high confidence and raised a due-soon warning at 07:23 UTC and a breach at 09:00 UTC.
  The next eligible comment asks for news (`1092949.0`). ASAP promises stayed undated (`1057814.0`, `1081665.0`, `1088227.0`).

## M2 · recurring invalid files

- At handoff (workflow `1068688.0`, after comment `1072996.0`), the card held the fact that invalid incoming files appeared daily (`211720447.0`). The promise list was empty.
- Duebook kept the investigation follow-up (`1074156.0`), added a duplicate (`1076269.0`), and combined the design update and expected fix in one undated promise (`1082536.0`).
  The initial follow-up stayed open after support identified the cause, scheduled a fix, and the customer tested it (`1082536.0`, `1096529.0`, `1096906.0`).
- The test deployment promise (`1096529.0`) resolved to Oct 16 at 20:59:59 UTC, with medium confidence, from “next Sunday.”
  Support reported deployment Oct 9 and the customer confirmed successful tests Oct 10 (`1096670.0`, `1096906.0`).
  The report was attached to the connection promise and the customer's confirmation targeted an unknown commitment. The deployment raised a due-soon warning and a false breach.
- The Oct 9 11:00 local test connection (`1096653.0`) resolved to 08:00 UTC with high confidence.
  It raised due-soon and breach notices, then an unconfirmed-claim notice when the deployment report was admitted as a claim on the connection (`1096670.0`).
- Duebook missed the production deployment promise (`1098623.0`). It recorded the delivery as a fact and refused a close aimed at the test deployment (`1098793.0`).
  The production connection (`1098629.0`) resolved to Oct 18 at 11:30 UTC with medium confidence. The reader extracted no fulfillment from the link posted at 11:21 UTC (`1098775.0`), so the card raised due-soon and false-breach notices.
- “Until tomorrow” (`1098793.0`) and “end of the day” (`1098897.0`) both resolved to Oct 19 at 20:59:59 UTC with high confidence. The card raised two due-soon warnings and two breaches.
  The customer had already reported four recurring files (`1098890.0`), and support's request to keep monitoring was recorded as its own separate obligation (`1098897.0`).
- Customer monitoring and reporting became one promise (`1099526.0`). “End of this week” resolved to that same Sunday, Oct 23 at 20:59:59 UTC, because the resolver treated Sunday as the last workday of a Monday-based week.
  The promise stayed in breach after the customer reported two more files and support asked for logs (`1100339.0`, `1100350.0`). The card caught the new promise to preserve the files (`1100339.0`).
  The default alert policy suppressed notices for the customer deadline (`1099526.0`).
  The premature breach at `1099526.0` came from a calendar bug fixed in [PR #32](https://github.com/Jericho2k/duebook/pull/32).
- Duebook kept the reopened investigation follow-up (`1100373.0`) open after a second test fix and successful retest (`1108290.0`, `1108812.0`).
  The final monitoring promise and conditional rollout (`1109645.0`) stayed pending at the final comment (`1110782.0`). Their medium-confidence cutoff was Dec 18 at 20:59:59 UTC, beyond observation.
  The card ended with 11 open or breached commitments and one claim. False closes totaled zero.

## Draft V1 scores (machine-drafted, not human-reviewed, n=2)

| Ticket | Matched / extra / missed | Precision / recall / F1 | Deadline right / judged | Status right / judged |
| --- | ---: | ---: | ---: | ---: |
| M1 | 6 / 5 / 4 | 0.545 / 0.600 / 0.571 | 1 / 1 | 0 / 4 |
| M2 | 10 / 2 / 3 | 0.833 / 0.769 / 0.800 | 1 / 1 | 1 / 6 |
| Total | 16 / 7 / 7 | 0.696 / 0.696 / 0.696 | 2 / 2 | 1 / 10 |

V1 scores the final cards by source anchor and owing side. Both judged deadlines were correctly absent. The deadline problems above sit outside that denominator.
Notices are derived from saved cards at observed event times and intervening scheduled wakeups.

## Recheck on merged main (fc4b3ff)

The same frozen draft labels and 220 comments give the following results on
the saved merged run. Neither ticket failed and no comment was unread.

| Ticket | Matched / extra / missed | Precision / recall / F1 | Deadline right / judged | Status right / judged |
| --- | ---: | ---: | ---: | ---: |
| M1 | 6 / 1 / 4 | 0.857 / 0.600 / 0.706 | 1 / 1 | 0 / 4 |
| M2 | 9 / 2 / 4 | 0.818 / 0.692 / 0.750 | 0 / 0 | 1 / 6 |
| Total | 15 / 3 / 8 | 0.833 / 0.652 / 0.732 | 1 / 1 | 1 / 10 |

All nine state errors were open promises. Five were labeled fulfilled and
four claimed. The remaining judged claim matched by state. Multiple actions
made four matched anchors ambiguous for state scoring. Three of the eight
misses shared a message with another matched promise (1097773.0, 1082536.0,
1099526.0). Review these compound actions with a human before tuning.

The trace contains 13 deadline checks, five with no messages and two with
proposed resolutions. Both proposals targeted the same deployment (1096529.0)
and were refused as ambiguous. The connection (1098629.0) had two empty
checks. For these cases examine evidence availability and target selection
before adjusting the verifier. These counts do not establish population rates.

To regenerate this table use the report command below with
`$p/merged-fc4b3ff/run.json` and a fresh output file. The merged record has
no wall-clock duration.

## Cost and latency for the original run

One run completed in 408.7 s with 233 calls (220 extraction, 13 verification) and zero unread comments. Ledger spend was $0.0273770336. OpenRouter key usage increased by $0.027376928.
The run had retries off. It needed none (zero unread comments and zero failures), so the results are unaffected.
M1 used $0.0126526736 and 195.2 model seconds. M2 used $0.0147243600 and 212.7 model seconds.

## Reproduce from the private artifacts

Set `p` to the frozen Mendeley study directory and `s` to the source survey directory. Use a fresh output directory.

```sh
tmp=$(mktemp -d)
python -m duebook.bench.experiment real prepare-mendeley "$s/mendeley-v3" \
  "$s/final/mendeley-ticket-manifest.jsonl" "$p/selection.json" "$tmp/bundle.json" "$tmp/source-review.json"
cmp "$p/bundle.json" "$tmp/bundle.json"
cmp "$p/source-review.json" "$tmp/source-review.json"
python -m duebook.bench.experiment real offline "$p/bundle.json" \
  --labels "$p/annotations-draft.json" --out "$tmp/offline.json"
python -m duebook.bench.experiment real report "$p/bundle.json" \
  --labels "$p/annotations-draft.json" --run "$p/run-01.json" --out "$tmp/report.md"
```

## Shadow reviews under decision 0011

Use the existing runner with a completed, current-rule result that contains
the event trace. Keep the bundle, original annotations and frozen run
unchanged. A live comparison requires a separate approval for its scope
and budget. Include the SHA-256 of the baseline file as `shadow_of` in
that approval, in addition to the usual bundle and annotation hashes.
Keep the input files, journal, approval and results private.

```sh
python -m duebook.bench.experiment real run "$p/bundle.json" \
  --labels "$p/labels.json" --shadow-of "$p/frozen.json" \
  --approval "$p/shadow-approval.json" --max-usd "$cap" --out "$p/shadow.json"
python -m duebook.bench.experiment real report "$p/bundle.json" \
  --labels "$p/labels.json" --shadow-of "$p/frozen.json" \
  --run "$p/shadow.json" --out "$p/shadow.md"
```

Only the first command calls a model. The same optional
`--reviewed-labels` sheet can rescore the comparison offline. Each
checkpoint starts from the original card. Independently review unresolved
company promises with later public evidence. Keep the same rivals for
each decision. Reuse an unchanged evidence window. A link is computed
on demand from the opening action and earlier public customer turns only.
A missing or invalid link reuses the ordinary review. The cited request
is outside the messages eligible as proof. Validation establishes a
literal source. The model still has to identify the right request.

The original card trace measures deadlines. Checkpoint changes do not
rewrite earlier alerts. Inspect the proposal and verdict in each review
alongside its refusal reason. The word audit on the original trace counts
a single matched obligation once if a positive full resolution on a
labelled proof message failed the overlap or rival check. It excludes
progress, disputes, uncertain verdicts and shared openings. Matching the
source message does not establish that the quoted passage is sufficient.

## Full conversation comparison

The `ledger` setting uses the existing full-context baseline. It reads the
public conversation from scratch after each message. A single final
summary cannot reveal a breach that a later reply would erase. Each
request contains only turn numbers, sides and masked public text. No
reader output, actor IDs, reference labels or future cutoff times enter
the prompt. The model selects source and closing turns. Code checks the
opening span and speaker, resolves literal deadline phrases with the
same calendar and keeps invalid resolutions open. The report counts
rejected fields. The model still judges the meaning of the reply.

Use the existing real commands. First reproduce the controls offline
with `report BUNDLE --labels LABELS --run PAIRED --shadow-of SCOPED
--out REPORT`. Use `estimate BUNDLE --ledger` to freeze the ordered
input hashes, schema and cost assumptions. Expected spending assumes
three bytes per input token and 300 generated tokens per answer. Stress
spending uses the full per-request reservation. Both use the checked-in
price snapshot.

Only after explicit approval, use `shadow_rule` set to `ledger` and
`shadow_of` set to the SHA-256 of SCOPED. Include `paired_sha256` for
PAIRED and the exact ledger estimate in the normal clearance record.
Supply `--shadow-of SCOPED --paired-run PAIRED` to both `run` and
`report`, using the new result as the report's `--run`. Both files
must come from the same frozen evaluation. A reviewer can rescore the
saved outputs with `--reviewed-labels`. Failed or mismatched runs cannot
produce a comparison. No result enters the product.

Compare sourced fulfillments over **all** expected fulfillments and
correct states over **all** known states alongside the matched counts.
Group potential alerts by company opening and due instant across all
prefixes. Compare at the exact deadline using only the prefix visible
then. Shared identities and alerts without a reviewed deadline remain
unjudged. A reduction in alert count alone cannot establish improved
precision. Inspect added and missing alerts individually. The guarded
projection preserves the frozen reader's dated states, while the
ledger must rediscover each promise and its deadline.

## Fulfillment with supplied promises

Use the frozen scoped reader and its paired judgments as in the ledger
comparison. Supply each eligible action's first turn, owing side and draft
action description. Check descriptions for hindsight before collecting
new labels. The runner withholds outcome labels, deadlines, annotated
proof, restatements, private identifiers and control predictions.

Run `real estimate BUNDLE --criteria LABELS`. For a separately approved run
set `shadow_rule` to `criteria`, include this estimate and bind the same
bundle, label sheet, scoped and paired file hashes as for the ledger.
Use `real run BUNDLE --labels LABELS --shadow-of SCOPED --paired-run PAIRED
--approval APPROVAL --max-usd CAP --out RESULT`. Keep all outputs local.
Rescore with `real report BUNDLE --labels LABELS --shadow-of SCOPED
--paired-run PAIRED --run RESULT --out REPORT`. A changed opening or action
requires new inference. A change to proof alone can be scored offline.

The criterion writer sees public messages only through the opening.
Two independent calls to the same judge then see the supplied action and
the public conversation through observation. Only one receives the written
criterion. Each selects an effect and a role-compatible later source turn
or leaves the action open or uncertain. With no subsequent message both
leave it open without a call. Replay verifies each input including the
generated criterion.

Compare exact states on actions with subsequent messages, then compare
fulfillment with its evidence. Check both on the common subset with unique
frozen matches. Only the two supplied-action arms isolate the effect of
criteria. Their final judgments bypass discovery and reduction and cannot
measure when a live alert would be safe to suppress.

## On-arrival comparisons

For a blind review in a different order, pass `--order order.json` to
`scripts/label.py`. Use a separate blank sheet. The order file contains
`bundle_sha256` and `tickets`, a permutation of all frozen ticket IDs.
Only the display order changes. Mix difficult cases with controls and keep
the selection reasons, drafts and predictions away from reviewers. The
editor rejects a draft sheet or extra source context in this mode.
Compare the completed sheet using `--reviewed-labels` on the same saved
run. A subset chosen for disagreements cannot estimate overall accuracy.

Current `scoped` reads record scope version 2. A single empty action quote
selects the exact supplied promise. Each part of a split needs a distinct
literal span. The paired batch keeps a whole target and a local mapping
from parts to that target. Archived decisions retain their original
question set. Never attach old judgments to a new batch.

For notifications, select the event clause in the promise. A separate
question asks which reply sentence reports that the event happened.
The event and delivery answers must agree on the sentence. This is a
consistency check within one model response. It cannot verify an external
action. Review blocked partial reports against the linked opening and
reply even if both models agree. The outcome and repeat projections keep
the original dated decisions.

For the same commands above, set `shadow_rule` in the scoped approval to
`0012` for answer review or `0013` for outcome, collective report and
dispute review. The source hash must still match. These comparisons replay
the frozen proposals and checks in order. The alternate trace supplies
the card at the deadline. The report counts breaches and unconfirmed
claims separately and together at the final observation. These are
potential notices, excluding reminders and retries. The reviewed
fulfillment denominator includes missed openings. Shared openings cannot
earn source credit from a guess about which action was delivered.

Two additional comparisons use the same runner and source requirements.

- `context` builds on 0013. For an undated update, link a literal customer
  description already available at opening. With no dated company rival,
  require separate subject and delivery judgments on the same obligation
  and sentence of the new message. Both select from the same IDs. The
  verifier sees the original sources without the proposed outcome type.
  Keep the issue link as context only. An identical company message after
  the opening cannot supply new information twice. An existing claim
  still needs confirmation. A separate check sees only the reply and the
  selected sentence. It must extract a literal factual clause. The
  context checks use separate prompts on the same short-output model
  preset, so their errors can be correlated.
- `openings` checks each uncovered passage of the public message for new
  work owed by the sender. A second call sees the passage and message
  without the proposed owner. It must independently identify the same
  owner and a unique literal clause. No date is required. Any timing
  must agree with the source. The reducer tests the additional proposals
  together on the same prefix. Only suggestions passing that check count
  toward potential opening coverage. They never enter the tracked card,
  affect a dispute, produce an alert or receive fulfillment credit.

The report separates an entirely missing opening from a partially
recognized group. It shows correct evidence over matched single actions
and over all expected fulfillments after the usual identity exclusions.
The latter includes missing and shared openings. A match on message
and owing side is a lead for review, not proof of action identity.

These are benchmark comparisons. Frozen reads cannot measure changes to
the production extractor. Keep the local review sheet and scores private.

An incomplete on-arrival report identifies model review failures and
budget stops. Score those tickets with the original trace in both arms
and omit them from review-stage counts. This conservative comparison
describes reverting the entire affected ticket. It cannot establish
accuracy for a complete run. The ledger includes spending on interrupted
tickets even when their individual usage is missing. Compare exact breach
keys at their own deadlines and at the final observation separately.
Unchanged keys alone say nothing about whether an alert was warranted.

## First closures on supplied promises

Install the optional `retrieval` extra. Freeze the completed criteria run,
its original action labels and the bundle. Use the existing runner with
`real estimate BUNDLE --arrival LABELS CRITERIA`. A separate approval must
bind this estimate, the bundle and label hashes, `shadow_rule` set to
`arrival`, and `shadow_of` set to the criteria file hash. Keep the run,
journal and reports private.

```sh
python -m duebook.bench.experiment real run BUNDLE --labels LABELS \
  --shadow-of CRITERIA --approval APPROVAL --max-usd CAP --out RESULT
python -m duebook.bench.experiment real report BUNDLE --labels LABELS \
  --shadow-of CRITERIA --run RESULT --out REPORT
```

Ask about each new public turn following the supplied opening, even after a
positive judgment. The only eligible proof is the incoming message. Every
arm sees the same supplied target and frozen opening criterion. History
includes all previous public messages. Minimal includes the opening alone.
Targeted uses the opening, first and last preceding counterparty turns as
request proxies, the previous turn and earlier competing action descriptions.
Hybrid also selects up to two other messages by adding lexical and latent
semantic cosine scores. Local truncated SVD uses half the prefix length
as its rank and fits binary TF-IDF on that prefix only. A short ticket can
provide little semantic structure. Identical requests within a ticket share
one recorded answer. Replay checks input hashes before scoring.

Grade the first proposed fulfillment, cancellation or replacement against
the action's final reference state and earliest cited evidence. Keep wrong
states separate from early votes on the right state. Unknown labels remain
ungraded. A dispute flag identifies later contradictory evidence without
resolving it. The final-only comparison cites historical turns retrospectively.
These are hypothetical decisions outside the reducer. Neither the first
vote nor a later challenge changes any live card or notice.

### Offline acceptance replay

Run `real report BUNDLE --labels LABELS --shadow-of SCOPED --run PAIRED
--out REPORT` to replay guarded Gemini at public message timestamps using
stored judgments only. Two independent filters hold a proposed closure
for review. One checks for first-person past transfers in the sender's
cited message (for example “we already sent”). The other checks for a
blocked review on that same promise and message. Neither changes the card.
The text heuristic can miss paraphrases and can hold a real update that
also mentions a transfer. It was chosen after inspecting development errors.

Score the first accepted closure even if subsequently withdrawn. Match
on unique opening and side, leaving unknown or ambiguous cases unjudged.
Retention requires the same promise, turn and citation as a correct guarded
fulfillment. Inspect held cases and unjudged closures before interpreting
zero observed errors. This is a development comparison, pending independent
adjudication and evaluation on unseen tickets.

The same report also compares two textual filters after transfer review.
Both require the named artifact terms in the reply, a shared term for
findings (using the preceding customer request for a generic investigation),
and a recipient confirmation matching the external action. A bare yes or
confirmed can use the preceding public confirmation question. Targeted
matching checks the linked request for updates flagged as ambiguous or
blocked. Always matching checks every update. Both use only the cited
message and earlier public evidence. Existing judgments propose closures.

These are English vocabulary heuristics developed on reviewed cases.
Shared words can occur in unrelated clauses or denials. Paraphrases and
masked identifiers can lose useful evidence. Evaluate against separately
reviewed promise IDs, first turns and citations as well as the draft labels.
Keep the two scores separate. A held proposal is a review candidate.

### Semantic review of guarded Gemini closures

Use the same masked bundle, scoped answers and paired judgments throughout.
Keep the original files immutable. A new scope run changes the questions sent
to Gemini and cannot be substituted into an existing comparison.

```sh
python -m duebook.bench.experiment real estimate BUNDLE --semantic SCOPED PAIRED
python -m duebook.bench.experiment real run BUNDLE --labels LABELS \
  --shadow-of SCOPED --paired-run PAIRED --approval APPROVAL --max-usd CAP --out RESULT
python -m duebook.bench.experiment real report BUNDLE --labels LABELS \
  --shadow-of SCOPED --paired-run PAIRED --run RESULT --out REPORT
```

For the separately cleared run use `shadow_rule` set to `semantic`, the estimate
above, `shadow_of` set to the SHA-256 of SCOPED, and `paired_sha256` set to
the SHA-256 of PAIRED along with the usual bundle and label bindings.
This reuses the stored Gemini decisions. Only the second opinion needs
inference. The report contains masked source text. Keep it local.

The baseline is the first fulfillment proposed by guarded Gemini. Earlier
public turns, the exact promise and the cited reply go to the verifier.
When the opening has a verified link to a customer request, its text is
also highlighted. No later reply, judgment, draft annotation or text
filter result is supplied. Permission, intention, progress, reported work,
direct delivery and recipient confirmation are separate evidence types.
A second field assesses whether the reply meets this specific obligation.
For example, reporting a repair can deliver a promised update. External
work itself still needs confirmation. A model vote cannot turn permission
or an intention into proof.

The queue preserves both kinds of disagreement with source positions
and wording. Each entry appears once even when both checks disagree.
The filter rows measure the cost of hypothetical holds at the first
decision only. No verifier changes a card, deadline or alert. Review
uncertain references separately. No rate here measures promises that
guarded Gemini missed.

### Recheck flagged evidence

Use `real estimate BUNDLE --recheck SCOPED PAIRED SEMANTIC` with the saved
semantic result. For a separately cleared run set `shadow_rule` to `recheck`,
bind `semantic_sha256` to that file and replace the estimate. Add
`--semantic-run SEMANTIC` to both commands above for run and report.
Use fresh output paths. Only proposals flagged by either check go to the
model. It classifies the obligation and what the recipient received, then
selects a sentence from the cited reply without seeing earlier votes.

Simple semantic agreement uses only the original votes for updates, notices,
artifacts and external actions. Any positive recheck tests how often accepting
a cited answer would let errors through. Typed recheck requires compatible
evidence and speaker, retaining explicit vetoes such as unrelated replies.
An update can be satisfied by news while work still needs recipient confirmation.
An unflagged finding stays in review because ownership can be ambiguous.
The queue shows typed holds. The table preserves every proposed closure.
Sentence numbers count nonempty spans split at line breaks and sentence ends.
Keep the report and any separate transcript assessments local.

Scope classification now specifies an empty quote for the whole action.
An invalid structured answer gets one format reminder using the same
opening prefix. The same span and trigger checks apply twice. An invalid
retry stays invalid. Transport failures remain visible. Check output
validity separately from the accuracy of classifications and splits.

### Reassess held updates

Estimate with `real estimate BUNDLE --reassess SCOPED PAIRED SEMANTIC RECHECK`.
Use the same run and report commands as for recheck, adding
`--recheck-run RECHECK`. Obtain separate clearance with the new estimate,
`shadow_rule` set to `reassess` and `recheck_sha256` bound to the saved
recheck alongside the earlier bindings. Keep all results local.

All policies preserve typed passes and hold unsupported promise types.
Only held updates, contact, explicit update notices and simple check-and-report
bundles are eligible. A asks whether the first citation meets the criterion
fixed from the opening. B infers the obligation and classifies the evidence
independently. C applies the fixed obligation to B's evidence, first at the
original citation, then at each later public owner reply. Each judgment sees
only its prefix. The benchmark collects all eligible replies for comparison,
including those after a simulated pass. Score only the first pass.

Two exploratory policies were designed after inspecting development errors.
Guarded requires A's approval plus compatible evidence on the first reply,
vetoes tentative wording and allows later explicit findings with exact scope.
It can accept initial findings despite partial or unclear scope. Exact scope
requires exact scope throughout. Neither provides a safety guarantee.
The report shows event numbers. For transcript scoring, map events back to
public message positions and check the actual evidence against the accepted
citations. A later uncatalogued citation needs separate adjudication.
