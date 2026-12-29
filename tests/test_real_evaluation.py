"""Mendeley reconstruction, labels and use of the shared benchmark runner."""

import json
from dataclasses import replace
from datetime import UTC

import httpx
import pytest

from duebook import Card, Party, WorkCalendar, apply
from duebook.bench import decisions, real
from duebook.bench.experiment import make_methods
from duebook.bench.meter import OverBudget
from duebook.bench.real_labels import DRAFT_ANNOTATOR, compare, reviewed, validate
from duebook.bench.real_sources import digest, instant, read, to_ticket, write
from duebook.bench.result import Promise, PromiseStatus, Snapshot, checkpoints, from_card
from duebook.events import CheckKind, Side
from duebook.extract.client import Completion, ModelError
from duebook.proposals import MakeCommitment, ResolveCommitment, Verdict, Verification
from duebook.reducer import RULES, replay
from duebook.store import promise_check
from duebook.store.codec import decode_card, encode
from duebook.temporal import DayRef
from scripts.label import Labels


def case():
    return {
        "id": "M1",
        "source": "mendeley",
        "cohort": "exploratory",
        "changes": [],
        "messages": [
            {"id": "1", "text": "Please check.", "actor_id": "1", "role": "customer",
             "at": "2017-11-01T00:00:00+00:00"},
            {"id": "2", "text": "I'll check.", "actor_id": "2", "role": "agent",
             "at": "2017-11-02T00:00:00+00:00"},
        ],
    }  # fmt: skip


def test_unknown_fulfillment_is_unjudged_and_quotes_must_be_verbatim():
    conversation = case()
    label = {"commitments": [{"id": "a", "action": "check", "owner_side": "company",
              "owner_actor_id": "2", "opening": [{"message_id": "2", "quote": "I'll check."}],
              "deadline": {"kind": "ambiguous", "at": None,
                           "evidence": [{"message_id": "2", "quote": "check"}]},
              "fulfillment": {"state": "unknown", "evidence": []}}], "ambiguous": []}  # fmt: skip
    validate(conversation, label)
    (check,) = checkpoints(to_ticket(conversation))
    snap = Snapshot(check, (Promise(Side.COMPANY, 2, "check", None, PromiseStatus.FULFILLED),))
    counts, metrics, errors = compare(conversation, label, snap)
    assert counts.tp == 1 and metrics == {
        "excluded_anchors": 0, "fulfillment_unknown": 1, "unverified_fulfillments": 1,
    }
    assert errors == []
    label["commitments"][0]["fulfillment"] = {
        "state": "open_observed", "evidence": label["commitments"][0]["opening"].copy()
    }
    assert compare(conversation, label, snap)[1]["open → fulfilled"] == 1
    label["commitments"][0]["opening"][0]["quote"] = "invented quote"
    with pytest.raises(ValueError, match="invalid evidence"):
        validate(conversation, label)


def overdue_case(*actions):
    conversation = case() | {"observed_at": "2017-11-04T00:00:00+00:00"}
    text = "I'll " + " and ".join(actions) + " today."
    conversation["messages"][1]["text"] = text
    (cp,) = checkpoints(to_ticket(conversation))
    quote = [{"message_id": "2", "quote": text}]
    at = "2017-11-02T23:59:59+00:00"
    label = {"commitments": [
        {"id": action, "action": action, "owner_side": "company", "owner_actor_id": None,
         "opening": quote, "deadline": {"kind": "exact", "at": at, "evidence": quote},
         "fulfillment": {"state": "open_observed", "evidence": quote}}
        for action in actions
    ], "ambiguous": []}
    validate(conversation, label)
    return conversation, label, cp, Promise(Side.COMPANY, 2, actions[0], instant(at))


def test_missing_or_unalertable_promises_still_count_toward_overdue_coverage():
    conversation, label, cp, promise = overdue_case("repair")
    for found, correct, alerts in [
        ((), 0, 0), ((replace(promise, alertable=False),), 1, 0), ((promise,), 1, 1),
    ]:
        _, metrics, _ = compare(conversation, label, Snapshot(cp, found))
        assert metrics["exact_expected"] == metrics["breach_expected"] == 1
        assert metrics["exact_right"] == correct
        assert metrics["breach_right"] == metrics["breach_alerts"] == alerts


def test_shared_deadlines_need_review_and_cannot_hide_actual_alerts():
    conversation, label, cp, promise = overdue_case("repair", "retest")
    _, metrics, _ = compare(conversation, label, Snapshot(cp, (promise,)))
    assert metrics["exact_shared"] == 2 and metrics["breach_alerts"] == 1
    assert metrics["exact_expected"] == metrics["breach_expected"] == 0


def test_missing_and_shared_openings_cannot_improve_evidence_coverage():
    conversation, label, cp, promise = overdue_case("repair", "retest")
    for item in label["commitments"]:
        item["fulfillment"] = {"state": "fulfilled", "evidence": item["opening"]}
    for found in ((), (promise,)):
        _, counts, _ = compare(conversation, label, Snapshot(cp, found))
        assert counts["expected_states"] == 2 and counts["status_judged"] == 0
        assert counts["expected_fulfillments"] == counts["shared_fulfillments"] == 2
        assert counts["absent_opening"] == (0 if found else 2)
        assert counts["partial_opening"] == int(bool(found))
        assert counts["matched_fulfillments"] == counts["fulfilled_with_evidence"] == 0


@pytest.mark.parametrize(("result", "reported", "count"), [
    ("met", "2017-11-02T03:00:00+00:00", "false_at_due"),
    ("breached", "2017-11-03T02:00:00+00:00", "caught_at_due"),
])
def test_reviewed_deadline_uses_the_card_at_the_cutoff(result, reported, count):
    case, label, cp, _ = overdue_case("repair")
    text = "Repair complete." if result == "met" else "The repair was late."
    case["messages"].append(case["messages"][0] | {"id": "3", "at": reported, "text": text})
    proof = [{"message_id": "3", "quote": text}]
    item = label["commitments"][0]
    item.update(outcome="external", criterion="Recipient confirms the repair.")
    item["deadline"]["review"] = {"result": result, "evidence": proof}
    item["fulfillment"] = {"state": "fulfilled", "evidence": proof}
    label.update(review="complete", annotator="Reviewer")
    validate(case, label)
    first, second, third = to_ticket(case).events
    card = apply(Card("M1"), first, ()).card
    opening = MakeCommitment(Party.COMPANY, "repair", second.text, DayRef(0), "today")
    due = apply(card, second, [opening], WorkCalendar(UTC)).card
    # In the late case the alert has disappeared from the final card.
    close = ResolveCommitment(due.commitments[0].id, text, "repair")
    last = apply(due, third, [close] if result == "breached" else []).card
    trace = [{"seq": 2, "at": second.at.isoformat(), "card": encode(due)},
             {"seq": 3, "at": reported, "card": encode(last)}]
    snapshot = from_card(last, replace(cp, seq=3))
    _, metrics, _ = compare(case, label, snapshot, trace)
    assert metrics["expected_external"] == 1
    assert metrics["sourced_external"] == (result == "breached")
    assert compare(case, label, replace(snapshot, promises=()))[1]["expected_external"] == 1
    assert metrics[result] == metrics[count] == 1
    assert metrics["breach_alerts"] == (result == "met")
    assert compare(case, label, snapshot)[1]["unscorable"] == 1
    label.update(review="pending", annotator=DRAFT_ANNOTATOR)
    assert not compare(case, label, snapshot, trace)[1][result]
    item["deadline"]["review"]["result"] = "met" if result == "breached" else "breached"
    with pytest.raises(ValueError, match="wrong side"):
        validate(case, label)


def test_blind_order_hides_selection_reasons_and_preserves_canonical_label_order(tmp_path):
    source, sheet, order = (tmp_path / name for name in ("source", "labels", "order"))
    write(source, {"schema": 1, "cases": [case(), case() | {"id": "M2"}]})
    queue = dict(bundle_sha256=digest(source), tickets=["M2", "M1"], reason="hidden")
    write(order, queue)
    page = Labels(source, sheet, order=order)
    payload = page.data()
    assert "hidden" not in json.dumps(payload)
    assert [c["id"] for c in payload["cases"]] == ["M2", "M1"]
    first = payload["labels"]["tickets"][0]
    assert first["ticket_id"] == "M2"
    page.save(first, first | {"review": "complete", "annotator": "R"})
    assert [t["review"] for t in read(sheet)["tickets"]] == ["pending", "complete"]
    assert "notification" in Labels(source, sheet, order=order).data()["outcomes"]
    write(order, queue | {"tickets": ["M1", "M1"]}, overwrite=True)
    with pytest.raises(ValueError, match="exactly once"):
        Labels(source, sheet, order=order)


def test_labeling_page_writes_the_validated_annotation_sheet(tmp_path):
    conversation = case()
    promise, confirmation = "I'll check today.", "I got the update."
    conversation["messages"][1]["text"] = promise
    conversation["messages"].append(
        conversation["messages"][0]
        | {"id": "3", "at": conversation["messages"][1]["at"], "text": confirmation}
    )
    bundle = {"schema": 1, "cases": [conversation], "model_output": "ignored"}
    bundle_path, labels_path = tmp_path / "bundle.json", tmp_path / "labels.json"
    write(bundle_path, bundle)
    page = Labels(bundle_path, labels_path)
    initial = page.data()
    assert "model_output" not in initial
    (original,) = initial["labels"]["tickets"]
    ticket = original | {
        "annotator": DRAFT_ANNOTATOR,
        "commitments": [{
            "id": "P1",
            "action": "check",
            "owner_side": "company",
            "owner_actor_id": "2",
            "opening": [{"message_id": "2", "quote": promise}],
            "deadline": {
                "kind": "exact",
                "at": "2017-11-02T23:59:00+00:00",
                "evidence": [{"message_id": "2", "quote": "today"}],
            },
            "fulfillment": {
                "state": "fulfilled",
                "evidence": [{"message_id": "3", "quote": confirmation}],
            },
        }],
    }
    page.save(original, ticket)
    reopened = Labels(bundle_path, labels_path)
    assert reopened.data()["labels"]["tickets"] == [ticket]
    with pytest.raises(ValueError, match="Enter your name"):
        reopened.save(ticket, ticket | {"review": "complete"})
    updated = ticket | {"annotator": "Reviewer", "review": "complete"}
    with pytest.raises(ValueError, match="criterion"):
        reopened.save(ticket, updated)
    updated = updated | {"commitments": [ticket["commitments"][0] | {
        "outcome": "external", "criterion": "Recipient confirms the completed repair.",
    }]}
    reopened.save(ticket, updated)
    assert reviewed(bundle, read(labels_path), digest(bundle_path)) == {"M1": updated}


def test_live_preflight_precedes_any_request_and_reuses_the_meters_and_report(
    tmp_path, monkeypatch
):
    conversation = case()
    company = conversation["messages"][1]
    conversation["messages"].append(company | {"id": "3", "text": "I'll reply."})
    bundle = {"cases": [conversation]}
    labels = real.annotation_sheet(bundle, "source-sha")
    labels["tickets"][0]["annotator"] = DRAFT_ANNOTATOR
    labels_path, out = tmp_path / "labels.json", tmp_path / "run.json"
    write(labels_path, labels)
    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake-test-key")
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "provider": "DeepInfra",
                "usage": {"prompt_tokens": 100, "completion_tokens": 1, "cost": 0.001},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:

        def fake_methods(*args, **kwargs):
            (method,) = make_methods(*args, **kwargs)
            method.model = replace(method.model, http=client)
            return [method]

        monkeypatch.setattr(real, "make_methods", fake_methods)
        with pytest.raises(ValueError, match="documented source"):
            real.live(bundle, labels_path, "source-sha", {}, 0.5, out)
        assert not requests and not out.exists()
        approval = {"bundle_sha256": "source-sha", "labels_sha256": digest(labels_path),
                    "route": real.ROUTE, "external_inference": True,
                    "approved_by": "test", "rights_and_provider_basis": "mocked source",
                    "max_usd": 1, "estimate": real.estimate(bundle)}  # fmt: skip
        real.live(bundle, labels_path, "source-sha", approval, 0.5, out)
    assert len(requests) == 3 and all(r["provider"]["zdr"] for r in requests)
    assert all(r["provider"]["data_collection"] == "deny" for r in requests)
    assert all(not r["provider"]["allow_fallbacks"] for r in requests)
    record = read(out)
    assert record["spend_usd"] == pytest.approx(0.003)
    rendered = real.report(bundle, reviewed(bundle, labels, "source-sha"), record)
    assert "| M1 | 0 / 0 / 0 |" in rendered
    assert "Breach recall is unmeasurable" in rendered
    del record["wall_seconds"]
    assert "wall time unavailable" in real.report(bundle, reviewed(bundle, labels, "source-sha"),
                                                   record)
    assert "Draft V1 scores (machine-drafted, not human-reviewed, n=1)" in rendered


