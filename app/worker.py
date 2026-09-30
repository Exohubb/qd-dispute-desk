"""Background payout worker. One payout in flight at a time (PaySwift blocks the whole account on
bursts). Every payout has a stable Idempotency-Key, so any retry, crash or restart is safe."""
from __future__ import annotations

import logging
import threading
import time

from .config import settings
from .db import audit, pool
from .payswift import PAID_STATUSES, PostResult, payswift

log = logging.getLogger("worker")

_wake = threading.Event()
_stop = threading.Event()
_thread: threading.Thread | None = None


def wake() -> None:
    _wake.set()


def _backoff(attempts: int) -> float:
    return min(60.0, 1.5 * (2 ** max(0, attempts - 1)))


def _claim_next():
    with pool.connection() as conn:
        return conn.execute(
            "UPDATE payouts SET status = 'in_flight', attempts = attempts + 1, updated_at = now() "
            "WHERE id = (SELECT id FROM payouts WHERE status = 'pending' AND next_attempt_at <= now() "
            "            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING *").fetchone()


def _mark_paid(p: dict, remote: dict, via: str) -> None:
    with pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE payouts SET status = 'paid', payswift_payout_id = %s, last_error = NULL, updated_at = now() "
                     "WHERE id = %s", (remote.get("payout_id"), p["id"]))
        conn.execute("UPDATE disputes SET status = 'paid', updated_at = now() WHERE id = %s", (p["dispute_id"],))
        audit(conn, "payout_paid", {"payout_id": p["id"], "payswift": remote, "via": via, "attempt": p["attempts"]},
              dispute_id=p["dispute_id"])
    log.info("payout %s paid via %s (attempt %s)", p["id"], via, p["attempts"])


def _reschedule(p: dict, delay_s: float, error: str, result: PostResult | None) -> None:
    with pool.connection() as conn, conn.transaction():
        if p["attempts"] >= settings.payswift_max_attempts:
            conn.execute("UPDATE payouts SET status = 'manual_review', last_error = %s, updated_at = now() WHERE id = %s",
                         (error, p["id"]))
            conn.execute("UPDATE disputes SET status = 'payout_failed', updated_at = now() WHERE id = %s",
                         (p["dispute_id"],))
            audit(conn, "payout_gave_up", {"payout_id": p["id"], "error": error}, dispute_id=p["dispute_id"])
            return
        conn.execute("UPDATE payouts SET status = 'pending', last_error = %s, "
                     "next_attempt_at = now() + make_interval(secs => %s), updated_at = now() WHERE id = %s",
                     (error, delay_s, p["id"]))
        audit(conn, "payout_attempt_failed", {"payout_id": p["id"], "attempt": p["attempts"], "error": error,
                                              "http_status": result.http_status if result else None,
                                              "retry_in_s": delay_s}, dispute_id=p["dispute_id"])


def _manual(p: dict, error: str, result: PostResult) -> None:
    with pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE payouts SET status = 'manual_review', last_error = %s, updated_at = now() WHERE id = %s",
                     (error, p["id"]))
        conn.execute("UPDATE disputes SET status = 'payout_failed', updated_at = now() WHERE id = %s",
                     (p["dispute_id"],))
        audit(conn, "payout_needs_manual_review", {"payout_id": p["id"], "error": error,
                                                   "http_status": result.http_status, "body": result.body},
              dispute_id=p["dispute_id"])


def _lookup(p: dict) -> dict | None:
    try:
        return payswift.find_by_reference(p["rider_id"], p["reference"])
    except Exception as e:  # noqa: BLE001
        log.warning("ledger lookup failed for payout %s: %s", p["id"], e)
        return None


def process_one(p: dict) -> None:
    # A retry after an unclear outcome: check the ledger first so we can report how it landed.
    if p["attempts"] > 1:
        found = _lookup(p)
        if found and str(found.get("status", "")).lower() in PAID_STATUSES:
            return _mark_paid(p, found, "ledger_lookup")
    res = payswift.create_payout(p["idempotency_key"], p["rider_id"], p["amount"], p["reference"])
    body = res.body if isinstance(res.body, dict) else {}
    if res.kind == "ok":
        if str(body.get("status", "")).lower() in PAID_STATUSES:
            return _mark_paid(p, body, f"http_{res.http_status}")
        return _reschedule(p, 5, f"accepted_with_status:{body.get('status')}", res)
    if res.kind == "unknown":  # 504 / timeout: the payout may exist
        found = _lookup(p)
        if found and str(found.get("status", "")).lower() in PAID_STATUSES:
            return _mark_paid(p, found, "ledger_after_unknown")
        return _reschedule(p, _backoff(p["attempts"]), f"unknown:{res.http_status or res.error}", res)
    if res.kind == "retry":
        return _reschedule(p, _backoff(p["attempts"]), f"http_{res.http_status}", res)
    if res.kind == "blocked":
        delay = max(settings.payswift_block_cooldown_s, payswift.blocked_until - time.monotonic())
        # Don't burn attempts while the account is blocked.
        with pool.connection() as conn:
            conn.execute("UPDATE payouts SET attempts = attempts - 1 WHERE id = %s", (p["id"],))
        p = {**p, "attempts": p["attempts"] - 1}
        return _reschedule(p, delay, f"rate_limited:{res.error or res.http_status}", res)
    if res.kind == "conflict":
        found = _lookup(p)
        if found and found.get("amount") == p["amount"] and str(found.get("status", "")).lower() in PAID_STATUSES:
            return _mark_paid(p, found, "ledger_after_409")
        return _manual(p, "idempotency_conflict", res)
    return _manual(p, f"rejected_http_{res.http_status}", res)


def _loop() -> None:
    log.info("payout worker started")
    while not _stop.is_set():
        try:
            if time.monotonic() < payswift.blocked_until:
                _wake.wait(timeout=1)
                _wake.clear()
                continue
            p = _claim_next()
            if p is None:
                _wake.wait(timeout=1)
                _wake.clear()
                continue
            process_one(p)
        except Exception:  # noqa: BLE001 - the worker must survive anything
            log.exception("payout worker iteration failed")
            time.sleep(2)


def start() -> None:
    global _thread
    with pool.connection() as conn:
        n = conn.execute("UPDATE payouts SET status = 'pending', updated_at = now() WHERE status = 'in_flight' "
                         "RETURNING id").fetchall()
        if n:
            log.warning("recovered %d in-flight payouts after restart (safe: same idempotency keys)", len(n))
    _thread = threading.Thread(target=_loop, name="payout-worker", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout=20)


def pending_count() -> int:
    with pool.connection() as conn:
        return int(conn.execute("SELECT count(*) AS n FROM payouts WHERE status IN ('pending', 'in_flight')")
                   .fetchone()["n"])
