from __future__ import annotations

import hashlib
import json
import logging
import os
import time

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .config import settings
from .core.ingest import load_all
from .core.pipeline import complete_data_range

log = logging.getLogger("db")

pool = ConnectionPool(settings.database_url, min_size=1, max_size=10, open=False,
                      kwargs={"autocommit": True, "row_factory": dict_row})


def open_pool(timeout_s: float = 60) -> None:
    pool.open(wait=True, timeout=timeout_s)


def audit(conn, kind: str, data: dict, dispute_id: int | None = None, message_id: str | None = None) -> None:
    conn.execute("INSERT INTO audit_events (dispute_id, message_id, kind, data) VALUES (%s, %s, %s, %s)",
                 (dispute_id, message_id, kind, Jsonb(json.loads(json.dumps(data, default=str)))))


def _data_hash(data_dir: str) -> str:
    h = hashlib.sha256()
    for name in ("riders.csv", "trips.csv", "payout_lines.csv"):
        with open(os.path.join(data_dir, name), "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def init_db() -> dict:
    """Create schema and (re)load the reference exports if they changed. Safe with concurrent starts."""
    schema = open(os.path.join(os.path.dirname(__file__), "schema.sql")).read()
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(42)")
            conn.execute(schema)
            digest = _data_hash(settings.data_dir)
            row = conn.execute("SELECT value FROM meta WHERE key = 'data'").fetchone()
            if row and row["value"].get("hash") == digest:
                return row["value"]
            t0 = time.monotonic()
            riders, trips, lines, report = load_all(settings.data_dir)
            conn.execute("TRUNCATE riders, trips, payout_lines")
            with conn.cursor() as cur:
                with cur.copy("COPY riders (rider_id, name, city) FROM STDIN") as cp:
                    for r in riders:
                        cp.write_row((r.rider_id, r.name, r.city))
                with cur.copy("COPY trips (trip_id, rider_id, started_at, ist_date, status, distance_km, surge, "
                              "anomalies) FROM STDIN") as cp:
                    for t in trips:
                        cp.write_row((t.trip_id, t.rider_id, t.started_at, t.ist_date, t.status, t.distance_km,
                                      t.surge, list(t.anomalies)))
                with cur.copy("COPY payout_lines (line_id, payout_date, rider_id, line_type, trip_id, amount) "
                              "FROM STDIN") as cp:
                    for ln in lines:
                        cp.write_row((ln.line_id, ln.payout_date, ln.rider_id, ln.line_type, ln.trip_id, ln.amount))
            first, last = complete_data_range([t.ist_date for t in trips])
            value = {"hash": digest, "first_day": first.isoformat(), "last_complete_day": last.isoformat(),
                     "riders": len(riders), "trips": len(trips), "payout_lines": len(lines),
                     "ingest_report": report, "load_ms": int((time.monotonic() - t0) * 1000)}
            conn.execute("INSERT INTO meta (key, value) VALUES ('data', %s) ON CONFLICT (key) DO UPDATE "
                         "SET value = EXCLUDED.value", (Jsonb(value),))
            log.info("loaded exports: %s", {k: v for k, v in value.items() if k != "ingest_report"})
            return value
