from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from fastapi.testclient import TestClient
from helpers import ANNA, CAL, IVAN, OLGA, START, Ticket, persist, promise

from duebook import Party, apply
from duebook.api import create_app
from duebook.api.zammad import _review_card, _SyncTicket
from duebook.brief import compose
from duebook.card import CommitmentState
from duebook.events import CheckKind
from duebook.extract.client import Completion
from duebook.extract.cost import Usage
from duebook.extract.extractor import Extraction, read_event
from duebook.extract.prompt import render_card
from duebook.extract.verifier import verifying_reader
from duebook.lifecycle import AlertPolicy, deadline_checks, handoff_checks
from duebook.proposals import AssertFact, MakeCommitment, ResolveCommitment, Verdict, Verification
from duebook.reducer import Reason
from duebook.settings import Settings
from duebook.store import promise_check
from duebook.store.codec import decode_card, decode_event, encode

YES = Verification(Verdict.YES)
PROMISE = "I will send the invoice"
PROOF = "I received the invoice"


def join(original, repeat):
    ticket = Ticket()
    ticket.say(IVAN, original, MakeCommitment(Party.AGENT, original, original))
    return ticket.say(
        IVAN, repeat, MakeCommitment(Party.COMPANY, repeat, repeat, restates="e1#0",
                                    target_quote="invoice", verification=YES, reconciliation=YES)
    )


def test_reconciled_join_keeps_one_promise():
    ticket = Ticket()
    original = f"{PROMISE} in 8 hours"
    ticket.say(IVAN, original, MakeCommitment(Party.AGENT, "send invoice", original))
    card = ticket.card
    repeat = "I will send the PDF invoice in 8 hours"
    ticket.say(IVAN, repeat)
    event = ticket.log[-1][0]
    reader, verifier, reconciler = Mock(), Mock(), Mock()
    reader.extract_with_context.return_value = Extraction(
        (MakeCommitment(Party.COMPANY, "send PDF invoice", repeat),)
    )
    reconciler.complete_json.return_value = Completion(
        {"result": "reschedule", "id": "e1#0", "target_quote": "invoice"}, Usage()
    )
    verifier.complete_json.return_value = Completion(
        {"verdict": "yes", "evidence_quote": repeat}, Usage()
    )
    model = verifying_reader(reader, verifier, CAL, reconciler=reconciler)
    proposals = read_event(model, card, event).proposals
    assert proposals[0].restates == "e1#0" and proposals[0].supersedes is None
    outcome = apply(card, event, proposals, CAL)
    assert [p.id for p in outcome.card.commitments] == ["e1#0"]
    assert outcome.rejections[0].reason is Reason.DUPLICATE


def test_reconciled_join_cannot_drop_a_naming_word():
    outcome = join(f"{PROMISE} for Alpha", PROMISE)
    assert [p.id for p in outcome.card.commitments] == ["e1#0", "e2#0"]


def earlier_proof(author=ANNA):
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    ticket.wait(minutes=10).say(author, PROOF)
    ticket.wait(minutes=1).assign(IVAN.id, OLGA.id)
    card = ticket.card
    target = card.commitments[0]
    messages = [ticket.log[1][0]]
    check = promise_check(card, target, CheckKind.HANDOFF, ticket.now, messages)
    proposal = ResolveCommitment(target.id, PROOF, "invoice", YES, evidence_id=messages[0].id)
    return ticket, check, proposal


def test_check_closes_on_a_quoted_earlier_message(store, dsn):
    ticket, _, proposal = earlier_proof()
    store.schedule_checks = True
    persist(store, ticket)
    check = store.next_check(store.card(ticket.card.ticket_id))
    app = create_app(Settings(database_url=dsn), clock=lambda: ticket.now)
    with TestClient(app) as client:
        path = f"/tickets/{ticket.card.ticket_id}/brief"
        assert client.get(path).status_code == 202
        recorded = store.record(check, (proposal,), now=ticket.now)
        assert client.get(path).status_code == 200
    result = recorded.card.commitments[0]
    assert result.state is CommitmentState.FULFILLED
    assert result.resolution.event_id == "e2"
    assert result.resolved_at == ticket.log[1][0].at
    assert store.replay(ticket.card.ticket_id) == recorded.card
    assert store.record(check, (proposal,), now=ticket.now).replayed


