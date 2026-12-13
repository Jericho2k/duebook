"""Durable state around the pure core: event log, card snapshots, alert outbox.

Needs PostgreSQL and psycopg 3 (``pip install duebook[store]``). Nothing in
the core imports this package.

The names below are imported on first use, not with the package, so that
``duebook.store.codec`` — plain JSON, no database — can be used where psycopg
is not installed, as the benchmark does to keep what a run proposed.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from importlib import import_module
from typing import Any

from ..card import Card, Commitment
from ..closing import NAMING, asks_to_confirm, confirms_reply, overlap
from ..events import CheckKind, MessagePosted, PromiseCheck, other_side

_WHERE = {
    "connect": "db",
    "migrate": "db",
    "Claim": "outbox",
    "Outbox": "outbox",
    "Conflict": "store",
    "Hold": "store",
    "Recorded": "store",
    "Store": "store",
    "Channel": "worker",
    "Round": "worker",
    "Worker": "worker",
}

__all__ = sorted((*_WHERE, "promise_check"))


def __getattr__(name: str) -> Any:
    if name not in _WHERE:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f".{_WHERE[name]}", __name__), name)


def promise_check(card: Card, c: Commitment, kind: CheckKind, at: datetime,
                  messages: Iterable[MessagePosted]) -> PromiseCheck:
    history = []
    sizes = {}
    for m in messages:  # newest first
        if m.ticket_id != card.ticket_id or not m.public or m.seq > card.last_seq or m.at > at:
            continue
        if m.seq <= (c.disputes[-1].denial.seq if c.disputes else c.source.seq):
            break
        if m.text.strip():
            history.append(m)
            row = json.dumps([m.id, m.author.side.value, m.text], ensure_ascii=False)
            sizes[m.id] = len(row.encode()) + 2
    evidence, gaps = _select_evidence(c, history, sizes)
    position = card.last_seq if kind is CheckKind.HANDOFF else at.isoformat()
    return PromiseCheck(id=f"check:{kind}:{c.id}:{position}",
                        ticket_id=card.ticket_id, seq=card.last_seq, at=at,
                        commitment_id=c.id, kind=kind, messages=tuple(evidence),
                        context_gaps=gaps)


def _select_evidence(c: Commitment, history: list[MessagePosted], sizes: dict[str, int]):
    # Keep whole messages. Never truncate a negation or splice two quotes together.
    remaining = 6400
    if sum(sizes.values()) <= remaining:
        return history, ()

    turns, previous = {}, {}
    for m in reversed(history):
        previous[m.id] = turns.get(other_side(m))
        turns[m.author.side] = m

    wording = (c.action, c.source.quote)
    scores = {m.id: overlap(m.text, wording) for m in history if sizes[m.id] <= remaining}
    candidates = []
    seen = set()
    for m in history:
        if m.id not in scores:
            continue
        prior = previous[m.id]
        if (prior and prior.author.side is c.owner.side and scores.get(prior.id, 0) >= NAMING
                and asks_to_confirm(prior.text) and confirms_reply(m.text)):
            candidates.append((scores[prior.id] + NAMING, (m, prior)))
        # Repeated status pings can bury the evidence even when it fits.
        key = (m.author.id, m.text)
        if key not in seen:
            candidates.append((scores[m.id], (m,)))
            seen.add(key)

    # Keep the latest available turn even if it just contradicts older evidence.
    if not scores:
        return [], ()
    latest = next(iter(scores))
    selected = {latest}
    remaining -= sizes[latest]
    for _, group in sorted(candidates, key=lambda item: item[0], reverse=True):
        ids = {m.id for m in group} - selected
        cost = sum(sizes[key] for key in ids)
        if cost <= remaining:
            selected.update(ids)
            remaining -= cost
    evidence = [m for m in history if m.id in selected]
    gaps = tuple(m.id for m in evidence if previous[m.id] and previous[m.id].id not in selected)
    return evidence, gaps
