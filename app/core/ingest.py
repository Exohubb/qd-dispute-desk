"""Parse and normalise the ops exports. Pure functions; the DB loader and tests both use them.

Known quirks in the exports (found by profiling, see README):
- trips.started_at is UTC; policy "day" is the IST calendar day.
- some rider ids are malformed ("R7", "r19") -> canonical "R007".
- some distances are in metres (e.g. 7400) -> any value >= 100 is treated as metres.
- a few trip rows are exact duplicates -> kept once. Conflicting duplicates are kept
  once and flagged so any dispute touching them goes to a human.
"""
from __future__ import annotations

import csv
import os
import re
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

from .models import IST, PayoutLine, Rider, Trip

_RIDER_RE = re.compile(r"^\s*R\s*0*(\d{1,6})\s*$", re.IGNORECASE)
METRES_THRESHOLD = Decimal(100)


def normalize_rider_id(raw: str) -> str | None:
    m = _RIDER_RE.match(raw or "")
    if not m:
        return None
    return "R%03d" % int(m.group(1))


def parse_trip_row(row: dict) -> Trip:
    anomalies: list[str] = []
    raw_rider = row["rider_id"]
    rider = normalize_rider_id(raw_rider)
    if rider is None:
        raise ValueError(f"bad rider id {raw_rider!r}")
    if rider != raw_rider:
        anomalies.append(f"rider_id_normalized:{raw_rider}")
    dist = Decimal(row["distance_km"].strip())
    if dist >= METRES_THRESHOLD:
        anomalies.append(f"distance_in_metres:{row['distance_km']}")
        dist = dist / 1000
    started = datetime.fromisoformat(row["started_at"].strip().replace("Z", "+00:00"))
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return Trip(
        trip_id=row["trip_id"].strip().upper(),
        rider_id=rider,
        started_at=started.astimezone(timezone.utc),
        ist_date=started.astimezone(IST).date(),
        status=row["status"].strip(),
        distance_km=dist,
        surge=Decimal(row["surge_multiplier"].strip() or "1.0"),
        anomalies=tuple(anomalies),
    )


def load_trips(path: str) -> tuple[list[Trip], dict]:
    trips: dict[str, Trip] = {}
    report = {"rows": 0, "exact_duplicates": 0, "conflicting_duplicates": [], "normalized_rider_ids": 0,
              "metre_distances": 0}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            report["rows"] += 1
            t = parse_trip_row(row)
            report["normalized_rider_ids"] += any(a.startswith("rider_id_normalized") for a in t.anomalies)
            report["metre_distances"] += any(a.startswith("distance_in_metres") for a in t.anomalies)
            prev = trips.get(t.trip_id)
            if prev is None:
                trips[t.trip_id] = t
            elif replace(prev, anomalies=()) == replace(t, anomalies=()):
                report["exact_duplicates"] += 1
            else:
                report["conflicting_duplicates"].append(t.trip_id)
                trips[t.trip_id] = replace(prev, anomalies=prev.anomalies + ("conflicting_duplicate_row",))
    return list(trips.values()), report


def load_payout_lines(path: str) -> list[PayoutLine]:
    out = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            out.append(PayoutLine(
                line_id=row["line_id"].strip(),
                payout_date=date.fromisoformat(row["payout_date"].strip()),
                rider_id=normalize_rider_id(row["rider_id"]) or row["rider_id"].strip(),
                line_type=row["line_type"].strip(),
                trip_id=(row["trip_id"] or "").strip().upper() or None,
                amount=int(row["amount"]),
            ))
    return out


def load_riders(path: str) -> list[Rider]:
    with open(path, newline="") as f:
        return [Rider(normalize_rider_id(r["rider_id"]) or r["rider_id"], r["name"].strip(), r["city"].strip())
                for r in csv.DictReader(f)]


def load_all(data_dir: str):
    riders = load_riders(os.path.join(data_dir, "riders.csv"))
    trips, report = load_trips(os.path.join(data_dir, "trips.csv"))
    lines = load_payout_lines(os.path.join(data_dir, "payout_lines.csv"))
    return riders, trips, lines, report