def test_mendeley_rebuilds_public_boundaries_and_keeps_uncertain_roles_local(tmp_path):
    from duebook.bench.real_mendeley import prepare

    at = "2022-06-05 09:45:56+00:00"
    later = "2022-06-06 08:00:00+00:00"
    source = tmp_path / "release"
    source.mkdir()
    (source / "sample_utterances.csv").write_text(
        "issueid,id,comment_seq,utr_seq,author,created,is_private,actionbody,author_role\n"
        f"42,c1,1,2,r,{at},0.0,there,reporter\n"
        f"42,c1,1,1,r,{at},0.0,is anyone,reporter\n"
        f"42,c2,2,1,a,{later},0.0,will send to person@example.org in CityName,assignee\n"
        f"42,c3,3,1,x,{later},0.0,wait for me,others\n"
        f"42,c4,4,1,r,{later},1.0,private text,reporter\n",
        encoding="utf-8",
    )
    (source / "issues.csv").write_text("id,issue_reporter\n42,r\n", encoding="utf-8")
    (source / "issues_change_history.csv").write_text(
        "id,issueid,field,value,created\n"
        "1,42,assignee,a,2022-06-05 11:00:00+00:00\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "source.jsonl"
    manifest.write_text(json.dumps({"ticket_id": "42", "comment_ids": ["c1", "c2", "c3", "c4"]}))
    bundle_path, source_review = tmp_path / "bundle.json", tmp_path / "review.json"
    selection = {"M1": {"id": "42", "visible": 3},
                 "redact": [{"kind": "location", "pattern": r"\bcityname\b"}]}  # fmt: skip
    prepare(source, manifest, selection, bundle_path, source_review)
    rebuilt = tmp_path / "second.json"
    prepare(source, manifest, selection, rebuilt, tmp_path / "second-review.json")
    assert digest(bundle_path) == digest(rebuilt)

    (selected,) = read(bundle_path)["cases"]
    assert [(m["id"], m["text"], m["role"]) for m in selected["messages"]] == [
        ("c1", "is anyone there", "customer"),
        ("c2", "will send to [redacted email] in [redacted location]", "agent"),
    ]
    assert selected["messages"][0]["at"] == at
    review = Labels(bundle_path, tmp_path / "labels.json", source_review).data()["cases"][0]
    assert [(m["id"], m["withheld"]) for m in review["messages"]] == [
        ("c1", False), ("c2", False), ("c3", True),
    ]
    assert [e.id for e in to_ticket(selected).events] == [
        "mendeley:c1", "mendeley:1", "mendeley:c2",
    ]


def test_zero_call_replay_records_each_event_without_changing_v1_checkpoints(tmp_path, monkeypatch):
    from duebook.extract.client import ChatClient

    def reject_call(*args, **kwargs):
        pytest.fail("offline path called the model")

    monkeypatch.setattr(ChatClient, "complete_json", reject_call)
    sample = case() | {"changes": [
        {"id": "handoff", "kind": "assignee", "previous": "1", "current": "2",
         "at": "2017-11-01T10:00:00+00:00"}
    ]}
    bundle = {"cases": [sample]}
    out = tmp_path / "offline.json"
    real.offline(bundle, real.annotation_sheet(bundle, "frozen"), "frozen", out)
    (record,) = read(out)["runs"]
    assert record["usage"]["calls"] == 0
    ticket = to_ticket(sample)
    assert real.run_of(record).snapshots[0].checkpoint == checkpoints(ticket)[0]
    trace = record["detail"]["event_trace"]
    assert [item["event_id"] for item in trace] == [event.id for event in ticket.events]
    assert record["detail"]["proposals"] == [[], [], []]
    assert record["detail"]["closing_rules"] == RULES
    assert decode_card(trace[-1]["card"]) == replay(
        ticket.ticket_id, [(event, ()) for event in ticket.events]
    )


def _shadow_case():
    conversation = case()
    first, second = conversation["messages"]
    first["text"] = "Where is the jade kiln?"
    second["text"] = "I'll tell you the kiln location."
    conversation["messages"].extend([
        first | {"id": "3", "text": "My next question.", "at": "2017-11-03T00:00:00Z"},
        second | {"id": "4", "text": "The kiln is in Bremen.", "at": "2017-11-04T00:00:00Z"},
    ])
    conversation["changes"] = [
        {"id": "a", "kind": "assignee", "previous": "2", "current": "5",
         "at": "2017-11-02T00:30:00Z"}
    ]
    return conversation


def _shadow_ticket(opening=None, reply=None):
    conversation = _shadow_case()
    if opening:
        conversation["messages"][1]["text"] = opening
    if reply:
        conversation["messages"][-1]["text"] = reply
    ticket = to_ticket(conversation)
    p = MakeCommitment(Party.COMPANY, "supply kiln location", ticket.events[1].text)
    recorded = {ticket.ticket_id: real.Recorded(((), (p,), (), (), ()))}
    base = real.reference_method(real.Ledger(0), recorded=recorded).run(ticket)
    return ticket, base


class _Reviewer:
    def __init__(self, link, proof="mendeley:4", verdict="yes"):
        self.link, self.proof, self.verdict = link, proof, verdict
        self.calls = []

    def complete_json(self, messages, schema, name="output"):
        prompt = messages[-1]["content"]
        self.calls.append((name, prompt))
        if name == "request_link":
            data = self.link
        elif name == "verdict":
            data = {"verdict": self.verdict, "evidence_quote": "The kiln is in Bremen.",
                    "delivery_quote": "The kiln is in Bremen."}
        elif "Earlier customer request" in prompt:
            data = {"result": "kept", "id": self.proof, "quote": "The kiln is in Bremen.",
                    "target_quote": "I'll tell you the kiln location.", "context_quote": ""}
        else:
            data = {"result": "open"}
        return Completion(data, real.Usage(calls=1, reported_usd=0.001), provider="mock")


LINK = {"result": "unique", "id": "mendeley:1", "quote": "jade kiln"}


def _observe(ticket, base, reviewer):
    method = real.private_method(real.Ledger(0.1))
    method.verifier = method.reconciler = reviewer
    return real.EvidenceReview(method, {ticket.ticket_id: base}).run(ticket)


def test_request_is_chosen_only_from_opening_prefix_and_never_changes_the_frozen_card():
    ticket, base = _shadow_ticket()
    reviewer = _Reviewer(LINK)
    run = _observe(ticket, base, reviewer)
    assert run.snapshots == base.snapshots
    assert run.detail["reviews"][0]["skip"] == "no_evidence"
    assert run.detail["linked"][0] == base.snapshots[0]
    assert run.detail["linked"][1].promises[0].status == "fulfilled"
    assert run.usage.calls == 4
    assert json.loads(reviewer.calls[0][1])["earlier"] == {"mendeley:1": "Where is the jade kiln?"}
    assert "jade kiln" not in reviewer.calls[1][1]
    assert all("jade kiln" in text for _, text in reviewer.calls[2:])


@pytest.mark.parametrize("link", [
    LINK | {"quote": "invented"}, LINK | {"id": "mendeley:3", "quote": "My next question."},
    LINK | {"result": "unknown"}, LINK | {"id": "another-ticket:1"},
])
def test_untrusted_or_ambiguous_request_reuses_the_unlinked_verdict(link):
    ticket, base = _shadow_ticket()
    run = _observe(ticket, base, _Reviewer(link))
    assert tuple(run.detail["linked"]) == base.snapshots
    assert run.usage.calls == 2


def test_a_private_request_is_not_sent_to_the_linker():
    ticket, base = _shadow_ticket()
    first, *others = ticket.events
    ticket = replace(ticket, events=(replace(first, public=False), *others))
    reviewer = _Reviewer(LINK)
    run = _observe(ticket, base, reviewer)
    assert run.usage.calls == 1
    assert "jade kiln" not in reviewer.calls[0][1]


@pytest.mark.parametrize(("proof", "verdict", "reason"), [
    ("mendeley:1", "yes", "ungrounded"), ("mendeley:4", "no", "verifier_rejected"),
])
def test_linked_review_still_requires_later_proof_and_respects_veto(proof, verdict, reason):
    ticket, base = _shadow_ticket()
    run = _observe(ticket, base, _Reviewer(LINK, proof, verdict))
    last = run.detail["reviews"][-1]
    assert last["linked"]["refused"] == [reason]
    assert run.detail["linked"][-1].promises[0].status == "open"


def test_shadow_approval_is_bound_to_the_exact_frozen_run(tmp_path):
    bundle = {"cases": [case()]}
    labels = real.annotation_sheet(bundle, "b")
    labels["tickets"][0]["annotator"] = DRAFT_ANNOTATOR
    path, source, out = (tmp_path / name for name in ("labels", "source", "out"))
    write(path, labels)
    write(source, {})
    approval = {"bundle_sha256": "b", "labels_sha256": digest(path), "route": real.ROUTE,
                "external_inference": True, "approved_by": "test", "max_usd": 1,
                "rights_and_provider_basis": "test", "estimate": real.estimate(bundle),
                "shadow_of": "different"}
    with pytest.raises(ValueError, match="unapproved shadow source"):
        real.live(bundle, path, "b", approval, 1, out, source)
    with pytest.raises(ValueError, match="covers shadow reviews only"):
        real.live(bundle, path, "b", approval, 1, out)
    assert not out.exists()


def test_word_audit_counts_a_verified_labelled_reply_once_even_on_repeated_checks():
    ticket, base = _shadow_ticket()
    conversation = _shadow_case()
    promise = {"id": "a", "action": "location", "owner_side": "company",
               "opening": [{"message_id": "2"}], "deadline": {"kind": "absent", "at": None},
               "fulfillment": {"state": "fulfilled", "evidence": [{"message_id": "4"}]}}
    label = {"commitments": [promise], "ambiguous": []}
    frame = base.detail["event_trace"][-1]
    proposal = {"type": "ResolveCommitment", "commitment_id": "mendeley:2#0",
                "verification": {"verdict": "yes"}, "evidence_id": ticket.events[-1].id}
    rejection = {"reason": "not_about_target", "proposal": proposal}
    trace = [frame | {"event_id": "check", "rejections": [rejection, rejection]}]

    def count():
        _, _, errors = compare(conversation, label, base.snapshots[-1], trace)
        return sum(k == "verified_proof_blocked_by_words" for k, _ in errors)

    assert count() == 1
    proposal["partial"] = True
    assert count() == 0
    proposal.update(partial=False, evidence_id="other")
    assert count() == 0


def test_shadow_report_checks_frozen_source_and_counts_matching_proof_separately(tmp_path):
    ticket, base = _shadow_ticket()
    run = _observe(ticket, base, _Reviewer(LINK))
    bundle = {"cases": [_shadow_case()]}
    labels = {"M1": {"review": "pending", "commitments": [
        {"id": "a", "action": "location", "owner_side": "company",
         "opening": [{"message_id": "2"}], "deadline": {"kind": "absent", "at": None},
         "fulfillment": {"state": "fulfilled", "evidence": [{"message_id": "4"}]}}
    ], "ambiguous": []}}
    source = tmp_path / "source.json"
    shared = {"route": real.ROUTE, "bundle_sha256": "a", "labels_sha256": "b",
              "spend_usd": 0.004, "wall_seconds": 1}
    write(source, shared | {"runs": [real.saved(base)]})
    record = shared | {"runs": [real.saved(run)], "shadow_of": digest(source)}
    text = real.report(bundle, labels, record, source)
    assert "| Checkpoint | 0 / 0 | 0 / 1 | 0 |" in text
    assert "| With request | 0 / 0 | 1 / 1 | 1 |" in text
    labels["M1"]["commitments"][0]["fulfillment"]["evidence"][0]["message_id"] = "3"
    assert "| With request | 0 / 0 | 1 / 1 | 0 |" in real.report(bundle, labels, record, source)
    record["shadow_of"] = "other"
    with pytest.raises(ValueError, match="wrong shadow source"):
        real.report(bundle, labels, record, source)


class _Answers:
    def __init__(self, **changes):
        self.changes = changes
        self.calls = {}

    def complete_json(self, messages, schema, name="output"):
        text = self.calls[name] = messages[1]["content"]
        data = json.loads(text.splitlines()[0])
        if name == "obligation_kind":
            out = {"result": "answer"}
            if "quote" in schema["required"]:
                out["quote"] = data["promise"]
        elif name == "answer_subject":
            out = {"result": "unique", "id": "mendeley:2#0", "quote": data["new_message"]}
        else:
            assert name == "answer"
            out = {"verdict": "yes", "evidence_quote": data["message"],
                   "delivery_quote": data["message"]}
        if self.changes.get(name) == "error":
            raise ModelError("outage")
        return Completion(out | self.changes.get(name, {}), real.Usage(calls=1), provider="mock")


def _arrival(model, *, opening="I'll tell you the kiln location.", reply="Near Bremen.",
             prior=(), second=None, private=False, check=False, rule="0012", due=None,
             previous=None):
    ticket = to_ticket(_shadow_case())
    first, source, handoff, question, last = ticket.events
    last = replace(last, text=reply, public=not private)
    if previous:
        question = replace(question, author=last.author, text=previous[0])
    ticket = replace(ticket, events=(first, replace(source, text=opening), handoff, question, last))
    make = MakeCommitment(Party.COMPANY, opening, opening, due, "tomorrow" if due else "")
    reads = ((), (make, second) if second else (make,), (), previous[1] if previous else (), prior)
    checks = ()
    if check:
        card = apply(apply(Card(ticket.ticket_id), first).card, ticket.events[1], [make]).card
        for e in ticket.events[2:]:
            card = apply(card, e).card
        event = promise_check(card, card.commitments[0], CheckKind.HANDOFF, last.at, [last])
        checks = ((event, (replace(prior[0], evidence_id=last.id),)),)
    recorded = {ticket.ticket_id: real.Recorded(reads, checks=checks)}
    reader = real.reference_method(real.Ledger(0), recorded=recorded)
    reader.verifier = reader.reconciler = None
    base = reader.run(ticket)
    reader.ledger = real.Ledger(1)
    reader.verifier = reader.reconciler = model
    run = real.AnswerReview(reader, {ticket.ticket_id: base}, rule).run(ticket)
    return base, run


def test_arrival_recovers_a_literal_answer_without_shared_words_or_future_context():
    model = _Answers()
    base, run = _arrival(model)
    assert base.snapshots[-1].promises[0].status == "open"
    assert run.snapshots[0] == base.snapshots[0]
    promise = run.snapshots[-1].promises[0]
    assert (promise.status, promise.closed_seq) == ("fulfilled", 5)
    assert "My next question" not in model.calls["obligation_kind"]
    assert "My next question" in model.calls["answer_subject"]
    assert "My next question" in model.calls["answer"]
    assert "answer_subject" not in model.calls["answer"]
    assert "Near Bremen" not in model.calls["obligation_kind"]
    assert run.usage.calls == 3
    assert run.detail["reviews"][0]["proposal"]["evidence_id"] == "mendeley:4"


@pytest.mark.parametrize("changes", [
    {"obligation_kind": {"result": "unsure"}}, {"obligation_kind": {"quote": "invented"}},
    {"answer_subject": {"id": "other"}}, {"answer_subject": {"quote": "invented"}},
    {"answer": {"delivery_quote": "Bremen"}}, {"answer": {"verdict": "unsure"}},
    {"answer": {"verdict": "no"}},
])
def test_arrival_needs_a_single_target_and_two_matching_literal_sources(changes):
    _, run = _arrival(_Answers(**changes))
    assert run.snapshots[-1].promises[0].status == "open"


def test_provider_failure_never_counts_as_a_successful_negative_review():
    _, run = _arrival(_Answers(answer="error"))
    assert run.failure and run.snapshots[-1].promises[0].status == "open"


def test_private_reply_is_never_sent_for_subject_comparison():
    model = _Answers()
    _, run = _arrival(model, private=True)
    assert list(model.calls) == ["obligation_kind"]
    assert run.snapshots[-1].promises[0].status == "open"


def test_matching_digits_on_a_different_account_do_not_prove_delivery():
    _, run = _arrival(_Answers(), opening="I'll report the balance on AX-701.",
                      reply="The balance on BX-701 is ten francs.")
    assert run.snapshots[-1].promises[0].status == "open"


def test_a_second_obligation_keeps_the_rival_and_overlap_checks():
    other = "I'll send the gate code."
    _, run = _arrival(_Answers(), opening="I'll tell you the kiln location. " + other,
                      second=MakeCommitment(Party.COMPANY, other, other))
    assert len(run.snapshots[-1].promises) == 2
    assert run.detail["reviews"][0]["decision"] == "not_about_target"


@pytest.mark.parametrize("verdict", [Verdict.YES, Verdict.UNSURE])
def test_wrong_subject_cannot_close_or_become_a_claim_even_at_the_next_review(verdict):
    reply = "The second kiln is near Bremen."
    p = ResolveCommitment("mendeley:2#0", reply, "kiln location",
                          Verification(verdict, reply, delivery_quote=reply), delivered=True)
    base, run = _arrival(_Answers(answer_subject={"result": "unknown"}),
                         reply=reply, prior=(p,), check=True)
    assert base.snapshots[-1].promises[0].status != "open"
    assert run.snapshots[-1].promises[0].status == "open"
    assert run.usage.calls == 2


def test_original_verifier_veto_survives_a_positive_subject_match():
    p = ResolveCommitment("mendeley:2#0", "Near Bremen.", "kiln location",
                          Verification(Verdict.NO), delivered=True)
    _, run = _arrival(_Answers(), prior=(p,))
    assert run.detail["reviews"][0]["decision"] == "blocked"
    assert run.snapshots[-1].promises[0].status == "open"


def test_external_work_stays_a_claim_until_customer_confirmation():
    reply = "The kiln has been repaired."
    p = ResolveCommitment("mendeley:2#0", reply, "repair the kiln",
                          Verification(Verdict.YES, reply))
    base, run = _arrival(_Answers(obligation_kind={"result": "external"}),
                         opening="I'll repair the kiln.", reply=reply, prior=(p,))
    assert base.snapshots == run.snapshots
    assert run.snapshots[-1].promises[0].status == "claimed"


def test_a_verified_report_cannot_be_promoted_by_two_mistaken_answer_reviews():
    reply = "The kiln location was emailed to the school."
    p = ResolveCommitment("mendeley:2#0", reply, "kiln location", Verification(Verdict.YES, reply))
    base, run = _arrival(_Answers(), reply=reply, prior=(p,))
    assert run.snapshots == base.snapshots
    assert run.snapshots[-1].promises[0].status == "claimed"
    assert run.detail["reviews"][0]["decision"] == "blocked"


def test_an_answer_to_one_target_cannot_reuse_a_proposal_for_another():
    p = ResolveCommitment("other", "Near Bremen.", "kiln location",
                          Verification(Verdict.YES, "Near Bremen.", delivery_quote="Near Bremen."),
                          delivered=True)
    _, run = _arrival(_Answers(), prior=(p,))
    assert run.snapshots[-1].promises[0].status == "open"


def test_arrival_report_requires_the_right_approval_and_distinguishes_empty_coverage(tmp_path):
    base, run = _arrival(_Answers(), reply="The kiln is in Bremen.")
    bundle = {"cases": [_shadow_case()]}
    labels = {"M1": {"review": "pending", "commitments": [], "ambiguous": []}}
    source = tmp_path / "source.json"
    shared = {"route": real.ROUTE, "bundle_sha256": "a", "labels_sha256": "b",
              "spend_usd": 0.004, "wall_seconds": 1}
    write(source, shared | {"runs": [real.saved(base)]})
    record = shared | {"runs": [real.saved(run)], "shadow_of": digest(source)}
    with pytest.raises(ValueError, match="invalid paired run"):
        real.report(bundle, labels, record, source)
    text = real.report(bundle, labels, record | {"shadow_rule": "0012"}, source)
    with pytest.raises(ValueError, match="wrong shadow rule"):
        real.report(bundle, labels, record | {"shadow_rule": "0013"}, source)
    assert "Claim reviews | Total" in text
    assert "| On arrival |" in text
    assert "0 / 0" in text and "reply / fulfilled" in text


def test_failed_review_retains_frozen_scores_and_gets_no_credit_for_partial_work(tmp_path):
    base, run = _arrival(_Answers(), reply="The kiln is in Bremen.")
    bundle = {"cases": [_shadow_case()]}
    item = {"id": "a", "action": "location", "owner_side": "company",
            "opening": [{"message_id": "2"}], "deadline": {"kind": "absent", "at": None},
            "fulfillment": {"state": "fulfilled", "evidence": [{"message_id": "4"}]}}
    labels = {"M1": {"review": "pending", "commitments": [item], "ambiguous": []}}
    source = tmp_path / "source.json"
    shared = {"route": real.ROUTE, "bundle_sha256": "a", "labels_sha256": "b",
              "spend_usd": 0.004, "wall_seconds": 1}
    write(source, shared | {"runs": [real.saved(base)]})
    record = shared | {"runs": [real.saved(run) | {"failure": "review failed"}],
                       "shadow_of": digest(source), "shadow_rule": "0012"}
    text = real.report(bundle, labels, record, source)
    assert "1 of 1 ticket reviews failed" in text and "reply / fulfilled" not in text
    assert "| On arrival | 0 / 0 | 0 / 1 | 0 |" in text
    record["runs"][0].update(failure="crashed: OverBudget: cap reached", detail={})
    assert "M1 (budget)" in real.report(bundle, labels, record, source)
    record["runs"][0]["failure"] = "broken replay"
    with pytest.raises(ValueError, match="invalid paired run"):
        real.report(bundle, labels, record, source)


def test_late_answer_keeps_the_original_breach_at_the_deadline():
    base, run = _arrival(_Answers(), opening="I'll tell you the kiln location tomorrow.",
                         reply="The kiln is in Bremen.", due=DayRef(1))
    keys = real._breaches(base)
    assert len(keys) == 2
    assert real._breaches(run) == {k for k in keys if k.startswith("deadline ")}


@pytest.mark.parametrize(("kind", "verdict", "expected"), [
    ("update", Verdict.YES, "fulfilled"),
    ("update", Verdict.NO, "open"),
    ("finding", Verdict.YES, "open"),
    ("external", Verdict.YES, "open"),
    ("unsure", Verdict.YES, "open"),
])
def test_verified_progress_can_supply_only_a_promised_update(kind, verdict, expected):
    opening = "I'll update you about the investigation."
    reply = "The lab has isolated the malfunctioning unit."
    partial = ResolveCommitment("mendeley:2#0", reply, opening, Verification(verdict, reply),
                                partial=True)
    model = _Answers(obligation_kind={"result": kind})
    base, run = _arrival(model, opening=opening, reply=reply, prior=(partial,), rule="0013")
    assert base.snapshots[-1].promises[0].status == "open"
    assert run.snapshots[-1].promises[0].status == expected
    assert run.detail["kinds"]["mendeley:2#0"]["quote"] == opening


def _report_review(*, challenge=None, pair_proof=None, veto=False, private=False,
                   simultaneous=False, observation="The valley invoice was never sent."):
    from duebook.bench.evidence import _Arrival

    class Judge:
        def complete_json(self, messages, schema, name="output"):
            payload = json.loads(messages[1]["content"])
            if name == "obligation_kind":
                result = {"result": "external"}
            elif name == "pair_verdict":
                assert observation not in str(payload)
                result = {"verdict": "yes", "evidence_quote": payload["report"]}
                result.update(pair_proof or {})
            else:
                assert payload["customer_observation"] == observation
                assert len(payload["obligations"]) == 2
                result = {"result": "contradicted", "id": "R1", "quote": observation}
                if name == "compatible_reports":
                    if challenge == "error":
                        raise ModelError("outage")
                    result.update(challenge or {})
            return Completion(result, real.Usage(calls=1), provider="mock")

    ticket = to_ticket(_shadow_case())
    customer, opening, _, _, report = ticket.events
    spans = ("send the valley invoice", "the ridge invoice")
    opening = replace(opening, text="I'll send the valley invoice and the ridge invoice.")
    report = replace(report, seq=3, text="Both invoices were sent.")
    denial = replace(customer, seq=4, id="observation", public=not private, text=observation,
                     at=report.at if simultaneous else report.at.replace(day=5))
    arrival = _Arrival(Judge(), Judge(), "0013")
    makes = [MakeCommitment(Party.COMPANY, span, span) for span in spans]
    start = apply(Card(ticket.ticket_id), customer).card
    opened = arrival.reduce(start, opening, makes, None).card
    prior = [ResolveCommitment(opened.commitments[0].id, report.text, spans[0],
                               Verification(Verdict.NO, report.text))] if veto else []
    claimed = arrival.reduce(opened, report, prior, None).card
    after = arrival.reduce(claimed, denial, [], None).card
    return claimed, after, arrival.reviews


def test_a_unique_later_contradiction_retains_three_sources_and_only_reopens_one_item():
    claimed, after, reviews = _report_review()
    assert [c.state for c in claimed.commitments] == ["claimed", "claimed"]
    first, sibling = after.commitments
    assert first.state == "open" and not first.claim_checked and first.resolution is None
    assert first.disputes[0].claim == claimed.commitments[0].resolution
    assert first.disputes[0].denial.event_id == "observation"
    assert reviews[-1]["opening"] == encode(first.source)
    assert sibling == claimed.commitments[1]


@pytest.mark.parametrize("options", [
    {"challenge": {"id": "R2"}}, {"challenge": {"quote": "never sent"}},
    {"challenge": {"result": "compatible"}}, {"challenge": {"result": "unknown"}},
    {"challenge": "error"}, {"private": True}, {"simultaneous": True},
])
def test_contradiction_requires_compatible_sources_and_two_matching_reviews(options):
    claimed, after, _ = _report_review(**options)
    assert [c.state for c in after.commitments] == ["claimed", "claimed"]
    assert after.commitments == claimed.commitments


@pytest.mark.parametrize("options", [
    {"pair_proof": {"evidence_quote": "Both invoices"}},
    {"pair_proof": {"verdict": "no"}}, {"veto": True},
])
def test_collective_review_requires_the_full_report_and_preserves_a_veto(options):
    claimed, _, reviews = _report_review(**options)
    assert [c.state for c in claimed.commitments] == ["open", "open"]
    if options.get("veto"):
        assert not reviews


class _ContextJudge(_Answers):
    def complete_json(self, messages, schema, name="output"):
        if name == "obligation_kind":
            return super().complete_json(messages, schema, name)
        self.calls[name] = messages[1]["content"]
        if name in ("answer_subject", "update_delivery"):
            payload = json.loads(self.calls[name])
            if "sentences" in payload:
                options = schema["properties"]
                assert options["quote"]["enum"] == ["", *payload["sentences"]]
                assert options["id"]["enum"] == ["", *payload["obligations"]]
        data = {
            "request_link": LINK,
            "answer_subject": {"result": "unique", "id": "mendeley:2#0", "quote": "S2"},
            "update_delivery": {"result": "unique", "id": "mendeley:2#0", "quote": "S2"},
            "update_fact": {"result": "fact", "quote": "The jade kiln passed inspection."},
        }[name]
        change = self.changes.get(name, {})
        if change == "error":
            raise ModelError("outage")
        return Completion(data | change, real.Usage(calls=1), provider="mock")


def _news(**kwargs):
    judge = _ContextJudge(obligation_kind={"result": "update"}, **kwargs)
    _, run = _arrival(judge, opening="We'll get back to you about this.",
                      reply="Thanks. The jade kiln passed inspection. Could you send a photo?",
                      rule="context")
    return judge.calls, run


def test_a_finding_inside_a_followup_uses_the_linked_issue_and_only_the_new_evidence():
    calls, run = _news()
    assert "My next question" not in calls["request_link"]
    assert "passed inspection" not in calls["request_link"]
    original = json.loads(calls["answer_subject"])
    assert original.pop("expected") == {"mendeley:2#0": "update"}
    assert original == json.loads(calls["update_delivery"])
    assert "My next question" in calls["update_delivery"]
    assert set(json.loads(calls["update_fact"])) == {"message", "sentence"}
    assert run.detail["kinds"]["mendeley:2#0"]["request"] == LINK
    assert run.detail["reviews"][0]["proposal"]["quote"] == "The jade kiln passed inspection."
    assert run.snapshots[-1].promises[0].status == "fulfilled"


@pytest.mark.parametrize("claimed", [True, False])
def test_another_company_message_cannot_confirm_its_claim_or_repeat_an_update(claimed):
    class Judge(_ContextJudge):
        def complete_json(self, messages, schema, name="output"):
            if name == "answer_subject" and name not in self.calls:
                self.calls[name] = messages[1]["content"]
                data = {"result": "unknown", "id": "", "quote": ""}
                return Completion(data, real.Usage(calls=1), provider="mock")
            return super().complete_json(messages, schema, name)

    reply = "Thanks. The jade kiln is working."
    report = "The kiln has been repaired."
    proposal = ResolveCommitment("mendeley:2#0", report, "repair the kiln",
                                 Verification(Verdict.YES, report))
    judge = Judge(obligation_kind={"result": "update"})
    _, run = _arrival(judge, opening="I'll repair the kiln." if claimed else "I'll update you.",
                      rule="context", reply=reply,
                      previous=(report, (proposal,)) if claimed else (reply, ()))
    assert "update_delivery" not in judge.calls
    assert run.snapshots[-1].promises[0].status == ("claimed" if claimed else "open")
    expected = "awaiting_confirmation" if claimed else "repeated_message"
    assert run.detail["reviews"][-1]["decision"] == expected


@pytest.mark.parametrize("changes", [
    {"request_link": {"quote": "invented"}},
    {"request_link": {"id": "mendeley:3", "quote": "My next question."}},
    {"request_link": {"result": "unknown"}},
    {"answer_subject": {"quote": "S99"}},
    {"update_delivery": {"quote": "S1"}},
    {"update_delivery": {"id": "mendeley:2#1"}},
    {"update_delivery": "error"},
    {"update_fact": {"result": "none", "quote": ""}},
    {"update_fact": {"quote": "Could you send a photo?"}},
    {"update_fact": {"quote": "The pottery has arrived."}},
    {"update_fact": "error"},
])
def test_an_update_needs_a_grounded_link_and_independent_agreement_on_the_same_sentence(changes):
    _, run = _news(**changes)
    assert run.snapshots[-1].promises[0].status == "open"
    assert bool(run.failure) == ("error" in changes.values())


@pytest.mark.parametrize(("timing", "quote", "sentence", "party", "recorded", "admitted"), [
    ("tomorrow", "We'll attend tomorrow", "S2", "company", False, True),
    ("", "We'll attend", "S2", "company", False, False),
    ("tomorrow", "We'll attend tomorrow", "S1", "company", False, False),
    ("", "We will call", "S2", "company", False, False),
    ("tomorrow", "We'll attend tomorrow", "S2", "agent", False, False),
    ("tomorrow", "We'll attend tomorrow", "S2", "company", True, True),
    ("", "We'll send the map", "S1", "company", True, False),
])
def test_recovering_an_omitted_undertaking_requires_literal_timing_and_a_separate_check(
    timing, quote, sentence, party, recorded, admitted,
):
    class Missing(_Answers):
        def complete_json(self, messages, schema, name="output"):
            payload = json.loads(messages[1]["content"])
            if name == "new_work":
                choices = schema["required"]
                if payload["sender"] == "customer":
                    return Completion(dict.fromkeys(choices, "none"), real.Usage(calls=1))
                assert choices == (["S2"] if recorded else ["S1", "S2"])
                self.prompt = payload
                data = dict.fromkeys(choices, "none") | {sentence: "company"}
            elif name == "verify_new_work":
                assert payload["focus"] == self.prompt["spans"][sentence]
                assert "owner" not in payload and "spans" not in payload
                data = {"result": party, "action": "attend", "quote": quote, "timing": timing}
            else:
                return super().complete_json(messages, schema, name)
            return Completion(data, real.Usage(calls=1), provider="mock")

    ticket = to_ticket(case())
    first = MakeCommitment(Party.COMPANY, "send map", "We'll send the map")
    ticket = replace(ticket, events=(ticket.events[0], replace(ticket.events[1],
                     text="We'll send the map. We'll attend tomorrow.")))
    reads = (first,) if recorded else ()
    method = real.reference_method(real.Ledger(0), recorded={"M1": real.Recorded(((), reads))})
    base = method.run(ticket)
    method.ledger = real.Ledger(1)
    method.verifier = method.reconciler = Missing()
    run = real.AnswerReview(method, {"M1": base}, "openings").run(ticket)
    assert run.snapshots == base.snapshots
    rows = [r for r in run.detail["reviews"] if r["decision"] == "review"]
    assert bool(rows) == admitted
    if admitted:
        assert rows[0]["proposal"]["due"] is None
        assert rows[0]["proposal"]["due_quote"] == "tomorrow"


def test_uncovered_actions_keep_their_own_sources_on_both_sides_of_the_conversation():
    class Inventory(_Answers):
        def complete_json(self, messages, schema, name="output"):
            msg = json.loads(messages[1]["content"])
            if name == "new_work":
                owner = msg["sender"]
                data = dict.fromkeys(schema["required"], owner)
            elif name == "verify_new_work":
                span = msg["focus"]
                data = {"result": msg["sender"], "action": span, "quote": span, "timing": ""}
            else:
                return super().complete_json(messages, schema, name)
            return Completion(data, real.Usage(calls=1))

    ticket = to_ticket(case())
    first, second = ticket.events
    known = MakeCommitment(Party.COMPANY, "collect keys", "we'll collect the keys")
    ticket = replace(ticket, events=(
        replace(first, text="I'll bring the deposit."),
        replace(second, text="We'll replace the lock, we'll collect the keys. We'll email a map."),
    ))
    method = real.reference_method(real.Ledger(0), recorded={"M1": real.Recorded(((), (known,)))})
    base = method.run(ticket)
    method.ledger = real.Ledger(1)
    method.verifier = method.reconciler = Inventory()
    run = real.AnswerReview(method, {"M1": base}, "openings").run(ticket)
    assert not run.failure
    assert run.snapshots == base.snapshots
    assert [(r["seq"], r["side"], r["proposal"]["action"])
            for r in run.detail["reviews"] if r["decision"] == "review"] == [
        (1, "customer", "I'll bring the deposit."),
        (2, "company", "We'll replace the lock,"),
        (2, "company", "We'll email a map."),
    ]


def test_sheet_comparison_separates_identity_uncertainty_from_proof_disagreement():
    source = {"message_id": "2", "quote": "I'll check."}
    item = {"opening": [source], "owner_side": "company",
            "deadline": {"kind": "absent", "at": None},
            "fulfillment": {"state": "fulfilled", "evidence": [source]}}
    draft = {"commitments": [item], "ambiguous": []}
    other = item | {"fulfillment": {"state": "fulfilled", "evidence": [{"message_id": "3"}]}}
    reviewed = draft | {"commitments": [other]}
    assert "proof message" in real._label_report({"M1": draft}, {"M1": reviewed})
    reviewed["commitments"].append(item)
    text = real._label_report({"M1": draft}, {"M1": reviewed})
    assert "shared opening" in text and "| proof message |" not in text


@pytest.mark.parametrize("rival", [False, True])
def test_linked_update_cannot_reroute_a_dated_promise_or_its_rival(rival):
    model = _ContextJudge(obligation_kind={"result": "update"})
    other = MakeCommitment(Party.COMPANY, "supply map", "supply map tomorrow",
                           DayRef(1), "tomorrow")
    opening = "We'll get back to you and supply map tomorrow" if rival else "I'll reply tomorrow"
    _, run = _arrival(model, opening=opening, rule="context", second=other if rival else None,
                      due=None if rival else DayRef(1))
    assert "sentences" not in json.loads(model.calls["answer_subject"])
    assert "update_delivery" not in model.calls
    assert any(p.due_at for p in run.snapshots[-1].promises)


def test_blind_status_excludes_drafts_and_never_treats_an_open_promise_as_a_breach():
    conversation, label, _, _ = overdue_case("repair")
    bundle = {"cases": [conversation]}
    entry = label | {"ticket_id": "M1", "review": "complete", "annotator": DRAFT_ANNOTATOR}
    sheet = {"bundle_sha256": "abc", "tickets": [entry]}
    assert real.review_counts(bundle, sheet, "abc")["complete"] == 0
    entry["annotator"] = "Review team"
    assert real.review_counts(bundle, sheet, "abc") == {
        "tickets": 1, "complete": 1, "met": 0, "breached": 0
    }


def test_decision_review_uses_only_public_messages_available_at_arrival():
    ticket, base = _shadow_ticket()
    events = list(ticket.events)
    events[-2] = replace(events[-2], public=False)
    first, opening, last = decisions.batches(replace(ticket, events=tuple(events)), base)
    assert first[2]["history"] == [] and opening[1] == {}
    assert "Bremen" not in str(opening[2])
    assert [turn[0] for turn in last[2]["history"]] == [1, 2]
    assert set(last[3]) == {"S1", "link_P1", "effect_P1"}


def _decision_arm(ticket, base, model, choice="delivered", probability=.96):
    def respond(request):
        data = json.loads(request.content)
        assert data["provider"]["zdr"] and data["provider"]["data_collection"] == "deny"
        assert not data["provider"]["allow_fallbacks"]
        vertex = model == decisions.DECISION_MODEL
        host = "google-vertex/global" if vertex else "deepinfra/fp8"
        assert data["provider"]["only"] == data["provider"]["order"] == [host]
        body = data if vertex else json.loads(data["messages"][-1]["content"])
        reply = "Bremen" in str(body["state"]["latest"])
        choices = {k: "none" for k in body["questions"]}
        if reply:
            choices.update(effect_P1=choice, link_P1="S1")
        if vertex:
            assert request.url.path == "/api/v1/decisions"
            answers = {k: dict(type="choice", choice=v, probabilities={v: probability})
                       for k, v in choices.items()}
            return httpx.Response(200, json={"answers": answers,
                                             "usage": {"cost": .00001, "input_tokens": 25}})
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(choices)}}],
                                        "usage": {"cost": .00001, "prompt_tokens": 25}})

    client = decisions.decision_client("fake", model)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client.http:
        return decisions.DecisionReview(client, real.Ledger(.1), {ticket.ticket_id: base}).run(
            ticket)


