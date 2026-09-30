"""Ops desk: dispute queue, full audit trail, approve/reject, PaySwift reconciliation.
All routes need OPS_API_KEY (header X-Ops-Key, or HTTP Basic password for the browser pages)."""
from __future__ import annotations

import base64
import hmac
import html
import json
from collections import Counter

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import worker
from .config import settings
from .db import audit, pool
from .payswift import payswift
from .service import create_payout

router = APIRouter(prefix="/ops")


def require_ops(request: Request) -> str:
    if not settings.ops_api_key:
        raise HTTPException(403, "ops endpoints disabled: set OPS_API_KEY")
    supplied, user = request.headers.get("x-ops-key"), "api"
    auth = request.headers.get("authorization", "")
    if not supplied and auth.lower().startswith("basic "):
        try:
            user, _, supplied = base64.b64decode(auth[6:]).decode().partition(":")
        except Exception:  # noqa: BLE001
            supplied = None
    if not supplied or not hmac.compare_digest(supplied.encode(), settings.ops_api_key.encode()):
        raise HTTPException(401, "invalid ops key", headers={"WWW-Authenticate": 'Basic realm="ops"'})
    return user or "ops"


class Decision(BaseModel):
    approver: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=1000)


def _list(status: str | None, outcome: str | None, rider_id: str | None, limit: int) -> list[dict]:
    q, args = ["SELECT id, created_at, rider_id, message_id, text, intent, outcome, amount, status, reasons, ops_flags, "
               "reply FROM disputes WHERE true"], []
    for col, val in (("status", status), ("outcome", outcome), ("rider_id", rider_id)):
        if val:
            q.append(f"AND {col} = %s")
            args.append(val)
    q.append("ORDER BY (status = 'pending_approval') DESC, (outcome = 'escalate') DESC, id DESC LIMIT %s")
    args.append(min(max(limit, 1), 500))
    with pool.connection() as conn:
        return conn.execute(" ".join(q), args).fetchall()


def _detail(dispute_id: int) -> dict:
    with pool.connection() as conn:
        d = conn.execute("SELECT * FROM disputes WHERE id = %s", (dispute_id,)).fetchone()
        if not d:
            raise HTTPException(404, "no such dispute")
        d["claims"] = conn.execute("SELECT item_key, amount, status FROM claims WHERE dispute_id = %s ORDER BY id",
                                   (dispute_id,)).fetchall()
        d["payout"] = conn.execute("SELECT * FROM payouts WHERE dispute_id = %s", (dispute_id,)).fetchone()
        d["audit"] = conn.execute("SELECT kind, data, created_at FROM audit_events WHERE dispute_id = %s "
                                  "OR (dispute_id IS NULL AND message_id = %s) ORDER BY id",
                                  (dispute_id, d["message_id"])).fetchall()
        d["message"] = conn.execute("SELECT deliveries, attempts, created_at FROM messages WHERE message_id = %s",
                                    (d["message_id"],)).fetchone()
        return d


def approve(dispute_id: int, approver: str, note: str) -> dict:
    with pool.connection() as conn:
        with conn.transaction():
            d = conn.execute("SELECT * FROM disputes WHERE id = %s FOR UPDATE", (dispute_id,)).fetchone()
            if not d:
                raise HTTPException(404, "no such dispute")
            if d["status"] != "pending_approval":
                raise HTTPException(409, f"dispute is {d['status']}, not pending_approval")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (d["rider_id"],))
            claims = conn.execute("SELECT id, amount FROM claims WHERE dispute_id = %s AND status = 'pending'",
                                  (dispute_id,)).fetchall()
            if sum(c["amount"] for c in claims) != d["amount"] or d["amount"] <= 0:
                raise HTTPException(409, "claimed items no longer match the dispute amount; re-check manually")
            conn.execute("UPDATE claims SET status = 'settled' WHERE dispute_id = %s AND status = 'pending'",
                         (dispute_id,))
            create_payout(conn, dispute_id, d["rider_id"], d["amount"], d["message_id"])
            conn.execute("UPDATE disputes SET status = 'paying', decided_by = %s, decided_at = now(), ops_note = %s, "
                         "updated_at = now() WHERE id = %s", (approver, note, dispute_id))
            audit(conn, "approved", {"approver": approver, "note": note, "amount": d["amount"]}, dispute_id=dispute_id)
            # No outbound messaging API was provided; record what the rider should be told.
            audit(conn, "rider_notification_pending",
                  {"text": f"Aapka ₹{d['amount']} approve ho gaya hai, account mein bhej rahe hain."},
                  dispute_id=dispute_id)
    worker.wake()
    return {"id": dispute_id, "status": "paying", "amount": d["amount"]}