def test_quote_must_be_in_the_cited_message():
    ticket, check, proposal = earlier_proof()
    other = replace(check.messages[0], id="another", text="Thanks")
    check = replace(check, messages=(other, *check.messages))
    outcome = apply(ticket.card, check, (replace(proposal, evidence_id=other.id),), CAL)
    assert outcome.card == ticket.card
    assert outcome.rejections[0].reason is Reason.UNGROUNDED


def test_debtors_proof_remains_a_claim():
    ticket, check, proposal = earlier_proof(IVAN)
    result = apply(ticket.card, check, (proposal,), CAL).card.commitments[0]
    assert result.state is CommitmentState.CLAIMED
    assert result.claim_checked
    assert result.resolution.event_id == "e2"


def test_late_check_does_not_delay_an_alert(store):
    ticket = promise("late")
    store.schedule_checks = True
    persist(store, ticket)
    check_at = START + timedelta(minutes=105)
    assert store.wake(check_at) == 1
    assert store.next_check(store.card("late")) is not None
    deadline = START + timedelta(hours=2)
    assert store.wake(deadline) == 1
    assert "breached" in store.outbox.claim("worker", deadline)[-1].notice.key


def test_checks_are_scheduled_at_the_required_times():
    ticket = Ticket()
    text = f"{PROMISE} in 8 hours"
    ticket.say(IVAN, text, MakeCommitment(Party.AGENT, "send invoice", text))
    ticket.say(ANNA, "I will send the receipt", MakeCommitment(
        Party.CUSTOMER, "send receipt", "I will send the receipt"
    ))
    ticket.assign(IVAN.id, OLGA.id)
    assert [at for at, _ in deadline_checks(ticket.card, AlertPolicy())] == [
        START + timedelta(hours=3), START + timedelta(hours=7, minutes=45)
    ]
    assert [c.id for _, c in handoff_checks(ticket.card, ticket.log[-1][0])] == ["e1#0"]


def delivery(text, quote, *, action="send meeting link"):
    ticket = Ticket()
    ticket.say(IVAN, action, MakeCommitment(Party.AGENT, action, action))
    card = ticket.card
    ticket.say(IVAN, text)
    reader, verifier = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction(
        (ResolveCommitment("e1#0", text, action),)
    )
    verifier.complete_json.return_value = Completion(
        {"verdict": "yes", "evidence_quote": text, "delivery_quote": quote}, Usage()
    )
    event = ticket.log[-1][0]
    proposals = read_event(verifying_reader(reader, verifier, CAL), card, event).proposals
    return apply(card, event, proposals, CAL).card.commitments[0]


def test_a_delivered_link_closes():
    link = "https://example.com/meeting"
    result = delivery(f"Here is the meeting link: {link}", link)
    assert result.state is CommitmentState.FULFILLED and result.resolution.quote == link


def test_a_report_of_work_elsewhere_stays_a_claim():
    assert delivery("I sent the meeting link separately.", "").state is CommitmentState.CLAIMED


def test_delivery_without_a_verbatim_quote_stays_a_claim():
    assert delivery("Here is the meeting link: https://example.com", "https://example.net"
                    ).state is CommitmentState.CLAIMED


def test_m0006_waybill_report_stays_a_claim():
    assert delivery("Накладная уже у вас — по ней отправлен VC-858", "",
                    action="Пришлём вам накладную").state is CommitmentState.CLAIMED


def test_handoff_brief_serves_after_two_minutes_pending(store, dsn):
    ticket, _, _ = earlier_proof()
    store.schedule_checks = True
    queued_at = ticket.now + timedelta(hours=1)
    persist(store, ticket, now=queued_at)
    now = queued_at + timedelta(minutes=2)
    app = create_app(Settings(database_url=dsn), clock=lambda: now)
    path = f"/tickets/{ticket.card.ticket_id}/brief"
    with TestClient(app) as client:
        assert client.get(path).status_code == 202
        now += timedelta(seconds=1)
        response = client.get(path)
        assert response.status_code == 200
        assert "сверка после передачи ещё не завершена" in response.text.splitlines()