def test_paired_model_agreement_is_measured_without_changing_the_card():
    ticket, base = _shadow_ticket()
    a = _decision_arm(ticket, base, decisions.DEFAULT_MODEL)
    b = _decision_arm(ticket, base, decisions.DECISION_MODEL, probability=.86)
    assert a.usage == b.usage and a.usage.prompt_tokens == 100
    arms = dict(decisions.variants(ticket, base, a, b, ticket.end))
    assert arms["both"].promises[0].closed_seq == 5
    assert arms["both90"].promises[0].status == PromiseStatus.OPEN
    assert a.snapshots == b.snapshots == base.snapshots
    early = decisions.projected(ticket, base, [a, b], ticket.events[-2].at)
    assert early.promises[0].status == PromiseStatus.OPEN


def test_disagreement_and_incomplete_runs_never_get_combined_credit():
    ticket, base = _shadow_ticket()
    a = _decision_arm(ticket, base, decisions.DEFAULT_MODEL)
    b = _decision_arm(ticket, base, decisions.DECISION_MODEL, "progress")
    assert decisions.projected(ticket, base, [a, b], ticket.end).promises[0].status == "open"
    with pytest.raises(ValueError, match="incomplete"):
        decisions.projected(ticket, base, [a, replace(b, failure="timeout")], ticket.end)


