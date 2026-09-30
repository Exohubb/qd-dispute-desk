"""End-to-end eval against the running stack (docker compose up).

  python -m eval.run_eval [--base http://localhost:8000] [--payswift http://localhost:8081]
                          [--ops-key KEY] [--delay 0] [--approve]

1. POSTs the 25 sample messages in order (the file includes one vendor retry) and scores
   outcome + amount against `expected` / `also_acceptable`.
2. Re-sends every message a second time, concurrently in pairs, to check idempotency.
3. Waits for the payout worker to drain, then checks the PaySwift ledger: exactly one payout
   per auto-paid dispute and the same total.
4. With --approve (needs --ops-key) approves the needs_approval disputes and re-checks the ledger.
Uses only the standard library so it runs anywhere. Start from a clean state: docker compose down -v.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def http(method, url, body=None, headers=None, timeout=30):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null"), time.monotonic() - t0
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), time.monotonic() - t0
        except ValueError:
            return e.code, raw.decode(errors="replace"), time.monotonic() - t0


def accepted(e):
    return [(e["outcome"], e["amount"])] + [(a["outcome"], a["amount"]) for a in e.get("also_acceptable", [])]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--payswift", default="http://localhost:8081")
    ap.add_argument("--ops-key", default=os.getenv("OPS_API_KEY", ""))
    ap.add_argument("--delay", type=float, default=0.0, help="seconds between messages (Gemini free-tier RPM)")
    ap.add_argument("--approve", action="store_true")
    ap.add_argument("--settle-timeout", type=float, default=240)
    a = ap.parse_args()
    ops_h = {"X-Ops-Key": a.ops_key} if a.ops_key else {}

    for _ in range(60):
        s, body, _ = http("GET", a.base + "/health")
        if s == 200:
            break
        time.sleep(1)
    else:
        print("service not healthy")
        return 2
    print(f"health: {body}\n")

    msgs = json.load(open(os.path.join(ROOT, "data", "messages.json")))
    results, ok, latencies = [], 0, []
    for i, m in enumerate(msgs, 1):
        payload = {k: m[k] for k in ("message_id", "rider_id", "text", "received_at")}
        s, body, dt = http("POST", a.base + "/messages", payload)
        latencies.append(dt)
        got = (body.get("outcome"), body.get("amount")) if isinstance(body, dict) and s == 200 else (f"HTTP{s}", None)
        good = got in accepted(m["expected"])
        ok += good
        results.append((m, body, got))
        print(f"{'OK ' if good else 'BAD'} #{i:02d} {m['rider_id']} {dt*1000:5.0f}ms expected "
              f"{m['expected']['outcome']}/{m['expected']['amount']:<4} got {got[0]}/{got[1]}")
        print(f"      {body.get('reply') if isinstance(body, dict) else body}")
        if a.delay:
            time.sleep(a.delay)
    print(f"\nSCORE {ok}/{len(msgs)}   latency p50={sorted(latencies)[len(latencies)//2]*1000:.0f}ms "
          f"max={max(latencies)*1000:.0f}ms (vendor retries after ~10s)")

    # Idempotency: replay everything, two concurrent deliveries per message.
    mismatches = 0
    first = {m["message_id"]: body for m, body, _ in results}
    for m in {m["message_id"]: m for m in msgs}.values():
        payload = {k: m[k] for k in ("message_id", "rider_id", "text", "received_at")}
        out = []
        ts = [threading.Thread(target=lambda: out.append(http("POST", a.base + "/messages", payload))) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        for s, body, _ in out:
            if s != 200 or body != first[m["message_id"]]:
                mismatches += 1
    print(f"idempotency: replayed {len(first)} messages x2 concurrently, mismatches={mismatches}")

    expected_paid = {m["message_id"]: body["amount"] for m, body, got in results
                     if isinstance(body, dict) and body.get("outcome") == "pay"}
    ledger_ok = settle_and_check(a, ops_h, sum(expected_paid.values()), len(expected_paid), "auto-pay")

    if a.approve and a.ops_key:
        s, rows, _ = http("GET", a.base + "/ops/disputes?status=pending_approval", headers=ops_h)
        for r in rows:
            s2, b2, _ = http("POST", f"{a.base}/ops/disputes/{r['id']}/approve",
                             {"approver": "eval-script", "note": "eval run"}, headers=ops_h)
            print(f"approve dispute #{r['id']} {r['rider_id']} ₹{r['amount']}: {s2} {b2}")
        total = sum(expected_paid.values()) + sum(r["amount"] for r in rows)
        ledger_ok &= settle_and_check(a, ops_h, total, len(expected_paid) + len(rows), "after approvals")

    if a.ops_key:
        s, rec, _ = http("GET", a.base + "/ops/reconcile", headers=ops_h)
        print(f"\n/ops/reconcile summary: {rec.get('summary') if isinstance(rec, dict) else rec}")
    return 0 if ok == len(msgs) and mismatches == 0 and ledger_ok else 1


def settle_and_check(a, ops_h, want_total, want_count, label) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < a.settle_timeout:
        s, h, _ = http("GET", a.base + "/health")
        if s == 200 and h.get("pending_payouts") == 0:
            break
        time.sleep(2)
    waited = time.monotonic() - t0
    s, led, _ = http("GET", a.payswift + "/v1/payouts")
    data = led.get("data", []) if isinstance(led, dict) else []
    refs = [p.get("reference") for p in data]
    total = sum(p.get("amount", 0) for p in data)
    dup = len(refs) - len(set(refs))
    good = total == want_total and len(data) == want_count and dup == 0
    print(f"\nledger ({label}, settled in {waited:.0f}s): {len(data)} payouts, ₹{total} "
          f"(want {want_count} / ₹{want_total}), duplicate references={dup} -> {'OK' if good else 'MISMATCH'}")
    return good


if __name__ == "__main__":
    sys.exit(main())
