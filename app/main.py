from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import worker
from .config import settings
from .core.models import IST
from .db import init_db, open_pool, pool
from .llm import gemini
from .ops import router as ops_router
from .service import Busy, handle_message

logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")
state = {"ready": False, "data": None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    for attempt in range(30):
        try:
            open_pool()
            state["data"] = init_db()
            break
        except Exception as e:  # noqa: BLE001 - DB may still be starting
            log.warning("db not ready (%s), retrying", e)
            time.sleep(2)
    else:
        raise RuntimeError("database never became ready")
    worker.start()
    state["ready"] = True
    log.info("ready: llm=%s model=%s autopay=%s max=%s", gemini.enabled, settings.gemini_model,
             settings.autopay_enabled, settings.autopay_max_amount)
    if not settings.ops_api_key:
        log.warning("OPS_API_KEY is empty: ops endpoints are disabled")
    yield
    worker.stop()
    pool.close()


app = FastAPI(title="QuickDrop rider payout dispute desk", lifespan=lifespan)
app.include_router(ops_router)


class InboundMessage(BaseModel):
    message_id: str = Field(min_length=1, max_length=200)
    rider_id: str = Field(min_length=1, max_length=40)
    text: str = Field(default="", max_length=4096)
    received_at: datetime


@app.get("/health")
def health():
    if not state["ready"]:
        return JSONResponse({"status": "starting"}, status_code=503)
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
    except Exception:  # noqa: BLE001
        return JSONResponse({"status": "db_unavailable"}, status_code=503)
    return {"status": "ok", "llm": gemini.enabled, "model": settings.gemini_model,
            "autopay_enabled": settings.autopay_enabled, "pending_payouts": worker.pending_count(),
            "data": {k: state["data"][k] for k in ("first_day", "last_complete_day", "trips", "payout_lines")}}


@app.post("/messages")
def post_message(m: InboundMessage):
    received = m.received_at if m.received_at.tzinfo else m.received_at.replace(tzinfo=IST)
    try:
        return handle_message(m.message_id.strip(), m.rider_id, m.text, received)
    except Busy:
        # Another delivery of this message is mid-flight; a non-2xx makes the vendor retry later,
        # by which time the stored response is ready.
        return JSONResponse({"error": "processing"}, status_code=503, headers={"Retry-After": "2"})
