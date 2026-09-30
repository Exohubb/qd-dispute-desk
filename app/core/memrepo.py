"""In-memory Repo over the CSV exports. Used by unit tests and the offline eval; the service uses PgRepo."""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from .decide import Decision
from .ingest import load_all
from .models import PayoutLine, Rider, Trip
from .pipeline import complete_data_range


class MemoryRepo:
    def __init__(self, data_dir: str):
        riders, trips, lines, self.report = load_all(data_dir)
        self.riders = {r.rider_id: r for r in riders}
        self.trips = {t.trip_id: t for t in trips}
        self._trips_by = defaultdict(list)
        for t in trips:
            self._trips_by[(t.rider_id, t.ist_date)].append(t)
        self._lines_by = defaultdict(list)
        for ln in lines:
            self._lines_by[(ln.rider_id, ln.payout_date)].append(ln)
        self._range = complete_data_range([t.ist_date for t in trips])
        self.claims: dict[str, list] = defaultdict(list)  # rider -> [(key, amount, status)]
        self.autopays: dict[tuple[str, date], int] = defaultdict(int)

    def get_rider(self, rider_id: str) -> Rider | None:
        return self.riders.get(rider_id)

    def get_trip(self, trip_id: str) -> Trip | None:
        return self.trips.get(trip_id)

    def trips_on(self, rider_id: str, day: date) -> list[Trip]:
        return list(self._trips_by.get((rider_id, day), []))

    def lines_on(self, rider_id: str, day: date) -> list[PayoutLine]:
        return list(self._lines_by.get((rider_id, day), []))

    def compensations(self, rider_id: str) -> dict[str, tuple[int, int]]:
        out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for key, amount, status in self.claims[rider_id]:
            out[key][0 if status == "settled" else 1] += amount
        return {k: (v[0], v[1]) for k, v in out.items()}

    def autopays_on(self, rider_id: str, day: date) -> int:
        return self.autopays[(rider_id, day)]

    def data_range(self) -> tuple[date, date]:
        return self._range

    def record(self, rider_id: str, day: date, d: Decision) -> None:
        if d.outcome in ("pay", "needs_approval"):
            status = "settled" if d.outcome == "pay" else "pending"
            for it in d.items:
                self.claims[rider_id].append((it["key"], it["amount"], status))
        if d.outcome == "pay":
            self.autopays[(rider_id, day)] += 1
