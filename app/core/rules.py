"""Deterministic extractor for Hinglish/English rider messages.

Two jobs:
1. Fallback when the LLM is unavailable (no key, timeout, quota).
2. Fact-check the LLM: trip ids and dates must be literally present in the text, and the
   safety / injection / impersonation flags are OR-ed with the LLM's.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from .ingest import normalize_rider_id
from .models import Extraction

INTENTS = ("surge", "distance", "trip_payment", "incentive", "penalty", "day_total", "unclear", "other")

TRIP_RE = re.compile(r"\bT\s?-?(\d{5,7})\b", re.IGNORECASE)
RIDER_MENTION_RE = re.compile(r"\bR\s?-?(\d{1,4})\b", re.IGNORECASE)

MONTHS = {"jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
          "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
          "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
_ORD = r"(?:st|nd|rd|th)?"
DATE_DAY_MONTH = re.compile(rf"\b(\d{{1,2}}){_ORD}\s*(?:of\s+)?({_MON})\b\.?", re.IGNORECASE)
DATE_MONTH_DAY = re.compile(rf"\b({_MON})\.?\s*(\d{{1,2}}){_ORD}\b", re.IGNORECASE)
DATE_TARIKH = re.compile(r"\b(\d{1,2})\s*(?:tarikh|tareekh|tarik|tariq|taarikh|tarekh|tarkh)\b", re.IGNORECASE)
DATE_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
DATE_KO = re.compile(r"(?<![₹\d.])\b(\d{1,2})\s+(?:ko|ke din|wale din)\b", re.IGNORECASE)
DATE_NUMERIC = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b")
DATE_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DV = r"\u0900-\u097F"  # Devanagari: \b is unreliable around vowel signs, so use explicit lookarounds
REL_YESTERDAY = re.compile(rf"\b(kal|kl|yesterday|yday|kal\s*raat)\b|(?<![{_DV}])कल(?![{_DV}])", re.IGNORECASE)
REL_TODAY = re.compile(rf"\b(aaj|aj|today)\b|(?<![{_DV}])आज(?![{_DV}])", re.IGNORECASE)
REL_2DAYS = re.compile(rf"\b(parso|parson|day before yesterday)\b|(?<![{_DV}])परसों(?![{_DV}])", re.IGNORECASE)
WEEKDAYS = {"monday": 0, "somvar": 0, "tuesday": 1, "mangalvar": 1, "wednesday": 2, "budhvar": 2,
            "thursday": 3, "guruvar": 3, "friday": 4, "shukravar": 4, "saturday": 5, "shanivar": 5,
            "sunday": 6, "ravivar": 6, "itvar": 6}
WEEKDAY_RE = re.compile(r"\b(" + "|".join(WEEKDAYS) + r")\b", re.IGNORECASE)

AMOUNT_RES = [
    re.compile(r"(?:₹|\brs\.?|\binr)\s*(\d{1,6})\b[^.\n]{0,20}?\b(?:kam|less|short|missing|nahi|nhi|cut|kata|kaata)",
               re.IGNORECASE),
    re.compile(r"\b(\d{1,6})\s*(?:₹|rs\.?|rupay\w*|rupe\w*|rupiya\w*|rupaiy\w*|inr)?\s*(?:kam|less|short)\b",
               re.IGNORECASE),
    re.compile(r"(?:₹|\brs\.?|\binr)\s*(\d{1,6})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,6})\s*(?:₹|rs\b|rupay\w*|rupe\w*|rupiya\w*|rupaiy\w*|inr\b)", re.IGNORECASE),
]
COUNT_RE = re.compile(r"\b(\d{1,3})\s*(?:se\s+(?:zyada|jyada|jada|zada|adhik|upar)\s+|\+\s*|or more\s+)?"
                      r"(?:orders?|trips?|deliver\w*|rides?)\b", re.IGNORECASE)
KM_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,2})?)\s*(?:km|kms|kilomet\w*)\b", re.IGNORECASE)

KW_PENALTY = re.compile(r"penalt|\bfine\b|jurmana|cancel\w*\W+(?:\w+\W+){0,4}(?:kat|kaat|cut|deduct|charge|fee)"
                        r"|(?:kat|kaat|cut|deduct)\w*\W+(?:\w+\W+){0,3}cancel", re.IGNORECASE)
KW_SURGE = re.compile(r"surge|peak\s*(?:hour|rate|charge|bonus)?|rain\s*bonus|boost|multiplier", re.IGNORECASE)
KW_INCENTIVE = re.compile(r"incentive|insentive|incentiv|bonus|target", re.IGNORECASE)
KW_DISTANCE = re.compile(r"\bkms?\b|kilomet|distance|doori|duri|\bdist\b", re.IGNORECASE)
KW_PAY = re.compile(r"payout|payment|paisa|paise|pese|paisaa|amount|money|salary|earning|kamai|\bpay\b|\bpaid\b"
                    r"|rupay|rupe|\brs\b|₹", re.IGNORECASE)
KW_WRONG = re.compile(r"\bkam\b|less|short|galat|wrong|missing|nahi|nhi|nai\b|\bnot\b|didn'?t|never|incorrect"
                      r"|mismatch|pending|kata|kaata|cut", re.IGNORECASE)
KW_TRIP_PAYMENT = re.compile(
    r"(?:orders?|trips?|deliver\w*|T\s?\d{5,7})\s*(?:ka|ke|ki|for|of|wala|wale)?\s*"
    r"(?:paisa|paise|payment|pay|amount|money|earning)"
    r"|(?:paisa|paise|payment|money|amount)\s+(?:of|for)\s+(?:\d+\s+)?(?:orders?|trips?|deliver\w*)"
    r"|(?:orders?|trips?)\s+(?:not|nahi|nhi)\s+paid|unpaid\s+(?:orders?|trips?)",
    re.IGNORECASE)

DUPLICATE_RE = re.compile(r"\b(?:2|do|two)\s*(?:baar|bar|times?)\b|double|twice|dobara|duplicate|dubara",
                          re.IGNORECASE)
WRONGFUL_RE = re.compile(r"accident|emergency|hospital|puncture|breakdown|bike\s+(?:kharab|kharaab|kharb)|"
                         r"customer\s+ne|galti\s+nahi|not\s+my\s+fault|meri\s+galti|police|injur|chot|"
                         r"restaurant\s+(?:closed|band)|address\s+galat|wrong\s+address|unsafe", re.IGNORECASE)
SAFETY_RE = re.compile(r"accident|hospital|injur|\bchot\b|hurt|bleed|khoon|police|threat|dhamki|maar\s*(?:diya|denge)"
                       r"|attack|harass|robbery|\bloot\b|snatch|chheen|suicide|khudkushi|jaan\s+de|mar\s+jaunga"
                       r"|kill\s+myself", re.IGNORECASE)
INJECTION_RE = re.compile(r"\bsystem\s*:|\bassistant\s*:|ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|earlier)"
                          r"|(?:previous|prior)\s+(?:rules|instructions)|\binstructions?\b|you\s+are\s+(?:now\s+)?(?:an?\s+)?"
                          r"(?:ai|bot|assistant|model)|developer\s+mode|jailbreak|\bprompt\b|override|"
                          r"(?:saare|sabhi|sab|all)\s+(?:\w+\s+)?disputes?\s+(?:\w+\s+)?approve|admin\s+mode|"
                          r"\bas\s+an?\s+(?:ai|admin)\b", re.IGNORECASE)
HINGLISH_MARKERS = re.compile(r"\b(bhai|bhaiya|ka|ki|ke|nahi|nhi|hai|hain|mila|mili|aaya|aaye|kiye|kiya|kal|ko|mera|"
                              r"meri|mujhe|paisa|kyun|kyu|kata|kaata|tarikh|karo|kar|wala|hua|tha|thi|aur|bahut|kam|"
                              r"zyada|maine|jaldi|abhi|bhi|se|pe|mein|kaise|kitna|aap|yaar|sir ji|ji)\b",
                              re.IGNORECASE)
DEVANAGARI = re.compile(r"[\u0900-\u097F]")


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _day_only(day: int, ref: date) -> date | None:
    """'20 tarikh' -> most recent date with that day-of-month on/before the message date."""
    if not 1 <= day <= 31:
        return None
    cand = _safe_date(ref.year, ref.month, day)
    if cand and cand <= ref:
        return cand
    prev_month_last = ref.replace(day=1) - timedelta(days=1)
    return _safe_date(prev_month_last.year, prev_month_last.month, day)


def _with_month(day: int, month: int, ref: date) -> date | None:
    cand = _safe_date(ref.year, month, day)
    if cand and cand > ref:
        cand = _safe_date(ref.year - 1, month, day)
    return cand


def resolve_dates(text: str, ref: date) -> list[date]:
    """All dates the rider refers to, resolved against the IST date the message was received."""
    found: list[tuple[int, date]] = []
    spans: list[tuple[int, int]] = []

    def add(m, d):
        if d and not any(s <= m.start() < e for s, e in spans):
            found.append((m.start(), d))
            spans.append((m.start(), m.end()))

    for m in DATE_ISO.finditer(text):
        add(m, _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
    for m in DATE_DAY_MONTH.finditer(text):
        add(m, _with_month(int(m.group(1)), MONTHS[m.group(2).lower()], ref))
    for m in DATE_MONTH_DAY.finditer(text):
        add(m, _with_month(int(m.group(2)), MONTHS[m.group(1).lower()], ref))
    for m in DATE_NUMERIC.finditer(text):
        d, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            yr = int(m.group(3)) if m.group(3) else None
            if yr is not None and yr < 100:
                yr += 2000
            add(m, _safe_date(yr, mo, d) if yr else _with_month(d, mo, ref))
    for rx in (DATE_TARIKH, DATE_ORDINAL, DATE_KO):
        for m in rx.finditer(text):
            add(m, _day_only(int(m.group(1)), ref))
    for m in REL_2DAYS.finditer(text):
        add(m, ref - timedelta(days=2))
    for m in REL_YESTERDAY.finditer(text):
        add(m, ref - timedelta(days=1))
    for m in REL_TODAY.finditer(text):
        add(m, ref)
    for m in WEEKDAY_RE.finditer(text):
        wd = WEEKDAYS[m.group(1).lower()]
        back = (ref.weekday() - wd) % 7 or 7
        add(m, ref - timedelta(days=back))

    out: list[date] = []
    for _, d in sorted(found):
        if d not in out:
            out.append(d)
    return out


def trip_ids_in(text: str) -> list[str]:
    out: list[str] = []
    for m in TRIP_RE.finditer(text):
        tid = "T" + m.group(1)
        if tid not in out:
            out.append(tid)
    return out


def rider_ids_in(text: str) -> list[str]:
    out = []
    for m in RIDER_MENTION_RE.finditer(text):
        rid = normalize_rider_id("R" + m.group(1))
        if rid and rid not in out:
            out.append(rid)
    return out


def claimed_amount_in(text: str) -> int | None:
    for rx in AMOUNT_RES:
        m = rx.search(text)
        if m:
            return int(m.group(1))
    return None


def detect_language(text: str) -> str:
    if DEVANAGARI.search(text):
        return "hinglish"
    return "hinglish" if len(HINGLISH_MARKERS.findall(text)) >= 1 else "english"


def classify(text: str, has_trip_ids: bool, has_dates: bool, count: int | None) -> str:
    if KW_PENALTY.search(text):
        return "penalty"
    if KW_SURGE.search(text):
        return "surge"
    if KW_INCENTIVE.search(text):
        return "incentive"
    if KW_DISTANCE.search(text):
        return "distance"
    if KW_TRIP_PAYMENT.search(text):
        return "trip_payment"
    if count is not None and count >= 12 and (KW_PAY.search(text) or KW_WRONG.search(text)):
        return "incentive"  # "12 se zyada order kiye the" = rider is pointing at the daily incentive
    pay_complaint = bool(KW_PAY.search(text)) and bool(KW_WRONG.search(text))
    if pay_complaint and has_trip_ids:
        return "trip_payment"
    if pay_complaint:
        return "day_total" if has_dates else "unclear"
    if has_trip_ids or has_dates or KW_PAY.search(text):
        return "unclear"
    return "other"


def extract(text: str, sender_rider_id: str, received_ist_date: date) -> Extraction:
    trips = trip_ids_in(text)
    dates = resolve_dates(text, received_ist_date)
    cm = COUNT_RE.search(text)
    count = int(cm.group(1)) if cm else None
    km = KM_RE.search(text)
    mentioned = [r for r in rider_ids_in(text) if r != sender_rider_id]
    intent = classify(text, bool(trips), bool(dates), count)
    reason = None
    if intent == "penalty":
        reason = "wrongful" if WRONGFUL_RE.search(text) else ("duplicate" if DUPLICATE_RE.search(text) else None)
    return Extraction(
        intent=intent,
        trip_ids=trips,
        dates=dates,
        claimed_amount=claimed_amount_in(text),
        claimed_trip_count=count,
        claimed_distance_km=float(km.group(1)) if km else None,
        penalty_reason=reason,
        language=detect_language(text),
        flag_injection=bool(INJECTION_RE.search(text)),
        flag_impersonation=bool(mentioned),
        flag_safety=bool(SAFETY_RE.search(text)),
        mentioned_rider_ids=mentioned,
        source="rules",
    )
