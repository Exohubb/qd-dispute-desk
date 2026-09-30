"""All 25 sample messages through the pure core (rules extractor, in-memory data), plus the
money invariants that must hold whatever the extractor says."""
import json
import os
from datetime import datetime

from app.core.decide import Message, Policy
from app.core.memrepo import MemoryRepo
from app.core.pipeline import run

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _accepted(e):
    return [(e["outcome"], e["amount"])] + [(a["outcome"], a["amount"]) for a in e.get("also_acceptable", [])]


def test_all_samples():
    repo = MemoryRepo(os.path.join(ROOT, "data"))
    msgs = json.load(open(os.path.join(ROOT, "data", "messages.json")))
    seen, bad = {}, []
    for m in msgs:
        if m["message_id"] not in seen:
            msg = Message(m["message_id"], m["rider_id"], m["text"], datetime.fromisoformat(m["received_at"]))
            _, dec, reply = run(msg, repo, Policy())
            repo.record(msg.rider_id, msg.received_ist_date, dec)
            seen[m["message_id"]] = dec
            assert reply
        dec = seen[m["message_id"]]
        if (dec.outcome, dec.amount) not in _accepted(m["expected"]):
            bad.append((m["rider_id"], m["text"], dec.outcome, dec.amount))
        if dec.outcome in ("pay", "needs_approval"):
            assert dec.amount == sum(i["amount"] for i in dec.items)
        if dec.outcome == "pay":
            assert dec.amount <= 200
    assert not bad, bad


def test_repeat_message_for_same_item_pays_nothing():
    repo = MemoryRepo(os.path.join(ROOT, "data"))
    pol = Policy()
    m1 = Message("w1", "R003", "order T926334 ka surge nahi mila", datetime.fromisoformat("2026-09-22T09:05:00+05:30"))
    _, d1, _ = run(m1, repo, pol)
    repo.record("R003", m1.received_ist_date, d1)
    m2 = Message("w2", "R003", "T926334 surge abhi bhi nahi aaya", datetime.fromisoformat("2026-09-24T09:05:00+05:30"))
    _, d2, reply = run(m2, repo, pol)
    assert d1.outcome == "pay" and d1.amount == 25
    assert d2.outcome == "explain" and d2.amount == 0 and "pehle hi" in reply


def test_shadow_mode_never_autopays():
    repo = MemoryRepo(os.path.join(ROOT, "data"))
    m = Message("w1", "R003", "order T926334 ka surge nahi mila", datetime.fromisoformat("2026-09-22T09:05:00+05:30"))
    _, d, _ = run(m, repo, Policy(autopay_enabled=False))
    assert d.outcome == "needs_approval" and d.amount == 25