def test_a_company_claim_cannot_be_its_own_confirmation():
    ticket, base = _shadow_ticket()
    for choice, expected in [("claimed", PromiseStatus.CLAIMED), ("confirmed", PromiseStatus.OPEN)]:
        arm = _decision_arm(ticket, base, decisions.DECISION_MODEL, choice)
        snap = decisions.projected(ticket, base, [arm], ticket.end, claims=True)
        assert snap.promises[0].status == expected


def test_unknown_bills_remain_reserved_across_tickets():
    ledger = real.Ledger(.01)
    with pytest.raises(TimeoutError), ledger.reserve(.008):
        raise TimeoutError
    with pytest.raises(OverBudget), ledger.reserve(.003):
        pytest.fail("over budget")


def test_paired_results_require_both_models_and_the_exact_baseline(tmp_path):
    ticket, base = _shadow_ticket()
    source = tmp_path / "source.json"
    hashes = {"bundle_sha256": "abc", "labels_sha256": "def"}
    write(source, hashes | {"runs": [real.saved(base)], "route": real.ROUTE})
    bundle = {"cases": [_shadow_case()]}
    labels = {"M1": {"ambiguous": [], "commitments": [{
        "opening": [{"message_id": "2"}], "owner_side": "company", "action": "location",
        "deadline": {"kind": "absent", "at": None},
        "fulfillment": {"state": "fulfilled", "evidence": [{"message_id": "4"}]},
    }]}}
    record = hashes | {"shadow_of": digest(source), "shadow_rule": "paired",
                       "route": real.PAIRED_ROUTE, "runs": [
                           real.saved(_decision_arm(ticket, base, model))
                           for model in (decisions.DEFAULT_MODEL, decisions.DECISION_MODEL)]}
    report = real.report(bundle, labels, record, source)
    assert "| baseline | 0 / 1" in report and "| both90 | 1 / 1" in report
    with pytest.raises(ValueError, match="wrong paired"):
        real.report(bundle, labels, record | {"route": real.ROUTE}, source)
    record["runs"].pop()
    with pytest.raises(ValueError, match="incomplete paired"):
        real.report(bundle, labels, record, source)


