"""Payout policy from docs/policy.md, in exact integer/Decimal arithmetic."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

BASE_FARE = Decimal(25)
PER_KM = Decimal(6)
FREE_KM = Decimal(2)
INCENTIVE_MIN_TRIPS = 12
INCENTIVE_AMOUNT = 150
RIDER_CANCEL_PENALTY = -10


def trip_fare_breakdown(distance_km: Decimal, surge: Decimal) -> dict:
    extra_km = max(Decimal(0), Decimal(distance_km) - FREE_KM)
    before_surge = BASE_FARE + PER_KM * extra_km
    exact = before_surge * Decimal(surge)
    # "Round each trip to the nearest rupee, 0.5 rounds up" - not Python's banker's round().
    total = int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return {"base": int(BASE_FARE), "extra_km": str(extra_km), "distance_part": str(PER_KM * extra_km),
            "before_surge": str(before_surge), "surge": str(surge), "exact": str(exact), "total": total}


def trip_fare(distance_km: Decimal, surge: Decimal) -> int:
    return trip_fare_breakdown(distance_km, surge)["total"]