def test_a_merged_repeat_cites_its_message_in_brief_and_review():
    quote = "I will send the PDF invoice"
    card = decode_card(encode(join(PROMISE, quote).card))
    (commitment,) = card.commitments
    (repeat,) = commitment.repeats
    assert (repeat.event_id, repeat.seq, repeat.quote) == ("e2", 2, quote)
    assert "повторено в сообщении №2" in compose(card, START).text
    ticket = _SyncTicket(id=1, number="1", title="Test", created_at=START,
                         owner_id=None, state_id=1, state="open")
    review = _review_card(card, ticket, "https://example.test/1", START, AlertPolicy(), {})
    (source,) = review["commitments"][0]["repeats"]
    assert (source["label"], source["seq"], source["quote"]) == ("повторено в сообщении", 2, quote)


def test_handoff_recovers_an_older_question_and_answer_after_filler(store):
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    question = "Did you receive the invoice?"
    ticket.say(IVAN, question)
    ticket.say(ANNA, "Yes")
    for _ in range(10):
        ticket.say(IVAN, "No news. " * 90)
    ticket.say(ANNA, "private invoice", public=False)
    ticket.assign(IVAN.id, OLGA.id)
    store.schedule_checks = True
    persist(store, ticket)
    check = store.next_check(ticket.card)
    assert [m.id for m in check.messages] == ["e13", "e3", "e2"]
    assert all(m.public for m in check.messages)
    judge, reconciler = Mock(), Mock()
    reconciler.complete_json.return_value = Completion(
        {"result": "kept", "id": "e3", "quote": "Yes", "target_quote": "invoice",
         "context_quote": ""}, Usage()
    )
    judge.complete_json.return_value = Completion(
        {"verdict": "yes", "id": "C1", "target_quote": "invoice",
         "evidence_quote": "Yes", "context_quote": question}, Usage()
    )
    reader = verifying_reader(Mock(), judge, CAL, reconciler=reconciler)
    answer = read_event(reader, ticket.card, check)
    result = store.record(check, answer.proposals, now=ticket.now).card
    assert result == store.replay(ticket.card.ticket_id)
    (invoice,) = result.commitments
    assert invoice.state is CommitmentState.FULFILLED
    assert (invoice.resolution_context.seq, invoice.resolution.seq) == (2, 3)
    assert invoice.resolution_context.quote == "receive the invoice?"


def test_skipping_an_oversized_turn_never_pairs_a_reply_with_an_older_question():
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    ticket.say(IVAN, "Did you receive the invoice?")
    ticket.say(IVAN, "Details " * 900 + "Did you receive the refund?")
    ticket.say(ANNA, "Yes")
    card = ticket.card
    check = promise_check(card, card.commitments[0], CheckKind.HANDOFF, ticket.now,
                          reversed([e for e, _ in ticket.log]))
    assert [m.seq for m in check.messages] == [4, 2]
    check = decode_event(encode(check))
    assert check.context_gaps == ("e4",)
    proof = ResolveCommitment("e1#0", "Yes", "invoice", Verification(Verdict.YES, "Yes"),
                              context_quote="invoice", evidence_id="e4")
    assert apply(card, check, (proof,), CAL).card.commitments[0].state is CommitmentState.OPEN


def test_a_late_confirmation_needs_its_own_verified_subject():
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    ticket.say(IVAN, "Invoice sent", ResolveCommitment("e1#0", "Invoice sent", "invoice"))
    ticket.say(IVAN, "The office is open until noon")
    claimed, previous = ticket.card, ticket.log[-1][0]
    assert 'unconfirmed claim #2: "Invoice sent"' in render_card(claimed, START, CAL).text
    ticket.say(ANNA, PROOF)
    event = ticket.log[-1][0]
    reader, judge = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction()
    model = verifying_reader(reader, judge, CAL)
    for verdict, quote in (("unsure", ""), ("yes", "received"), ("no", "")):
        judge.complete_json.return_value = Completion(
            {"verdict": verdict, "evidence_quote": quote}, Usage()
        )
        answer = read_event(model, claimed, event, previous)
        assert not answer.proposals and answer.verifier_usage.calls == 1
    judge.complete_json.return_value = Completion(
        {"verdict": "yes", "evidence_quote": PROOF}, Usage()
    )
    answer = read_event(model, claimed, event, previous)
    result = apply(claimed, event, answer.proposals, CAL, previous=previous).card
    assert result.commitments[0].state is CommitmentState.FULFILLED
    assert result.commitments[0].resolution.seq == 4


