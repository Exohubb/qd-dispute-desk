# Rider Payout Dispute Desk

Rider WhatsApp complaints come in on `POST /messages`. The service checks each one against the trips and payout exports and answers `pay | needs_approval | explain | ask | escalate` with a reply that shows the numbers. PaySwift is paid in the background, and an ops desk shows every decision. **Gemini reads the message; deterministic code decides the money.**

## Result on the 25 samples

| Check (clean `docker compose up`, `eval/run_eval.py`) | Result |
|---|---|
| Outcome + amount, Gemini `gemini-3.5-flash-lite` + rules | **25/25**, p50 1.5 s, max 4.0 s (vendor retries at ~10 s) |
| Same, LLM off (no key → rule extractor only) | **25/25**, ~10 ms |
| All messages replayed twice, concurrently | identical responses, no extra payouts |
| PaySwift ledger | 10 auto-payouts = ₹639, one each. After ops approves the 3 `needs_approval` (₹425, ₹249, ₹10): 13 = ₹1323, `/ops/reconcile` clean |
| Stress: 40 queued payouts + a forced PaySwift account block | 40/40 landed exactly once, through 503s, "failed" 504s that had actually paid, and a 60 s block |

## Run

```bash
cp .env.example .env                               # set GEMINI_API_KEY and OPS_API_KEY
docker compose down -v && docker compose up -d --build   # start fresh: app :8000, Postgres, payswift :8081
curl -s localhost:8000/health                      # 200 when ready
python3 -m eval.run_eval --ops-key "$(grep ^OPS_API_KEY .env | cut -d= -f2)" --delay 3 --approve  # e2e eval
docker run --rm qd-dispute-desk python -m pytest -q # 28 unit tests
```
`down -v` wipes the DB, and PaySwift's in-memory ledger resets with its container; run the eval from this clean state. `--delay 3` keeps under the Gemini free-tier rate limit (without it, some messages use the rule extractor, still correct).

**Send a rider message** (resend the same `message_id` to see the vendor-retry replay):
```bash
curl -s -X POST localhost:8000/messages -H 'Content-Type: application/json' -d '{"message_id":"wamid.TEST1",
  "rider_id":"R003","text":"Bhai order T926334 ka surge nahi mila, 20 tarikh wala","received_at":"2026-09-22T09:05:00+05:30"}'
# -> {"reply":"Aapki baat sahi hai. ₹25 aapke account mein bhej rahe hain. ...","outcome":"pay","amount":25}
# over ₹200 -> needs_approval: rider R016, text "19 sept ke 5 orders ka paisa hi nahi aaya" (₹425)
```

**Ops API** (header `X-Ops-Key: <OPS_API_KEY>`; the endpoints return 401 without it and 403 if the key is unset):
```bash
K=$(grep ^OPS_API_KEY .env | cut -d= -f2)
curl -s -H "X-Ops-Key: $K" "localhost:8000/ops/disputes?status=pending_approval"   # queue (also ?outcome=, ?rider_id=)
ID=1   # an "id" from the queue above
curl -s -H "X-Ops-Key: $K" localhost:8000/ops/disputes/$ID      # message, extraction, calculation, claims, payout, audit
curl -s -X POST -H "X-Ops-Key: $K" -H 'Content-Type: application/json' \
     -d '{"approver":"meera","note":"checked"}' localhost:8000/ops/disputes/$ID/approve   # or /reject (409 unless pending)
curl -s -H "X-Ops-Key: $K" localhost:8000/ops/reconcile         # our payouts vs the PaySwift ledger
curl -s -H "X-Ops-Key: $K" localhost:8000/ops/stats             # counts by outcome/status, payouts
curl -s localhost:8081/v1/payouts                               # the PaySwift ledger itself
```
**Ops desk in the browser:** http://localhost:8000/ops. Log in with any username and `OPS_API_KEY` as the password. It shows the queue (pending approvals first), each dispute's full trail, and Approve/Reject buttons.

## How it works

1. **Dedupe** on `message_id` (Postgres). A retry gets the stored response. A duplicate that arrives mid-processing waits up to 7 s, then gets a 503 so the vendor retries.
2. **Extract.** Gemini fills a strict JSON schema: intent, trip IDs, dates, claims, and injection/impersonation/safety flags. A regex extractor always runs too. It replaces Gemini on timeout or quota and fact-checks it: trip IDs, dates and amounts must appear in the text, and risk flags are OR-ed. The LLM never sees payout data or picks amounts.
3. **Reconcile** (`app/core/`, pure Python, `Decimal`). For each disputed IST day, every trip, penalty and incentive becomes an item: expected (policy) vs paid (export) vs already compensated by earlier disputes.
4. **Decide**, under a per-rider Postgres advisory lock. The amount is the verified gap on the items the rider disputed. Auto-pay only if **≤ ₹200**, it's the **first auto-pay that IST day**, there's no overpayment elsewhere that day, and the rider's PaySwift ledger has no payouts we don't know about. Otherwise `needs_approval`. A partial unique index on active claims means the DB refuses to compensate any item twice.
5. **Reply** from Hinglish or English templates, with every number taken from the calculation.
6. **Pay** in a background worker: one request in flight, a random Idempotency-Key per payout, a ledger lookup after unclear results, backoff, and a 60 s pause on 429. It survives restarts.

## What the data and sandbox hid (found by profiling / probing)

- **Data:**
  - `started_at` is UTC; the policy day is IST. R025 has 11 IST trips on the 19th, 13 by UTC.
  - 222 distances are in metres (`5000`).
  - Some rider IDs are malformed (`R7`, `r19`).
  - 10 trip rows are duplicates (R009: 12 rows, 11 trips).
  - Fares round half-up (100.5 → 101, not Python's 100).
  - The exports are complete only through 21 Sep IST.
- **PaySwift:**
  - ~20% of POSTs return `503` without creating anything.
  - ~5% return `504` after 2 s **but the payout was created**.
  - Some `201`s take 8 s.
  - Reusing a key with a different body returns `409`.
  - A burst of parallel requests gets `429 account_blocked` for the whole account, for 30–50 s, with no Retry-After.

## Assumptions

- **Dates:**
  - The 7-day window and "once per day" use the IST date of `received_at`.
  - A bare "20 tarikh" means the most recent 20th.
  - A trip's own date beats the date the rider states.
- **Scope:** we pay only what the rider disputed. Other gaps found that day are flagged to ops, not paid. An overpayment that day sends the dispute to approval instead of netting silently.
- **Rider identity:** it comes only from the payload. Any other rider ID in the text → escalate. Someone else's trip → explain, without revealing whose.
- **Other escalations:** injection, safety or accident pleas, data conflicts, and days without final data (22 Sep onwards).
- **Setting:** `AUTOPAY_ENABLED=false` is shadow mode: every pay waits for ops approval, so the team can build trust before money moves.

## Built vs skipped

- **Built:** the API, extraction and decision engine, the PaySwift worker, the ops desk (HTML + JSON) with approvals and reconciliation, the audit trail, unit tests, and offline (`python3 -m eval.offline`) and end-to-end evals.
- **Skipped:**
  - Rider notification after approval (there's no outbound API, so it's only logged).
  - Conversation memory after `ask`.
  - Per-user ops auth (a shared key today).
  - Vendor signature check on `/messages` (it's unauthenticated per the brief; add HMAC or an IP allowlist before production).
  - Multi-instance scaling (the worker and rate limiter are in-process).
  - Replies in regional languages.
