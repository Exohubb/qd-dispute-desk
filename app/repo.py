"""Postgres implementation of core.decide.Repo. Always used inside the per-rider transaction."""
from __future__ import annotations

from datetime import date

from .core.models import PayoutLine, Rider, Trip


def _trip(r: dict) -> Trip:
    return Trip(r["trip_id"], r["rider_id"], r["started_at"], r["ist_date"], r["status"], r["distance_km"],
                r["surge"], tuple(r["anomalies"] or ()))


class PgRepo:
    def __init__(self, conn, data_meta: dict):
        self.conn = conn
        self._range = (date.fromisoformat(data_meta["first_day"]), date.fromisoformat(data_meta["last_complete_day"]))

    def get_rider(self, rider_id: str) -> Rider | None:
        r = self.conn.execute("SELECT rider_id, name, city FROM riders WHERE rider_id = %s", (rider_id,)).fetchone()
        return Rider(r["rider_id"], r["name"], r["city"]) if r else None

    def get_trip(self, trip_id: str) -> Trip | None:
        r = self.conn.execute("SELECT * FROM trips WHERE trip_id = %s", (trip_id,)).fetchone()
        return _trip(r) if r else None

    def trips_on(self, rider_id: str, day: date) -> list[Trip]:
        rows = self.conn.execute("SELECT * FROM trips WHERE rider_id = %s AND ist_date = %s ORDER BY started_at",
                                 (rider_id, day)).fetchall()
        return [_trip(r) for r in rows]

    def lines_on(self, rider_id: str, day: date) -> list[PayoutLine]:
        rows = self.conn.execute("SELECT * FROM payout_lines WHERE rider_id = %s AND payout_date = %s ORDER BY line_id",
                                 (rider_id, day)).fetchall()
        return [PayoutLine(r["line_id"], r["payout_date"], r["rider_id"], r["line_type"], r["trip_id"], r["amount"])
                for r in rows]

    def compensations(self, rider_id: str) -> dict[str, tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT item_key, COALESCE(SUM(amount) FILTER (WHERE status = 'settled'), 0) AS settled, "
            "COALESCE(SUM(amount) FILTER (WHERE status = 'pending'), 0) AS pending "
            "FROM claims WHERE rider_id = %s AND status <> 'released' GROUP BY item_key", (rider_id,)).fetchall()
        return {r["item_key"]: (int(r["settled"]), int(r["pending"])) for r in rows}

    def autopays_on(self, rider_id: str, day: date) -> int:
        r = self.conn.execute("SELECT count(*) AS n FROM disputes WHERE rider_id = %s AND received_ist_date = %s "
                              "AND autopay", (rider_id, day)).fetchone()
        return int(r["n"])

    def data_range(self) -> tuple[date, date]:
        return self._range