def test_late_receipt_cannot_choose_between_a_claim_and_an_open_rival():
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    ticket.say(IVAN, "Invoice sent", ResolveCommitment("e1#0", "Invoice sent", "invoice"))
    other = "I will send the replacement invoice"
    ticket.say(IVAN, other, MakeCommitment(Party.AGENT, "send replacement invoice", other))
    card = ticket.card
    ticket.say(ANNA, PROOF)
    reader, judge = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction()
    result = read_event(verifying_reader(reader, judge, CAL), card, ticket.log[-1][0])
    assert not result.proposals
    judge.complete_json.assert_not_called()


def test_an_english_confirmation_must_keep_the_invoice_qualifier():
    ticket = Ticket()
    ticket.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    question = "Did you receive the replacement invoice?"
    ticket.say(IVAN, question)
    card, previous = ticket.card, ticket.log[-1][0]
    ticket.say(ANNA, "Yes")
    event = ticket.log[-1][0]
    reader, judge = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction()
    judge.complete_json.return_value = Completion(
        {"verdict": "yes", "id": "C1", "target_quote": "invoice",
         "context_quote": question, "evidence_quote": "Yes"}, Usage()
    )
    answer = read_event(verifying_reader(reader, judge, CAL), card, event, previous)
    outcome = apply(card, event, answer.proposals, CAL, previous=previous)
    assert outcome.rejections[0].reason is Reason.CONTEXT_NAMES_OTHER
    assert outcome.card.commitments[0].state is CommitmentState.OPEN


def claimed_invoice():
    t = Ticket()
    t.say(IVAN, PROMISE + " in 2 hours",
          MakeCommitment(Party.AGENT, "send invoice", PROMISE, due_quote="in 2 hours"))
    claim = "We sent the invoice"
    t.say(IVAN, claim, ResolveCommitment("e1#0", claim, "invoice", YES))
    return t


DENIAL = "No, I did not receive the invoice"
DISPUTE = ResolveCommitment("e1#0", DENIAL, "invoice", Verification(Verdict.YES, DENIAL),
                            disputed=True)


def test_disputed_claim_restores_overdue_alert_and_preserves_both_sources(store):
    from duebook.lifecycle import NoticeKind, notices

    t = claimed_invoice()
    t.wait(hours=3).say(ANNA, DENIAL, DISPUTE)
    c = t.card.commitments[0]
    assert c.state is CommitmentState.OPEN and c.claimed_at is None and c.resolution is None
    assert (c.disputes[0].claim.seq, c.disputes[0].denial.seq) == (2, 3)
    assert [n.kind for n in notices(t.card, t.now)] == [NoticeKind.BREACHED]
    persist(store, t)
    assert store.replay(t.card.ticket_id) == t.card
    t.say(ANNA, PROOF, ResolveCommitment(c.id, PROOF, "invoice", YES))
    assert t.card.commitments[0].state is CommitmentState.FULFILLED


def test_reconciliation_cannot_reuse_a_disputed_report():
    t = claimed_invoice()
    t.say(ANNA, DENIAL, DISPUTE)
    c = t.card.commitments[0]
    check = promise_check(t.card, c, CheckKind.HANDOFF, t.now, [e for e, _ in reversed(t.log)])
    assert not check.messages
    claim, (p,) = t.log[1]
    stale = replace(check, messages=(claim,))
    assert apply(t.card, stale, [replace(p, evidence_id=claim.id)]).card == t.card