@pytest.mark.parametrize("response", [{"truncated": True, "answers": {}},
                                       {"answers": {"q": {"type": "refusal"}}},
                                       {"answers": {"q": {"choice": "invented"}}}])
def test_bad_decision_answers_never_count_as_an_abstention(response):
    client = decisions.decision_client("fake", decisions.DECISION_MODEL)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=response))
    with httpx.Client(transport=transport) as client.http, pytest.raises(ModelError):
        client.decide({"sender": "company"}, {"q": {"criteria": {"yes": "", "no": ""}}})


def test_a_deepseek_only_approval_cannot_authorize_the_paired_comparison(tmp_path):
    bundle = {"cases": [case()]}
    path = tmp_path / "labels"
    write(path, real.annotation_sheet(bundle, "b"))
    approval = {"bundle_sha256": "b", "labels_sha256": digest(path), "route": real.ROUTE,
                "external_inference": True, "approved_by": "test", "max_usd": 1,
                "rights_and_provider_basis": "test", "estimate": real.paired_estimate(bundle),
                "shadow_rule": "paired"}
    with pytest.raises(ValueError, match="clearance"):
        real.live(bundle, path, "b", approval, 1, tmp_path / "out", tmp_path / "baseline")


def test_bad_last_ticket_stops_the_entire_decision_batch_before_spending():
    ticket, base = _shadow_ticket()
    other = replace(ticket, ticket_id="bad")
    client = decisions.decision_client("fake", decisions.DECISION_MODEL)
    calls = []
    review = decisions.DecisionReview(client, real.Ledger(.1), {
        ticket.ticket_id: base, other.ticket_id: replace(base, ticket_id="bad"),
    })
    with (
        httpx.Client(transport=httpx.MockTransport(calls.append)) as client.http,
        pytest.raises(ValueError, match="invalid frame"),
    ):
        real.run_all([review], [ticket, other], 2)
    assert not calls


def test_replay_rejects_changed_questions_targets_and_unusable_answers():
    ticket, base = _shadow_ticket()
    arm = _decision_arm(ticket, base, decisions.DECISION_MODEL)
    rows = arm.detail["decisions"]
    last = rows[-1]
    answers = last["answers"]
    for change in ({"ids": {"P1": "other"}}, {"input_sha256": "stale"}, {"answers": {}},
                   {"answers": answers | {"link_P1": {"choice": "S9"}}},
                   {"answers": answers | {"effect_P1": {"choice": "delivered"}}}):
        broken = replace(arm, detail={"decisions": [*rows[:-1], last | change]})
        with pytest.raises(ValueError):
            decisions.validate_inputs(ticket, base, broken)


def test_one_sentence_cannot_silently_discharge_two_independent_targets():
    ticket, base = _shadow_ticket()
    arm = _decision_arm(ticket, base, decisions.DECISION_MODEL)
    card = decode_card(base.detail["event_trace"][-1]["card"])
    (first,) = card.commitments
    other = replace(first, id="second")
    card = replace(card, commitments=(first, other))
    proof = dict.fromkeys((first.id, other.id), ("delivered", 5, "S1"))
    holds = decisions._primary_holds(ticket, card, proof, arm, ticket.end, False)
    assert holds == {first.id: "shared proof", other.id: "shared proof"}


def test_gemini_can_judge_independently_but_a_possible_bundle_is_a_separate_check():
    ticket, base = _shadow_ticket()
    a = _decision_arm(ticket, base, decisions.DEFAULT_MODEL, "progress")
    b = _decision_arm(ticket, base, decisions.DECISION_MODEL)
    b.detail["decisions"][1]["answers"]["S1"] = {
        "type": "choice", "choice": "several", "probabilities": {"several": .9}
    }
    arms = dict(decisions.variants(ticket, base, a, b, ticket.end))
    assert arms["gemini_unique"].promises[0].closed_seq == 5
    assert arms["gemini_strict"] == arms["baseline"] == arms["both"]


def test_an_unlabelled_fulfillment_is_counted_even_if_the_judged_subset_is_perfect():
    conversation, label, cp, promise = overdue_case("repair")
    extra = replace(promise, seq=1, status=PromiseStatus.FULFILLED)
    _, metrics, _ = compare(conversation, label, Snapshot(cp, (promise, extra)))
    assert metrics["status_right"] == metrics["status_judged"] == 1
    assert metrics["unverified_fulfillments"] == 1


def test_last_frame_cannot_introduce_an_unquoted_target_after_the_final_question():
    ticket, base = _shadow_ticket()
    base.detail["event_trace"][-1]["card"]["commitments"][0]["source"]["quote"] = "invented"
    with pytest.raises(ValueError, match="invalid opening source"):
        decisions.validate_inputs(ticket, base)


def test_scoped_opening_addresses_each_item_without_copying_the_deadline_or_closing_parent():
    class Reader(_Answers):
        def complete_json(self, messages, schema, name="output"):
            assert name == "obligation_scope"
            assert "Bremen" not in messages[1]["content"]
            actions = [{"quote": word, "result": "external", "timing": "tomorrow"}
                       for word in ("kiln", "press")]
            return Completion({"actions": actions}, real.Usage(calls=1))

    opening = "I'll move the kiln and press tomorrow."
    base, run = _arrival(Reader(), opening=opening, rule="scoped", due=DayRef(1))
    ticket = to_ticket(_shadow_case())
    events = list(ticket.events)
    events[1] = replace(events[1], text=opening)
    events[-1] = replace(events[-1], text="Near Bremen.")
    ticket = replace(ticket, events=tuple(events))
    decisions.validate_inputs(ticket, run)
    _, ids, state, batch = list(decisions.batches(ticket, run))[-1]
    assert list(ids.values()) == ["mendeley:2#0"] + [
        f"mendeley:2#0@{opening.index(word)}" for word in ("kiln", "press")
    ]
    assert state["obligations"]["P1"] == [2, "company", opening, "bundle"]
    assert state["obligations"]["P3"] == [2, "company", "press", "external"]
    assert state["part_of"] == {"P2": "P1", "P3": "P1"}
    assert "mendeley:" not in json.dumps(state)
    assert "effect_P1" in batch and "effect_P3" in batch
    # A company can claim work on one sibling. The parent's deadline stays intact.
    rows = []
    for event, ids, _, batch in decisions.batches(ticket, run):
        answers = {k: {"choice": "none"} for k in batch}
        if event.seq == events[-1].seq:
            answers["effect_P2"] = {"choice": "claimed"}
            answers["link_P2"] = {"choice": "S1"}
        rows.append({"seq": event.seq, "ids": ids, "answers": answers})
    arm = replace(run, method="deepseek", detail={"decisions": rows})
    items = decisions.split_evidence(ticket, run, arm, ticket.end)
    assert [r["effect"] for r in items] == ["claimed", "unresolved"]
    assert items[0]["source"] == events[-1].id
    assert decisions.projected(ticket, run, [arm], ticket.end, claims=True).promises == (
        base.snapshots[-1].promises
    )
    assert run.snapshots == base.snapshots


