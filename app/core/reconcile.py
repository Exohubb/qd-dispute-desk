"""Expected-vs-paid reconciliation for one rider on one IST day.

Every payable thing is an *item* with a stable key, so the same trip/incentive/penalty can
never be compensated twice (the DB enforces a unique active claim per item key):
  trip:<trip_id>                  fare for a completed trip (0 for cancelled trips)
  penalty:<trip_id>               cancellation penalty (-10 for rider cancellations, else 0)
  incentive:<rider_id>:<date>     daily incentive
owed = expected - paid_in_payout_lines - already_compensated - under_review
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from . import policy
from .models import PayoutLine, Trip


@dataclass
class Item:
    key: str
    kind: str  # trip | penalty | incentive
    trip_id: str | None
    expected: int
    paid: int
    compensated: int = 0  # settled by earlier disputes (paid or being paid)
    under_review: int = 0  # reserved by disputes waiting for ops approval
    detail: dict = field(default_factory=dict)
    anomalies: list[str] = field(default_factory=list)

    @property
    def gap(self) -> int:
        """What the export says is still missing, before earlier disputes."""
        return self.expected - self.paid

    @property
    def owed(self) -> int:
        return self.expected - self.paid - self.compensated - self.under_review

    def to_dict(self) -> dict:
        return {"key": self.key, "kind": self.kind, "trip_id": self.trip_id, "expected": self.expected,
                "paid": self.paid, "compensated": self.compensated, "under_review": self.under_review,
                "owed": self.owed, "detail": self.detail, "anomalies": self.anomalies}


@dataclass
class DayAnalysis:
    rider_id: str
    day: date
    items: list[Item]
    completed_trips: int
    has_data: bool

    def item(self, key: str) -> Item | None:
        return next((i for i in self.items if i.key == key), None)

    def trip_item(self, trip_id: str) -> Item | None:
        return self.item(f"trip:{trip_id}")

    def penalty_items(self) -> list[Item]:
        return [i for i in self.items if i.kind == "penalty"]

    def incentive_item(self) -> Item:
        return self.item(incentive_key(self.rider_id, self.day))  # always present

    @property
    def net_owed(self) -> int:
        return sum(i.owed for i in self.items)

    @property
    def expected_total(self) -> int:
        return sum(i.expected for i in self.items)

    @property
    def paid_total(self) -> int:
        return sum(i.paid for i in self.items)

    def to_dict(self) -> dict:
        return {"rider_id": self.rider_id, "day": self.day.isoformat(), "completed_trips": self.completed_trips,
                "expected_total": self.expected_total, "paid_total": self.paid_total, "net_owed": self.net_owed,
                "has_data": self.has_data,
                # keep the audit payload readable: only items that are off, plus totals
                "items_off": [i.to_dict() for i in self.items if i.owed != 0 or i.compensated or i.under_review]}


def incentive_key(rider_id: str, day: date) -> str:
    return f"incentive:{rider_id}:{day.isoformat()}"


def analyze_day(rider_id: str, day: date, trips: list[Trip], lines: list[PayoutLine],
                compensations: dict[str, tuple[int, int]] | None = None) -> DayAnalysis:
    """trips: this rider's trips on this IST day; lines: this rider's payout lines for this date.
    compensations: item_key -> (settled_amount, pending_review_amount) from earlier disputes."""
    comp = compensations or {}
    trip_paid: dict[str, int] = defaultdict(int)
    trip_line_count: dict[str, int] = defaultdict(int)
    pen_paid: dict[str, int] = defaultdict(int)
    pen_line_count: dict[str, int] = defaultdict(int)
    incentive_paid = 0
    for ln in lines:
        if ln.line_type == "trip" and ln.trip_id:
            trip_paid[ln.trip_id] += ln.amount
            trip_line_count[ln.trip_id] += 1
        elif ln.line_type == "cancellation_penalty" and ln.trip_id:
            pen_paid[ln.trip_id] += ln.amount
            pen_line_count[ln.trip_id] += 1
        elif ln.line_type == "daily_incentive":
            incentive_paid += ln.amount

    items: list[Item] = []
    seen_trips = set()
    completed = 0
    for t in sorted(trips, key=lambda x: x.started_at):
        seen_trips.add(t.trip_id)
        anomalies = list(t.anomalies)
        base_detail = {"status": t.status, "distance_km": str(t.distance_km), "surge": str(t.surge),
                       "started_at_utc": t.started_at.isoformat(), "ist_date": t.ist_date.isoformat()}
        if t.status == "completed":
            completed += 1
            bd = policy.trip_fare_breakdown(t.distance_km, t.surge)
            items.append(Item(f"trip:{t.trip_id}", "trip", t.trip_id, bd["total"], trip_paid.get(t.trip_id, 0),
                              detail={**base_detail, "fare": bd, "paid_lines": trip_line_count.get(t.trip_id, 0)},
                              anomalies=anomalies))
        else:
            items.append(Item(f"trip:{t.trip_id}", "trip", t.trip_id, 0, trip_paid.get(t.trip_id, 0),
                              detail={**base_detail, "paid_lines": trip_line_count.get(t.trip_id, 0)},
                              anomalies=anomalies))
        expected_pen = policy.RIDER_CANCEL_PENALTY if t.status == "cancelled_by_rider" else 0
        if expected_pen or t.trip_id in pen_paid:
            items.append(Item(f"penalty:{t.trip_id}", "penalty", t.trip_id, expected_pen, pen_paid.get(t.trip_id, 0),
                              detail={**base_detail, "penalty_lines": pen_line_count.get(t.trip_id, 0)},
                              anomalies=anomalies))

    # Lines pointing at trips we have no record of for this rider/day: can't verify, never auto-pay.
    for tid in set(trip_paid) - seen_trips:
        items.append(Item(f"trip:{tid}", "trip", tid, trip_paid[tid], trip_paid[tid],
                          detail={"paid_lines": trip_line_count[tid]}, anomalies=["line_without_trip_record"]))
    for tid in set(pen_paid) - seen_trips:
        items.append(Item(f"penalty:{tid}", "penalty", tid, pen_paid[tid], pen_paid[tid],
                          detail={"penalty_lines": pen_line_count[tid]}, anomalies=["line_without_trip_record"]))

    exp_inc = policy.INCENTIVE_AMOUNT if completed >= policy.INCENTIVE_MIN_TRIPS else 0
    items.append(Item(incentive_key(rider_id, day), "incentive", None, exp_inc, incentive_paid,
                      detail={"completed_trips": completed, "threshold": policy.INCENTIVE_MIN_TRIPS}))

    for it in items:
        settled, pending = comp.get(it.key, (0, 0))
        it.compensated, it.under_review = settled, pending
    return DayAnalysis(rider_id, day, items, completed, has_data=bool(trips or lines))