def test_dispute_requires_public_verified_counterparty_denial():
    t = claimed_invoice()
    t.say(IVAN, DENIAL, DISPUTE)
    t.say(ANNA, DENIAL, DISPUTE, public=False)
    t.say(ANNA, DENIAL, replace(DISPUTE, verification=Verification(Verdict.UNSURE)))
    t.say(ANNA, PROOF, replace(DISPUTE, quote=PROOF, verification=Verification(Verdict.YES, PROOF)))
    assert t.card.commitments[0].state is CommitmentState.CLAIMED


def test_denial_cannot_choose_between_two_invoices():
    t = claimed_invoice()
    second = "I will send the invoice for Beta"
    t.say(IVAN, second, MakeCommitment(Party.AGENT, "send invoice for Beta", second))
    result = t.say(ANNA, DENIAL, DISPUTE)
    assert result.rejections[0].reason is Reason.AMBIGUOUS_TARGET


def test_short_negative_result_uses_the_named_evidence_and_respects_historical_rules(store):
    from duebook.lifecycle import NoticeKind, notices
    from duebook.reducer import Guards

    t = claimed_invoice()
    before = t.card
    line = "I checked for the invoice, nothing arrived."
    p = replace(DISPUTE, quote="nothing arrived", verification=Verification(Verdict.YES, line))
    t.wait(hours=3).say(ANNA, line, p)
    (event, ps) = t.log[-1]
    old = apply(before, event, ps, CAL, guards=Guards(rules=11))
    assert old.card.commitments[0].state is CommitmentState.CLAIMED
    assert t.card.commitments[0].disputes[0].denial.quote == line
    assert [n.kind for n in notices(t.card, t.now)] == [NoticeKind.BREACHED]
    persist(store, t)
    assert store.replay(t.card.ticket_id) == t.card


def test_unrelated_or_qualified_negative_results_cannot_turn_reviews_into_breaches():
    t = claimed_invoice()
    for line in ("Nothing arrived", "For my passport, nothing arrived",
                 "Nothing arrived except the invoice", "What if nothing arrived for the invoice?",
                 "The invoice arrived and nothing was wrong"):
        proof = Verification(Verdict.YES, line)
        t.say(ANNA, line, replace(DISPUTE, quote=line, verification=proof))
    assert t.card.commitments[0].state is CommitmentState.CLAIMED


def test_a_continuing_block_disputes_only_a_verified_unlock_under_new_rules(store):
    from duebook.reducer import Guards

    t = Ticket()
    promise = "Разблокируем профиль"
    t.say(IVAN, promise, MakeCommitment(Party.COMPANY, "разблокировать профиль", promise))
    claim = "Профиль разблокирован"
    t.say(IVAN, claim, ResolveCommitment("e1#0", claim, promise, YES))
    for line in ("Другой профиль остался заблокирован", "Вчера профиль остался заблокирован",
                 "Доступ остался заблокирован", "Профиль остался заблокирован?"):
        t.say(ANNA, line, replace(DISPUTE, quote=line, target_quote=promise,
                                  verification=Verification(Verdict.YES, line)))
    before = t.card
    assert before.commitments[0].state is CommitmentState.CLAIMED
    line = "Перезашла, профиль остался заблокирован."
    seq = before.last_seq + 1
    event = replace(t.log[-1][0], id=f"e{seq}", seq=seq, text=line)
    reader, judge = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction()
    quote = "профиль остался заблокирован"
    judge.complete_json.return_value = Completion({"verdict": "yes", "evidence_quote": quote},
                                                  Usage())
    ps = read_event(verifying_reader(reader, judge, CAL), before, event).proposals
    assert apply(before, event, ps, CAL, guards=Guards(rules=12)).card.commitments[0].resolution
    t.say(ANNA, line, *ps)
    assert t.card.commitments[0].disputes[0].denial.quote == quote
    persist(store, t)
    assert store.replay(t.card.ticket_id) == t.card


