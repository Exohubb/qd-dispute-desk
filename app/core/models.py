"""Plain data types shared by the pure core (no DB, no HTTP)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

IST = timezone(timedelta(hours=5, minutes=30), "IST")


@dataclass(frozen=True)
class Rider:
    rider_id: str
    name: str
    city: str


@dataclass(frozen=True)
class Trip:
    trip_id: str
    rider_id: str
    started_at: datetime  # tz-aware UTC
    ist_date: date
    status: str  # completed | cancelled_by_customer | cancelled_by_rider
    distance_km: Decimal
    surge: Decimal
    anomalies: tuple[str, ...] = ()


@dataclass(frozen=True)
class PayoutLine:
    line_id: str
    payout_date: date
    rider_id: str
    line_type: str  # trip | daily_incentive | cancellation_penalty
    trip_id: str | None
    amount: int


@dataclass
class Extraction:
    """What the rider is claiming. Filled by the rules extractor and optionally the LLM."""
    intent: str = "unclear"  # see extract.INTENTS
    trip_ids: list[str] = field(default_factory=list)
    dates: list[date] = field(default_factory=list)
    claimed_amount: int | None = None
    claimed_trip_count: int | None = None
    claimed_distance_km: float | None = None
    penalty_reason: str | None = None  # duplicate | wrongful | None
    language: str = "hinglish"  # hinglish | english
    flag_injection: bool = False
    flag_impersonation: bool = False
    flag_safety: bool = False
    flag_abuse: bool = False
    mentioned_rider_ids: list[str] = field(default_factory=list)
    source: str = "rules"  # rules | llm+rules
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["dates"] = [x.isoformat() for x in self.dates]
        return d
