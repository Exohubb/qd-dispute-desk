"""PaySwift client, shaped by probing the sandbox:
- 503 fast, nothing created        -> retry with the same Idempotency-Key
- 504 after ~2s, payout WAS created -> never assume failure; look it up / retry with same key (returns 200)
- 201 can take ~8s                  -> request timeout 15s, and payouts run off the request path
- 409 on key reuse with other body  -> key is bound to one (rider, amount, reference)
- 429 account_blocked after bursts  -> account-wide ~30-50s, no Retry-After: pace requests and back off hard
- GET /v1/payouts is not rate limited -> used for reconciliation
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import httpx

from .config import settings

log = logging.getLogger("payswift")

PAID_STATUSES = {"processed", "paid", "success", "succeeded", "completed"}


@dataclass
class PostResult:
    kind: str  # ok | retry | unknown | blocked | conflict | rejected
    http_status: int | None
    body: dict | str | None
    error: str | None = None


class PaySwift:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self._client = httpx.Client(timeout=httpx.Timeout(settings.payswift_request_timeout_s, connect=3.0))
        self._lock = threading.Lock()
        self._last_post = 0.0
        self.blocked_until = 0.0

    def _pace(self) -> None:
        with self._lock:
            wait = self._last_post + settings.payswift_min_interval_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_post = time.monotonic()

    def create_payout(self, idempotency_key: str, rider_id: str, amount: int, reference: str) -> PostResult:
        if time.monotonic() < self.blocked_until:
            return PostResult("blocked", None, None, "local_cooldown")
        self._pace()
        try:
            r = self._client.post(f"{self.base_url}/v1/payouts", headers={"Idempotency-Key": idempotency_key},
                                  json={"rider_id": rider_id, "amount": amount, "reference": reference})
        except httpx.TimeoutException as e:
            return PostResult("unknown", None, None, f"timeout: {e}")
        except httpx.HTTPError as e:
            # Connection refused/reset: the request may or may not have reached PaySwift.
            return PostResult("unknown", None, None, f"{type(e).__name__}: {e}")
        try:
            body = r.json()
        except ValueError:
            body = r.text[:500]
        s = r.status_code
        if s in (200, 201):
            return PostResult("ok", s, body)
        if s == 429:
            self.blocked_until = time.monotonic() + settings.payswift_block_cooldown_s
            return PostResult("blocked", s, body)
        if s == 409:
            return PostResult("conflict", s, body)
        if s in (500, 502, 503):
            return PostResult("retry", s, body)
        if s == 504:
            return PostResult("unknown", s, body)
        return PostResult("rejected", s, body)

    def list_payouts(self, rider_id: str | None = None, timeout_s: float | None = None) -> list[dict]:
        params = {"rider_id": rider_id} if rider_id else None
        r = self._client.get(f"{self.base_url}/v1/payouts", params=params,
                             timeout=timeout_s or settings.payswift_request_timeout_s)
        r.raise_for_status()
        data = r.json()
        return data.get("data", []) if isinstance(data, dict) else list(data)

    def find_by_reference(self, rider_id: str, reference: str) -> dict | None:
        for p in self.list_payouts(rider_id):
            if p.get("reference") == reference:
                return p
        return None

    def healthy(self) -> bool:
        try:
            return self._client.get(f"{self.base_url}/health", timeout=2).status_code == 200
        except httpx.HTTPError:
            return False


payswift = PaySwift(settings.payswift_base_url)
