"""POST /messages processing: dedupe on the vendor's message id, extract, decide, persist."""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime

from psycopg.types.json import Jsonb

from . import worker
from .config import settings
from .core.decide import Message, Policy, require_approval
from .core.ingest import normalize_rider_id
from .core.pipeline import run
from .core.replies import render
from .db import audit, pool
from .llm import gemini
from .payswift import payswift
from .repo import PgRepo

log = logging.getLogger("service")

WAIT_FOR_DUPLICATE_S = 7.0  # vendor retries after ~10s; answer the duplicate before that
STALE_PROCESSING_S = 30


class Busy(Exception):
    """Same message is being processed by another request; the vendor should retry."""


def policy() -> Policy:
    return Policy(settings.autopay_enabled, settings.autopay_max_amount, settings.dispute_window_days)


def _data_meta(conn) -> dict:
    return conn.execute("SELECT value FROM meta WHERE key = 'data'").fetchone()["value"]


def _claim_message(msg: Message) -> dict | None:
    """Returns None if we own processing, else the stored response of an earlier delivery."""
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO messages (message_id, rider_id, text, received_at, status) VALUES (%s, %s, %s, %s, 'processing') "
            "ON CONFLICT (message_id) DO NOTHING RETURNING message_id",
            (msg.message_id, msg.rider_id, msg.text, msg.received_at)).fetchone()
        if row:
            return None
        conn.execute("UPDATE messages SET deliveries = deliveries + 1 WHERE message_id = %s", (msg.message_id,))
    deadline = time.monotonic() + WAIT_FOR_DUPLICATE_S
    while True:
        with pool.connection() as conn:
            r = conn.execute("SELECT * FROM messages WHERE message_id = %s", (msg.message_id,)).fetchone()
            if r["status"] == "done":
                if r["text"] != msg.text or r["rider_id"] != msg.rider_id:
                    audit(conn, "message_id_reused_with_different_content",
                          {"stored_text": r["text"], "new_text": msg.text, "new_rider": msg.rider_id},
                          message_id=msg.message_id)
                else:
                    audit(conn, "duplicate_delivery_replayed", {}, message_id=msg.message_id)
                return r["response"]
            reclaimed = conn.execute(
                "UPDATE messages SET status = 'processing', attempts = attempts + 1, updated_at = now() "
                "WHERE message_id = %s AND (status = 'error' OR (status = 'processing' AND "
                "updated_at < now() - make_interval(secs => %s))) RETURNING message_id",
                (msg.message_id, STALE_PROCESSING_S)).fetchone()
            if reclaimed:
                return None
        if time.monotonic() > deadline:
            raise Busy(msg.message_id)
        time.sleep(0.2)


def _ledger_guard(rider_id: str, conn) -> str | None:
    """Finance reconciles against PaySwift, so before auto-paying check the rider's PaySwift ledger for
    payouts our DB doesn't know about. Returns a reason to require approval, or None."""
    try:
        remote = payswift.list_payouts(rider_id, timeout_s=2)
    except Exception as e:  # noqa: BLE001
        log.warning("payswift ledger check failed for %s: %s", rider_id, e)
        return None  # the worker reconciles again before any retry; don't block on a read failure
    ours = {r["reference"] for r in conn.execute("SELECT reference FROM payouts WHERE rider_id = %s",
                                                 (rider_id,)).fetchall()}
    unknown = [p for p in remote if str(p.get("reference", "")).startswith("QD-D") and p.get("reference") not in ours]
    if unknown:
        return f"unreconciled_payswift_payouts:{len(unknown)}"
    return None


def handle_message(message_id: str, rider_id_raw: str, text: str, received_at: datetime) -> dict:
    rider_id = normalize_rider_id(rider_id_raw) or rider_id_raw.strip()
    msg = Message(message_id, rider_id, text, received_at)
    stored = _claim_message(msg)
    if stored is not None:
        return stored
    try:
        return _process(msg)
    except Exception:
        log.exception("processing failed for %s", message_id)
        with pool.connection() as conn:
            conn.execute("UPDATE messages SET status = 'error', updated_at = now() WHERE message_id = %s",
                         (message_id,))
        raise


