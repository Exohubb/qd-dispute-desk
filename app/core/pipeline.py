from __future__ import annotations

import statistics
from collections import Counter
from datetime import date

from . import rules
from .decide import Decision, Message, Policy, Repo, decide
from .merge import merge
from .models import Extraction
from .replies import render


def run(msg: Message, repo: Repo, pol: Policy, llm_result: dict | None = None) -> tuple[Extraction, Decision, str]:
    rules_ext = rules.extract(msg.text, msg.rider_id, msg.received_ist_date)
    ext = merge(rules_ext, llm_result, msg.text, msg.rider_id, msg.received_ist_date)
    dec = decide(msg, ext, repo, pol)
    return ext, dec, render(dec, ext.language)


def complete_data_range(trip_days: list[date]) -> tuple[date, date]:
    """Exports end mid-day (22 Sep has 11 trips vs ~330 on other days). A day whose volume is under
    half the median is treated as not yet settled, so disputes about it go to a human."""
    counts = Counter(trip_days)
    med = statistics.median(counts.values())
    full = sorted(d for d, n in counts.items() if n >= med / 2)
    return full[0], full[-1]