def reject(dispute_id: int, approver: str, note: str) -> dict:
    with pool.connection() as conn:
        with conn.transaction():
            d = conn.execute("SELECT * FROM disputes WHERE id = %s FOR UPDATE", (dispute_id,)).fetchone()
            if not d:
                raise HTTPException(404, "no such dispute")
            if d["status"] != "pending_approval":
                raise HTTPException(409, f"dispute is {d['status']}, not pending_approval")
            conn.execute("UPDATE claims SET status = 'released' WHERE dispute_id = %s AND status = 'pending'",
                         (dispute_id,))
            conn.execute("UPDATE disputes SET status = 'rejected', decided_by = %s, decided_at = now(), ops_note = %s, "
                         "updated_at = now() WHERE id = %s", (approver, note, dispute_id))
            audit(conn, "rejected", {"approver": approver, "note": note}, dispute_id=dispute_id)
    return {"id": dispute_id, "status": "rejected"}


def reconcile() -> dict:
    """Compare our payouts with the PaySwift ledger (the source of truth for finance)."""
    remote = payswift.list_payouts()
    with pool.connection() as conn:
        ours = conn.execute("SELECT id, dispute_id, rider_id, amount, reference, status, payswift_payout_id "
                            "FROM payouts ORDER BY id").fetchall()
    by_ref: dict[str, list[dict]] = {}
    for p in remote:
        by_ref.setdefault(p.get("reference", ""), []).append(p)
    report = {"matched": [], "missing_in_payswift": [], "amount_mismatch": [], "landed_but_not_marked": [],
              "duplicates_in_payswift": [], "unknown_in_payswift": []}
    our_refs = set()
    for o in ours:
        our_refs.add(o["reference"])
        hits = by_ref.get(o["reference"], [])
        if len(hits) > 1:
            report["duplicates_in_payswift"].append({"payout": o, "remote": hits})
        if not hits:
            if o["status"] == "paid":
                report["missing_in_payswift"].append(o)
            continue
        h = hits[0]
        if h.get("amount") != o["amount"] or h.get("rider_id") != o["rider_id"]:
            report["amount_mismatch"].append({"payout": o, "remote": h})
        elif o["status"] != "paid":
            report["landed_but_not_marked"].append({"payout": o, "remote": h})
        else:
            report["matched"].append(o["id"])
    report["unknown_in_payswift"] = [p for p in remote if p.get("reference") not in our_refs]
    summary = {k: len(v) for k, v in report.items()}
    summary.update({
        "payswift_total": sum(p.get("amount", 0) for p in remote),
        "our_paid_total": sum(o["amount"] for o in ours if o["status"] == "paid"),
        "our_open_total": sum(o["amount"] for o in ours if o["status"] in ("pending", "in_flight")),
        "manual_review": sum(1 for o in ours if o["status"] == "manual_review"),
    })
    summary["clean"] = (summary["missing_in_payswift"] == summary["amount_mismatch"] ==
                        summary["duplicates_in_payswift"] == summary["unknown_in_payswift"] == 0)
    return {"summary": summary, **report}


# ---------- JSON API ----------

@router.get("/disputes")
def list_disputes(status: str | None = None, outcome: str | None = None, rider_id: str | None = None,
                  limit: int = 100, _: str = Depends(require_ops)):
    return _list(status, outcome, rider_id, limit)


@router.get("/disputes/{dispute_id}")
def get_dispute(dispute_id: int, _: str = Depends(require_ops)):
    return _detail(dispute_id)


@router.post("/disputes/{dispute_id}/approve")
def approve_dispute(dispute_id: int, body: Decision, _: str = Depends(require_ops)):
    return approve(dispute_id, body.approver, body.note)


@router.post("/disputes/{dispute_id}/reject")
def reject_dispute(dispute_id: int, body: Decision, _: str = Depends(require_ops)):
    return reject(dispute_id, body.approver, body.note)


@router.get("/reconcile")
def reconcile_endpoint(_: str = Depends(require_ops)):
    return reconcile()


@router.get("/stats")
def stats(_: str = Depends(require_ops)):
    with pool.connection() as conn:
        rows = conn.execute("SELECT outcome, status, count(*) AS n, COALESCE(sum(amount), 0) AS amount "
                            "FROM disputes GROUP BY outcome, status ORDER BY outcome, status").fetchall()
        payouts = conn.execute("SELECT status, count(*) AS n, COALESCE(sum(amount), 0) AS amount FROM payouts "
                               "GROUP BY status").fetchall()
        msgs = conn.execute("SELECT count(*) AS n, COALESCE(sum(deliveries - 1), 0) AS duplicate_deliveries "
                            "FROM messages").fetchone()
    return {"disputes": rows, "payouts": payouts, "messages": msgs, "autopay_enabled": settings.autopay_enabled}


# ---------- HTML pages (server-rendered, no JS) ----------

_CSS = """body{font:14px system-ui,sans-serif;margin:24px;color:#1b1b1b}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ddd;padding:6px 8px;text-align:left;vertical-align:top}th{background:#f4f4f4}
.pay{color:#0a6b2d}.needs_approval{color:#8a5a00}.escalate{color:#b00020}.explain,.ask{color:#444}
pre{background:#f7f7f7;padding:8px;overflow:auto;max-height:420px}form{display:inline}
button{padding:6px 12px;margin-right:6px}label{display:block;margin:6px 0}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}"""