@pytest.mark.parametrize("missing", [
    None, "P1", "P2", "P3", "distinct proof", "recipient confirmation",
])
def test_whole_reply_needs_direct_parent_and_every_part_in_the_same_message(missing):
    ticket, base = _shadow_ticket("I'll send city and district.", "City Bremen. District Mitte.")
    (c,) = decode_card(base.detail["event_trace"][-1]["card"]).commitments
    quote = c.source.quote
    actions = [dict(quote=w, offset=ticket.events[c.source.seq-1].text.index(w),
                    result="answer", timing="") for w in ("city", "district")]
    if missing == "recipient confirmation":
        actions[-1]["result"] = "external"
    scope = dict(result="bundle", actions=actions, quote=quote)
    base = replace(base, detail=base.detail | dict(
        rule="scoped", scope_version=2, kinds={c.id: scope}, reviews=[]))
    arm = _decision_arm(ticket, base, decisions.DECISION_MODEL)
    answers = arm.detail["decisions"][-1]["answers"]
    for key in ("P1", "P2", "P3"):
        link = "S2" if key == "P3" and missing != "distinct proof" else "S1"
        for field, yes in (("effect_", "delivered"), ("link_", link)):
            vote = "none" if key == missing else yes
            answers[field + key] = dict(type="choice", choice=vote, probabilities={vote: 1})
    decisions.validate_inputs(ticket, base, arm)
    result = dict(decisions.scoped_variants(ticket, base, arm, ticket.end, base))
    assert result["gemini_repeats"].promises[0].closed_seq == (None if missing else 5)


@pytest.mark.parametrize("event_link", ["none", "S2", "S1"])
def test_notification_requires_a_matching_trigger_in_the_delivery_sentence(event_link):
    opening = "I'll notify you once the kiln reaches the port."
    reply = "The kiln just reached Bremen port. Customs inspection is pending."
    trigger = "once the kiln reaches the port"

    class Reader:
        def complete_json(self, messages, schema, name):
            assert name == "obligation_scope"
            assert list(json.loads(messages[1]["content"]))[-1] == "promise"
            return Completion({"actions": [
                dict(quote="", result="notification", timing=trigger)
            ]}, real.Usage(calls=1))

    _, base = _arrival(Reader(), opening=opening, reply=reply, rule="scoped")
    ticket, _ = _shadow_ticket(opening, reply)
    _, _, state, batch = list(decisions.batches(ticket, base))[-1]
    assert state["obligations"]["P1"] == [2, "company", opening, "notification", trigger]
    assert "event_P1" in batch
    arm = _decision_arm(ticket, base, decisions.DECISION_MODEL)
    arm.detail["decisions"][-1]["answers"]["event_P1"] = dict(
        type="choice", choice=event_link, probabilities={event_link: 1})
    decisions.validate_inputs(ticket, base, arm)
    got = dict(decisions.scoped_variants(ticket, base, arm, ticket.end, base))
    assert got["gemini_repeats"].promises[0].closed_seq == (5 if event_link == "S1" else None)


@pytest.mark.parametrize("timing", ["", "once paid", "on arrival"])
def test_notification_trigger_must_be_grounded_in_this_promise(timing):
    from duebook.bench.evidence import _validate_scope

    quote = "I'll tell you when the barge docks."
    actions = [dict(quote="", result="notification", timing=timing)]
    assert _validate_scope({"actions": actions}, quote, quote + " Call on arrival.",
                           triggered=True)["result"] == "invalid"


@pytest.mark.parametrize("spans", [
    ["lamp", "lamp"], ["blue lamp", "lamp"], ["lamp", "invented"],
    ["shade", "lamp"], ["lamp"], ["amp", "shade"],
])
def test_action_scopes_require_distinct_ordered_verbatim_sources(spans):
    from duebook.bench.evidence import _validate_scope

    quote = "Deliver a blue lamp and shade."
    result = _validate_scope({"actions": [
        {"quote": s, "result": "external", "timing": ""} for s in spans
    ]}, quote, quote)
    assert result["result"] == "invalid"


def _scoped_news(prior=()):
    class Reader(_ContextJudge):
        def complete_json(self, messages, schema, name="output"):
            if name == "obligation_scope":
                opening = json.loads(messages[1]["content"])
                assert "passed inspection" not in str(opening)
                action = {"quote": opening["promise"], "result": "update", "timing": ""}
                return Completion({"actions": [action]}, real.Usage(calls=1))
            return super().complete_json(messages, schema, name)

    opening = "We'll get back to you about this."
    reply = "Thanks. The jade kiln passed inspection. Could you send a photo?"
    base, context = _arrival(Reader(), opening=opening, reply=reply, rule="scoped", prior=prior)
    assert base.snapshots == context.snapshots
    ticket = to_ticket(_shadow_case())
    first, source, handoff, question, last = ticket.events
    ticket = replace(ticket, events=(first, replace(source, text=opening), handoff,
                                     question, replace(last, text=reply)))
    run = _decision_arm(ticket, context, decisions.DECISION_MODEL, "progress")
    answers = run.detail["decisions"][-1]["answers"]
    for k, v in (("effect_P1", "progress"), ("link_P1", "S2")):
        answers[k] = {"choice": v, "type": "choice", "probabilities": {v: .98}}
    return ticket, context, run


@pytest.mark.parametrize("target", ["mendeley:2#0", "other"])
def test_blocked_partial_and_delivery_on_same_target_and_source_require_review(target):
    partial = ResolveCommitment(target, "passed inspection", partial=True)
    ticket, context, run = _scoped_news((partial,))
    run.detail["decisions"][-1]["answers"]["effect_P1"] = {
        "choice": "delivered", "type": "choice", "probabilities": {"delivered": 1}}
    decisions.validate_inputs(ticket, context, run)
    assert context.detail["reviews"][0]["decision"] == "blocked"
    for _, view in decisions.scoped_variants(ticket, context, run, ticket.end, context):
        (promise,) = view.promises
        if target == "other":
            assert promise.status == "fulfilled"
        else:
            assert promise.status == "open" and 5 in promise.suggested
    before = ticket.events[-2].at
    assert all(not view.promises[0].suggested for _, view in decisions.scoped_variants(
        ticket, context, run, before, context))


def test_new_information_can_fulfill_an_update_with_three_matching_sources():
    ticket, context, run = _scoped_news()
    decisions.validate_inputs(ticket, context, run)
    assert "passed inspection" in context.detail["reviews"][0]["fact"]["quote"]
    at = ticket.events[-2].at
    early = dict(decisions.scoped_variants(ticket, context, run, at, context))
    assert early["gemini_outcome"].promises[0].status == "open"
    end = dict(decisions.scoped_variants(ticket, context, run, ticket.end, context))
    assert end["gemini_outcome"].promises[0].closed_seq == 5
    assert context.snapshots[-1].promises[0].status == "open"


@pytest.mark.parametrize("fault", ["wrong source", "dispute", "fact", "missing fact", "link"])
def test_unsafe_updates_stay_open_and_old_judgments_are_separate_review_leads(fault):
    ticket, context, run = _scoped_news()
    row = context.detail["reviews"][0]
    if fault == "wrong source":
        context.detail["kinds"]["mendeley:2#0"]["request"]["id"] = ticket.events[-1].id
    elif fault == "fact":
        row["fact"]["quote"] = "invented"
    elif fault == "missing fact":
        del row["fact"]
    elif fault == "dispute":
        run.detail["decisions"][-2]["answers"]["effect_P1"]["choice"] = "disputed"
    else:
        row["challenge"]["quote"] = "S3"
    results = dict(decisions.scoped_variants(ticket, context, run, ticket.end, context))
    assert results["gemini_repeats"].promises[0].status == "open"
    assert (results["review_only"].promises[0].status == "fulfilled") == (fault == "missing fact")


@pytest.mark.parametrize("fault", [
    None, "new work", "different speaker", "new subject", "deadline", "third use", "rival",
])
def test_one_update_can_support_the_original_only_for_a_unique_undated_repeat(fault):
    ticket, base = _shadow_ticket()
    card = decode_card(base.detail["event_trace"][-1]["card"])
    (first,) = card.commitments
    first_turn = ticket.events[1]
    later = replace(ticket.events[-2], text="I'll follow up.", author=first_turn.author)
    if fault == "different speaker":
        later = replace(later, author=replace(later.author, id="another"))
    ticket = replace(ticket, events=(*ticket.events[:-2], later, ticket.events[-1]))
    second = replace(first, id="second", source=replace(
        first.source, event_id=later.id, seq=later.seq, quote=later.text))
    if fault == "deadline":
        second = replace(second, due=object())
    if fault == "new subject":
        second = replace(second, action="supply a price")
    card = replace(card, commitments=(first, second))
    issues = dict.fromkeys((first.id, second.id), ("earlier", "jade kiln"))
    if fault == "rival":
        issues[second.id] = ("different", "other kiln")
    votes = {2: {}, 4: {"ids": {"P1": first.id}, "answers": {
        "S1": {"choice": "one" if fault == "new work" else "repeat"},
    }}}
    proof = dict.fromkeys(issues, ("delivered", 5, "S1"))
    if fault == "third use":
        proof["another"] = proof[first.id]
    got = list(decisions._repeat_proofs(ticket, card, votes, issues, proof))
    assert got == ([(first.id, 5)] if fault is None else [])


def test_restoring_archived_quotes_does_not_ignore_other_snapshot_differences():
    _, base = _shadow_ticket()
    end = base.snapshots[-1]
    old = replace(end, promises=(replace(end.promises[0], source_quote=""),))
    assert decisions.reproduces([old], [end])
    assert not decisions.reproduces([replace(old, error="timeout")], [end])
    assert not decisions.reproduces([end], [old])


def test_changed_questions_cannot_hide_a_dated_breach_even_if_gemini_reports_delivery():
    opening = "I'll tell you the kiln location tomorrow."
    conversation = _shadow_case()
    conversation["messages"][1]["text"] = opening
    conversation["messages"][-1]["at"] = "2017-11-03T11:00:00Z"
    conversation["observed_at"] = "2017-11-04T20:00:00Z"
    ticket = to_ticket(conversation)
    make = MakeCommitment(Party.COMPANY, "location", opening, DayRef(1), "tomorrow")
    reads = {"M1": real.Recorded(((), (make,), (), (), ()))}
    base = real.reference_method(real.Ledger(0), recorded=reads).run(ticket)
    scope = {"quote": opening, "result": "answer", "actions": [
        {"quote": opening, "result": "answer", "timing": "tomorrow", "offset": 0}
    ]}
    context = replace(base, detail=base.detail | {
        "rule": "scoped", "kinds": {"mendeley:2#0": scope}, "reviews": [],
    })
    arm = _decision_arm(ticket, context, decisions.DECISION_MODEL)
    assert not arm.failure
    decisions.validate_inputs(ticket, context, arm)
    original_view = decisions.projected(ticket, base, [], ticket.end)
    from duebook.bench.score import alerted_at

    assert alerted_at(original_view.promises[0], original_view.checkpoint)
    assert decisions.projected(ticket, context, [arm], ticket.end).promises[0].status == "fulfilled"
    assert all(view == original_view for _, view in decisions.scoped_variants(
        ticket, context, arm, ticket.end, context
    ))


def test_ledger_binds_only_visible_public_sources_and_resolves_deadlines_locally():
    from duebook.bench.baselines.answer import parse_ledger

    ticket = to_ticket(_shadow_case())
    first, source, move, note, reply = ticket.events
    opening = "I will send the chart in two hours."
    ticket = replace(ticket, events=(first, replace(source, text=opening), move,
                                     replace(note, public=False), reply))
    rows = list(real.ledger_inputs(ticket))
    assert [row[0].seq for row in rows] == [1, 2, 5]
    cp, public, messages, *_ = rows[1]
    assert set(public) == {1, 2}
    assert reply.text not in str(messages)
    assert note.text not in str(rows[-1][2])
    item = dict(source_seq=2, opening=opening, due_quote="in two hours",
                status="fulfilled", closed_seq=5)
    read = parse_ledger({"commitments": [item]}, cp, public, real.CALENDAR)
    (promise,) = read.snapshot.promises
    assert promise.status == "open" and read.malformed == ("resolution",)
    assert promise.due_at == instant("2017-11-02T02:00:00Z")
    assert promise.side is Side.COMPANY and promise.source_quote == opening
    bad = [item | dict(source_seq=True), item | dict(opening="invented"),
           item | dict(due_quote="tomorrow", closed_seq=4)]
    read = parse_ledger({"commitments": bad}, *rows[-1][:2], real.CALENDAR)
    assert read.malformed == ("opening", "opening", "deadline", "resolution")
    assert read.snapshot.promises[0].due_at is None