def test_a_blocked_profile_does_not_dispute_a_claim_to_export_it():
    t = Ticket()
    promise = "Экспортируем профиль"
    t.say(IVAN, promise, MakeCommitment(Party.COMPANY, "экспортировать профиль", promise))
    claim = "Профиль экспортирован"
    t.say(IVAN, claim, ResolveCommitment("e1#0", claim, promise, YES))
    line = "Профиль всё еще заблокирован."
    t.say(ANNA, line, replace(DISPUTE, quote=line, target_quote=promise,
                              verification=Verification(Verdict.YES, line)))
    assert t.card.commitments[0].state is CommitmentState.CLAIMED


def test_partial_work_is_recorded_once_across_message_and_handoff():
    from duebook.extract.schema import parse_output

    t = Ticket()
    t.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    line = "I have prepared the invoice but have not sent it yet"
    proposals, errors = parse_output(
        {"progress": [{"id": "C1", "quote": line, "target_quote": "invoice"}]}, {"C1": "e1#0"}
    )
    assert not errors
    p = replace(proposals[0], verification=Verification(Verdict.YES, "prepared the invoice"))
    t.say(IVAN, line, p)
    c = t.card.commitments[0]
    assert c.state is CommitmentState.OPEN and c.progress[0].seq == 2
    check = promise_check(t.card, c, CheckKind.HANDOFF, t.now, [t.log[-1][0]])
    assert apply(t.card, check, [replace(p, evidence_id="e2")]).card == t.card
    assert decode_card(encode(t.card)) == t.card


def test_unverified_partial_work_cannot_turn_into_a_claim_or_suggest_completion():
    t = Ticket()
    t.say(IVAN, PROMISE, MakeCommitment(Party.AGENT, "send invoice", PROMISE))
    line = "I prepared the invoice"
    t.say(IVAN, line, ResolveCommitment("e1#0", line, "invoice", partial=True))
    c = t.card.commitments[0]
    assert c.state is CommitmentState.OPEN and not c.progress and not c.suggestions


def test_denial_can_cite_the_claim_and_verifier_can_include_the_leading_no():
    t = claimed_invoice()
    t.say(ANNA, DENIAL, replace(DISPUTE, quote=DENIAL[4:], target_quote="We sent the invoice"))
    assert t.card.commitments[0].state is CommitmentState.OPEN


def test_reader_checks_an_omitted_named_denial_against_the_claim():
    t = claimed_invoice()
    card = t.card
    line = "I didn't receive the invoice"
    t.say(ANNA, line)
    event = t.log[-1][0]
    reader, judge = Mock(), Mock()
    reader.extract_with_context.return_value = Extraction()
    judge.complete_json.return_value = Completion({"verdict": "yes", "evidence_quote": line},
                                                  Usage())
    result = read_event(verifying_reader(reader, judge, CAL), card, event)
    assert apply(card, event, result.proposals).card.commitments[0].state is CommitmentState.OPEN


def test_a_receipt_recorded_as_a_fact_requires_the_full_verified_item():
    t = Ticket()
    t.say(IVAN, "I'll ship the wool blanket and the cotton blanket",
          MakeCommitment(Party.COMPANY, "ship the wool blanket", "ship the wool blanket"),
          MakeCommitment(Party.COMPANY, "ship the cotton blanket", "the cotton blanket"))
    reader, judge = Mock(), Mock()
    model = verifying_reader(reader, judge, CAL)

    def receipt(line, verdict="yes", evidence=None):
        card = t.card
        t.say(ANNA, line)
        event = t.log[-1][0]
        reader.extract_with_context.return_value = Extraction((AssertFact("item", line, line),))
        judge.complete_json.return_value = Completion(
            {"verdict": verdict, "evidence_quote": evidence or line}, Usage()
        )
        proposals = read_event(model, card, event).proposals
        return [c.state for c in apply(card, event, proposals).card.commitments]

    open_pair = [CommitmentState.OPEN] * 2
    line = "Only the cotton blanket arrived."
    assert receipt("The blanket arrived.") == open_pair
    assert receipt("The old cotton blanket arrived.") == open_pair
    judge.complete_json.assert_not_called()
    assert receipt(line, "no") == open_pair
    assert receipt(line, evidence="blanket arrived.") == open_pair
    assert receipt(line) == [CommitmentState.OPEN, CommitmentState.FULFILLED]