def _same_origin(request: Request) -> None:
    """Browsers resend Basic credentials automatically, so block cross-site form posts (CSRF)."""
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    host = request.headers.get("host", "")
    if origin and origin.split("://", 1)[-1].split("/", 1)[0] != host:
        raise HTTPException(403, "cross-origin form post rejected")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>{html.escape(title)}"
                        f"</title><style>{_CSS}</style></head><body><main>{body}</main></body></html>")


@router.get("", response_class=HTMLResponse)
def queue_page(status: str | None = None, outcome: str | None = None, _: str = Depends(require_ops)):
    rows = _list(status, outcome, None, 300)
    counts = Counter(r["status"] for r in rows)
    trs = "".join(
        f"<tr><td><a href='/ops/view/{r['id']}'>#{r['id']}</a></td><td>{r['created_at']:%d %b %H:%M}</td>"
        f"<td>{html.escape(r['rider_id'])}</td><td>{html.escape(r['text'][:120])}</td>"
        f"<td class='{r['outcome']}'>{r['outcome']}</td><td>₹{r['amount']}</td><td>{r['status']}</td>"
        f"<td>{html.escape(', '.join(r['reasons'][:3]))}</td></tr>" for r in rows)
    filt = " · ".join(f"<a href='/ops?status={s}'>{s} ({n})</a>" for s, n in sorted(counts.items()))
    return _page("Dispute desk", f"<h1>Dispute desk</h1><p>Filter: <a href='/ops'>all</a> · {filt} · "
                 f"<a href='/ops/reconcile'>PaySwift reconciliation (JSON)</a></p>"
                 f"<table><caption class='sr-only'>Disputes, pending approvals first</caption><thead><tr><th>ID</th>"
                 f"<th>Received</th><th>Rider</th><th>Message</th><th>Outcome</th><th>Amount</th><th>Status</th>"
                 f"<th>Why</th></tr></thead><tbody>{trs}</tbody></table>")


@router.get("/view/{dispute_id}", response_class=HTMLResponse)
def dispute_page(dispute_id: int, _: str = Depends(require_ops)):
    d = _detail(dispute_id)
    esc = lambda o: html.escape(json.dumps(o, indent=2, default=str, ensure_ascii=False))  # noqa: E731
    actions = ""
    if d["status"] == "pending_approval":
        actions = (f"<h2>Decision</h2><form method='post' action='/ops/view/{dispute_id}/approve'>"
                   f"<label>Your name <input name='approver' required maxlength='80'></label>"
                   f"<label>Note <input name='note' maxlength='1000'></label>"
                   f"<button type='submit'>Approve ₹{d['amount']}</button>"
                   f"<button type='submit' formaction='/ops/view/{dispute_id}/reject'>Reject</button></form>")
    return _page(f"Dispute #{dispute_id}", f"""<p><a href='/ops'>← queue</a></p>
<h1>Dispute #{dispute_id} <span class='{d['outcome']}'>{d['outcome']} ₹{d['amount']}</span> ({d['status']})</h1>
<p><strong>Rider</strong> {html.escape(d['rider_id'])} · <strong>received</strong> {d['received_at']} ·
<strong>message</strong> {html.escape(d['message_id'])} (delivered {d['message']['deliveries']}x)</p>
<blockquote>{html.escape(d['text'])}</blockquote>
<p><strong>Reply sent:</strong> {html.escape(d['reply'])}</p>
<p><strong>Reasons:</strong> {html.escape(', '.join(d['reasons']))}<br><strong>Flags:</strong>
{html.escape(', '.join(d['ops_flags']) or 'none')}</p>{actions}
<h2>Claimed items</h2><pre>{esc(d['claims'])}</pre><h2>Payout</h2><pre>{esc(d['payout'])}</pre>
<h2>What the rider claimed (extraction)</h2><pre>{esc(d['extraction'])}</pre>
<h2>Calculation (expected vs paid)</h2><pre>{esc(d['analysis'])}</pre>
<h2>Audit trail</h2><pre>{esc(d['audit'])}</pre><h2>LLM call</h2><pre>{esc(d['llm_meta'])}</pre>""")


@router.post("/view/{dispute_id}/approve")
def approve_form(dispute_id: int, request: Request, approver: str = Form(...), note: str = Form(""),
                 _: str = Depends(require_ops)):
    _same_origin(request)
    approve(dispute_id, approver[:80], note[:1000])
    return RedirectResponse(f"/ops/view/{dispute_id}", status_code=303)


@router.post("/view/{dispute_id}/reject")
def reject_form(dispute_id: int, request: Request, approver: str = Form(...), note: str = Form(""),
                _: str = Depends(require_ops)):
    _same_origin(request)
    reject(dispute_id, approver[:80], note[:1000])
    return RedirectResponse(f"/ops/view/{dispute_id}", status_code=303)