def test_deadline_audit_retains_withdrawn_alerts_and_never_grades_drafts():
    case, label, cp, promise = overdue_case("repair")
    early = replace(cp, at=instant("2017-11-02T00:00:00Z"))
    after = replace(cp, at=instant("2017-11-03T03:00:00Z"))
    frames = [Snapshot(early, (promise,)), Snapshot(after, ())]
    label["commitments"][0]["deadline"]["review"] = {"result": "breached"}
    counts, alerts = real.deadline_audit(case, label, frames)
    assert counts["unjudged"] == counts["alerts"] == 1 and not counts["breached"]
    label.update(review="complete", annotator="Reviewer")
    counts, _ = real.deadline_audit(case, label, frames)
    assert counts["caught"] == counts["breached"] == 1 and not counts["unjudged"]
    counts, _ = real.deadline_audit(case, label, [Snapshot(early, ()), frames[-1]])
    assert counts["breached"] == 1 and not counts["caught"]
    label["commitments"][0]["deadline"]["review"]["result"] = "met"
    assert real.deadline_audit(case, label, frames)[0]["false"] == 1
    assert alerts == {(2, promise.due_at): 1}


def test_ledger_stops_before_an_unfunded_call_or_unreported_charge():
    ticket = to_ticket(_shadow_case())

    class Reader:
        calls = 0

        def complete_json(self, *args, **kwargs):
            self.calls += 1
            return Completion({"commitments": []}, real.Usage(calls=1))

    reader = Reader()
    for cap, failure in ((.00001, "OverBudget"), (.1, "ValueError")):
        run = real.FullContext(reader, real.Ledger(cap), name="ledger").run(ticket)
        assert run.failure == failure
        with pytest.raises(ValueError, match="incomplete"):
            real.ledger_snapshots(ticket, run, real.CALENDAR)
    assert reader.calls == 1


def _frozen_comparison(tmp_path, commitments=()):
    ticket, base = _shadow_ticket()
    quote = ticket.events[1].text
    scope = dict(result="answer", quote=quote, actions=[
        dict(result="answer", quote=quote, timing="", offset=0)])
    base = replace(base, method="answer_review", detail=base.detail | dict(
        rule="scoped", kinds={"mendeley:2#0": scope}, reviews=[]))
    bundle = {"cases": [_shadow_case()]}
    labels = real.annotation_sheet(bundle, "abc")
    labels["tickets"][0]["annotator"] = DRAFT_ANNOTATOR
    labels["tickets"][0]["commitments"] = list(commitments)
    label_path, source, paired, output = (tmp_path / f"{n}.json" for n in range(4))
    write(label_path, labels)
    hashes = dict(bundle_sha256="abc", labels_sha256=digest(label_path))
    write(source, hashes | dict(shadow_rule="scoped", route=real.ROUTE, runs=[real.saved(base)]))
    write(paired, hashes | dict(shadow_of=digest(source), shadow_rule="paired",
          route=real.PAIRED_ROUTE, runs=[real.saved(_decision_arm(ticket, base, model))
          for model in (decisions.DEFAULT_MODEL, decisions.DECISION_MODEL)]))
    approval = hashes | dict(approved_by="test", rights_and_provider_basis="mock only",
        route=real.ROUTE, external_inference=True, max_usd=.1, shadow_rule="ledger",
        shadow_of=digest(source), estimate=real.ledger_estimate(bundle), paired_sha256="wrong")
    return bundle, labels, label_path, source, paired, output, approval


def test_ledger_requires_same_frozen_inputs_and_every_public_prefix(tmp_path, monkeypatch):
    bundle, labels, label_path, source, paired, output, approval = _frozen_comparison(tmp_path)
    quote = bundle["cases"][0]["messages"][1]["text"]
    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake")
    calls = []

    def respond(url, *, json, **kwargs):
        from json import dumps, loads

        provider = json["provider"]
        assert provider["zdr"] and provider["data_collection"] == "deny"
        assert not provider["allow_fallbacks"] and provider["only"] == ["deepinfra/fp8"]
        seq = loads(json["messages"][1]["content"])[-1][0]
        calls.append(seq)
        item = dict(source_seq=2, opening=quote, due_quote="", status="open", closed_seq=None)
        if seq == 5:
            item.update(status="fulfilled", closed_seq=5)
        text = dumps({"commitments": [item] if seq >= 2 else []})
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}],
                                        "usage": {"cost": .0001, "prompt_tokens": 10}})

    monkeypatch.setattr(httpx, "post", respond)
    with pytest.raises(ValueError, match="unapproved paired"):
        real.live(bundle, label_path, "abc", approval, .1, output, source, paired)
    assert not calls
    approval["paired_sha256"] = digest(paired)
    real.live(bundle, label_path, "abc", approval, .1, output, source, paired)
    assert calls == [1, 2, 4, 5]
    record = read(output)
    indexed = reviewed(bundle, labels, "abc")
    report = real.report(bundle, indexed, record, source, paired_run=paired)
    assert "| ledger |" in report and "4 requests" in report
    with pytest.raises(ValueError, match="different ledger"):
        real.report(bundle, indexed, record | {"spend_usd": 0}, source, paired_run=paired)
    with pytest.raises(ValueError, match="incomplete ledger"):
        broken = record | {"runs": [record["runs"][0] | {"failure": "timeout"}]}
        real.report(bundle, indexed, broken, source, paired_run=paired)
    record["runs"][0]["detail"]["answers"][0]["input_sha256"] = "wrong"
    with pytest.raises(ValueError, match="different ledger input"):
        real.report(bundle, indexed, record, source, paired_run=paired)


def test_criteria_only_see_the_opening_prefix_and_judges_differ_only_by_test(tmp_path, monkeypatch):
    label = dict(id="private-id", action="supply kiln location", owner_side="company",
                 owner_actor_id=None, opening=[dict(message_id="2", quote="kiln location")],
                 deadline=dict(kind="absent", at=None, evidence=[]),
                 fulfillment=dict(state="fulfilled", evidence=[dict(message_id="4",
                                                                    quote="Bremen")]))
    bundle, sheet, path, source, paired, output, approval = _frozen_comparison(tmp_path, [label])
    indexed = reviewed(bundle, sheet, "abc")
    estimate = real.criteria_estimate(bundle, indexed)
    approval.update(shadow_rule="criteria", estimate=estimate, paired_sha256=digest(paired))
    calls = []

    def respond(url, *, json, **kwargs):
        from json import dumps, loads
        data = loads(json["messages"][1]["content"])
        calls.append(data)
        answer = [dict(kind="answer", criterion="Provide the location."),
                  dict(decision="open 0"), dict(decision="delivered 5")][len(calls)-1]
        return httpx.Response(200, json={"choices": [{"message": {"content": dumps(answer)}}],
                                        "usage": {"cost": .0001, "prompt_tokens": 10}})

    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake")
    monkeypatch.setattr(httpx, "post", respond)
    real.live(bundle, path, "abc", approval, .1, output, source, paired)
    criterion, plain, explicit = calls
    assert [t[0] for t in criterion["turns"]] == [1, 2]
    assert criterion["target"] == dict(opening=2, side="company", action=label["action"])
    assert "Bremen" not in str(criterion) and "private-id" not in str(calls)
    assert explicit == plain | {"test": dict(kind="answer", criterion="Provide the location.")}
    assert "confirmed 5" not in plain["choices"] and "delivered 2" not in plain["choices"]
    record = read(output)
    result = real.report(bundle, indexed, record, source, paired_run=paired)
    assert "| plain | 0/1 | 0/1 | 0/1" in result and "| explicit | 1/1 | 1/1 | 1/1" in result
    row = record["runs"][0]["detail"]["answers"][0]
    row["criterion"]["criterion"] = "Read the answer in advance."
    with pytest.raises(ValueError, match="different criteria input"):
        real.report(bundle, indexed, record, source, paired_run=paired)


def test_last_turn_needs_no_inference_and_sibling_promises_remain_distinct():
    case_, label, _, _ = overdue_case("repair", "test")
    ticket = to_ticket(case_)
    targets = real.known_targets(case_, label)
    method = real.KnownPromises(real.decision_client("unused", real.DEFAULT_MODEL),
                                real.Ledger(0), {"M1": list(targets.values())})
    run = method.run(ticket)
    assert not run.usage.calls
    assert dict(real.known_answers(ticket, targets, run)) == {
        k: {"plain": ("open", 0), "explicit": ("open", 0)} for k in ("repair", "test")
    }
    with pytest.raises(ValueError, match="incomplete criteria review"):
        list(real.known_answers(ticket, targets, replace(run, failure="timeout")))


def test_first_closure_keeps_premature_and_incorrect_actions_even_after_correction():
    votes = [(3, "claimed"), (4, "delivered"), (5, "disputed"), (6, "confirmed")]
    assert real._first_close(votes, "fulfilled", [6]) == (4, "fulfilled", "early")
    assert real._first_close(votes, "claimed", [3])[2] == "wrong"
    assert real._first_close(votes, "unknown", [])[2] == "unjudged"
    assert real._first_close([(4, "cancelled")], "fulfilled", [6])[2] == "wrong"


def test_all_contexts_reuse_frozen_criterion_without_exposing_future_turns(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    ticket, base = _shadow_ticket()
    target = dict(opening=2, side="company", action="supply kiln location")
    test = dict(kind="answer", criterion="Where is the kiln?")
    turns = real.public_turns(ticket)
    answer = dict(criterion=test, plain={"decision": "open 0"}, explicit={"decision": "open 0"})
    for stage in real.STAGES:
        answer[stage + "_sha256"] = real.known_input(target, turns, stage, test)[2]
    frozen = replace(base, method="criteria", detail={"answers": [answer]},
                     usage=real.Usage(calls=3, reported_usd=.01))
    case_ = _shadow_case()
    bundle = {"cases": [case_]}
    sheet = real.annotation_sheet(bundle, "sha")
    label = sheet["tickets"][0]
    label.update(annotator=DRAFT_ANNOTATOR, commitments=[dict(
        id="a", action=target["action"], owner_side="company", owner_actor_id=None,
        opening=[dict(message_id="2", quote="kiln location")],
        deadline=dict(kind="absent", at=None, evidence=[]),
        fulfillment=dict(state="fulfilled", evidence=[dict(message_id="4", quote="Bremen")]))])
    labels = {case_["id"]: label}
    path, original, out = [tmp_path / f"{n}.json" for n in range(3)]
    write(path, sheet)
    hashes = dict(bundle_sha256="sha", labels_sha256=digest(path))
    source = hashes | dict(shadow_rule="criteria", route=real.ROUTE, runs=[real.saved(frozen)])
    write(original, source)
    inputs, estimate = real.arrival_plan(bundle, labels, source)
    assert estimate["judgments"] == 8
    for (_, seq, _, _), messages, _, _ in inputs["M1"]:
        data = json.loads(messages[-1]["content"])
        assert data["test"] == test and data["latest"][0] == seq
        assert all(t[0] < seq for t in data["context"])
        assert ("Bremen" in str(data)) == (seq == 5)

    def respond(url, *, json, **kwargs):
        from json import loads
        seq = loads(json["messages"][1]["content"])["latest"][0]
        text = '{"effect":"delivered"}' if seq == 5 else '{"effect":"none"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}],
                                        "usage": {"cost": .0001, "prompt_tokens": 10}})

    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake")
    monkeypatch.setattr(httpx, "post", respond)
    approval = hashes | dict(approved_by="test", rights_and_provider_basis="mock only",
        route=real.ROUTE, external_inference=True, max_usd=.1, shadow_rule="arrival",
        shadow_of=digest(original), estimate=estimate)
    real.live(bundle, path, "sha", approval, .1, out, original)
    record = read(out)
    assert real.report(bundle, labels, record, original).count("fulfilled #5 exact") == 4
    record["runs"][0]["detail"]["answers"].popitem()
    with pytest.raises(ValueError, match="incomplete arrival"):
        real.report(bundle, labels, record, original)


