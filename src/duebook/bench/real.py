"""Public support evaluation inputs and reporting for the existing benchmark."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path
from zoneinfo import ZoneInfo

from ..events import Side
from ..extract.client import DECISION_MODEL, DEFAULT_MODEL, openrouter_fields, settings_for
from ..extract.cost import PRICES, Usage
from ..lifecycle import NoticeKind, notices
from ..store.codec import decode_card
from ..temporal import WorkCalendar
from .baselines.full_context import (
    CONTEXTS,
    LEDGER_TOKENS,
    STAGES,
    ArrivalReview,
    FullContext,
    KnownPromises,
    arrival_inputs,
    known_answers,
    known_input,
    ledger_bound,
    ledger_inputs,
    ledger_snapshots,
    public_turns,
)
from .decisions import (
    DecisionReview,
    acceptance_replay,
    decision_client,
    evidence_matches,
    frozen_kind,
    guarded_evidence,
    opening_positions,
    reassess_inputs,
    recheck_input,
    semantic_inputs,
    split_evidence,
    validate_inputs,
    variants,
)
from .evidence import AnswerReview, EvidenceReview
from .experiment import make_methods, run_all, run_of, saved
from .meter import Ledger
from .methods import Recorded
from .real_labels import (
    OUTCOMES,
    compare,
    deadline_audit,
    index_labels,
    label_differences,
    review_counts,
    reviewed,
    validate,
)
from .real_mendeley import prepare as prepare_mendeley
from .real_sources import instant, read, read_frozen, source_messages, to_ticket, write
from .result import Checkpoint, Moment, Promise, checkpoints, from_card, snapshot_of
from .score import Counts

ROUTE = "OpenRouter / DeepInfra FP8 / " + DEFAULT_MODEL
PAIRED_ROUTE = ROUTE + " + Google Vertex global / " + DECISION_MODEL
SHADOW = {"reassess": ArrivalReview,
          "arrival": ArrivalReview, "semantic": ArrivalReview, "recheck": ArrivalReview,
          "paired": DecisionReview, "ledger": FullContext, "criteria": KnownPromises,
          "0011": EvidenceReview, "0012": AnswerReview,
          "0013": AnswerReview, "context": AnswerReview, "openings": AnswerReview,
          "scoped": AnswerReview}
CALENDAR = WorkCalendar(ZoneInfo("Asia/Amman"), frozenset({6, 0, 1, 2, 3}))


def estimate(bundle):
    # Round 10 test5 used about 2,460 input and 106 output tokens per call, across all calls.
    # Charge for two occurrences of the current source body's bytes, plus fixed/card context.
    pricing = PRICES[DEFAULT_MODEL]
    groups = defaultdict(Counter)
    for case in bundle["cases"]:
        group = groups[case["cohort"]]
        group["tickets"] += 1
        for message in case["messages"]:
            group["messages"] += 1
            if not message["text"].strip():
                continue
            group["readable_messages"] += 1
            body = len(message["text"].encode("utf-8"))
            for key, calls, context, output in (
                ("expected_usd", 1.1, 3_000, 150),
                ("stress_usd", 2.0, 6_000, 1_500),
            ):
                group[key] += (
                    calls
                    * ((context + 2 * body) * pricing.input_per_m + output * pricing.output_per_m)
                    / 1_000_000
                )
        for key, calls in (("expected_usd", 50), ("stress_usd", 150)):
            group[key] += calls * (6400 * pricing.input_per_m + 4000 * pricing.output_per_m) / 1e6
    return {
        "route": ROUTE,
        "pricing_per_million": asdict(pricing),
        "cohorts": dict(groups),
        "expected_usd": sum(g["expected_usd"] for g in groups.values()),
        "stress_usd": sum(g["stress_usd"] for g in groups.values()),
    }


def paired_estimate(bundle):
    # Approximate text-only planning envelope. Actual caps use each serialized batch.
    n = sum(bool(m["text"].strip()) for c in bundle["cases"] for m in c["messages"])
    prices = {k: PRICES[k] for k in (DEFAULT_MODEL, DECISION_MODEL)}
    return {"route": PAIRED_ROUTE, "messages": n,
            "prices": {k: asdict(p) for k, p in prices.items()},
            "expected_usd": n * sum(1500*p.input_per_m + 100*p.output_per_m
                                    for p in prices.values()) / 1e6}


def ledger_estimate(bundle):
    rows = [(digest, size) for c in bundle["cases"]
            for _, _, _, digest, size in ledger_inputs(to_ticket(c))]
    price = PRICES[DEFAULT_MODEL]
    return {"route": ROUTE, "calls": len(rows), "max_tokens": LEDGER_TOKENS,
            "inputs_sha256": hashlib.sha256("".join(h for h, _ in rows).encode()).hexdigest(),
            "expected_usd": sum((size / 3 * price.input_per_m + 300 * price.output_per_m)
                                / 1e6 for _, size in rows),
            "stress_usd": sum(ledger_bound(size) for _, size in rows)}


def known_targets(case, label):
    """Keep only the first source, side and action. Never forward a label record."""
    messages = source_messages(case, to_ticket(case))
    ids = {m["id"]: i for i, m in messages.items()}
    excluded = {a["evidence"][0]["message_id"] for a in label["ambiguous"]
                if a["kind"] in ("identity", "ownership")}
    targets = {}
    for c in label["commitments"]:
        first = c["opening"][0]["message_id"]
        if first not in excluded:
            targets[c["id"]] = {"opening": ids[first], "side": c["owner_side"],
                                "action": c["action"]}
    return targets


def criteria_estimate(bundle, labels):
    hashes, size = [], 0
    for case in bundle["cases"]:
        turns = public_turns(to_ticket(case))
        for target in known_targets(case, labels[case["id"]]).values():
            if target["opening"] not in {t[0] for t in turns}:
                raise ValueError("unavailable opening")
            if target["opening"] == turns[-1][0]:
                continue
            for stage in STAGES:
                _, _, digest, n = known_input(target, turns, stage)
                hashes.append(digest)
                size += n
    price = PRICES[DEFAULT_MODEL]
    return {"route": ROUTE, "calls": len(hashes), "max_tokens": 384,
            "inputs_sha256": hashlib.sha256("".join(hashes).encode()).hexdigest(),
            "expected_usd": ((size / 3 + 50 * len(hashes)) * price.input_per_m
                             + 70 * len(hashes) * price.output_per_m) / 1e6}


def arrival_plan(bundle, labels, source):
    if source.get("shadow_rule") != "criteria" or source["route"] != ROUTE:
        raise ValueError("need the frozen criteria comparison")
    runs = {r["ticket"]: run_of(r) for r in source["runs"]}
    if len(runs) != len(source["runs"]) or set(runs) != set(labels):
        raise ValueError("incomplete frozen criteria")
    inputs = {c["id"]: list(arrival_inputs(to_ticket(c), known_targets(c, labels[c["id"]]),
                                           runs[c["id"]])) for c in bundle["cases"]}
    return inputs, _effect_estimate(inputs)


def semantic_plan(bundle, baseline, paired):
    keys = {c["id"] for c in bundle["cases"]}
    control, arms = _paired_inputs(keys, paired, baseline, scoped=True)
    inputs = {}
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        base, gemini = control[key], arms[key, "gemini"]
        validate_inputs(ticket, base, arms[key, "deepseek"], gemini)
        inputs[key] = list(semantic_inputs(ticket, base, gemini))
    return inputs, _effect_estimate(inputs)


def _target_matches(ticket, base, gemini):
    return {(cid, first, p.closed_seq) for arm, cid, first, p, _ in
            acceptance_replay(ticket, base, gemini)
            if arm == "targeted match" and p.status == "fulfilled"}


def recheck_plan(bundle, baseline, paired_run, prior):
    inputs, effects, control, arms = _semantic_source(bundle, prior, baseline, paired_run)
    for case in bundle["cases"]:
        key = case["id"]
        matches = _target_matches(to_ticket(case), control[key], arms[key, "gemini"])
        flagged = []
        for row, (cid, first, proof, vote) in zip(inputs[key], effects[key], strict=True):
            kind = control[key].detail["kinds"].get(cid, {}).get("result")
            if ((cid, first, proof) not in matches
                    or not _semantic_support(kind, vote["effect"], vote["fulfills"])):
                flagged.append(recheck_input(row))
        inputs[key] = flagged
    return inputs, _effect_estimate(inputs)


def _recheck_votes(bundle, baseline, paired_run, semantic_run, record):
    prior, sha = read_frozen(semantic_run)
    if (record.get("shadow_rule") != "recheck" or sha != record.get("semantic_sha256")
            or any(record[k] != prior[k] for k in (
                "route", "bundle_sha256", "labels_sha256", "shadow_of", "paired_sha256"))):
        raise ValueError("wrong semantic source")
    inputs, estimate = recheck_plan(bundle, baseline, paired_run, prior)
    effects = _checked_effects(record, inputs, estimate)
    votes = {(key, cid, first, proof): v for key, rows in effects.items()
             for cid, first, proof, v in rows}
    return prior, votes


def reassess_plan(bundle, baseline, paired_run, semantic_run, record):
    prior, votes = _recheck_votes(bundle, baseline, paired_run, semantic_run, record)
    inputs, effects, control, arms = _semantic_source(bundle, prior, baseline, paired_run)
    proposals = {}
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        checks = []
        matches = _target_matches(ticket, control[key], arms[key, "gemini"])
        for row, (cid, first, proof, answer) in zip(inputs[key], effects[key], strict=True):
            data = json.loads(row[1][1]["content"])
            vote = votes.get((key, cid, first, proof))
            policies = dict(_review_policies(data, (cid, first, proof) in matches, answer, vote))
            accepted = policies["Typed recheck"]
            proposals[key, cid, first, proof] = accepted, frozen_kind(data["kind"], data["promise"])
            if not accepted:
                checks.extend(reassess_inputs(ticket, row))
        inputs[key] = checks
    return inputs, _effect_estimate(inputs), proposals


def _effect_estimate(inputs):
    hashes = []
    size = calls = 0
    for rows in inputs.values():
        unique = {k[-1]: n for k, _, _, n in rows}
        calls += len(unique)
        size += sum(unique.values())
        hashes.extend(k for k, _, _, _ in rows)
    price = PRICES[DEFAULT_MODEL]
    return dict(route=ROUTE, calls=calls, judgments=len(hashes), max_tokens=64,
                inputs_sha256=hashlib.sha256(json.dumps(hashes).encode()).hexdigest(),
                expected_usd=(size / 3 * price.input_per_m
                              + 12 * calls * price.output_per_m) / 1e6)


def annotation_sheet(bundle, bundle_sha):
    return {
        "bundle_sha256": bundle_sha,
        "tickets": [
            {
                "ticket_id": case["id"],
                "review": "pending",
                "annotator": "",
                "commitments": [],
                "ambiguous": [],
            }
            for case in bundle["cases"]
        ],
    }


def preflight(bundle_sha, labels_sha, approval, projection, max_usd, route=ROUTE):
    if (
        approval.get("bundle_sha256") != bundle_sha
        or approval.get("labels_sha256") != labels_sha
        or approval.get("route") != route
        or approval.get("external_inference") is not True
        or not approval.get("approved_by", "").strip()
        or not approval.get("rights_and_provider_basis", "").strip()
    ):
        raise ValueError("live run requires documented source and provider clearance for this draw")
    if approval.get("estimate") != projection:
        raise ValueError("live run requires the current, reviewed cost estimate")
    if not math.isfinite(max_usd) or not 0 < max_usd <= approval["max_usd"]:
        raise ValueError("budget must be positive and within approval")


def reference_method(ledger, *, recorded=None):
    (method,) = make_methods(("event_memory",), DEFAULT_MODEL, ledger, CALENDAR, recorded=recorded)
    method.capture_trace = True
    return method


def offline(bundle, labels, bundle_sha, out):
    by_ticket = index_labels(bundle, labels, bundle_sha)
    tickets = []
    for case in bundle["cases"]:
        validate(case, by_ticket[case["id"]])
        tickets.append(to_ticket(case))
    ledger = Ledger(0, PRICES[DEFAULT_MODEL])
    method = reference_method(
        ledger, recorded={ticket.ticket_id: Recorded() for ticket in tickets}
    )
    runs = run_all([method], tickets, 1)
    if ledger.usd() or any(
        run.failure or run.usage.calls or len(run.detail["event_trace"]) != len(ticket.events)
        for ticket, run in zip(tickets, runs, strict=True)
    ):
        raise ValueError("offline fold did not complete with empty proposals")
    anchors = {}
    for case, run in zip(bundle["cases"], runs, strict=True):
        (scored, _, _) = compare(case, by_ticket[run.ticket_id], run.snapshots[-1])
        anchors[run.ticket_id] = asdict(scored)
    write(out, {"bundle_sha256": bundle_sha, "spend_usd": 0, "runs": [saved(r) for r in runs],
                "empty_proposal_anchor_counts": anchors})


def private_method(ledger):
    method = reference_method(ledger)
    for field in ("model", "escalation", "verifier", "reconciler"):
        client = getattr(method, field)
        if client is None:
            continue
        provider = openrouter_fields(
            client.settings or settings_for(client.model, client.reasoning)
        )["provider"]
        setattr(
            method,
            field,
            replace(
                client,
                extra=client.extra
                | {
                    "provider": provider | {"zdr": True, "data_collection": "deny"},
                },
            ),
        )
    return method


def live(bundle, labels_path, bundle_sha, approval, max_usd, out, baseline=None, paired_run=None,
         semantic_run=None, recheck_run=None):
    projection = estimate(bundle)
    labels, labels_sha = read_frozen(labels_path)
    arrival = approval.get("shadow_rule") == "arrival"
    if bool(recheck_run) != (approval.get("shadow_rule") == "reassess"):
        raise ValueError("--recheck-run required exclusively for reassessment")
    recheck = bool(recheck_run) or approval.get("shadow_rule") == "recheck"
    if bool(semantic_run) != recheck:
        raise ValueError("--semantic-run required exclusively for recheck")
    semantic = recheck or approval.get("shadow_rule") == "semantic"
    paired = approval.get("shadow_rule") == "paired"
    simple = approval.get("shadow_rule") == "ledger"
    criteria = approval.get("shadow_rule") == "criteria"
    if paired_run and not (simple or criteria or semantic):
        raise ValueError("--paired-run requires a ledger, criteria or semantic approval")
    route = PAIRED_ROUTE if paired else ROUTE
    if paired:
        projection = paired_estimate(bundle)
    if simple:
        projection = ledger_estimate(bundle)
    if semantic:
        if not baseline or not paired_run:
            raise ValueError("semantic needs frozen scoped and paired runs")
        judgments, digest = read_frozen(paired_run)
        if recheck:
            prior, prior_sha = read_frozen(semantic_run)
            if approval.get("semantic_sha256") != prior_sha:
                raise ValueError("unapproved semantic comparison")
            if recheck_run:
                saved_run, saved_sha = read_frozen(recheck_run)
                if approval.get("recheck_sha256") != saved_sha:
                    raise ValueError("unapproved recheck")
                inputs, projection, _ = reassess_plan(
                    bundle, baseline, paired_run, semantic_run, saved_run)
            else:
                inputs, projection = recheck_plan(bundle, baseline, paired_run, prior)
        else:
            inputs, projection = semantic_plan(bundle, baseline, judgments)
    if arrival:
        if not baseline:
            raise ValueError("provide frozen criteria")
        indexed = reviewed(bundle, labels, bundle_sha)
        inputs, projection = arrival_plan(bundle, indexed, read(baseline))
    elif criteria:
        indexed = reviewed(bundle, labels, bundle_sha)
        projection = criteria_estimate(bundle, indexed)
    preflight(bundle_sha, labels_sha, approval, projection, max_usd, route)
    if not (criteria or arrival):
        indexed = reviewed(bundle, labels, bundle_sha)
    metadata = {}
    if baseline:
        record, sha = read_frozen(baseline)
        if (approval.get("shadow_of") != sha or record["bundle_sha256"] != bundle_sha
                or record["labels_sha256"] != labels_sha or record["route"] != ROUTE):
            raise ValueError("unapproved shadow source")
        frozen = {r["ticket"]: run_of(r) for r in record["runs"]}
        if len(frozen) != len(record["runs"]) or set(frozen) != {c["id"] for c in bundle["cases"]}:
            raise ValueError("incomplete shadow source")
        rule = approval.get("shadow_rule", "0011")
        if rule not in SHADOW:
            raise ValueError("unapproved shadow rule")
        metadata = {"shadow_of": sha, "shadow_rule": rule}
    elif approval.get("shadow_of") or "shadow_rule" in approval:
        raise ValueError("approval covers shadow reviews only")
    if simple or criteria or semantic:
        if (not paired_run or record.get("shadow_rule") != "scoped"
                or any(r.detail.get("rule") != "scoped" for r in frozen.values())):
            raise ValueError(f"{rule} needs frozen scoped and paired runs")
        if not semantic:
            judgments, digest = read_frozen(paired_run)
        if approval.get("paired_sha256") != digest:
            raise ValueError("unapproved paired comparison")
        if not semantic:
            _paired_report(bundle, indexed, judgments, baseline, None)
        metadata["paired_sha256"] = digest
        if recheck:
            metadata["semantic_sha256"] = prior_sha
            if recheck_run:
                metadata["recheck_sha256"] = saved_sha
    if not os.environ.get("DUEBOOK_OPENROUTER_API_KEY"):
        raise ValueError("live evaluation requires DUEBOOK_OPENROUTER_API_KEY")
    journal = out.with_suffix(".journal.jsonl")
    if out.exists():
        raise ValueError(f"result already exists at {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    # An interrupted run keeps its partial journal. Reusing its name would reset the spend ledger.
    journal.touch(exist_ok=False, mode=0o600)
    ledger = Ledger(max_usd, PRICES[DEFAULT_MODEL])
    if arrival or semantic:
        client = decision_client(os.environ["DUEBOOK_OPENROUTER_API_KEY"], DEFAULT_MODEL)
        methods = [ArrivalReview(replace(client, max_tokens=projection["max_tokens"]),
                                 ledger, inputs)]
    elif criteria:
        client = decision_client(os.environ["DUEBOOK_OPENROUTER_API_KEY"], DEFAULT_MODEL)
        targets = {c["id"]: list(known_targets(c, indexed[c["id"]]).values())
                   for c in bundle["cases"]}
        methods = [KnownPromises(replace(client, max_tokens=projection["max_tokens"]),
                                 ledger, targets)]
    elif simple:
        client = decision_client(os.environ["DUEBOOK_OPENROUTER_API_KEY"], DEFAULT_MODEL)
        methods = [FullContext(replace(client, max_tokens=LEDGER_TOKENS),
                               ledger, CALENDAR, name="ledger")]
    elif paired:
        key = os.environ["DUEBOOK_OPENROUTER_API_KEY"]
        methods = [DecisionReview(decision_client(key, model), ledger, frozen)
                   for model in (DEFAULT_MODEL, DECISION_MODEL)]
    else:
        method = private_method(ledger)
        if baseline:
            method = (AnswerReview(method, frozen, rule) if SHADOW[rule] is AnswerReview
                      else EvidenceReview(method, frozen))
        methods = [method]
    started = time.perf_counter()
    workers = 12 if arrival else 4 if paired or criteria or semantic else 1
    runs = run_all(methods, [to_ticket(c) for c in bundle["cases"]], workers,
                   journal=journal)
    write(
        out,
        {
            **metadata,
            "bundle_sha256": bundle_sha,
            "labels_sha256": labels_sha,
            "route": route,
            "estimate": projection,
            "spend_usd": ledger.usd(),
            "max_usd": max_usd,
            "wall_seconds": time.perf_counter() - started,
            "runs": [saved(r) for r in runs],
        },
    )


def score_row(ticket, score, fields):
    precision = f"{score.precision:.3f}" if score.tp + score.fp else "—"
    recall = f"{score.recall:.3f}" if score.tp + score.fn else "—"
    f1 = f"{score.f1:.3f}" if score.tp + score.fp + score.fn else "—"
    return (
        f"| {ticket} | {score.tp} / {score.fp} / {score.fn} | "
        f"{precision} / {recall} / {f1} | "
        f"{fields['deadline_right']} / {fields['deadline_judged']} | "
        f"{fields['status_right']} / {fields['status_judged']} |"
    )


def _breaches(run):
    """Track the original notice keys, including alerts withdrawn before the end."""
    end = run.snapshots[-1].checkpoint.at
    frames = [(instant(f["at"]), decode_card(f["card"])) for f in run.detail["event_trace"]]
    cutoffs = {c.due.deadline.due_at for _, card in frames for c in card.commitments
               if c.due and c.due.deadline.due_at <= end}
    keys = set()
    for at in cutoffs | {end}:
        card = next((card for when, card in reversed(frames) if when <= at), None)
        if card:
            for n in notices(card, at):
                if n.kind is NoticeKind.BREACHED:
                    if n.due_at == at:
                        keys.add("deadline " + n.key)
                    if at == end:
                        keys.add("final " + n.key)
    return keys


def _shadow_report(bundle, labels, record, baseline):
    original, sha = read_frozen(baseline)
    if (record["shadow_of"] != sha or record["route"] != ROUTE
            or any(original[k] != record[k] for k in ("bundle_sha256", "labels_sha256", "route"))):
        raise ValueError("wrong shadow source")
    paired = {r["ticket"]: run_of(r) for r in record["runs"]}
    if len(paired) != len(record["runs"]) or set(paired) != set(labels):
        raise ValueError("incomplete paired comparison")
    baseline_runs = {r["ticket"]: run_of(r) for r in original["runs"]}
    method = SHADOW.get(record.get("shadow_rule", "0011"))
    scores = defaultdict(Counter)
    links, stages = Counter(), Counter()
    candidates = Counter()
    failed, removed, added = [], [], []
    for case in bundle["cases"]:
        key = case["id"]
        before, run = baseline_runs[key], paired[key]
        stopped = (run.failure or "").startswith("crashed: OverBudget:")
        review_failed = method is AnswerReview and (stopped or run.failure == "review failed")
        if (before.failure or (run.failure and not review_failed) or not method
                or run.method != method.name or run.ticket_id != key):
            raise ValueError(f"failed or invalid paired run for {key}")
        arms = {"Frozen": before.snapshots}
        if method is AnswerReview:
            if not stopped and run.detail.get("rule", "0012") != record["shadow_rule"]:
                raise ValueError("wrong shadow rule in trace")
            if review_failed:
                # Never credit a partial review or silently remove its ticket from the cohort.
                failed.append(key + (" (budget)" if stopped else ""))
                arms["On arrival"] = before.snapshots
            else:
                arms["On arrival"] = run.snapshots
                old, new = _breaches(before), _breaches(run)
                removed.extend(sorted(old - new))
                added.extend(sorted(new - old))
        else:
            arms["Checkpoint"] = run.snapshots
            arms["With request"] = tuple(map(snapshot_of, run.detail["linked"]))
        for name, snaps in arms.items():
            if tuple(s.checkpoint for s in snaps) != checkpoints(to_ticket(case)):
                raise ValueError(f"wrong checkpoints for {key}")
            scored = before if name == "Frozen" or review_failed else run
            trace = scored.detail.get("event_trace", ())
            score, counts, errors = compare(case, labels[key], snaps[-1], trace)
            scores[name].update(counts)
            scores[name].update(kind for kind, _ in errors)
            scores[name].update(missed=score.fn, extra=score.fp)
        if method is AnswerReview:
            if review_failed:
                continue
            proposed = tuple(
                Promise(Side(x["side"]), x["seq"], x["proposal"]["action"], None, alertable=False)
                for x in run.detail["reviews"]
                if x.get("stage") == "action" and x["decision"] == "review"
            )
            if proposed:
                snap = run.snapshots[-1]
                trial = replace(snap, promises=snap.promises + proposed)
                widened, _, _ = compare(case, labels[key], trial)
                candidates.update(matched=widened.tp - score.tp, extra=widened.fp - score.fp)
            stages.update("opening / " + x["result"] for x in run.detail["kinds"].values())
            stages.update("issue / " + x["request"]["result"]
                          for x in run.detail["kinds"].values() if "request" in x)
            stages.update(x.get("stage", "reply") + " / " + x["decision"]
                          for x in run.detail["reviews"])
            continue
        links.update(x["result"] for x in run.detail["links"].values())
        for row in run.detail["reviews"]:
            if row.get("skip") or row.get("reused"):
                stages[row.get("skip", "reused")] += 1
                continue
            for arm in ("timing", "linked"):
                step = row[arm]
                if step["result"] == "failed" or step["verification"] == "failed":
                    stage = "model failure"
                elif not step["proposals"]:
                    stage = "no proposal" if step["result"] == "open" else "invalid response"
                else:
                    stage = next(iter(step["refused"]), "admitted")
                stages[f"{arm} / {stage}"] += 1
    table = [
        f"| {name} | {m['missed']} / {m['extra']} | {m['status_right']} / {m['status_judged']} "
        f"| {m['fulfilled_with_evidence']} | {m['unsupported_fulfillment']} "
        f"| {m['wrong_or_missing_closing_evidence']} | {m['breach_alerts']} "
        f"| {m['claim_reviews']} | {m['claim_reviews'] + m['breach_alerts']} |"
        for name, m in scores.items()
    ]
    notes = ["Only checkpoint outcomes can change. Deadline results above use the frozen trace.",
             "A missing link reuses the checkpoint decision."]
    if method is AnswerReview:
        m = scores["On arrival"]
        notes = [
            "The original reads and checks are frozen. Only the shadow card changes.",
            f"On arrival, confirmed breaches detected on time {m['caught_at_due']} / "
            f"{m['breached']}, false alerts on kept promises {m['false_at_due']} / {m['met']}. "
            "An empty denominator gives no rate.",
        ]
        if failed:
            notes[0] += (f" **Incomplete comparison.** {len(failed)} of {len(paired)} "
                         "ticket reviews failed. These retain their frozen results and are "
                         "excluded from the stage counts. Affected tickets — " + ", ".join(failed))
        notes.append("Breach keys compared separately at their own deadline and at the end. "
                     f"Removed {len(removed)}, added {len(added)}. A changed key needs review.")
        if removed or added:
            notes.extend(["Removed keys — " + (", ".join(removed) or "none"),
                          "Added keys — " + (", ".join(added) or "none")])
        if candidates:
            notes.append(f"Review-only candidates matched {candidates['matched']} additional "
                         f"opening slots and added {candidates['extra']} unmatched suggestions. "
                         "Matching the message and side does not verify the action. These "
                         "suggestions cannot affect tracked promises, evidence or alerts.")
    return report(bundle, labels, original) + "\n".join([
        "", "## Paired shadow review", "",
        notes[0],
        "Final states exclude ambiguous, unmatched and unknown outcomes. "
        "Check the cited message separately even when a state agrees.", "",
        "| Arm | Missed / extra openings | Correct states | Right fulfillment and source "
        "| Unsupported fulfillments | Wrong evidence | Final breaches | Claim reviews | Total |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |", *table, "",
        "Totals count breach and claim notices at the final observation, excluding reminders "
        "and delivery attempts.", "",
        "### Where coverage is lost", "",
        "An absent opening has no action on the labelled message for the owing side. "
        "A partial opening has fewer than expected. Both counts are in actions. "
        "Source credit requires a single matched action. The last column also counts "
        "missing and shared actions in the denominator.", "",
        "| Arm | Absent | Partial | Missing fulfilled | Shared fulfilled | "
        "Right source / matched | Right source / all expected |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        *(f"| {name} | {m['absent_opening']} | {m['partial_opening']} | "
          f"{m['missing_fulfillments']} | {m['shared_fulfillments']} | "
          f"{m['fulfilled_with_evidence']} / {m['matched_fulfillments']} | "
          f"{m['fulfilled_with_evidence']} / {m['expected_fulfillments']} |"
          for name, m in scores.items()), "",
        *(f"{name} · {kind} with the reviewed source — "
          f"{m['sourced_' + kind]} / {m['expected_' + kind]}."
          for name, m in scores.items() for kind in OUTCOMES if m["expected_" + kind]),
        f"Incremental cost ${record['spend_usd']:.5f} in {record['wall_seconds']:.1f} seconds "
        f"for {len(paired)} tickets and {sum(r.usage.calls for r in paired.values())} "
        "recorded calls. Interrupted tickets can lack per-call accounting.",
        *notes[1:],
        f"Maximum recorded additional spend per ticket was "
        f"${max(r.usage.usd() or 0 for r in paired.values()):.5f}.", "",
        "| Link or review stage | Count |", "| --- | ---: |",
        *(f"| {k} | {v} |" for k, v in sorted((links + stages).items())), "",
    ])


def _known_report(bundle, labels, runs, controls):
    counts = defaultdict(Counter)
    lines = []
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        targets = known_targets(case, labels[key])
        truth = {c["id"]: c for c in labels[key]["commitments"]}
        ids = {m["id"]: i for i, m in source_messages(case, ticket).items()}
        multiplicity = Counter((t["opening"], t["side"]) for t in targets.values())
        for name, snap in controls[key].items():
            _, fields, errors = compare(case, labels[key], snap)
            counts[name].update(fields)
            counts[name]["unsupported_fulfillment"] += sum(
                kind == "unsupported_fulfillment" for kind, _ in errors)
        for cid, answers in known_answers(ticket, targets, runs[key]):
            t, ref = targets[cid], truth[cid]["fulfillment"]
            state = "open" if ref["state"] == "open_observed" else ref["state"]
            sources = [ids[m["message_id"]] for m in ref["evidence"]]
            seq, side = t["opening"], t["side"]
            for name, snap in controls[key].items():
                matches = [p for p in snap.promises if p.seq == seq and p.side.value == side
                           and p.activated_seq is None]
                answers[name] = ((matches[0].status.value, matches[0].closed_seq or 0)
                                 if len(matches) == multiplicity[seq, side] == 1
                                 else ("unmatched", 0))
            common = answers["baseline"][0] != "unmatched"
            for name, (status, proof) in answers.items():
                m = counts[name]
                right = state == status
                sourced = right and state == "fulfilled" and proof in sources
                if name not in controls[key]:
                    m["status_right"] += right
                    m["expected_states"] += state != "unknown"
                    m["expected_fulfillments"] += state == "fulfilled"
                    m["fulfilled_with_evidence"] += sourced
                    if status == "fulfilled" and not right:
                        m["unverified_fulfillments" if state == "unknown"
                          else "unsupported_fulfillment"] += 1
                if common:
                    m["common"] += state == "fulfilled"
                    m["common_right"] += sourced
                if seq < max(ids.values()) and state != "unknown":
                    m["later"] += 1
                    m["later_right"] += right
                    if common:
                        m["common_later"] += 1
                        m["common_later_right"] += right
                m["recognized"] += right and state == "fulfilled"
                m["wrong_source"] += right and state == "fulfilled" and not sourced
                m["unsure"] += status == "unsure"
            cells = [f"{answers[n][0]} {answers[n][1] or '—'}"
                     for n in ("baseline", "gemini_repeats", "plain", "explicit")]
            lines.append(f"| {key} | {cid} | {seq} | {state} {sources} | "
                         + " | ".join(cells) + " |")
    usage = sum((r.usage for r in runs.values()), Usage())
    return "\n".join([
        "## Fulfillment with supplied promises", "",
        f"{len(runs)} tickets, {len(lines)} actions, {usage.calls} requests, "
        f"${usage.reported_usd or 0:.6f} reported. Provisional with draft labels.", "",
        "Plain and explicit receive the same labeled action and public conversation. "
        "Explicit also receives a criterion generated at opening. Both keep last-turn "
        "actions open. This measures final judgments only. No alert decisions are tested.", "",
        "Recognized counts fulfilled actions with the right state. Proof also requires the "
        "reference source turn. Common restricts each score to unique matches in the frozen "
        "reader. Only supplied actions identify siblings directly. "
        "Contradicted counts fulfillments against known other states. Unverified includes "
        "unknown or unassignable outcomes. Wrong source counts true fulfillments attributed "
        "to a different turn. Uncertainty earns no credit.", "",
        "| Method | States | With later replies | Common with replies | Recognized | "
        "Proof | Common proof | "
        "Contradicted | Unverified | Wrong source | Unsure |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        *(f"| {name} | {m['status_right']}/{m['expected_states']} | "
          f"{m['later_right']}/{m['later']} | "
          f"{m['common_later_right']}/{m['common_later']} | "
          f"{m['recognized']}/{m['expected_fulfillments']} | "
          f"{m['fulfilled_with_evidence']}/{m['expected_fulfillments']} | "
          f"{m['common_right']}/{m['common']} | {m['unsupported_fulfillment']} | "
          f"{m['unverified_fulfillments']} | {m['wrong_source']} | {m['unsure']} |"
          for name, m in counts.items()), "",
        "| Ticket | Action | Opening | Reference | Baseline | Guarded Gemini | Plain | Explicit |",
        "|---|---|---:|---|---|---|---|---|", *lines, "",
    ])


def _paired_inputs(labels, record, baseline, *, scoped):
    original, sha = read_frozen(baseline)
    if (record.get("shadow_rule") != "paired" or record["shadow_of"] != sha
            or record["route"] != PAIRED_ROUTE
            or original["route"] != ROUTE or any(original[k] != record[k]
            for k in ("bundle_sha256", "labels_sha256"))):
        raise ValueError("wrong paired source")
    control = {r["ticket"]: run_of(r) for r in original["runs"]}
    arms = {(r["ticket"], r["method"]): run_of(r) for r in record["runs"]}
    expected = {(key, method) for key in labels for method in ("deepseek", "gemini")}
    if (set(control) != set(labels) or len(control) != len(original["runs"])
            or scoped and any(r.detail.get("rule") != "scoped" for r in control.values())
            or set(arms) != expected or len(arms) != len(record["runs"])
            or any(r.failure for r in (*arms.values(), *control.values()))):
        raise ValueError("incomplete paired comparison")
    return control, arms


def _paired_report(bundle, labels, record, baseline, outcomes, simple=None, criteria=None):
    control, arms = _paired_inputs(labels, record, baseline,
                                   scoped=simple is not None or criteria is not None)
    context = {}
    notes = []
    if outcomes is not None:
        source = read(outcomes)
        rule = source.get("shadow_rule")
        context = {r["ticket"]: run_of(r) for r in source["runs"]}
        if (rule not in ("context", "openings", "scoped") or source["route"] != ROUTE
                or any(source[k] != record[k] for k in ("bundle_sha256", "labels_sha256",
                                                        "shadow_of"))
                or set(context) != set(labels) or len(context) != len(source["runs"])
                or any(r.failure or r.method != AnswerReview.name or r.detail["rule"] != rule
                       for r in context.values())):
            raise ValueError("incomplete or unrelated outcome review")
    if context or any(r.detail.get("rule") == "scoped" for r in control.values()):
        notes = [
            "The outcome check holds unverified self-reports of external work. "
            "Repeat-only uses the original guarded comparison. The combined variant "
            "adds repeat handling to the outcome check. All three preserve dated items.",
            "The review-only row assumes every additional suggestion is accepted. "
            "It is diagnostic and cannot establish verified coverage.", "",
        ]
    counts, openings, split = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    audit, changes = defaultdict(Counter), []
    acceptance = []
    conflicts = []
    controls = {}
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        a, b = arms[key, "deepseek"], arms[key, "gemini"]
        ids = {m["id"]: seq for seq, m in source_messages(case, ticket).items()}
        if control[key].detail.get("scope_version") == 2:
            for row in control[key].detail["reviews"]:
                if row.get("partial") and row["decision"] == "blocked":
                    conflicts.append((key, row["subject"]["id"], row["source"]))
        truth = {ids[c["opening"][0]["message_id"]] for c in labels[key]["commitments"]}
        for name, found in (("baseline", {p.seq for p in control[key].snapshots[-1].promises}),
                            ("deepseek", opening_positions([a])),
                            ("gemini", opening_positions([b])),
                            ("both", opening_positions([a, b]))):
            openings[name].update(hits=len(truth & found), extra=len(found - truth),
                                  missed=len(truth - found))
        views = dict(variants(ticket, control[key], a, b, ticket.end, context=context.get(key)))
        if criteria is not None:
            controls[key] = {n: views[n] for n in ("baseline", "gemini_repeats")}
            continue
        timelines = {}
        if control[key].detail.get("rule") == "scoped":
            frames = [from_card(decode_card(f["card"]), Checkpoint(
                f["seq"], instant(f["at"]), Moment.MESSAGE))
                for f in control[key].detail["event_trace"]]
            if simple is None and not context:
                acceptance.extend(_acceptance_rows(case, labels[key], ticket, control[key], b))
            timelines = {"baseline": frames, "gemini_repeats": frames}
            if simple is not None:
                timelines["ledger"] = ledger_snapshots(ticket, simple[key], CALENDAR)
                views["ledger"] = simple[key].snapshots[-1]
                audit["ledger"]["rejections"] += len(simple[key].detail["malformed"])
        notices, proofs = {}, {}
        for name, snap in views.items():
            score, fields, errors = compare(case, labels[key], snap)
            counts[name].update(fields)
            counts[name].update(k for k, _ in errors if k == "unsupported_fulfillment")
            if name in timelines:
                timing, notices[name] = deadline_audit(case, labels[key], timelines[name])
                audit[name].update(timing)
                audit[name].update(asdict(score))
                proofs[name] = fields["fulfilled_with_evidence"]
        if simple is not None:
            removed = notices["gemini_repeats"] - notices["ledger"]
            added = notices["ledger"] - notices["gemini_repeats"]
            delta = proofs["ledger"] - proofs["gemini_repeats"]
            if delta or removed or added:
                changes.append(f"| {key} | {delta:+} | {_alert_sources(removed)} | "
                               f"{_alert_sources(added)} |")
        for arm in (a, b):
            for item in split_evidence(ticket, control[key], arm, ticket.end):
                split[arm.method][item["effect"]] += 1
    if criteria is not None:
        return _known_report(bundle, labels, criteria, controls)
    if split:
        notes.append("A single item lead cannot close its parent or change a deadline.")
        for model, leads in split.items():
            summary = ", ".join(f"{n} {effect}" for effect, n in sorted(leads.items()))
            notes.append(f"- {model} recorded {summary}")
        notes.append("")
    if acceptance:
        notes.extend(_acceptance_table(acceptance))
    if conflicts:
        notes.extend(["### Partial reports blocked during review", "",
                      "Check the original action and reply before accepting delivery.", "",
                      "| Ticket | Promise | Reply |", "|---|---|---|",
                      *(f"| {key} | {cid} | {reply} |" for key, cid, reply in conflicts), ""])
    if audit:
        notes.extend([
            "### Whole-ticket comparison", "",
            "Opening counts use message, side and multiplicity. State and proof denominators "
            "include missing and shared promises. The guarded arm preserves the original "
            "dated states by design. Potential alerts count an opening and due instant across "
            "all prefixes, including alerts withdrawn later. Duplicate notices at one opening "
            "retain their maximum simultaneous multiplicity.", "",
            "| Arm | Openings hit / extra / missed | States / matched | States / known | "
            "Alerts | Claim checks | "
            "Caught / reviewed breaches | False / reviewed met | Unjudged alerts |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            *(f"| {name} | {m['tp']} / {m['fp']} / {m['fn']} | "
              f"{counts[name]['status_right']} / {counts[name]['status_judged']} | "
              f"{counts[name]['status_right']} / {counts[name]['expected_states']} | "
              f"{m['alerts']} | {m['checks']} | {m['caught']} / {m['breached']} | "
              f"{m['false']} / {m['met']} | {m['unjudged']} |" for name, m in audit.items()),
            "", "An empty denominator gives no rate. A missing alert can be a missed breach. "
            "Adjudicate changes before interpreting them.", "",
        ])
    if simple is not None:
        usage = sum((run.usage for run in simple.values()), Usage())
        notes.extend([
            f"Full conversation ledger · {usage.calls} requests, "
            f"${usage.reported_usd:.6f} reported. "
            f"The ledger rejected {audit['ledger']['rejections']} fields across prefixes. "
            "Changes are relative to the guarded arm. Alerts show opening and due instant.", "",
            "| Ticket | Correct proof change | Alerts removed | Alerts added |",
            "|---|---:|---:|---:|", *changes, "",
        ])
    return "\n".join([
        "## Paired projections on frozen reads", "",
        "Provisional unless independently reviewed. Final notice counts cannot establish "
        "deadline recall. Openings count source messages, including shared actions once.", "",
        "Unverified means that a proposed fulfillment lacks a unique, known reference "
        "outcome. Unsupported means the reference contradicts fulfillment.", "",
        *notes,
        "| Arm | Proof / expected | Proof / matched | Unsupported | Unverified | Breaches | "
        "Claim checks |",
        "|---|---:|---:|---:|---:|---:|---:|",
        *(f"| {name} | {m['fulfilled_with_evidence']} / {m['expected_fulfillments']} | "
          f"{m['fulfilled_with_evidence']} / {m['matched_fulfillments']} | "
          f"{m['unsupported_fulfillment']} | {m['unverified_fulfillments']} | "
          f"{m['breach_alerts']} | {m['claim_reviews']} |"
          for name, m in counts.items()), "",
        "| Opening messages | Found | Extra | Missed |", "|---|---:|---:|---:|",
        *(f"| {name} | {m['hits']} | {m['extra']} | {m['missed']} |"
          for name, m in openings.items()), "",
    ])


def _alert_sources(alerts):
    return ", ".join(f"#{seq} at {due.isoformat()}" for seq, due in alerts.elements()) or "—"


def _first_close(events, state, evidence):
    """Never let later votes erase the first proposed terminal change."""
    for seq, effect in events:
        if effect not in ("delivered", "confirmed", "fulfilled", "cancelled", "superseded"):
            continue
        outcome = "fulfilled" if effect in ("delivered", "confirmed") else effect
        if state == "unknown":
            grade = "unjudged"
        elif outcome != state:
            grade = "wrong"
        elif seq < min(evidence):
            grade = "early"
        else:
            grade = "exact" if seq in evidence else "late"
        return seq, outcome, grade
    return None, None, "miss" if state == "fulfilled" else "quiet"


def _acceptance_rows(case, label, ticket, base, gemini):
    targets = known_targets(case, label)
    refs = {c["id"]: c["fulfillment"] for c in label["commitments"]}
    ids = {m["id"]: i for i, m in source_messages(case, ticket).items()}
    for arm, cid, seq, p, unique in acceptance_replay(ticket, base, gemini):
        matches = [k for k, t in targets.items() if t["opening"] == p.seq and t["side"] == p.side]
        ref = refs[matches[0]] if unique and len(matches) == 1 else None
        grade = "unjudged"
        if ref:
            proof = [ids[m["message_id"]] for m in ref["evidence"]]
            grade = _first_close([(seq, p.status.value)], ref["state"], proof)[2]
        yield arm, (case["id"], cid, p.seq, seq, p.closed_seq, p.status.value), grade


def _acceptance_table(rows):
    decisions = defaultdict(dict)
    for arm, key, grade in rows:
        decisions[arm][key] = grade
    arms = ("guarded", "transfer review", "blocked review", "targeted match", "always match")
    correct = {k for k, g in decisions["guarded"].items() if g == "exact" and k[-1] == "fulfilled"}
    yield "### First closures on public replies"
    yield ""
    yield ("Transfer review holds sender reports of prior handoffs. Blocked review separately "
           "holds citations blocked for that promise. Both match rules retain transfer review. "
           "Targeted requires a textual match for artifacts, findings, external actions and "
           "blocked or ambiguous updates. Always extends this to every update. "
           "Held cases can close on new evidence. "
           "Kept requires the same exact fulfillment, first turn and citation. Early means "
           "the right state before its proof. Ambiguous or unknown outcomes are unjudged.")
    yield ""
    yield "| Rule | Closed | Kept | Wrong | Early | Late | Unjudged |"
    yield "|---|---:|---:|---:|---:|---:|---:|"
    for arm in arms:
        results = decisions[arm]
        m = Counter(results.values())
        yield (f"| {arm} | {len(results)} | {len(correct.intersection(results))}/{len(correct)} "
               f"| {m['wrong']} | {m['early']} | {m['late']} | {m['unjudged']} |")
    yield ""
    yield ("| Ticket | Promise | Opening | First | Proof | State | Guarded | Transfer | Blocked | "
           "Targeted | Always |")
    yield "|---|---|---|---|---|---|---|---|---|---|---|"
    for key in sorted({key for _, key, _ in rows}):
        cells = [decisions[a].get(key, "—") for a in arms]
        yield "| " + " | ".join([*map(str, key), *cells]) + " |"
    yield ""


def _checked_effects(record, inputs, projection):
    runs = {r["ticket"]: run_of(r) for r in record["runs"]}
    if (projection != record["estimate"] or set(runs) != set(inputs)
            or len(runs) != len(record["runs"])
            or not math.isclose(sum(r.usage.reported_usd or 0 for r in runs.values()),
                                record["spend_usd"], abs_tol=1e-10)):
        raise ValueError("inconsistent arrival comparison")
    effects = defaultdict(list)
    for key, run in runs.items():
        answers = run.detail["answers"]
        if (run.failure or run.method != "arrival" or run.usage.calls != len(answers)
                or (answers and run.usage.reported_usd is None)
                or set(answers) != {k[-1] for k, *_ in inputs[key]}):
            raise ValueError("incomplete arrival judgments")
        for (cid, seq, tag, digest), _, schema, _ in inputs[key]:
            effect = answers[digest]
            fields = schema["properties"]
            values = effect if len(fields) > 1 else {"effect": effect}
            if (not isinstance(values, dict) or values.keys() != fields.keys()
                    or any(v not in fields[k]["enum"] for k, v in values.items())):
                raise ValueError("invalid arrival vote")
            effects[key].append((cid, seq, tag, effect))
    return effects


def _semantic_support(kind, effect, verdict):
    if verdict != "yes" or (kind == "external" and effect != "confirmed"):
        return False
    return effect in ("delivered", "confirmed") or (
        kind in ("update", "notification") and effect in ("reported", "progress"))


def _semantic_source(bundle, record, baseline, paired_run):
    if record.get("shadow_rule") != "semantic":
        raise ValueError("expected semantic votes")
    paired, digest = read_frozen(paired_run)
    if (record["route"] != ROUTE or record.get("paired_sha256") != digest
            or any(record[k] != paired[k] for k in (
                "bundle_sha256", "labels_sha256", "shadow_of"))):
        raise ValueError("wrong semantic comparison")
    inputs, projection = semantic_plan(bundle, baseline, paired)
    effects = _checked_effects(record, inputs, projection)
    control, arms = _paired_inputs(inputs, paired, baseline, scoped=True)
    return inputs, effects, control, arms


def _review_policies(data, matched, answer, vote):
    kind = data["kind"]
    owner = data["owner"] == data["candidate"][1]
    effect = answer["effect"]
    supported = _semantic_support(kind, effect, answer["fulfills"])
    simple = kind in ("update", "notification", "artifact", "external")
    yield "Simple semantic agreement", simple and supported
    cited = bool(vote and vote["sentence"] != "none" and vote["effect"] != "none")
    yield "Any positive recheck", vote is None or cited
    # A finding may describe someone else's obligation even when both checks pass.
    if vote is None:
        accept = simple
    elif not cited or effect in ("unrelated", "authorization", "intention", "unclear"):
        accept = False
    else:
        pair = vote["obligation"], vote["effect"]
        if kind == "update" and owner:
            accept = pair in (("update", "news"), ("update", "remedy"), ("contact", "outreach"))
        elif kind == "finding" and owner:
            accept = matched and answer["fulfills"] == "yes" and pair == ("update", "news")
        elif kind == "external" and not owner:
            accept = supported and pair == ("work", "receipt")
        elif kind == "artifact" and owner:
            accept = supported and pair == ("item", "supplied")
        else:
            accept = (kind == "notification" and owner and supported
                      and pair in (("notice", "trigger"), ("update", "news")))
    yield "Typed recheck", accept


def _semantic_report(bundle, labels, record, baseline, paired_run, votes=None):
    inputs, effects, control, arms = _semantic_source(bundle, record, baseline, paired_run)
    flags, counts = Counter(), defaultdict(Counter)
    lines, queue = [], []
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        rows = _acceptance_rows(case, labels[key], ticket, control[key], arms[key, "gemini"])
        grades = {(a, cid, first, proof): (opening, grade)
                  for a, (_, cid, opening, first, proof, state), grade in rows
                  if state == "fulfilled"}
        for row, (_, messages, _, _) in zip(effects[key], inputs[key], strict=True):
            cid, first, proof, answer = row
            effect, verdict = answer["effect"], answer["fulfills"]
            opening, grade = grades["guarded", cid, first, proof]
            matched = ("targeted match", cid, first, proof) in grades
            kind = control[key].detail["kinds"].get(cid, {}).get("result")
            supported = _semantic_support(kind, effect, verdict)
            flags[effect] += 1
            for policy, accept in (("Guarded Gemini", True), ("Text filter", matched),
                                   ("Semantic check", supported),
                                   ("Both agree", matched and supported)):
                counts[policy][grade if accept else "review"] += 1
            why = [reason for reason, ok in (("text", matched), ("semantic", supported)) if not ok]
            review = " + ".join(why) or "—"
            data = json.loads(messages[1]["content"])
            held = bool(why)
            if votes is not None:
                vote = votes.get((key, cid, first, proof))
                if bool(vote) != held:
                    raise ValueError("inconsistent review flags")
                for policy, accept in _review_policies(data, matched, answer, vote):
                    counts[policy][grade if accept else "review"] += 1
                    if policy == "Typed recheck":
                        held = not accept
                if vote:
                    fields = ("obligation", "effect", "sentence")
                    review += " / " + " ".join(vote[k] for k in fields)
                review += " / " + ("hold" if held else "pass")
            if held:
                queue.extend([f"### {key} · {cid} · {review} · {effect}", ""])
                for title, text in ((f"Promise #{opening}", data["promise"]),
                                    ("Request", data["request"]),
                                    (f"Evidence #{proof}", data["candidate"][2])):
                    if text:
                        queue.extend([title, "", "    " + " ".join(text.split()), ""])
            lines.append(f"| {key} | {cid} | {opening} | {first} | {proof} | {effect} | "
                         f"{verdict} | {review} | {grade} |")
    return "\n".join([
        "# Guarded Gemini fulfillment review", "",
        "Every first proposal remains visible. Review flags identify disagreements with "
        "the guarded decision. Filter rows simulate holding those proposals. "
        "No card or alert changes. Grades use the supplied labels and event positions.", "",
        "| Policy | Accepted | Exact | Late | Wrong | Early | Unjudged | Review |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        *(f"| {name} | {sum(m.values()) - m['review']} | {m['exact']} | {m['late']} | "
          f"{m['wrong']} | {m['early']} | {m['unjudged']} | {m['review']} |"
          for name, m in counts.items()), "",
        ", ".join(f"{n} {k}" for k, n in sorted(flags.items())), "",
        "| Ticket | Promise | Opening | First | Evidence | Effect | Fulfills | "
        "Review flags | Grade |",
        "|---|---|---|---|---|---|---|---|---|", *lines, "",
        "## Typed recheck queue" if votes is not None else "## Review queue", "", *queue,
    ])


def _arrival_report(bundle, labels, record, baseline):
    source, sha = read_frozen(baseline)
    if (sha != record["shadow_of"] or record["route"] != ROUTE or
            any(record[k] != source[k] for k in ("bundle_sha256", "labels_sha256"))):
        raise ValueError("wrong frozen criteria comparison")
    inputs, projection = arrival_plan(bundle, labels, source)
    effects = _checked_effects(record, inputs, projection)
    frozen = {r["ticket"]: run_of(r) for r in source["runs"]}
    counts = defaultdict(Counter)
    lines = []
    for case in bundle["cases"]:
        key, ticket = case["id"], to_ticket(case)
        history = defaultdict(list)
        for cid, seq, arm, effect in effects[key]:
            history[cid, arm].append((seq, effect))
        targets = known_targets(case, labels[key])
        refs = {c["id"]: c["fulfillment"] for c in labels[key]["commitments"]}
        ids = {m["id"]: i for i, m in source_messages(case, ticket).items()}
        for cid, final in known_answers(ticket, targets, frozen[key]):
            effect, seq = final["explicit"]
            history[cid, "final"] = [(seq, effect)]
            ref = refs[cid]
            proof = [ids[m["message_id"]] for m in ref["evidence"]]
            cells = []
            for arm in ("final", *CONTEXTS):
                votes = history[cid, arm]
                seq, outcome, grade = _first_close(votes, ref["state"], proof)
                m = counts[arm]
                m[grade] += 1
                m["expected"] += ref["state"] == "fulfilled"
                m["closed"] += bool(seq)
                m["fulfilled"] += outcome == "fulfilled"
                m["false_fulfilled"] += grade == "wrong" and outcome == "fulfilled"
                m["before"] += bool(seq and proof and ref["state"] != "unknown"
                                    and seq < min(proof))
                m["sourced"] += grade == "exact" and outcome == "fulfilled"
                disputes = [i for i, v in votes if v == "disputed" and seq and i > seq]
                m["challenged"] += bool(disputes)
                cells.append(f"{outcome} #{seq} {grade}" + (f" disputed {disputes}" if disputes
                             else "") if seq else grade)
            lines.append(f"| {key} | {cid} | {targets[cid]['opening']} | {ref['state']} "
                         f"{proof} | " + " | ".join(cells) + " |")
    return "\n".join([
        "# First proposed closures on supplied promises", "",
        "Provisional against draft labels. Final is the earlier retrospective citation, "
        "not a live decision. All other rows score the first terminal vote per action. "
        "Wrong means the reference state differs. Wrong fulfillment is a subset. Early "
        "requires the right state before its proof. Before reference also includes wrong "
        "states preceding a cited claim or other outcome and can overlap wrong. "
        "Unknown outcomes are unjudged. "
        "A later dispute flags a challenge without erasing a closure.", "",
        "| Context | Closed | Fulfilled | Exact fulfillment | Wrong | Wrong fulfillment | "
        "Early | Before reference | Late | Unjudged | Later dispute |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        *(f"| {arm} | {m['closed']} | {m['fulfilled']} | {m['sourced']}/{m['expected']} | "
          f"{m['wrong']} | {m['false_fulfilled']} | {m['early']} | {m['before']} | "
          f"{m['late']} | {m['unjudged']} | "
          f"{m['challenged']} |" for arm, m in counts.items()), "",
        "| Ticket | Action | Opening | Reference | Final | History | Minimal | Targeted | Hybrid |",
        "|---|---|---|---|---|---|---|---|---|", *lines, "",
    ])


def reassess_choices(proposals, effects, inputs):
    groups = defaultdict(list)
    for key, rows in effects.items():
        for (cid, first, seq, vote), (_, msgs, _, _) in zip(rows, inputs[key], strict=True):
            spans = json.loads(msgs[1]["content"])["candidate"][2]
            groups[key, cid, first].append((seq, vote, spans))
    for identity, (accepted, kind) in proposals.items():
        key, cid, first, proof = identity
        names = ("Current", "A", "B", "C first", "C", "Guarded", "Exact scope")
        choices = dict.fromkeys(names, proof if accepted else None)
        for seq, vote, spans in groups[key, cid, first]:
            if "met" in vote:
                if vote["met"] == "yes" and vote["sentence"] != "none":
                    choices["A"] = seq
                continue
            initial = seq == proof
            text = " ".join(spans.values()) if initial else spans.get(vote["sentence"], "")
            if guarded_evidence(kind, vote, text, initial=initial, met=bool(choices["A"])):
                choices["Guarded"] = choices["Guarded"] or seq
                if vote["scope"] == "exact":
                    choices["Exact scope"] = choices["Exact scope"] or seq
            if seq == proof and evidence_matches(vote["obligation"], vote):
                choices["B"] = seq
            if choices["C"] is None and evidence_matches(kind, vote):
                choices["C"] = seq
                if seq == proof:
                    choices["C first"] = seq
        yield identity, choices


def _reassess_report(bundle, baseline, paired_run, semantic_run, recheck_run, record):
    previous, sha = read_frozen(recheck_run)
    if (record.get("recheck_sha256") != sha or any(record[k] != previous[k] for k in (
            "route", "bundle_sha256", "labels_sha256", "shadow_of", "paired_sha256",
            "semantic_sha256"))):
        raise ValueError("wrong recheck source")
    inputs, estimate, proposals = reassess_plan(
        bundle, baseline, paired_run, semantic_run, previous)
    effects = _checked_effects(record, inputs, estimate)
    lines = ["# First accepted evidence by policy", "",
             "Event numbers identify evidence. A dash means review. "
             "Score against transcript assessments separately.", "",
             "| Ticket | Promise | First | Proof | Current | A | B | C first | C | "
             "Guarded | Exact scope |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    counts = Counter()
    for identity, choices in reassess_choices(proposals, effects, inputs):
        counts.update(name for name, seq in choices.items() if seq)
        cells = (*identity, *choices.values())
        lines.append("| " + " | ".join(str(c or "—") for c in cells) + " |")
    lines.extend(["", "Accepted " + ", ".join(f"{k} {v}" for k, v in counts.items()), "",
                  "## Cited judgments", ""])
    for key, rows in effects.items():
        for (cid, _, seq, vote), (_, msgs, _, _) in zip(rows, inputs[key], strict=True):
            spans = json.loads(msgs[1]["content"])["candidate"][2]
            quote = spans.get(vote["sentence"], "—")
            lines.append(f"- {key} {cid} #{seq} {vote} — {quote}")
    return "\n".join(lines)


def report(bundle, labels, record, baseline=None, outcomes=None, paired_run=None,
           semantic_run=None, recheck_run=None):
    rule = record.get("shadow_rule")
    if bool(recheck_run) != (rule == "reassess"):
        raise ValueError("--recheck-run required exclusively for reassessment")
    if bool(semantic_run) != (rule in ("recheck", "reassess")):
        raise ValueError("incorrect --semantic-run binding")
    if semantic_run:
        if not baseline or not paired_run or outcomes:
            raise ValueError("recheck needs scoped and paired runs")
        if recheck_run:
            return _reassess_report(bundle, baseline, paired_run, semantic_run, recheck_run, record)
        prior, votes = _recheck_votes(bundle, baseline, paired_run, semantic_run, record)
        return _semantic_report(bundle, labels, prior, baseline, paired_run, votes)
    if rule == "semantic":
        if not baseline or not paired_run or outcomes:
            raise ValueError("semantic report needs --shadow-of and --paired-run only")
        return _semantic_report(bundle, labels, record, baseline, paired_run)
    if rule == "arrival":
        if not baseline or paired_run or outcomes:
            raise ValueError("arrival report needs only --shadow-of CRITERIA")
        return _arrival_report(bundle, labels, record, baseline)
    if rule in ("ledger", "criteria"):
        if not paired_run or not baseline or outcomes:
            raise ValueError(f"{rule} report needs --shadow-of and --paired-run only")
        judgments, digest = read_frozen(paired_run)
        simple = {r["ticket"]: run_of(r) for r in record["runs"]}
        estimate = (criteria_estimate(bundle, labels) if rule == "criteria"
                    else ledger_estimate(bundle))
        if (record.get("paired_sha256") != digest or record["route"] != ROUTE
                or record["estimate"]["inputs_sha256"] != estimate["inputs_sha256"]
                or set(simple) != set(labels) or len(simple) != len(record["runs"])
                or any(r.usage.reported_usd is None and (r.usage.calls or rule == "ledger")
                       for r in simple.values())
                or not math.isclose(sum(r.usage.reported_usd or 0 for r in simple.values()),
                                    record["spend_usd"], abs_tol=1e-10)
                or any(record[k] != judgments[k] for k in (
                    "bundle_sha256", "labels_sha256", "shadow_of"))):
            raise ValueError(f"incomplete or different {rule} comparison")
        if rule == "criteria":
            return _paired_report(bundle, labels, judgments, baseline, None, criteria=simple)
        return _paired_report(bundle, labels, judgments, baseline, None, simple)
    if paired_run:
        raise ValueError("--paired-run requires a ledger or criteria result")
    if outcomes is not None and record.get("shadow_rule") != "paired":
        raise ValueError("--outcomes requires a paired comparison")
    if "shadow_of" in record:
        if baseline is None:
            raise ValueError("provide --shadow-of with the frozen source")
        if record.get("shadow_rule") == "paired":
            return _paired_report(bundle, labels, record, baseline, outcomes)
        return _shadow_report(bundle, labels, record, baseline)
    cases = {case["id"]: case for case in bundle["cases"]}
    runs = {run["ticket"]: run for run in record["runs"]}
    if set(runs) != set(cases) or len(runs) != len(record["runs"]) or record["route"] != ROUTE:
        raise ValueError("run coverage or route differs from the frozen evaluation")
    total, fields, usage = Counts(), Counter(), Usage()
    kinds, examples = Counter(), defaultdict(list)
    seconds = failed = unread = 0
    rows = []
    for key, raw in runs.items():
        case, run = cases[key], run_of(raw)
        ticket = to_ticket(case)
        if run.method != "event_memory" or tuple(
            snap.checkpoint for snap in run.snapshots
        ) != checkpoints(ticket):
            raise ValueError(f"unexpected snapshots for {key}")
        score, metrics, errors = compare(
            case, labels[key], run.snapshots[-1], run.detail.get("event_trace", ())
        )
        rows.append(score_row(key, score, metrics))
        total += score
        fields.update(metrics)
        usage += run.usage
        seconds += run.ingest_seconds
        failed += bool(run.failure)
        unread_messages = run.detail.get("unread", ())
        unread += len(unread_messages)
        errors.extend(("unread_message", (seq,)) for seq, _ in unread_messages)
        if run.failure:
            errors.append(("processing_failure", ()))
        messages = source_messages(case, ticket)
        for kind, seqs in errors:
            kinds[kind] += 1
            if len(examples[kind]) < 3:
                anchors = ", ".join(f"`{messages[s]['id']}`" for s in seqs if s in messages)
                examples[kind].append(anchors or key)
    wall = (f"{record['wall_seconds']:.1f} s wall time" if "wall_seconds" in record
            else "wall time unavailable")
    heading = "V1 scores"
    if any(label["review"] == "pending" for label in labels.values()):
        heading = f"Draft V1 scores (machine-drafted, not human-reviewed, n={len(cases)})"
    coverage = (
        f"Breaches raised with the correct deadline on company promises labelled open "
        f"past due — {fields['breach_right']} / {fields['breach_expected']}."
        if fields["breach_expected"] else
        "Breach recall is unmeasurable. No eligible company promise was labelled open past due."
    )
    return "\n".join([
        "# Duebook Mendeley evaluation",
        "",
        f"Route ({record['route']}).",
        f"{len(cases)} tickets, {sum(len(c['messages']) for c in cases.values())} comments, "
        f"{failed} failed tickets, {unread} unread comments.",
        f"Ledger spend ${record['spend_usd']:.4f}, {usage.calls} calls, "
        f"{wall} and {seconds:.1f} s summed model time.",
        "",
        f"## {heading}",
        "",
        "| Ticket | Matched / extra / missed | Precision / recall / F1 | "
        "Deadline right / judged | Status right / judged |",
        "| --- | ---: | ---: | ---: | ---: |",
        *rows,
        score_row("Total", total, fields),
        "",
        "### Deadline coverage at the last observation",
        "",
        f"Correct explicit deadlines on single-action anchors, including missed promises "
        f"in the denominator — {fields['exact_right']} / {fields['exact_expected']}. "
        f"Another {fields['exact_shared']} explicit deadlines share an opening and side "
        "with other actions and need manual review.",
        "",
        f"{coverage} Total breach alerts across all anchors — "
        f"{fields['breach_alerts']}. Review other alerts individually. Unknown outcomes "
        "and ambiguous dates cannot establish whether a breach occurred.",
        "",
        "### Human-reviewed evidence at the deadline",
        "",
        f"Confirmed breaches detected on time — {fields['caught_at_due']} / "
        f"{fields['breached']}. False alerts on promises kept on time — "
        f"{fields['false_at_due']} / {fields['met']}. Missing traces — "
        f"{fields['unscorable']}. Only reviewed single-action company promises count. "
        "An empty denominator means the rate is unknown.",
        "",
        "| Expected state → observed state | Count |",
        "| --- | ---: |",
        *(f"| {key} | {n} |" for key, n in sorted(fields.items()) if " → " in key),
        "",
        "| Category | Count | Source comment examples |",
        "| --- | ---: | --- |",
        *(f"| {kind.replace('_', ' ')} | {count} | {' · '.join(examples[kind])} |"
          for kind, count in sorted(kinds.items())),
        "",
    ])


def _label_report(original, reviewed_labels):
    rows = list(label_differences(original, reviewed_labels))
    changed = [r for r in rows if r[-1]]
    return "\n".join([
        "### Annotation differences before model scoring", "",
        f"{len(rows) - len(changed)} of {len(rows)} opening-message and side pairs "
        "had one action on each sheet and matching deadline, state and proof message. "
        "This does not establish that the actions or quoted spans have the same meaning. "
        "Review shared and ambiguous openings separately.", "",
        "| Ticket | Opening | Side | Original / reviewed actions | Review needed |",
        "| --- | --- | --- | ---: | --- |",
        *(f"| {ticket} | {msg} | {side} | {a} / {b} | {', '.join(why)} |"
          for ticket, msg, side, a, b, why in changed), "",
    ])


def main(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m duebook.bench.experiment real")
    cmds = parser.add_subparsers(dest="cmd", required=True)
    mendeley = cmds.add_parser("prepare-mendeley")
    for field in ("source", "manifest", "selection", "bundle", "review"):
        mendeley.add_argument(field, type=Path)
    for command in ("estimate", "annotations", "review-status", "offline", "run", "report"):
        sub = cmds.add_parser(command)
        sub.add_argument("bundle", type=Path)
        if command == "estimate":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--paired", action="store_true")
            mode.add_argument("--reassess", nargs=4, type=Path,
                              metavar=("SCOPED", "PAIRED", "SEMANTIC", "RECHECK"))
            mode.add_argument("--recheck", nargs=3, type=Path,
                              metavar=("SCOPED", "PAIRED", "SEMANTIC"))
            mode.add_argument("--semantic", nargs=2, type=Path, metavar=("SCOPED", "PAIRED"))
            mode.add_argument("--ledger", action="store_true")
            mode.add_argument("--arrival", nargs=2, type=Path, metavar=("LABELS", "CRITERIA"))
            mode.add_argument("--criteria", type=Path, metavar="LABELS")
        if command not in ("estimate", "review-status"):
            sub.add_argument("--out", required=True, type=Path)
        if command in ("offline", "run", "report", "review-status"):
            sub.add_argument("--labels", required=True, type=Path)
        if command == "report":
            sub.add_argument("--run", required=True, type=Path)
            sub.add_argument("--reviewed-labels", type=Path)
            sub.add_argument("--outcomes", type=Path, help="frozen opening and update judgments")
        if command in ("run", "report"):
            sub.add_argument("--shadow-of", type=Path)
            sub.add_argument("--paired-run", type=Path)
            sub.add_argument("--semantic-run", type=Path)
            sub.add_argument("--recheck-run", type=Path)
        if command == "run":
            sub.add_argument("--approval", required=True, type=Path)
            sub.add_argument("--max-usd", required=True, type=float)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "prepare-mendeley":
            prepare_mendeley(
                args.source, args.manifest, read(args.selection), args.bundle, args.review
            )
            return
        bundle, bundle_sha = read_frozen(args.bundle)
        if bundle["schema"] != 1 or not bundle["cases"] or any(
            case["source"] != "mendeley" for case in bundle["cases"]
        ):
            raise ValueError("a frozen Mendeley bundle is required")
        if args.cmd == "estimate":
            if args.semantic or args.recheck or args.reassess:
                scoped, paired = (args.semantic or args.recheck or args.reassess)[:2]
                if read(scoped)["bundle_sha256"] != bundle_sha:
                    raise ValueError("different bundle")
                if args.reassess:
                    _, projection, _ = reassess_plan(
                        bundle, scoped, paired, args.reassess[2], read(args.reassess[3]))
                elif args.recheck:
                    _, projection = recheck_plan(bundle, scoped, paired, read(args.recheck[2]))
                else:
                    _, projection = semantic_plan(bundle, scoped, read(paired))
            elif args.arrival:
                sheet, frozen = args.arrival
                indexed = reviewed(bundle, read(sheet), bundle_sha)
                _, projection = arrival_plan(bundle, indexed, read(frozen))
            elif args.criteria:
                indexed = reviewed(bundle, read(args.criteria), bundle_sha)
                projection = criteria_estimate(bundle, indexed)
            else:
                projection = (ledger_estimate(bundle) if args.ledger else
                              paired_estimate(bundle) if args.paired else estimate(bundle))
            print(json.dumps(projection, indent=2))
        elif args.cmd == "review-status":
            print(json.dumps(review_counts(bundle, read(args.labels), bundle_sha)))
        elif args.cmd == "annotations":
            write(args.out, annotation_sheet(bundle, bundle_sha))
        elif args.cmd == "offline":
            offline(bundle, read(args.labels), bundle_sha, args.out)
        elif args.cmd == "run":
            live(bundle, args.labels, bundle_sha, read(args.approval), args.max_usd, args.out,
                 args.shadow_of, args.paired_run, args.semantic_run, args.recheck_run)
        else:
            record = read(args.run)
            label_data, labels_sha = read_frozen(args.labels)
            if record["bundle_sha256"] != bundle_sha or record["labels_sha256"] != labels_sha:
                raise ValueError("results were produced against a different bundle or labels")
            original = reviewed(bundle, label_data, bundle_sha)
            formatted = report(bundle, original, record, args.shadow_of, args.outcomes,
                               args.paired_run, args.semantic_run, args.recheck_run)
            if args.reviewed_labels:
                sheet, sha = read_frozen(args.reviewed_labels)
                labels = reviewed(bundle, sheet, bundle_sha)
                if any(t["review"] != "complete" for t in labels.values()):
                    raise ValueError("the second label sheet requires completed human review")
                formatted += (f"\n## Offline rescore against reviewed labels `{sha}`\n\n"
                              + _label_report(original, labels)
                              + report(bundle, labels, record, args.shadow_of, args.outcomes,
                                       args.paired_run, args.semantic_run, args.recheck_run))
            with args.out.open("x", encoding="utf-8") as stream:
                stream.write(formatted)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
