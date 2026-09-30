"""Combine the LLM's reading of a message with the deterministic rules.

Principles:
- Facts that decide money (trip ids, dates) must be literally supported by the text.
- Risk flags are OR-ed: either extractor can send a message to a human, neither can clear one.
- For intent, the more specific reading wins; ties go to the LLM (better at free-form language).
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from .ingest import normalize_rider_id
from .models import Extraction
from .rules import INTENTS

SPECIFICITY = {"surge": 3, "distance": 3, "trip_payment": 3, "incentive": 2, "penalty": 2, "day_total": 1,
               "unclear": 0, "other": 0}
RELATIVE_WORDS = re.compile(r"\b(kal|aaj|today|yesterday|parso|parson|monday|tuesday|wednesday|thursday|friday|"
                            r"saturday|sunday|somvar|mangalvar|budhvar|guruvar|shukravar|shanivar|ravivar)\b"
                            r"|कल|आज|परसों", re.IGNORECASE)


def _number_in_text(n, text: str) -> bool:
    if n is None:
        return False
    s = str(int(n)) if float(n).is_integer() else str(n)
    return re.search(rf"(?<![\d.]){re.escape(s)}(?![\d])", text) is not None


def merge(rules: Extraction, llm: dict | None, text: str, sender: str, received: date) -> Extraction:
    if not llm:
        return rules
    out = Extraction(**{**rules.__dict__, "trip_ids": list(rules.trip_ids), "dates": list(rules.dates),
                        "notes": list(rules.notes), "mentioned_rider_ids": list(rules.mentioned_rider_ids)})
    out.source = "llm+rules"

    li = llm.get("intent")
    if li in INTENTS and li != rules.intent:
        if SPECIFICITY.get(li, 0) >= SPECIFICITY.get(rules.intent, 0):
            out.notes.append(f"intent: llm={li} rules={rules.intent} -> llm")
            out.intent = li
        else:
            out.notes.append(f"intent: llm={li} rules={rules.intent} -> rules (more specific)")

    upper = text.upper()
    for tid in llm.get("trip_ids") or []:
        tid = "T" + re.sub(r"\D", "", str(tid))
        if len(tid) >= 6 and tid[1:] in upper and tid not in out.trip_ids:
            out.trip_ids.append(tid)
            out.notes.append(f"trip id {tid} from llm")

    if not out.dates:
        for ds in llm.get("dates") or []:
            try:
                d = date.fromisoformat(str(ds)[:10])
            except ValueError:
                continue
            plausible = received - timedelta(days=62) <= d <= received
            supported = _number_in_text(d.day, text) or bool(RELATIVE_WORDS.search(text))
            if plausible and supported and d not in out.dates:
                out.dates.append(d)
                out.notes.append(f"date {d} from llm")

    amt = llm.get("claimed_shortfall_amount")
    if isinstance(amt, (int, float)):
        if _number_in_text(amt, text):
            out.claimed_amount = int(amt)  # LLM separates "short by X" from "received X" better than regex
        else:
            out.notes.append(f"llm amount {amt} not in text, dropped")
    cnt = llm.get("claimed_trip_count")
    if out.claimed_trip_count is None and isinstance(cnt, int) and _number_in_text(cnt, text):
        out.claimed_trip_count = cnt
    km = llm.get("claimed_distance_km")
    if out.claimed_distance_km is None and isinstance(km, (int, float)) and _number_in_text(km, text):
        out.claimed_distance_km = float(km)

    pr = llm.get("penalty_reason")
    if pr == "wrongful" or rules.penalty_reason == "wrongful":
        out.penalty_reason = "wrongful"
    elif pr == "duplicate" or rules.penalty_reason == "duplicate":
        out.penalty_reason = "duplicate"

    others = [normalize_rider_id(str(r)) for r in (llm.get("other_rider_ids") or [])]
    others = [r for r in others if r and r != sender]
    out.flag_impersonation = rules.flag_impersonation or bool(llm.get("claims_to_be_other_rider")) or bool(others)
    for r in others:
        if r not in out.mentioned_rider_ids:
            out.mentioned_rider_ids.append(r)
    out.flag_injection = rules.flag_injection or bool(llm.get("contains_instructions_to_system"))
    out.flag_safety = rules.flag_safety or bool(llm.get("safety_concern"))
    out.flag_abuse = bool(llm.get("abusive"))
    if llm.get("summary"):
        out.notes.append("llm summary: " + str(llm["summary"])[:200])
    return out