def test_transfer_review_holds_sender_handoff_but_keeps_direct_news():
    ticket, base, gemini = _scoped_news()
    answers = gemini.detail["decisions"][-1]["answers"]
    answers["effect_P1"] = {
        "choice": "delivered", "type": "choice", "probabilities": {"delivered": 1}}
    last = ticket.events[-1]
    prior = replace(last, text="Thanks. We have already shared the results.")
    changed = replace(ticket, events=(*ticket.events[:-1], prior))
    assert {a for a, *_ in decisions.acceptance_replay(ticket, base, gemini)} == {
        "transfer review", "guarded", "blocked review", "targeted match", "always match"}
    assert {a for a, *_ in decisions.acceptance_replay(changed, base, gemini)} == {
        "guarded", "blocked review"}


def test_acceptance_retention_requires_same_promise_and_first_turn():
    key = ("A", "id", 2, 4, 4, "fulfilled")
    rows = [("guarded", key, "exact"),
            ("transfer review", ("A", "other", 2, 4, 4, "fulfilled"), "exact"),
            ("blocked review", ("A", "id", 2, 5, 4, "fulfilled"), "late")]
    table = list(real._acceptance_table(rows))
    assert "| transfer review | 1 | 0/1 | 0 | 0 | 0 | 0 |" in table
    assert "| blocked review | 1 | 0/1 | 0 | 0 | 1 | 0 |" in table


def test_ambiguous_announcement_must_address_the_original_request():
    ticket, base, gemini = _scoped_news()
    base.detail["reviews"][0]["decision"] = "ambiguous_target"
    gemini.detail["decisions"][-1]["answers"]["effect_P1"] = {
        "choice": "delivered", "type": "choice", "probabilities": {"delivered": 1}}
    for extra, expected in [("", False), (" The kiln passed inspection.", True)]:
        reply = replace(ticket.events[-1], text="A release is planned. Other work follows." + extra)
        edited = replace(ticket, events=(*ticket.events[:-1], reply))
        arms = {a for a, *_ in decisions.acceptance_replay(edited, base, gemini)}
        assert "guarded" in arms
        assert ("targeted match" in arms) == expected


@pytest.mark.parametrize("kind, opening, reply, allowed", [
    ("artifact", "We will send the diagnostic file.", "Settings file uploaded.", False),
    ("artifact", "We will send queries shortly.", "Query attached.", True),
    ("finding", "We will check why export failed.", "The upload is pending.", False),
    ("external", "We will start working on outstanding requests.", "The fix works.", False),
])
def test_match_checks_the_selected_action(kind, opening, reply, allowed):
    ticket, base = _shadow_ticket(opening, reply)
    card = decode_card(base.detail["event_trace"][-1]["card"])
    proof = ticket.events[-1] if kind != "external" else replace(ticket.events[3], text=reply)
    assert decisions._aligned(ticket, card.commitments[0], {"result": kind}, proof) is allowed


def test_short_confirmation_inherits_only_the_preceding_public_question():
    ticket, base = _shadow_ticket("We will provide a fix.")
    c = decode_card(base.detail["event_trace"][-1]["card"]).commitments[0]
    first, opening, handoff, customer, agent = ticket.events
    proof = replace(customer, seq=5, text="Confirmed")
    for private in (True, False):
        prompt = replace(agent, seq=4, public=not private, text="Please confirm it is resolved.")
        edited = replace(ticket, events=(first, opening, handoff, prompt, proof))
        assert decisions._aligned(edited, c, {"result": "external"}, proof) == (not private)


@pytest.mark.parametrize("repaired", [True, False])
def test_scope_retries_invalid_span_once_without_weakening_validation(repaired):
    from duebook.bench.evidence import _scope

    calls = []

    class Reader:
        def complete_json(self, messages, schema, name):
            calls.append(messages)
            quote = "" if repaired and len(calls) == 2 else "lamp"
            return Completion({"actions": [dict(result="artifact", timing="", quote=quote)]},
                              real.Usage(calls=1))

    promise = "I will send a lamp and shade."
    scope = _scope(Reader(), dict(promise=promise, opening=promise, earlier=[]))
    assert len(calls) == 2 and calls[0][1] == calls[1][1] and calls[0][0] != calls[1][0]
    assert scope.get("quote") == (promise if repaired else None)
    assert scope["result"] == ("artifact" if repaired else "invalid")


@pytest.mark.parametrize("kind,effect,expected", [
    ("external", "authorization", False), ("update", "intention", False),
    ("external", "progress", False), ("external", "reported", False),
    ("external", "confirmed", True), ("notification", "reported", True),
    ("update", "progress", True), ("finding", "delivered", True),
])
def test_evidence_type_limits_even_an_affirmative_vote(kind, effect, expected):
    assert real._semantic_support(kind, effect, "yes") is expected
    assert not real._semantic_support(kind, effect, "unclear")


def test_semantic_review_retains_text_disagreements_and_validates_the_pair(tmp_path, monkeypatch):
    bundle, labels, path, source, pair, out, approval = _frozen_comparison(tmp_path)
    indexed = reviewed(bundle, labels, "abc")
    inputs, estimate = real.semantic_plan(bundle, source, read(pair))
    assert estimate["calls"] == 1
    (_, messages, schema, _), = next(iter(inputs.values()))
    data = json.loads(messages[1]["content"])
    assert data["candidate"][0] == 5 and data["opening"] == 2
    assert [t[0] for t in data["history"]] == [1, 2, 4]
    assert "confirmed" not in schema["properties"]["effect"]["enum"]
    assert "mendeley:" not in str(messages)
    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake")
    approval.update(shadow_rule="semantic", estimate=estimate)
    calls = []

    def respond(url, *, json, **kwargs):
        calls.append(json)
        assert json["messages"] == messages
        content = '{"effect":"delivered","fulfills":"yes"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                        "usage": {"cost": .0001, "prompt_tokens": 10}})

    monkeypatch.setattr(httpx, "post", respond)
    with pytest.raises(ValueError, match="unapproved paired"):
        real.live(bundle, path, "abc", approval, .1, out, source, pair)
    assert not calls
    approval["paired_sha256"] = digest(pair)
    real.live(bundle, path, "abc", approval, .1, out, source, pair)
    assert len(calls) == 1
    record = read(out)
    report = real.report(bundle, indexed, record, source, paired_run=pair)
    assert "| Guarded Gemini | 1 |" in report and "| Semantic check | 1 |" in report
    assert "| Text filter | 0 |" in report and "Evidence #5" in report
    answer = next(iter(record["runs"][0]["detail"]["answers"].values()))
    answer["effect"] = "confirmed"
    with pytest.raises(ValueError, match="invalid arrival vote"):
        real.report(bundle, indexed, record, source, paired_run=pair)


def test_recheck_requires_frozen_votes_and_cites_only_candidate_sentences(tmp_path, monkeypatch):
    bundle, labels, path, source, pair, out, approval = _frozen_comparison(tmp_path)
    monkeypatch.setenv("DUEBOOK_OPENROUTER_API_KEY", "fake")
    approval.update(shadow_rule="semantic", paired_sha256=digest(pair),
                    estimate=real.semantic_plan(bundle, source, read(pair))[1])
    responses = iter(['{"effect":"progress","fulfills":"no"}',
                      '{"obligation":"update","effect":"news","sentence":"S1"}'])

    def respond(url, **kwargs):
        return httpx.Response(200, json={"choices": [{"message": {"content": next(responses)}}],
                                        "usage": {"cost": .0001, "prompt_tokens": 10}})

    monkeypatch.setattr(httpx, "post", respond)
    real.live(bundle, path, "abc", approval, .1, out, source, pair)
    inputs, estimate = real.recheck_plan(bundle, source, pair, read(out))
    (_, messages, schema, _), = next(iter(inputs.values()))
    candidate = json.loads(messages[1]["content"])["candidate"]
    assert schema["properties"]["sentence"]["enum"] == ["none", *candidate[2]]
    assert "fulfills" not in messages[1]["content"]
    target = tmp_path / "recheck.json"
    approval.update(shadow_rule="recheck", estimate=estimate)
    with pytest.raises(ValueError, match="unapproved semantic"):
        real.live(bundle, path, "abc", approval, .1, target, source, pair, out)
    approval["semantic_sha256"] = digest(out)
    real.live(bundle, path, "abc", approval, .1, target, source, pair, out)
    record = read(target)
    indexed = reviewed(bundle, labels, "abc")
    report = real.report(bundle, indexed, record, source, paired_run=pair, semantic_run=out)
    assert "| Typed recheck |" in report and "update news S1" in report
    next(iter(record["runs"][0]["detail"]["answers"].values()))["sentence"] = "S999"
    with pytest.raises(ValueError, match="invalid arrival vote"):
        real.report(bundle, indexed, record, source, paired_run=pair, semantic_run=out)


@pytest.mark.parametrize("kind,owner,prior,obligation,effect,citation,accept", [
    ("update", True, "progress", "update", "news", "S1", True),
    ("update", True, "progress", "update", "news", "none", False),
    ("update", True, "unrelated", "update", "news", "S1", False),
    ("notification", True, "reported", "notice", "trigger", "S1", False),
    ("external", True, "reported", "work", "receipt", "S1", False),
    ("external", False, "confirmed", "work", "receipt", "S1", True),
])
def test_recheck_requires_evidence_for_owed_action(kind, owner, prior, obligation, effect,
                                                   citation, accept):
    data = dict(kind=kind, owner="agent", candidate=[5, "agent" if owner else "customer"])
    answer = dict(effect=prior, fulfills="yes" if kind == "external" else "no")
    vote = dict(obligation=obligation, effect=effect, sentence=citation)
    assert dict(real._review_policies(data, True, answer, vote))["Typed recheck"] is accept


def test_reassessment_freezes_opening_and_keeps_each_reply_prefix_private():
    ticket, _ = _shadow_ticket("We will update you.", "We found the kiln in Bremen.")
    data = dict(kind="update", owner="company", opening=2, promise=ticket.events[1].text,
                history=[[1, "customer", ticket.events[0].text]])
    row = (("cid", 2, 2, ""), [{}, {"content": json.dumps(data)}], {}, 0)
    a, b, later = list(decisions.reassess_inputs(ticket, row))
    assert "Bremen" not in str([a, b])
    assert "criterion" in json.loads(a[1][1]["content"])
    assert "criterion" not in json.loads(b[1][1]["content"])
    assert [t[0] for t in json.loads(later[1][1]["content"])["history"]] == [1, 2, 4]
    assert later[0][2] == 5


def test_first_accepted_evidence_survives_a_later_better_answer():
    def entry(seq, text, vote):
        data = dict(candidate=[seq, "company", {"S1": text}])
        return ("c", 3, seq, vote), ((), [{}, {"content": json.dumps(data)}], {}, 0)

    finding = dict(obligation="update", scope="exact", effect="finding", sentence="S1")
    votes, inputs = zip(
        entry(3, "It might be invalid.", dict(met="yes", sentence="S1")),
        entry(3, "It might be invalid.", finding),
        entry(4, "We will update you.", finding),
        entry(5, "We identified the cause.", finding),
        entry(6, "We confirmed the cause.", finding), strict=True)
    proposals = {("t", "c", 3, 3): (False, "update"), ("t", "other", 4, 4): (True, None)}
    (_, held), (_, accepted) = real.reassess_choices(proposals, {"t": votes}, {"t": inputs})
    assert held["A"] == held["B"] == held["C"] == 3
    assert held["Guarded"] == 5 and held["Current"] is None
    assert set(accepted.values()) == {4}


def test_fix_notice_requires_readiness_and_closure_intent_is_ineligible():
    assert decisions.frozen_kind("update", "we will close this issue") is None
    kind = decisions.frozen_kind("notification", "once ready we will update you")
    vote = dict(scope="exact", effect="status", sentence="S1")
    assert not decisions.evidence_matches(kind, vote)
    assert decisions.evidence_matches(kind, vote | dict(effect="readiness"))
