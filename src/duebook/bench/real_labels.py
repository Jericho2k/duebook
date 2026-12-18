"""Validate labels and score commitments at the end of each ticket."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

from ..card import Party
from ..events import Side
from ..lifecycle import NoticeKind, notices
from ..store.codec import decode_card
from .generate import Fate, GoldCommitment
from .real_sources import instant, source_messages, to_ticket
from .result import PromiseStatus
from .score import Counts, alerted_at, match, same_deadline

OUTCOMES = ("update", "notification", "answer", "finding", "artifact", "external", "unsure")
STATES = {"open_observed", "claimed", "fulfilled", "cancelled", "superseded", "unknown"}
UNCLEAR = {"identity", "ownership", "conditional", "other"}
DRAFT_ANNOTATOR = "codex-gpt"


def index_labels(bundle, labels, bundle_sha):
    if labels["bundle_sha256"] != bundle_sha:
        raise ValueError("annotation was made for another bundle")
    by_ticket = {entry["ticket_id"]: entry for entry in labels["tickets"]}
    if len(by_ticket) != len(labels["tickets"]) or set(by_ticket) != {
        case["id"] for case in bundle["cases"]
    }:
        raise ValueError("annotation must cover every frozen ticket exactly once")
    return by_ticket


def review_counts(bundle, labels, bundle_sha):
    """Count complete blind annotations separately from draft or unresolved cases."""
    indexed = index_labels(bundle, labels, bundle_sha)
    counts = Counter(tickets=len(indexed), complete=0, met=0, breached=0)
    for case in bundle["cases"]:
        entry = indexed[case["id"]]
        if entry["review"] != "complete" or entry["annotator"].strip() in ("", DRAFT_ANNOTATOR):
            continue
        validate(case, entry)
        counts["complete"] += 1
        for action in entry["commitments"]:
            if outcome := action["deadline"].get("review"):
                counts[outcome["result"]] += 1
    return dict(counts)


def reviewed(bundle, labels, bundle_sha):
    by_ticket = index_labels(bundle, labels, bundle_sha)
    for case in bundle["cases"]:
        label = by_ticket[case["id"]]
        draft = label["review"] == "pending" and label["annotator"] == DRAFT_ANNOTATOR
        if not draft and (label["review"] != "complete"
                          or label["annotator"].strip() in ("", DRAFT_ANNOTATOR)):
            raise ValueError(f"unfinished human labels for {case['id']}")
        validate(case, label)
    return by_ticket


def validate(case, label):
    ticket = to_ticket(case)
    messages = {m["id"]: (seq, m) for seq, m in source_messages(case, ticket).items()}
    actors = {m["actor_id"] for _, m in messages.values()}

    def evidence(items, earliest=1):
        for item in items:
            seq, message = messages[item["message_id"]]
            quote = item["quote"]
            if seq < earliest or not quote.strip() or quote not in message["text"]:
                raise ValueError(f"invalid evidence for {case['id']} at {message['id']}")

    keys = set()
    for c in label["commitments"]:
        if (
            not c["id"].strip()
            or c["id"] in keys
            or not c["action"].strip()
            or not c["opening"]
            or c["owner_side"] not in ("customer", "company")
            or c["owner_actor_id"] is not None
            and c["owner_actor_id"] not in actors
        ):
            raise ValueError(f"invalid commitment identity or owner for {case['id']}")
        # Legacy drafts predate explicit acceptance criteria. Never infer them from predictions.
        if ("outcome" in c or "criterion" in c) and (
            c.get("outcome") not in OUTCOMES or not isinstance(c.get("criterion"), str)
            or not c["criterion"].strip()
            or c["outcome"] == "unsure" and c["fulfillment"]["state"] != "unknown"
        ):
            raise ValueError(f"invalid outcome or acceptance criterion for {case['id']}")
        keys.add(c["id"])
        evidence(c["opening"])
        first = messages[c["opening"][0]["message_id"]][0]
        evidence(c["opening"], first)
        deadline = c["deadline"]
        kind, at, source = deadline["kind"], deadline["at"], deadline["evidence"]
        if (
            kind not in ("absent", "exact", "ambiguous")
            or (kind == "exact") != bool(at)
            or kind != "absent"
            and not source
        ):
            raise ValueError(f"invalid deadline for {case['id']}")
        cutoff = instant(at) if at else None
        evidence(source, first)
        if review := deadline.get("review"):
            proof = review["evidence"]
            opened = instant(messages[c["opening"][0]["message_id"]][1]["at"])
            if (kind != "exact" or c["owner_side"] != "company" or not proof
                    or review["result"] not in ("met", "breached")
                    or not opened < cutoff <= ticket.end):
                raise ValueError(f"invalid deadline review for {case['id']}")
            evidence(proof, first + 1)
            times = [instant(messages[e["message_id"]][1]["at"]) for e in proof]
            if (review["result"] == "breached" and max(times) < cutoff
                    or review["result"] == "met" and min(times) > cutoff):
                raise ValueError(f"deadline evidence on wrong side of cutoff for {case['id']}")
        state, source = c["fulfillment"]["state"], c["fulfillment"]["evidence"]
        if state not in STATES or state != "unknown" and not source:
            raise ValueError(f"invalid fulfillment for {case['id']}")
        evidence(source, first)
        if c.get("outcome") and state in ("fulfilled", "claimed"):
            evidence(source, first + 1)
    for item in label["ambiguous"]:
        if item["kind"] not in UNCLEAR or not item["evidence"] or not item["note"].strip():
            raise ValueError(f"invalid ambiguity for {case['id']}")
        evidence(item["evidence"])


def label_differences(first, second):
    """Compare two annotation sheets before consulting any reader predictions."""
    def anchors(ticket):
        groups = {}
        for c in ticket["commitments"]:
            key = c["opening"][0]["message_id"], c["owner_side"]
            groups.setdefault(key, []).append(c)
        return groups

    def sources(c):
        return {e["message_id"] for e in c["fulfillment"]["evidence"]}

    for ticket, draft in first.items():
        review = second[ticket]
        old, new = anchors(draft), anchors(review)
        excluded = {item["evidence"][0]["message_id"] for t in (draft, review)
                    for item in t["ambiguous"] if item["kind"] in ("identity", "ownership")}
        for key in sorted(old.keys() | new.keys()):
            left, right = old.get(key, []), new.get(key, [])
            if key[0] in excluded:
                changes = ["ambiguous"]
            elif len(left) > 1 or len(right) > 1:
                changes = ["shared opening"]
            elif not left or not right:
                changes = ["review only" if right else "original only"]
            else:
                a, b = left[0], right[0]
                changes = []
                x, y = a["deadline"], b["deadline"]
                if x["kind"] != y["kind"] or (x["at"] and instant(x["at"]) != instant(y["at"])):
                    changes.append("deadline")
                if a["fulfillment"]["state"] != b["fulfillment"]["state"]:
                    changes.append("state")
                elif a["fulfillment"]["state"] != "unknown" and sources(a) != sources(b):
                    changes.append("proof message")
            yield ticket, *key, len(left), len(right), changes


def _at_deadline(g, result, trace):
    """Use only the prefix visible at the cutoff, even after a later confirmation."""
    frame = next((f for f in reversed(trace) if instant(f["at"]) <= g.due_at), None)
    if not frame or "card" not in frame or frame["seq"] < g.seq:
        return {"unscorable": 1}
    card = decode_card(frame["card"])
    ids = {c.id for c in card.commitments if c.source.seq == g.seq
           and c.owner.side is Side.COMPANY and not c.activated_by}
    raised = [n for n in notices(card, g.due_at)
              if n.kind is NoticeKind.BREACHED and n.commitment_id in ids]
    if result == "met":
        return {"met": 1, "false_at_due": int(bool(raised))}
    caught = len(ids) == 1 and len(raised) == 1 and same_deadline(raised[0].due_at, g.due_at)
    return {"breached": 1, "caught_at_due": int(caught)}


def _word_blocks(trace):
    """Deduplicate retries by the actual proof message, including historical checks."""
    if not trace or "card" not in trace[-1]:
        return set()
    card = decode_card(trace[-1]["card"])
    blocked = set()
    for frame in trace:
        for rejection in frame.get("rejections", ()):
            if rejection["reason"] not in ("not_about_target", "ambiguous_target"):
                continue
            p = rejection["proposal"]
            if (p["type"] != "ResolveCommitment" or p.get("partial") or p.get("disputed")
                    or (p.get("verification") or {}).get("verdict") != "yes"):
                continue
            target = card.commitment(p["commitment_id"])
            if target:
                proof = p.get("evidence_id") or frame["event_id"]
                blocked.add((target.source.seq, target.owner.side, proof))
    return blocked


def deadline_audit(case, label, snapshots):
    """Compare potential notices with independently reviewed, unambiguous deadline outcomes."""
    ticket = to_ticket(case)
    ids = {m["id"]: seq for seq, m in source_messages(case, ticket).items()}
    excluded = {ids[a["evidence"][0]["message_id"]] for a in label["ambiguous"]
                if a["kind"] in ("identity", "ownership")}
    company = [(ids[c["opening"][0]["message_id"]], c["deadline"])
               for c in label["commitments"] if c["owner_side"] == "company"]
    multiplicity = Counter(seq for seq, _ in company)
    reviewed = {}
    for seq, due in company:
        if (label.get("review") == "complete" and due.get("review")
                and seq not in excluded and multiplicity[seq] == 1):
            reviewed[seq, instant(due["at"])] = due["review"]["result"]
    counts = Counter(reviewed.values())
    alerts, claims = Counter(), Counter()
    # A clock tick can happen between turns. At a tie use the complete visible prefix.
    times = {s.checkpoint.at for s in snapshots} | {at for _, at in reviewed}
    times.update(p.due_at for s in snapshots for p in s.promises
                 if p.due_at and s.checkpoint.at <= p.due_at <= ticket.end)
    for at in sorted(times):
        snap = next((s for s in reversed(snapshots) if s.checkpoint.at <= at), None)
        if not snap:
            continue
        cp = replace(snap.checkpoint, at=at)
        active = Counter((p.seq, p.due_at) for p in snap.promises if alerted_at(p, cp))
        alerts |= active
        claims |= Counter((p.seq, p.claim_check_at) for p in snap.promises
                          if p.claim_check_at and p.claim_check_at <= at)
        for (seq, due), result in reviewed.items():
            if due != at:
                continue
            matches = [p for p in snap.promises if p.seq == seq and p.side is Side.COMPANY]
            if len(matches) == 1 and alerted_at(matches[0], cp) and matches[0].due_at == due:
                counts["caught" if result == "breached" else "false"] += 1
    counts.update(alerts=alerts.total(), checks=claims.total(),
                  unjudged=alerts.total() - counts["caught"] - counts["false"])
    return counts, alerts


def compare(case, label, snapshot, trace=()):
    """Use synthetic anchor matching, then grade only evidence-backed fields."""
    ticket = to_ticket(case)
    ids = {m["id"]: seq for seq, m in source_messages(case, ticket).items()}
    blocked = _word_blocks(trace)
    excluded = {
        ids[item["evidence"][0]["message_id"]]
        for item in label["ambiguous"]
        if item["kind"] in ("identity", "ownership")
    }
    labelled = [
        c for c in label["commitments"] if ids[c["opening"][0]["message_id"]] not in excluded
    ]
    gold = [
        GoldCommitment(
            ids[c["opening"][0]["message_id"]],
            Party(c["owner_side"]),
            c["action"],
            instant(c["deadline"]["at"]) if c["deadline"]["at"] else None,
            Fate.OPEN,
        )
        for c in labelled
    ]
    found = [p for p in snapshot.promises if p.activated_seq is None and p.seq not in excluded]
    labels = dict(zip(map(id, gold), labelled, strict=True))
    gold_anchors = Counter((g.seq, g.owner.side) for g in gold)
    found_anchors = Counter((p.seq, p.side) for p in found)
    counts: Counter[str] = Counter(excluded_anchors=len(excluded))
    errors = []

    # Count coverage by opening multiplicity, but never guess a shared action.
    shared = {k for k in gold_anchors.keys() & found_anchors.keys()
              if max(gold_anchors[k], found_anchors[k]) > 1}
    pairs, extra, missing = match(
        [g for g in gold if (g.seq, g.owner.side) not in shared],
        [p for p in found if (p.seq, p.side) not in shared],
    )

    # Keep missed promises in the denominator. A shared anchor cannot identify
    # which action was due, even if a predicted date happens to match.
    overdue = set()
    for g in gold:
        c = labels[id(g)]
        if c["fulfillment"]["state"] != "unknown":
            counts["expected_states"] += 1
        if c["fulfillment"]["state"] == "fulfilled":
            counts["expected_fulfillments"] += 1
            anchor = g.seq, g.owner.side
            if gold_anchors[anchor] > 1 or found_anchors[anchor] > 1:
                counts["shared_fulfillments"] += 1
            elif not found_anchors[anchor]:
                counts["missing_fulfillments"] += 1
            else:
                counts["matched_fulfillments"] += 1
            if "outcome" in c and label.get("review") == "complete":
                counts["expected_" + c["outcome"]] += 1
        if g.due_at is None:
            continue
        if gold_anchors[g.seq, g.owner.side] > 1 or (g.seq, g.owner.side) in shared:
            counts["exact_shared"] += 1
            continue
        counts["exact_expected"] += 1
        review = labels[id(g)]["deadline"].get("review")
        if review and label["review"] == "complete":
            counts.update(_at_deadline(g, review["result"], trace))
        if (g.owner.side is Side.COMPANY and g.due_at <= snapshot.checkpoint.at
                and labels[id(g)]["fulfillment"]["state"] == "open_observed"):
            overdue.add(g.seq)
    if overdue:
        counts["breach_expected"] = len(overdue)
    for p in snapshot.promises:
        if p.status == PromiseStatus.FULFILLED and p.activated_seq is None:
            counts["unverified_fulfillments"] += 1
        if alerted_at(p, snapshot.checkpoint):
            counts["breach_alerts"] += 1
        if (p.status is PromiseStatus.CLAIMED and p.claim_check_at
                and p.claim_check_at <= snapshot.checkpoint.at):
            counts["claim_reviews"] += 1

    def error(kind, *seqs):
        errors.append((kind, tuple(dict.fromkeys(seq for seq in seqs if seq is not None))))

    for anchor in sorted(shared):
        seq, _ = anchor
        error("identity_review_multiple_actions", seq)
        counts["partial_opening"] += max(0, gold_anchors[anchor] - found_anchors[anchor])
        for _ in range(found_anchors[anchor] - gold_anchors[anchor]):
            error("extra_commitment_same_anchor", seq)
    for g in missing:
        counts["absent_opening"] += 1
        later = {ids[e["message_id"]] for e in labels[id(g)]["opening"][1:]}
        swapped = any(p.seq == g.seq and p.side != g.owner.side for p in extra)
        if swapped:
            error("owing_side_mismatch", g.seq)
        elif alternate := next(
            (p for p in extra if p.seq in later and p.side == g.owner.side), None
        ):
            error("possible_restatement_anchor", g.seq, alternate.seq)
        else:
            error("missed_commitment_anchor", g.seq)
    for p in extra:
        kind = "extra_commitment_same_anchor" if gold_anchors[p.seq, p.side] else "spurious_anchor"
        error(kind, p.seq)
    for g, p in pairs:
        anchor = g.seq, g.owner.side
        c = labels[id(g)]
        deadline, fulfillment = c["deadline"], c["fulfillment"]
        if deadline["kind"] != "ambiguous":
            counts["deadline_judged"] += 1
            if same_deadline(g.due_at, p.due_at):
                counts["deadline_right"] += 1
                if g.due_at is not None:
                    counts["exact_right"] += 1
                    if g.seq in overdue and alerted_at(p, snapshot.checkpoint):
                        counts["breach_right"] += 1
            else:
                error(
                    "invented_deadline"
                    if g.due_at is None
                    else "missed_deadline"
                    if p.due_at is None
                    else "wrong_deadline",
                    g.seq,
                )
        state = fulfillment["state"]
        source = [ids[e["message_id"]] for e in fulfillment["evidence"]]
        if state == "unknown":
            counts["fulfillment_unknown"] += 1
            continue
        if p.status == PromiseStatus.FULFILLED:
            counts["unverified_fulfillments"] -= 1
        expected = PromiseStatus.OPEN if state == "open_observed" else PromiseStatus(state)
        counts["status_judged"] += 1
        counts[f"{expected} → {p.status}"] += 1
        if p.status == expected:
            counts["status_right"] += 1
            if p.status == PromiseStatus.FULFILLED and p.closed_seq in source:
                counts["fulfilled_with_evidence"] += 1
                if "outcome" in c and label.get("review") == "complete":
                    counts["sourced_" + c["outcome"]] += 1
            if p.status != PromiseStatus.OPEN and p.closed_seq not in source:
                error("wrong_or_missing_closing_evidence", g.seq, p.closed_seq, *source)
        elif p.status == PromiseStatus.FULFILLED:
            error("unsupported_fulfillment", g.seq, p.closed_seq, *source)
        elif expected == PromiseStatus.FULFILLED:
            error("missed_fulfillment", g.seq, *source)
            if any((*anchor, ticket.events[seq - 1].id) in blocked for seq in source):
                error("verified_proof_blocked_by_words", g.seq, *source)
        else:
            error("wrong_commitment_state", g.seq, p.closed_seq, *source)
    hits = (gold_anchors & found_anchors).total()
    return Counts(hits, len(found) - hits, len(gold) - hits), counts, errors
