"""Deterministic dispute decisions. Input: the message, what the rider claims (Extraction),
and read access to trips / payout lines / earlier dispute claims. Output: outcome, amount,
the items being paid, machine-readable reasons, and facts for the reply.

Money invariants (each is enforced here and again by the DB/worker):
  amount == sum of verified positive gaps on the items the rider disputed, net of earlier compensation
  auto-pay only if amount <= AUTOPAY_MAX_AMOUNT, first auto-pay for the rider that IST day,
  no overpayment on the same day that would make the rider's net owed smaller, and autopay enabled
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Protocol

from .models import IST, Extraction, PayoutLine, Rider, Trip
from .reconcile import DayAnalysis, Item, analyze_day

BLOCKING_ANOMALIES = ("conflicting_duplicate_row", "line_without_trip_record")


class Repo(Protocol):
    def get_rider(self, rider_id: str) -> Rider | None: ...
    def get_trip(self, trip_id: str) -> Trip | None: ...
    def trips_on(self, rider_id: str, day: date) -> list[Trip]: ...
    def lines_on(self, rider_id: str, day: date) -> list[PayoutLine]: ...
    def compensations(self, rider_id: str) -> dict[str, tuple[int, int]]: ...
    def autopays_on(self, rider_id: str, day: date) -> int: ...
    def data_range(self) -> tuple[date, date]: ...  # (first day, last complete day) of the exports


@dataclass(frozen=True)
class Policy:
    autopay_enabled: bool = True
    autopay_max_amount: int = 200
    window_days: int = 7


@dataclass
class Message:
    message_id: str
    rider_id: str
    text: str
    received_at: datetime

    @property
    def received_ist_date(self) -> date:
        return self.received_at.astimezone(IST).date()


@dataclass
class Fact:
    code: str
    params: dict = field(default_factory=dict)


@dataclass
class Decision:
    outcome: str  # pay | needs_approval | explain | ask | escalate
    amount: int
    reasons: list[str]
    facts: list[Fact]
    items: list[dict]  # [{key, amount}] claimed by this dispute (paid or reserved)
    autopay: bool
    analysis: dict
    ops_flags: list[str]


def _analyses(repo: Repo, rider_id: str, days: list[date]) -> dict[date, DayAnalysis]:
    comp = repo.compensations(rider_id)
    return {d: analyze_day(rider_id, d, repo.trips_on(rider_id, d), repo.lines_on(rider_id, d), comp) for d in days}


def _trip_fact(item: Item, trip: Trip, intent: str) -> Fact:
    p = {"trip_id": trip.trip_id, "day": trip.ist_date, "expected": item.expected, "paid": item.paid,
         "owed": max(0, item.owed), "km": trip.distance_km, "surge": trip.surge, "status": trip.status,
         "intent": intent, "compensated": item.compensated, "under_review": item.under_review}
    if trip.status != "completed":
        return Fact("trip_not_completed", p)
    if item.gap > 0 and item.owed <= 0:
        return Fact("trip_under_review" if item.under_review else "trip_already_compensated", p)
    if item.owed > 0:
        return Fact("trip_missing" if item.paid == 0 else "trip_underpaid", p)
    return Fact("trip_ok", p)


def decide(msg: Message, ext: Extraction, repo: Repo, pol: Policy) -> Decision:
    reasons: list[str] = []
    facts: list[Fact] = []
    flags: list[str] = []
    rider = msg.rider_id
    today = msg.received_ist_date

    def done(outcome: str, amount: int = 0, items=None, autopay=False, analysis=None) -> Decision:
        return Decision(outcome, amount if outcome in ("pay", "needs_approval") else 0, reasons, facts,
                        items or [], autopay, analysis or {}, flags)

    # 1. Hard stops: identity, manipulation, safety. A human looks at these before anything else.
    if repo.get_rider(rider) is None:
        reasons.append("unknown_rider")
        facts.append(Fact("escalate_generic"))
        return done("escalate")
    if ext.flag_injection:
        reasons.append("instructions_in_message")
        facts.append(Fact("escalate_generic"))
        return done("escalate")
    if ext.flag_impersonation:
        reasons.append("mentions_other_rider:" + ",".join(ext.mentioned_rider_ids))
        facts.append(Fact("escalate_identity"))
        return done("escalate")

    # 2. Resolve which trips / days the rider is talking about.
    own_trips: list[Trip] = []
    for tid in ext.trip_ids:
        t = repo.get_trip(tid)
        if t is None:
            facts.append(Fact("trip_not_found", {"trip_id": tid}))
            reasons.append(f"trip_not_found:{tid}")
        elif t.rider_id != rider:
            facts.append(Fact("trip_not_yours", {"trip_id": tid}))
            reasons.append(f"trip_not_yours:{tid}")
            flags.append("claimed_other_riders_trip")
        else:
            own_trips.append(t)

    days: list[date] = []
    for d in [t.ist_date for t in own_trips] + (ext.dates if not own_trips else []):
        if d not in days:
            days.append(d)
    if own_trips and ext.dates and not set(ext.dates) & {t.ist_date for t in own_trips}:
        flags.append("rider_date_differs_from_trip_date")

    if ext.flag_safety:
        reasons.append("safety_or_distress")
        flags.append("safety")
    if ext.intent == "penalty" and ext.penalty_reason == "wrongful":
        flags.append("penalty_exception_requested")

    if not days:
        if ext.flag_safety:
            facts.append(Fact("escalate_safety"))
            return done("escalate")
        if any(f.code == "trip_not_yours" for f in facts):
            return done("explain")
        if any(f.code == "trip_not_found" for f in facts):
            reasons.append("ask_valid_trip_id")
            return done("ask")
        if ext.intent == "other":
            reasons.append("not_a_payout_query")
            facts.append(Fact("escalate_generic"))
            return done("escalate")
        reasons.append("need_trip_or_date")
        facts.append(Fact("need_details", {"intent": ext.intent}))
        return done("ask")

    # 3. Window and data coverage.
    first_day, last_day = repo.data_range()
    window_start = today - timedelta(days=pol.window_days)
    in_scope: list[date] = []
    for d in days:
        if d > today:
            facts.append(Fact("future_date", {"day": d}))
            reasons.append(f"future_date:{d}")
        elif d < window_start:
            facts.append(Fact("outside_window", {"day": d, "window": pol.window_days}))
            reasons.append(f"outside_window:{d}")
        elif d > last_day or d < first_day:
            facts.append(Fact("no_data_for_day", {"day": d}))
            reasons.append(f"no_data:{d}")
        else:
            in_scope.append(d)
    own_trips = [t for t in own_trips if t.ist_date in in_scope]

    if not in_scope:
        if ext.flag_safety:
            facts.append(Fact("escalate_safety"))
            return done("escalate")
        if any(f.code == "no_data_for_day" for f in facts):
            facts.append(Fact("escalate_generic"))
            return done("escalate")
        if any(f.code == "future_date" for f in facts) and not any(f.code == "outside_window" for f in facts):
            return done("ask")
        return done("explain")

    an = _analyses(repo, rider, in_scope)
    analysis = {d.isoformat(): a.to_dict() for d, a in an.items()}

    # 4. Which items does this claim cover?
    intent = ext.intent
    scope: list[Item] = []
    trip_by_id = {t.trip_id: t for t in own_trips}
    if intent in ("surge", "distance", "trip_payment", "unclear", "other") and own_trips:
        for t in own_trips:
            it = an[t.ist_date].trip_item(t.trip_id)
            scope.append(it)
            facts.append(_trip_fact(it, t, intent))
            # A rider-cancelled trip disputed as "payment" is really about its penalty.
            if t.status != "completed":
                pen = an[t.ist_date].item(f"penalty:{t.trip_id}")
                if pen:
                    scope.append(pen)
    elif intent in ("surge", "distance", "trip_payment"):
        for d in in_scope:
            trip_items = [i for i in an[d].items if i.kind == "trip"]
            bad = [i for i in trip_items if i.gap > 0]
            if not bad:
                facts.append(Fact("day_trips_ok", {"day": d, "count": an[d].completed_trips}))
            for i in bad:
                t = repo.get_trip(i.trip_id)
                scope.append(i)
                facts.append(_trip_fact(i, t, intent) if t else Fact("trip_missing", {"trip_id": i.trip_id}))
            if ext.claimed_trip_count and len([i for i in bad if i.owed > 0]) not in (0, ext.claimed_trip_count):
                flags.append("trip_count_differs_from_claim")
    elif intent == "incentive":
        for d in in_scope:
            it = an[d].incentive_item()
            scope.append(it)
            p = {"day": d, "count": an[d].completed_trips, "threshold": it.detail["threshold"],
                 "claimed_count": ext.claimed_trip_count, "expected": it.expected, "paid": it.paid,
                 "owed": max(0, it.owed)}
            if it.expected == 0:
                facts.append(Fact("incentive_not_eligible", p))
            elif it.owed > 0:
                facts.append(Fact("incentive_missing", p))
            elif it.gap > 0:
                facts.append(Fact("incentive_under_review" if it.under_review else "incentive_already_compensated", p))
            else:
                facts.append(Fact("incentive_paid", p))
    elif intent == "penalty":
        for d in in_scope:
            pens = an[d].penalty_items()
            if own_trips:
                pens = [p for p in pens if p.trip_id in trip_by_id]
            if not pens:
                facts.append(Fact("no_penalty_found", {"day": d}))
            for p in pens:
                scope.append(p)
                params = {"trip_id": p.trip_id, "day": d, "expected": p.expected, "paid": p.paid,
                          "owed": max(0, p.owed), "lines": p.detail.get("penalty_lines"),
                          "status": p.detail.get("status")}
                if p.owed > 0:
                    facts.append(Fact("penalty_duplicate" if p.expected < 0 else "penalty_not_applicable", params))
                elif p.gap > 0:
                    facts.append(Fact("penalty_already_compensated", params))
                else:
                    facts.append(Fact("penalty_ok", params))
    else:  # day_total, or unclear/other with only a date
        for d in in_scope:
            a = an[d]
            day_items = [i for i in a.items if i.gap != 0 or i.compensated or i.under_review]
            scope.extend(a.items)
            owed = sum(max(0, i.owed) for i in a.items)
            facts.append(Fact("day_summary", {"day": d, "expected": a.expected_total, "paid": a.paid_total,
                                              "owed": owed, "count": a.completed_trips}))
            for i in day_items:
                if i.owed > 0:
                    if i.kind == "incentive":
                        facts.append(Fact("incentive_missing", {"day": d, "count": a.completed_trips,
                                                                "owed": i.owed, "threshold": 12}))
                    elif i.kind == "penalty":
                        facts.append(Fact("penalty_duplicate" if i.expected < 0 else "penalty_not_applicable",
                                          {"trip_id": i.trip_id, "day": d, "owed": i.owed}))
                    else:
                        t = repo.get_trip(i.trip_id)
                        if t:
                            facts.append(_trip_fact(i, t, "day_total"))

    # 5. Amount = verified positive gaps on the disputed items, minus earlier compensation.
    payable = [i for i in scope if i.owed > 0]
    blocked = [i for i in payable if any(a in BLOCKING_ANOMALIES for a in i.anomalies)]
    for i in scope:
        for a in i.anomalies:
            if a.startswith(("distance_in_metres", "rider_id_normalized")):
                flags.append(f"data_normalized:{i.trip_id}:{a}")
    amount = sum(i.owed for i in payable)
    items = [{"key": i.key, "amount": i.owed} for i in payable]
    scope_keys = {i.key for i in scope}
    other_gaps = [i for d in in_scope for i in an[d].items if i.key not in scope_keys and i.owed > 0]
    for d in in_scope:
        for i in an[d].items:
            if i.owed < 0:
                flags.append(f"overpayment_found:{i.key}:{i.owed}")
    if other_gaps:
        flags.append("other_gaps_same_day:" + ",".join(f"{i.key}={i.owed}" for i in other_gaps))
    if ext.claimed_amount and amount and ext.claimed_amount > amount and not other_gaps:
        facts.append(Fact("claimed_more", {"claimed": ext.claimed_amount, "owed": amount}))
    if intent == "distance" and ext.claimed_distance_km is not None:
        for t in own_trips:
            if abs(float(t.distance_km) - ext.claimed_distance_km) > 0.05:
                flags.append(f"distance_disputed:{t.trip_id}:ours={t.distance_km}:rider={ext.claimed_distance_km}")
    if intent == "distance" and amount == 0 and own_trips:
        flags.append("distance_disputed")

    if blocked:
        reasons.append("data_conflict:" + ",".join(i.key for i in blocked))
        facts.append(Fact("escalate_generic"))
        return done("escalate", analysis=analysis)
    if ext.flag_safety or ("penalty_exception_requested" in flags and amount == 0):
        # The numbers are attached for ops, but a person decides (e.g. accident-related cancellation).
        reasons.append("human_judgement_needed")
        facts.append(Fact("escalate_safety" if ext.flag_safety else "escalate_generic"))
        return done("escalate", analysis=analysis)

    if amount <= 0:
        reasons.append("nothing_owed")
        return done("explain", analysis=analysis)

    # 6. Finance guardrails decide between auto-pay and ops approval.
    day_net = sum(an[d].net_owed for d in in_scope)
    approval: list[str] = []
    if not pol.autopay_enabled:
        approval.append("autopay_disabled")
    if amount > pol.autopay_max_amount:
        approval.append(f"amount_over_{pol.autopay_max_amount}")
    if repo.autopays_on(rider, today) >= 1:
        approval.append("repeat_autopay_same_day")
    if day_net < amount:
        approval.append(f"overpaid_elsewhere_same_day:net_owed={day_net}")
    if approval:
        reasons.extend(approval)
        facts.append(Fact("needs_approval", {"amount": amount, "why": approval}))
        return done("needs_approval", amount, items, False, analysis)
    reasons.append("verified_underpayment")
    return done("pay", amount, items, True, analysis)


def require_approval(dec: Decision, reason: str) -> Decision:
    """Turn an auto-pay into an ops approval (used by guards outside the pure core, e.g. PaySwift
    ledger reconciliation). Never goes the other way."""
    if dec.outcome != "pay":
        return dec
    dec.outcome = "needs_approval"
    dec.autopay = False
    dec.reasons = [r for r in dec.reasons if r != "verified_underpayment"] + [reason]
    dec.facts.append(Fact("needs_approval", {"amount": dec.amount, "why": [reason]}))
    return dec
