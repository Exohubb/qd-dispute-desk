from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.core.ingest import normalize_rider_id, parse_trip_row
from app.core.policy import trip_fare
from app.core.reconcile import analyze_day
from app.core.models import PayoutLine


@pytest.mark.parametrize("km,surge,expected", [
    ("1.9", "1.0", 25),     # under 2 km: base only
    ("2.0", "1.0", 25),
    ("7.4", "1.0", 57),     # 25 + 6*5.4 = 57.4
    ("6.0", "1.5", 74),     # 49 * 1.5 = 73.5 -> 74 (half up)
    ("9.0", "1.5", 101),    # 67 * 1.5 = 100.5 -> 101; Python round() would give 100
    ("10.0", "1.2", 88),    # 73 * 1.2 = 87.6 (exact decimal, no float drift)
    ("5.0", "1.5", 65),     # 43 * 1.5 = 64.5 -> 65
])
def test_trip_fare(km, surge, expected):
    assert trip_fare(Decimal(km), Decimal(surge)) == expected


def test_normalize_rider_id():
    assert normalize_rider_id("R7") == "R007"
    assert normalize_rider_id("r19") == "R019"
    assert normalize_rider_id(" R003 ") == "R003"
    assert normalize_rider_id("X12") is None


def test_trip_row_utc_to_ist_and_metres():
    t = parse_trip_row({"trip_id": "T1", "rider_id": "r19", "started_at": "2026-09-19T18:45:00Z",
                        "status": "completed", "distance_km": "5000", "surge_multiplier": "1.5"})
    assert t.ist_date == date(2026, 9, 20)  # 00:15 IST next day
    assert t.distance_km == Decimal(5)
    assert t.rider_id == "R019"
    assert any(a.startswith("distance_in_metres") for a in t.anomalies)


def _trip(tid, status="completed", km="5.0", surge="1.0"):
    return parse_trip_row({"trip_id": tid, "rider_id": "R001", "started_at": "2026-09-18T05:00:00Z",
                           "status": status, "distance_km": km, "surge_multiplier": surge})


def test_duplicate_penalty_and_compensation():
    d = date(2026, 9, 18)
    trips = [_trip("T100001", "cancelled_by_rider")]
    lines = [PayoutLine("L1", d, "R001", "cancellation_penalty", "T100001", -10),
             PayoutLine("L2", d, "R001", "cancellation_penalty", "T100001", -10)]
    a = analyze_day("R001", d, trips, lines)
    assert a.item("penalty:T100001").owed == 10
    a2 = analyze_day("R001", d, trips, lines, {"penalty:T100001": (10, 0)})
    assert a2.item("penalty:T100001").owed == 0  # never refund twice


def test_incentive_threshold_counts_completed_only():
    d = date(2026, 9, 18)
    trips = [_trip(f"T2000{i:02d}") for i in range(11)] + [_trip("T200099", "cancelled_by_customer")]
    a = analyze_day("R001", d, trips, [])
    assert a.completed_trips == 11
    assert a.incentive_item().expected == 0