def _process(msg: Message) -> dict:
    t0 = time.monotonic()
    # LLM call happens outside any DB transaction / lock.
    llm_result, llm_meta = gemini.extract(msg.text, msg.received_ist_date)
    with pool.connection() as conn:
        with conn.transaction():
            # Serialise all decisions for one rider: the "one auto-pay per day" and "never pay an item
            # twice" checks read state that this transaction then writes.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (msg.rider_id,))
            repo = PgRepo(conn, _data_meta(conn))
            ext, dec, reply = run(msg, repo, policy(), llm_result)
            if dec.outcome == "pay":
                guard = _ledger_guard(msg.rider_id, conn)
                if guard:
                    dec = require_approval(dec, guard)
                    reply = render(dec, ext.language)
            status = {"pay": "paying", "needs_approval": "pending_approval"}.get(dec.outcome, "closed")
            d = conn.execute(
                "INSERT INTO disputes (message_id, rider_id, received_at, received_ist_date, text, intent, extraction, "
                "llm_meta, analysis, facts, reasons, ops_flags, outcome, amount, autopay, reply, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (msg.message_id, msg.rider_id, msg.received_at, msg.received_ist_date, msg.text, ext.intent,
                 Jsonb(ext.to_dict()), Jsonb(llm_meta | {"raw": llm_result}), Jsonb(dec.analysis),
                 Jsonb([{"code": f.code, "params": {k: str(v) for k, v in f.params.items()}} for f in dec.facts]),
                 dec.reasons, sorted(set(dec.ops_flags)), dec.outcome, dec.amount, dec.autopay, reply, status),
            ).fetchone()
            dispute_id = d["id"]
            claim_status = "settled" if dec.outcome == "pay" else "pending"
            if dec.outcome in ("pay", "needs_approval"):
                for it in dec.items:
                    conn.execute("INSERT INTO claims (dispute_id, rider_id, item_key, amount, status) "
                                 "VALUES (%s, %s, %s, %s, %s)",
                                 (dispute_id, msg.rider_id, it["key"], it["amount"], claim_status))
            if dec.outcome == "pay":
                create_payout(conn, dispute_id, msg.rider_id, dec.amount, msg.message_id)
            response = {"reply": reply, "outcome": dec.outcome, "amount": dec.amount}
            audit(conn, "decided", {"outcome": dec.outcome, "amount": dec.amount, "reasons": dec.reasons,
                                    "extractor": ext.source, "llm": llm_meta,
                                    "ms": int((time.monotonic() - t0) * 1000)},
                  dispute_id=dispute_id, message_id=msg.message_id)
            conn.execute("UPDATE messages SET status = 'done', response = %s, updated_at = now() WHERE message_id = %s",
                         (Jsonb(response), msg.message_id))
    if dec.outcome == "pay":
        worker.wake()
    log.info("message %s rider %s -> %s %s (%s, %dms)", msg.message_id, msg.rider_id, dec.outcome, dec.amount,
             ext.source, int((time.monotonic() - t0) * 1000))
    return response


def create_payout(conn, dispute_id: int, rider_id: str, amount: int, message_id: str) -> None:
    if not 1 <= amount <= 10000:
        raise ValueError(f"refusing payout amount {amount}")
    key = str(uuid.uuid4())  # random so a reset DB can never collide with keys PaySwift already saw
    reference = f"QD-D{dispute_id} {message_id}"[:120]
    conn.execute("INSERT INTO payouts (dispute_id, rider_id, amount, idempotency_key, reference, status) "
                 "VALUES (%s, %s, %s, %s, %s, 'pending')", (dispute_id, rider_id, amount, key, reference))
    audit(conn, "payout_queued", {"amount": amount, "reference": reference}, dispute_id=dispute_id)
