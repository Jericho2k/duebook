"""Scoring a method's snapshot against a ticket's gold labels.

Every method answers in the same format (``result.Snapshot``) at the same
checkpoints — each handoff and the end — and is judged by this code alone.

**Promises** (RQ1)

* *Commitments* — precision, recall and F1 of the promises found against the
  ones planted so far. A promise is identified by the message it was made in
  and the side that owes it. Shared openings also require a unique action.
* *Deadlines* — of the promises found, the share whose deadline is the planted
  instant (within a minute, so "23:59" and "23:59:59" agree), or correctly
  absent. An hour off is wrong: an alert would fire at the wrong time.
* *Statuses* — of the promises found, the share whose state agrees with what
  had happened by the checkpoint: still owed, done, or dropped (cancelled or
  replaced by a renegotiated promise). Exact state also distinguishes a
  claim from fulfillment and cancellation from replacement.
* *Breach alerts* — a company promise the method holds as open, with a
  deadline it trusts, that has passed by the checkpoint is an alert. Precision
  and recall against the promises planted as broken; every alert that is not
  one is a false alert.
* *Unconfirmed claims* (decision 0006) — a promise the method holds as
  claimed, past the moment it asks a person to check it, is a check. It is
  right when the label says the promise is still owed and noise when the
  label says it was settled; a company promise held as claimed past its
  planted deadline while still owed, with no check, is a missed one.
* *Closes* — of the promises found, which the method holds as closed (done,
  claimed, cancelled or replaced). A *false close* is one closed while the
  label says it is still owed — the costliest error, because a promise closed
  by mistake is never alerted on again. A *wrong-target close* is closed when
  the label is too, but by a different message than the one that closed it:
  the right outcome reached through the wrong evidence. A *missed close* is
  still held open when the label is closed. *Suggestions* are closes the event
  memory held back for a person to confirm; one is right when it names the
  message that really closed the promise.
* *Hard close cases* — after a labelled reply, the method must retain every
  affected promise and show the correct one as fulfilled if the reply
  identifies it. Any still owed must remain open.

**Context** (RQ2) — facts are matched by VALUE, because methods do not agree
on names (see ``match``). For every fact a method presents as current that
carries a planted value, the gold label at that checkpoint says whether the
value is current, stale (it was changed, or lost a dispute) or contested.

* *Freshness error* — the share of those facts that are stale or contested.
  Lower is better.
* *Fact recall* — of the planted values current at the checkpoint (said,
  not changed since, not lost or still in a dispute), the share the method
  presents among its facts.
* *Fact changes* — after a planted change, the new value is presented as
  current and the old one is not.
* *Disputes* — precision and recall of the open disagreements a method reports
  against the planted ones still open; one still reported after it was settled
  is a false one.
* *Failed steps* — precision and recall of the steps a method knows failed,
  against the planted failed fixes. A step is recognised by any message it
  rests on or by a word stem of the step.

**Conditional offers** (decision 0004) — an offer is identified by its
message. *Offers* — precision and recall of the offers held against the ones
planted. *Offer states* — of those found, the share pending, activated or
lapsed as the label says by the checkpoint. *Condition-due alerts* — an
offer still pending past its condition's deadline must raise one, and no
other may. A commitment an activated offer became is judged here, not among
the promises.

**When a method knows** (``timeliness``, ``stability``) — a method's answers
form a timeline: each holds from its moment until the next answer, the last
until the ticket ends. *Promise delay* is the time from the message that makes
a planted promise to the first answer that holds it. *Alert delay* is the time
from the planted deadline of a promise broken by the label to the breach
alert: the first moment an answer holds the promise open past a deadline it
trusts, with a scheduler on top of every answer. Either is "never" (None) when
it does not happen before the ticket ends. *Stability* counts what changes
between consecutive answers of one method: a promise held and then dropped,
or held again after it was dropped; one closed and then open again; a
deadline changed; a planted value still current, presented and then not; an
open dispute reported and then not. A false close or false alert that no
checkpoint answer shows exists only between checkpoints.

**Where a promise was lost** (``attribute``) — every gold promise at the end
of a ticket is in one stage: *right*; *missed by the model* (no commitment of
its side proposed at its message); *dropped by the reducer* (proposed, never
on the card); *mishandled later* (on the card, but closed or open, alerted or
not, against the label). The first two need the method's proposals, which
only the event memory has; for another method a promise not on its answer is
*missing*. Round 8's beats are reported the same way, and a beat that makes no
promise is judged by whether a promise was put on its message. A conditional
offer also counts whether its state at the end (pending, activated, lapsed)
is right, and a correction (decision 0005) how the old value ended: replaced,
disputed, both still current, or the new one missing.

Counts add up across checkpoints and tickets, so a result is a micro-average.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import timedelta
from enum import StrEnum

from ..events import Side
from ..proposals import MakeCommitment, Proposal
from .generate import (
    CORRECTION_BEATS,
    PROMISE_BEATS,
    Beat,
    Fate,
    GoldCommitment,
    GoldFact,
    SimTicket,
)
from .match import mentions, mentions_any
from .result import (
    Checkpoint,
    Dispute,
    FailedStep,
    Moment,
    Promise,
    PromiseStatus,
    Snapshot,
    checkpoints,
)

#: Two deadlines this close are the same deadline.
TOLERANCE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class Counts:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    def __add__(self, other: Counts) -> Counts:
        return Counts(self.tp + other.tp, self.fp + other.fp, self.fn + other.fn)

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 1.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0


@dataclass(frozen=True, slots=True)
class Score:
    commitments: Counts = field(default_factory=Counts)
    #: Found promises whose deadline is right, and how many were found.
    deadlines_right: int = 0
    deadlines_judged: int = 0
    #: Found promises whose done / not done is right.
    statuses_right: int = 0
    statuses_judged: int = 0
    exact_right: int = 0
    state_pairs: Counter[str] = field(default_factory=Counter)
    destructive_false_closes: int = 0
    claims_while_owed: int = 0
    required_reviews: Counts = field(default_factory=Counts)
    alerts: Counts = field(default_factory=Counts)
    # Subsets of strict errors. An unresolved bundle gets no individual credit.
    unassigned_alerts: int = 0
    unassigned_breaches: int = 0
    unassigned_terminal: int = 0
    #: Found promises the method closed rightly, closed while still owed,
    #: closed on the wrong message, and left open although closed.
    closes_right: int = 0
    closes_false: int = 0
    closes_wrong_target: int = 0
    closes_missed: int = 0
    #: Held-back closes that name the message that closed the promise, and others.
    suggestions_right: int = 0
    suggestions_wrong: int = 0
    #: Presented facts that carry a planted value, and of those, the stale and
    #: the contested ones. Facts with no planted value are counted, not judged.
    facts_judged: int = 0
    facts_stale: int = 0
    facts_contested: int = 0
    facts_unjudged: int = 0
    changes_right: int = 0
    changes_judged: int = 0
    disputes: Counts = field(default_factory=Counts)
    failed_steps: Counts = field(default_factory=Counts)
    #: Checkpoints scored, and how many of them the method could not answer.
    checkpoints: int = 0
    errors: int = 0
    #: Planted values current at the checkpoint, and how many were presented.
    facts_current: int = 0
    facts_recalled: int = 0
    #: Per-case successes and failures, counted once per eligible checkpoint.
    rescue_close_correct: Counts = field(default_factory=Counts)
    ambiguous_close_refrained: Counts = field(default_factory=Counts)
    wrong_thing_not_closed: Counts = field(default_factory=Counts)
    offers: Counts = field(default_factory=Counts)
    offer_states_right: int = 0
    offer_states_judged: int = 0
    condition_alerts: Counts = field(default_factory=Counts)
    #: Checks of unconfirmed claims: right (still owed), noise (settled), missed.
    claim_checks: Counts = field(default_factory=Counts)

    def __add__(self, other: Score) -> Score:
        return Score(*(getattr(self, f.name) + getattr(other, f.name) for f in fields(self)))

    @property
    def deadline_accuracy(self) -> float:
        return self.deadlines_right / self.deadlines_judged if self.deadlines_judged else 1.0

    @property
    def status_accuracy(self) -> float:
        return self.statuses_right / self.statuses_judged if self.statuses_judged else 1.0

    @property
    def exact_state_accuracy(self) -> float:
        return self.exact_right / self.statuses_judged if self.statuses_judged else 1.0

    @property
    def commitments_correct(self) -> bool:
        return (
            not self.errors and not self.commitments.fp and not self.commitments.fn
            and self.exact_right == self.deadlines_right == self.statuses_judged
            and not self.closes_wrong_target and not self.alerts.fp and not self.alerts.fn
            and not self.required_reviews.fp and not self.required_reviews.fn
        )

    @property
    def freshness_error(self) -> float:
        """Share of judged current facts that are stale or contested. Lower is better."""
        bad = self.facts_stale + self.facts_contested
        return bad / self.facts_judged if self.facts_judged else 0.0

    @property
    def closes_judged(self) -> int:
        """Found promises whose label says they were closed by the checkpoint."""
        return self.closes_right + self.closes_wrong_target + self.closes_missed

    @property
    def close_precision(self) -> float:
        """Of the closes a method made, the share both due and on the right message."""
        made = self.closes_right + self.closes_false + self.closes_wrong_target
        return self.closes_right / made if made else 1.0

    @property
    def fact_recall(self) -> float:
        return self.facts_recalled / self.facts_current if self.facts_current else 1.0

    @property
    def change_accuracy(self) -> float:
        return self.changes_right / self.changes_judged if self.changes_judged else 1.0

    def as_dict(self) -> dict:
        out = {}
        for f in fields(self):
            value = getattr(self, f.name)
            out[f.name] = [value.tp, value.fp, value.fn] if isinstance(value, Counts) else value
        return out

@dataclass(frozen=True, slots=True)
class TicketScore:
    """One ticket: the end of it, and all its handoffs added up."""

    end: Score
    handoffs: Score
    complete: bool

    @property
    def correct(self) -> bool:
        s = self.all
        return (
            self.complete and s.commitments_correct
            and s.facts_recalled == s.facts_current and not s.facts_stale and not s.facts_contested
            and s.changes_right == s.changes_judged
            and s.offer_states_right == s.offer_states_judged
            and all(not c.fp and not c.fn for c in (
                s.disputes, s.failed_steps, s.offers, s.condition_alerts,
                s.rescue_close_correct, s.ambiguous_close_refrained, s.wrong_thing_not_closed,
            ))
        )

    @property
    def all(self) -> Score:
        return self.end + self.handoffs


def score_ticket(ticket: SimTicket, snapshots: Sequence[Snapshot]) -> TicketScore:
    end, handoffs = Score(), Score()
    for snap in snapshots:
        s = score_snapshot(ticket, snap)
        if snap.checkpoint.kind is Moment.END:
            end += s
        else:
            handoffs += s
    complete = set(checkpoints(ticket)) <= {snap.checkpoint for snap in snapshots}
    return TicketScore(end, handoffs, complete)


def score_snapshot(ticket: SimTicket, snap: Snapshot) -> Score:
    cp, gold = snap.checkpoint, ticket.gold
    planted = tuple(c for c in gold.commitments if c.seq <= cp.seq)
    promises = _unconditional(snap)
    pairs, spurious, missed = match(planted, promises)

    deadlines = sum(1 for g, f in pairs if same_deadline(g.due_at, f.due_at))
    statuses = sum(1 for g, f in pairs if _state(f.status) == _gold_state(g, cp))
    states = Counter(f"{_expected(g, cp)}->{f.status}" for g, f in pairs)
    closes = _closes(pairs, cp)

    alerted = [f for f in promises if alerted_at(f, cp)]
    matched = {id(f): g for g, f in pairs}
    true_alerts = sum(1 for f in alerted if id(f) in matched and _breached(matched[id(f)], cp))
    breached = sum(1 for g in planted if _breached(g, cp))
    unmatched = {(g.seq, g.owner.side) for g in missed} & {(f.seq, f.side) for f in spurious}
    unresolved = [f for f in spurious if (f.seq, f.side) in unmatched]

    judged, stale, contested, unjudged = _freshness(ticket, snap)
    changes_right, changes_judged = _changes(ticket, snap)
    current, recalled = _recall(ticket, snap)

    return Score(
        commitments=Counts(len(pairs), len(spurious), len(missed)),
        unassigned_alerts=sum(alerted_at(f, cp) for f in unresolved),
        unassigned_breaches=sum(_breached(g, cp) for g in missed
                                if (g.seq, g.owner.side) in unmatched),
        unassigned_terminal=sum(f.status not in (PromiseStatus.OPEN, PromiseStatus.CLAIMED)
                                for f in unresolved),
        deadlines_right=deadlines,
        deadlines_judged=len(pairs),
        statuses_right=statuses,
        statuses_judged=len(pairs),
        state_pairs=states,
        exact_right=sum(states[f"{s}->{s}"] for s in PromiseStatus),
        claims_while_owed=states["open->claimed"],
        destructive_false_closes=sum(
            states[f"{expected}->{actual}"]
            for expected in ("open", "claimed")
            for actual in ("fulfilled", "cancelled", "superseded")
        ),
        required_reviews=_required_reviews(planted, pairs, promises, cp),
        alerts=Counts(true_alerts, len(alerted) - true_alerts, breached - true_alerts),
        **closes,
        **_close_cases(ticket, pairs, cp),
        facts_judged=judged,
        facts_stale=stale,
        facts_contested=contested,
        facts_unjudged=unjudged,
        changes_right=changes_right,
        changes_judged=changes_judged,
        disputes=_disputes(ticket, snap),
        failed_steps=_failed_steps(ticket, snap),
        checkpoints=1,
        errors=int(snap.error is not None),
        facts_current=current,
        facts_recalled=recalled,
        **_offers(ticket, snap),
        claim_checks=_claim_checks(pairs, spurious, cp),
    )


def _unconditional(snap: Snapshot) -> list[Promise]:
    """The promises judged as promises: an activated offer is judged as an offer."""
    return [f for f in snap.promises if f.activated_seq is None]


def _offers(ticket: SimTicket, snap: Snapshot) -> dict:
    cp = snap.checkpoint
    gold = [g for g in ticket.gold.conditionals if g.seq <= cp.seq]
    found = {o.seq: o for o in snap.offers}
    hit = [g for g in gold if g.seq in found]
    due = {g.seq for g in gold if g.state_at(cp.seq) == "pending" and g.due_at <= cp.at}
    raised = {o.seq for o in snap.offers
              if o.state == "pending" and o.alertable and o.due_at and o.due_at <= cp.at}
    return {
        "offers": Counts(len(hit), len(found.keys() - {g.seq for g in gold}), len(gold) - len(hit)),
        "offer_states_right": sum(found[g.seq].state == g.state_at(cp.seq) for g in hit),
        "offer_states_judged": len(hit),
        "condition_alerts": Counts(len(raised & due), len(raised - due), len(due - raised)),
    }  # fmt: skip


# ------------------------------------------------------------- promises ----


def match(
    gold: Sequence[GoldCommitment], found: Sequence[Promise]
) -> tuple[list[tuple[GoldCommitment, Promise]], list[Promise], list[GoldCommitment]]:
    """Only mutually unique matches count. Dates and outcomes are being tested."""
    expected, observed = defaultdict(list), defaultdict(list)
    for g in gold:
        expected[g.seq, g.owner.side].append(g)
    for f in found:
        observed[f.seq, f.side].append(f)
    pairs = []
    for anchor, labels in expected.items():
        predictions = observed[anchor]
        if len(labels) == len(predictions) == 1:
            pairs.append((labels[0], predictions[0]))
            continue
        links = [(g, f) for g in labels for f in predictions if identifies(g.action, f)]
        left = Counter(id(g) for g, _ in links)
        right = Counter(id(f) for _, f in links)
        pairs.extend((g, f) for g, f in links if left[id(g)] == right[id(f)] == 1)
    used = {id(f) for _, f in pairs}
    seen = {id(g) for g, _ in pairs}
    return pairs, [f for f in found if id(f) not in used], [g for g in gold if id(g) not in seen]


def identifies(action: str, promise: Promise) -> bool:
    if not promise.source_quote:
        return bool(action) and action == promise.action
    return action_span(promise.source_quote, action) is not None


def action_span(text: str, action: str) -> tuple[int, int] | None:
    # Gold markers are verbatim spans. Do not match Ann inside Anna.
    hits = list(re.finditer(r"(?<!\w)" + re.escape(action) + r"(?!\w)", text))
    return hits[0].span() if action.strip() and len(hits) == 1 else None


def same_deadline(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= TOLERANCE


def alerted_at(p: Promise, cp: Checkpoint) -> bool:
    """A company promise held open past a deadline the method trusts."""
    return (
        p.side is Side.COMPANY
        and p.status is PromiseStatus.OPEN
        and p.alertable
        and p.due_at is not None
        and p.due_at <= cp.at
    )


def _expected(g: GoldCommitment, cp: Checkpoint) -> PromiseStatus:
    if not g.closed(cp.seq):
        return PromiseStatus.OPEN
    if g.report_only:
        return PromiseStatus.CLAIMED
    return {
        Fate.KEPT: PromiseStatus.FULFILLED,
        Fate.CANCELLED: PromiseStatus.CANCELLED,
        Fate.RENEGOTIATED: PromiseStatus.SUPERSEDED,
    }[g.fate]


def _required_reviews(planted, pairs, promises, cp: Checkpoint) -> Counts:
    """Compare visible evidence with policy separately from the hidden outcome."""
    due = {id(g) for g in planted if g.report_only and g.closed(cp.seq)
           and g.due_at is not None and g.due_at <= cp.at}
    raised = {id(f) for f in promises if f.status is PromiseStatus.CLAIMED
              and f.claim_check_at is not None and f.claim_check_at <= cp.at}
    right = sum(id(g) in due and id(f) in raised for g, f in pairs)
    return Counts(right, len(raised) - right, len(due) - right)


def _claim_checks(pairs, spurious: Sequence[Promise], cp: Checkpoint) -> Counts:
    def checked(f: Promise) -> bool:
        return (f.status is PromiseStatus.CLAIMED and f.claim_check_at is not None
                and f.claim_check_at <= cp.at)  # fmt: skip

    right = sum(1 for g, f in pairs if checked(f) and not g.closed(cp.seq))
    noise = sum(1 for g, f in pairs if checked(f) and g.closed(cp.seq))
    missed = sum(1 for g, f in pairs if f.status is PromiseStatus.CLAIMED and not checked(f)
                 and _breached(g, cp))  # fmt: skip
    return Counts(right, noise + sum(1 for f in spurious if checked(f)), missed)


def _state(status: PromiseStatus) -> str:
    if status is PromiseStatus.OPEN:
        return "owed"
    return "done" if status.done else "dropped"


def _gold_state(g: GoldCommitment, cp: Checkpoint) -> str:
    if not g.closed(cp.seq):
        return "owed"
    return "done" if g.done(cp.seq) else "dropped"


def _closes(pairs, cp: Checkpoint) -> dict[str, int]:
    out = dict.fromkeys(("closes_right", "closes_false", "closes_wrong_target", "closes_missed",
                         "suggestions_right", "suggestions_wrong"), 0)  # fmt: skip
    for g, f in pairs:
        closed, due = f.status is not PromiseStatus.OPEN, g.closed(cp.seq)
        if closed and not due:
            out["closes_false"] += 1
        elif closed and f.closed_seq is not None and f.closed_seq != g.resolved_seq:
            out["closes_wrong_target"] += 1
        elif closed:
            out["closes_right"] += 1
        elif due:
            out["closes_missed"] += 1
        for seq in f.suggested:
            right = due and seq == g.resolved_seq
            out["suggestions_right" if right else "suggestions_wrong"] += 1
    return out


def _close_cases(
    ticket: SimTicket, pairs: Sequence[tuple[GoldCommitment, Promise]], cp: Checkpoint
) -> dict[str, Counts]:
    out: dict[str, Counts] = {}
    # These cases name a target by message only.
    multiplicity = Counter(g.seq for g in ticket.gold.commitments)
    found = {g.seq: p for g, p in pairs if multiplicity[g.seq] == 1}
    for case in ticket.gold.close_cases:
        if case.seq > cp.seq:
            continue
        right = all(
            seq in found and found[seq].status is PromiseStatus.OPEN
            for seq in case.promise_seqs if seq != case.target_seq
        )  # fmt: skip
        if case.target_seq is not None:
            target = found.get(case.target_seq)
            right = (
                right
                and target is not None
                and target.status is PromiseStatus.FULFILLED
                and target.closed_seq in (None, case.seq)
            )
        key = case.kind.value
        out[key] = out.get(key, Counts()) + Counts(tp=int(right), fn=int(not right))
    return out


def _breached(g: GoldCommitment, cp: Checkpoint) -> bool:
    return (
        g.owner.side is Side.COMPANY
        and g.due_at is not None
        and g.due_at <= cp.at
        and not g.closed(cp.seq)
    )


# ---------------------------------------------------------------- facts ----


def fact_status(ticket: SimTicket, fact: GoldFact, seq: int) -> str | None:
    """What a planted value is after event ``seq``: current, stale or contested.

    None when it had not been said yet.
    """
    if fact.seq > seq:
        return None
    gold = ticket.gold
    if any(c.slot == fact.slot and c.old == fact.value and c.seq <= seq for c in gold.changes):
        return "stale"
    for d in gold.contradictions:
        if d.slot != fact.slot or fact.value not in d.values:
            continue
        if d.open_at(seq):
            return "contested"
        if d.settled_seq is not None and d.settled_seq <= seq and d.winner != fact.value:
            return "stale"
    return "current"


def presented(ticket: SimTicket, text: str, seq: int) -> dict[str, GoldFact]:
    """Per slot, the planted value a piece of text presents.

    When an item mentions several values of one slot ("was Лайт, now
    Премиум"), it is taken to present the latest one said.
    """
    found: dict[str, GoldFact] = {}
    for g in ticket.gold.facts:
        newer = g.slot not in found or g.seq > found[g.slot].seq
        if g.seq <= seq and newer and mentions(text, g.key):
            found[g.slot] = g
    return found


def _freshness(ticket: SimTicket, snap: Snapshot) -> tuple[int, int, int, int]:
    judged = stale = contested = unjudged = 0
    for item in snap.facts:
        values = presented(ticket, item.text, snap.checkpoint.seq)
        if not values:
            unjudged += 1
        for g in values.values():
            status = fact_status(ticket, g, snap.checkpoint.seq)
            judged += 1
            stale += status == "stale"
            contested += status == "contested"
    return judged, stale, contested, unjudged


def _recall(ticket: SimTicket, snap: Snapshot) -> tuple[int, int]:
    """Planted values current at the checkpoint, and how many the snapshot presents."""
    seq = snap.checkpoint.seq
    current = [g for g in ticket.gold.facts if fact_status(ticket, g, seq) == "current"]
    shown = {(g.slot, g.value) for item in snap.facts
             for g in presented(ticket, item.text, seq).values()}  # fmt: skip
    return len(current), sum(1 for g in current if (g.slot, g.value) in shown)


def _changes(ticket: SimTicket, snap: Snapshot) -> tuple[int, int]:
    seq = snap.checkpoint.seq
    shown = [g for item in snap.facts for g in presented(ticket, item.text, seq).values()]
    values = {(g.slot, g.value) for g in shown}
    judged = [c for c in ticket.gold.changes if c.seq <= seq]
    right = sum(
        1 for c in judged if (c.slot, c.new) in values and (c.slot, c.old) not in values
    )  # fmt: skip
    return right, len(judged)


def _key(ticket: SimTicket, slot: str, value: str) -> tuple[str, ...]:
    return next(f.key for f in ticket.gold.facts if f.slot == slot and f.value == value)


def _disputes(ticket: SimTicket, snap: Snapshot) -> Counts:
    seq = snap.checkpoint.seq
    gold = [d for d in ticket.gold.contradictions if d.open_at(seq)]
    remaining: list[Dispute] = list(snap.disputes)
    tp = 0
    for d in gold:
        keys = [_key(ticket, d.slot, v) for v in d.values]
        hit = next((x for x in remaining if all(mentions(x.text, k) for k in keys)), None)
        if hit is not None:
            remaining.remove(hit)
            tp += 1
    return Counts(tp, len(remaining), len(gold) - tp)


def _failed_steps(ticket: SimTicket, snap: Snapshot) -> Counts:
    seq = snap.checkpoint.seq
    gold = [f for f in ticket.gold.repeated_fixes if f.failed_seq <= seq]
    remaining: list[FailedStep] = list(snap.failed_steps)
    tp = 0
    for fix in gold:
        seqs = {fix.suggested_seq, fix.failed_seq, fix.repeated_seq}

        def recognised(step: FailedStep, fix=fix, seqs=seqs) -> bool:
            return bool({step.seq, step.failed_seq} & seqs) or mentions_any(step.action, fix.key)

        hit = next((s for s in remaining if recognised(s)), None)
        if hit is not None:
            remaining.remove(hit)
            tp += 1
    return Counts(tp, len(remaining), len(gold) - tp)


# ------------------------------------------------- where promises are lost ----


class Stage(StrEnum):
    RIGHT = "right"
    MISSED_BY_MODEL = "missed_by_model"
    DROPPED_BY_REDUCER = "dropped_by_reducer"
    MISHANDLED_LATER = "mishandled_later"
    #: Not on the answer of a method whose proposals are unknown.
    MISSING = "missing"


def attribute(
    ticket: SimTicket, end: Snapshot, proposed: Sequence[Sequence[Proposal]] | None = None
) -> dict[int, Stage]:
    """The stage each gold promise is in at the end, by the message it was made in."""
    cp = end.checkpoint
    pairs, _, missed = match([c for c in ticket.gold.commitments if c.seq <= cp.seq],
                             _unconditional(end))  # fmt: skip
    out = {}
    for g, f in pairs:
        wrong = _state(f.status) != _gold_state(g, cp) or alerted_at(f, cp) != _breached(g, cp)
        if wrong or g.seq not in out:
            out[g.seq] = Stage.MISHANDLED_LATER if wrong else Stage.RIGHT
    for g in missed:
        if proposed is None:
            out[g.seq] = Stage.MISSING
            continue
        said = proposed[g.seq - 1] if g.seq <= len(proposed) else ()
        made = any(isinstance(p, MakeCommitment) and p.owner.side is g.owner.side for p in said)
        out[g.seq] = Stage.DROPPED_BY_REDUCER if made else Stage.MISSED_BY_MODEL
    return out


def beat_outcomes(
    ticket: SimTicket, end: Snapshot, stages: dict[int, Stage]
) -> dict[str, Counter[str]]:
    """Per Round 8 beat: its promise's stage, or whether a promise was wrongly made."""
    out: dict[str, Counter[str]] = {}
    promised = {f.seq for f in _unconditional(end)}
    offered = {o.seq: o for o in end.offers}
    for beat in ticket.gold.beats:
        counts = out.setdefault(beat.kind.value, Counter())
        if beat.kind in PROMISE_BEATS:
            counts[stages[beat.seq].value] += 1
            continue
        if beat.kind in CORRECTION_BEATS:
            counts[_correction(ticket, end, beat.seq)] += 1
            continue
        counts["promise_made" if beat.seq in promised else "no_promise"] += 1
        if beat.kind is Beat.CONDITIONAL:
            counts["offer_recorded" if beat.seq in offered else "offer_missing"] += 1
            state = next(g for g in ticket.gold.conditionals if g.seq == beat.seq).state_at(
                end.checkpoint.seq)
            right = beat.seq in offered and offered[beat.seq].state == state
            counts[f"{state}_{'right' if right else 'wrong'}"] += 1
    return out


def _correction(ticket: SimTicket, end: Snapshot, seq: int) -> str:
    """How a corrected value ended: replaced by the new one, disputed, or neither."""
    new = next(f for f in ticket.gold.facts if f.seq == seq)
    old = max((f for f in ticket.gold.facts if f.slot == new.slot and f.seq < seq),
              key=lambda f: f.seq)  # fmt: skip
    if any(mentions(d.text, old.key) and mentions(d.text, new.key) for d in end.disputes):
        return "disputed"
    shown = {(g.slot, g.value) for item in end.facts
             for g in presented(ticket, item.text, end.checkpoint.seq).values()}  # fmt: skip
    if (new.slot, new.value) not in shown:
        return "new_missing"
    return "both_current" if (old.slot, old.value) in shown else "replaced"


# ------------------------------------------------------ when a method knows ----


@dataclass(frozen=True, slots=True)
class Timeliness:
    """Per planted promise, and per one broken by the label: the delay, or None for never."""

    promise_delays: tuple[timedelta | None, ...]
    alert_delays: tuple[timedelta | None, ...]


def timeliness(ticket: SimTicket, timeline: Sequence[Snapshot]) -> Timeliness:
    """When the answers in ``timeline`` first hold each promise, and alert on each broken one."""
    held = [_held(ticket, snap) for snap in timeline]
    until = [s.checkpoint.at for s in timeline[1:]] + [ticket.end]
    promise_delays, alert_delays = [], []
    for g in ticket.gold.commitments:
        said = ticket.events[g.seq - 1].at
        first = next((s.checkpoint.at for s, h in zip(timeline, held, strict=True)
                      if id(g) in h), None)  # fmt: skip
        promise_delays.append(first - said if first else None)
        if _broken(ticket, g):
            alert_delays.append(_alert(g, timeline, held, until))
    return Timeliness(tuple(promise_delays), tuple(alert_delays))


def _held(ticket: SimTicket, snap: Snapshot) -> dict[int, Promise]:
    planted = [c for c in ticket.gold.commitments if c.seq <= snap.checkpoint.seq]
    pairs, _, _ = match(planted, _unconditional(snap))
    return {id(g): f for g, f in pairs}


def _broken(ticket: SimTicket, g: GoldCommitment) -> bool:
    """A company promise still owed when its deadline passed within the ticket."""
    if g.owner.side is not Side.COMPANY or g.due_at is None or g.due_at > ticket.end:
        return False
    seq = max((e.seq for e in ticket.events if e.at <= g.due_at), default=0)
    return not g.closed(seq)


def _alert(g: GoldCommitment, timeline, held, until) -> timedelta | None:
    for snap, h, end in zip(timeline, held, until, strict=True):
        f = h.get(id(g))
        if f is None or f.due_at is None:
            continue
        fires = max(snap.checkpoint.at, f.due_at)
        if fires <= end and alerted_at(f, Checkpoint(snap.checkpoint.seq, fires, Moment.END)):
            # A deadline within a minute is the same deadline ("23:59" and "23:59:59").
            late = fires - g.due_at
            return late if abs(late) > TOLERANCE else timedelta(0)
    return None


@dataclass(frozen=True, slots=True)
class Stability:
    answers: int = 0
    promise_drops: int = 0
    promise_returns: int = 0
    reopened: int = 0
    due_changes: int = 0
    fact_drops: int = 0
    dispute_drops: int = 0
    #: (answer, promise) pairs closed while owed, or alerted on while not breached.
    false_closes: int = 0
    false_alerts: int = 0
    #: Stretches of consecutive answers with one false close or false alert, and
    #: of those, the ones no checkpoint answer shows.
    false_close_stretches: int = 0
    false_close_stretches_between: int = 0
    false_alert_stretches: int = 0
    false_alert_stretches_between: int = 0

    def __add__(self, other: Stability) -> Stability:
        return Stability(*(getattr(self, f.name) + getattr(other, f.name) for f in fields(self)))


def stability(ticket: SimTicket, timeline: Sequence[Snapshot]) -> Stability:
    """What changes between consecutive answers of ``timeline``, against the labels."""
    counts: Counter[str] = Counter(answers=len(timeline))
    seen: set = set()
    previous: _Answer | None = None
    stretches: dict[str, dict[tuple, bool]] = {"false_close": {}, "false_alert": {}}
    for snap in timeline:
        now = _Answer.of(ticket, snap)
        if previous is not None:
            dropped = previous.promises.keys() - now.promises.keys()
            counts["promise_drops"] += len(dropped)
            counts["promise_returns"] += len((now.promises.keys() - previous.promises.keys())
                                             & seen)  # fmt: skip
            for key in previous.promises.keys() & now.promises.keys():
                before, after = previous.promises[key], now.promises[key]
                counts["reopened"] += (before.status is not PromiseStatus.OPEN
                                       and after.status is PromiseStatus.OPEN)  # fmt: skip
                counts["due_changes"] += not same_deadline(before.due_at, after.due_at)
            counts["fact_drops"] += len((previous.facts - now.facts) & now.current)
            counts["dispute_drops"] += len((previous.disputes - now.disputes) & now.open)
        seen |= now.promises.keys()
        for kind, wrong in (("false_close", now.false_closes), ("false_alert", now.false_alerts)):
            counts[f"{kind}s"] += len(wrong)
            open_ = stretches[kind]
            for key in list(open_):
                if key not in wrong:
                    counts[f"{kind}_stretches_between"] += not open_.pop(key)
            for key in wrong:
                shown = open_.get(key, False) or snap.checkpoint.kind is not Moment.MESSAGE
                counts[f"{kind}_stretches"] += key not in open_
                open_[key] = shown
        previous = now
    for kind, open_ in stretches.items():
        counts[f"{kind}_stretches_between"] += sum(not shown for shown in open_.values())
    return Stability(**counts)


@dataclass(frozen=True, slots=True)
class _Answer:
    """One answer, keyed for comparison with the next: promises by (side, message)."""

    promises: dict[tuple, Promise]
    facts: frozenset[tuple[str, str]]
    current: frozenset[tuple[str, str]]
    disputes: frozenset[int]
    open: frozenset[int]
    false_closes: frozenset[tuple]
    false_alerts: frozenset[tuple]

    @classmethod
    def of(cls, ticket: SimTicket, snap: Snapshot) -> _Answer:
        cp, gold = snap.checkpoint, ticket.gold
        shared = Counter((g.owner.side, g.seq) for g in gold.commitments)

        def key(f):
            anchor = (f.side, f.seq)
            return (*anchor, f.source_quote or f.action) if shared[anchor] > 1 else anchor

        promises = {key(f): f for f in snap.promises}
        pairs, spurious, _ = match([c for c in gold.commitments if c.seq <= cp.seq],
                                   _unconditional(snap))  # fmt: skip
        closed = {key(f) for g, f in pairs
                  if f.status is not PromiseStatus.OPEN and not g.closed(cp.seq)}  # fmt: skip
        alerts = {key(f) for g, f in pairs if alerted_at(f, cp) and not _breached(g, cp)}
        alerts |= {key(f) for f in spurious if alerted_at(f, cp)}
        facts = {(g.slot, g.value) for item in snap.facts
                 for g in presented(ticket, item.text, cp.seq).values()}  # fmt: skip
        current = {(g.slot, g.value) for g in gold.facts
                   if fact_status(ticket, g, cp.seq) == "current"}  # fmt: skip
        return cls(promises, frozenset(facts), frozenset(current),
                   frozenset(_reported_disputes(ticket, snap)),
                   frozenset(i for i, d in enumerate(gold.contradictions) if d.open_at(cp.seq)),
                   frozenset(closed), frozenset(alerts))  # fmt: skip


def _reported_disputes(ticket: SimTicket, snap: Snapshot) -> set[int]:
    """The planted disputes, by index, that the snapshot reports."""
    out = set()
    for i, d in enumerate(ticket.gold.contradictions):
        keys = [_key(ticket, d.slot, v) for v in d.values]
        if any(all(mentions(x.text, k) for k in keys) for x in snap.disputes):
            out.add(i)
    return out
