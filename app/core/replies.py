"""Rider-facing replies built from decision facts. Deterministic on purpose: every rupee and
kilometre in a reply comes from the reconciliation, never from a language model."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from .decide import Decision, Fact

STATUS = {"cancelled_by_rider": ("aapne cancel kiya tha", "you cancelled it"),
          "cancelled_by_customer": ("customer ne cancel kiya tha", "the customer cancelled it")}


def _d(v) -> str:
    return f"{v.day} {v.strftime('%b')}" if isinstance(v, date) else str(v)


def _x(v) -> str:
    v = Decimal(str(v))
    return f"{v.normalize():f}" if v != v.to_integral() else f"{int(v)}.0"


def _km(v) -> str:
    return f"{Decimal(str(v)).normalize():f}"


def _line(f: Fact) -> tuple[str, str] | None:
    p = f.params
    tid, day = p.get("trip_id"), _d(p.get("day", ""))
    c = f.code
    if c in ("trip_underpaid", "trip_missing"):
        if c == "trip_missing":
            return (f"Order {tid} ({day}) ka ₹{p['expected']} payout mein aaya hi nahi tha.",
                    f"Trip {tid} ({day}) worth ₹{p['expected']} was missing from your payout.")
        if Decimal(str(p["surge"])) > 1:
            return (f"Order {tid} ({day}) pe {_x(p['surge'])}x surge lagna tha: ₹{p['expected']} banta tha, "
                    f"₹{p['paid']} mila. Farak ₹{p['owed']}.",
                    f"Trip {tid} ({day}) had a {_x(p['surge'])}x surge: it should have paid ₹{p['expected']}, "
                    f"you got ₹{p['paid']}. Difference ₹{p['owed']}.")
        return (f"Order {tid} ({day}) {_km(p['km'])} km ka tha: ₹{p['expected']} banta tha, ₹{p['paid']} mila. "
                f"Farak ₹{p['owed']}.",
                f"Trip {tid} ({day}) was {_km(p['km'])} km: it should have paid ₹{p['expected']}, you got "
                f"₹{p['paid']}. Difference ₹{p['owed']}.")
    if c == "trip_ok":
        if p["intent"] == "surge" and Decimal(str(p["surge"])) <= 1:
            return (f"Order {tid} ({day}) pe humare record mein koi surge nahi tha. {_km(p['km'])} km ke hisaab se "
                    f"₹{p['paid']} banta hai, jo aapko mila hai.",
                    f"Our records show no surge on trip {tid} ({day}). For {_km(p['km'])} km the fare is "
                    f"₹{p['paid']}, which you were paid.")
        if p["intent"] == "surge":
            return (f"Order {tid} ({day}) pe {_x(p['surge'])}x surge laga hua hai, ₹{p['paid']} sahi mila hai.",
                    f"Trip {tid} ({day}) was already paid with its {_x(p['surge'])}x surge: ₹{p['paid']}.")
        if p["intent"] == "distance":
            return (f"Humare record mein order {tid} ({day}) {_km(p['km'])} km ka hai. Uska ₹{p['expected']} banta "
                    f"hai aur ₹{p['paid']} mila hai, jo sahi hai. Agar distance galat lag raha hai to reply karein, "
                    f"ops team GPS route check karegi.",
                    f"Our records show trip {tid} ({day}) as {_km(p['km'])} km. That pays ₹{p['expected']} and you "
                    f"got ₹{p['paid']}, which matches. If the distance looks wrong, reply and ops will check the "
                    f"GPS route.")
        return (f"Order {tid} ({day}) ka ₹{p['paid']} sahi mila hai.",
                f"Trip {tid} ({day}) was paid correctly: ₹{p['paid']}.")
    if c == "trip_not_completed":
        hi, en = STATUS.get(p["status"], ("complete nahi hua tha", "it was not completed"))
        return (f"Order {tid} complete nahi hua tha ({hi}), isliye iska trip payment nahi banta.",
                f"Trip {tid} was not completed ({en}), so it has no trip fare.")
    if c == "trip_already_compensated":
        return (f"Order {tid} ka baaki ₹{p['compensated']} pehle hi bhej diya gaya hai.",
                f"The balance for trip {tid} (₹{p['compensated']}) has already been sent.")
    if c == "trip_under_review":
        return (f"Order {tid} ki complaint pehle se ops team ke paas approval ke liye hai.",
                f"A claim for trip {tid} is already waiting for ops approval.")
    if c == "trip_not_yours":
        return (f"Order {tid} aapke account pe nahi hai. Trip ID dobara check karke bhejiye.",
                f"Trip {tid} is not on your account. Please check the trip ID and send it again.")
    if c == "trip_not_found":
        return (f"Order {tid} humare record mein nahi mila. Trip ID dobara check karke bhejiye.",
                f"We couldn't find trip {tid}. Please check the trip ID and send it again.")
    if c == "day_trips_ok":
        return (f"{day} ke aapke sab {p['count']} completed orders ka payment sahi hua hai.",
                f"All {p['count']} of your completed trips on {day} were paid correctly.")
    if c == "incentive_missing":
        return (f"{day} ko aapke {p['count']} completed orders the, isliye ₹150 incentive banta tha jo nahi mila tha.",
                f"You completed {p['count']} trips on {day}, so the ₹150 daily incentive was due and wasn't paid.")
    if c == "incentive_not_eligible":
        extra_hi = extra_en = ""
        if (p.get("claimed_count") or 0) >= p["threshold"]:
            extra_hi = (" Din raat 12 baje se raat 12 baje (IST) tak ginte hain, aur cancel hue orders count "
                        "nahi hote.")
            extra_en = " The day runs midnight to midnight IST, and cancelled trips don't count."
        return (f"{day} ko aapke {p['count']} completed orders the. Incentive ke liye {p['threshold']} chahiye, "
                f"isliye is din ka incentive nahi banta.{extra_hi}",
                f"You completed {p['count']} trips on {day}. The incentive needs {p['threshold']}, so it doesn't "
                f"apply that day.{extra_en}")
    if c == "incentive_paid":
        return (f"{day} ka ₹150 incentive aapko mil chuka hai.", f"The ₹150 incentive for {day} was already paid.")
    if c == "incentive_already_compensated":
        return (f"{day} ka incentive pehle hi bhej diya gaya hai.", f"The incentive for {day} has already been sent.")
    if c == "incentive_under_review":
        return (f"{day} ke incentive ki complaint pehle se ops team ke paas hai.",
                f"A claim for the {day} incentive is already waiting for ops approval.")
    if c == "penalty_duplicate":
        return (f"{day} ko order {tid} ka ₹10 penalty do baar kata gaya tha, ek hi baar banta hai (extra ₹{p['owed']}).",
                f"The ₹10 penalty for trip {tid} on {day} was deducted twice; only one applies (extra ₹{p['owed']}).")
    if c == "penalty_not_applicable":
        return (f"Order {tid} pe penalty nahi banta tha (₹{p['owed']}).",
                f"No penalty applied to trip {tid} (₹{p['owed']}).")
    if c == "penalty_ok":
        return (f"Order {tid} ({day}) aapne cancel kiya tha, isliye ₹10 penalty ek baar policy ke hisaab se sahi hai.",
                f"You cancelled trip {tid} ({day}), so one ₹10 penalty applies under the policy.")
    if c == "penalty_already_compensated":
        return (f"Order {tid} ka extra penalty pehle hi wapas bhej diya gaya hai.",
                f"The extra penalty for trip {tid} has already been refunded.")
    if c == "no_penalty_found":
        return (f"{day} ko aapke account pe koi cancellation penalty nahi kata.",
                f"No cancellation penalty was deducted from your account on {day}.")
    if c == "day_summary":
        if p["owed"] > 0:
            return (f"{day} ko aapke {p['count']} completed orders the.",
                    f"You completed {p['count']} trips on {day}.")
        return (f"{day} ka aapka payout ₹{p['paid']} sahi hai ({p['count']} completed orders).",
                f"Your payout for {day} (₹{p['paid']}, {p['count']} completed trips) is correct.")
    if c == "outside_window":
        return (f"{day} ki complaint {p['window']} din se purani hai. Hum sirf pichhle {p['window']} din ke payout check "
                f"kar sakte hain.",
                f"{day} is more than {p['window']} days ago. We can only review payouts from the last "
                f"{p['window']} days.")
    if c == "future_date":
        return (f"{day} ki date abhi aayi nahi hai, date check karke bhejiye.",
                f"{day} hasn't happened yet. Please check the date.")
    if c == "claimed_more":
        return (f"Aapne ₹{p['claimed']} bola tha, par baaki payout sahi hai; farak sirf ₹{p['owed']} ka tha.",
                f"You mentioned ₹{p['claimed']}, but the rest of your payout is correct; the gap was ₹{p['owed']}.")
    return None


def render(decision: Decision, lang: str) -> str:
    en = lang == "english"
    lines = []
    for f in decision.facts:
        ln = _line(f)
        if ln:
            txt = ln[1] if en else ln[0]
            if txt not in lines:
                lines.append(txt)
    codes = {f.code for f in decision.facts}
    o, amt = decision.outcome, decision.amount

    if o == "pay":
        head = (f"You're right. We're sending ₹{amt} to your account now." if en else
                f"Aapki baat sahi hai. ₹{amt} aapke account mein bhej rahe hain.")
        return " ".join([head] + lines)
    if o == "needs_approval":
        tail = ("This payment needs a quick approval from our ops team; you'll get an update within 24 hours."
                if en else "Yeh payment ops team approve karegi, 24 ghante mein update mil jayega.")
        head = f"We checked: you are owed ₹{amt}." if en else f"Humne check kiya, aapka ₹{amt} banta hai."
        return " ".join([head] + lines + [tail])
    if o == "ask":
        if "need_details" in codes:
            intent = next(f.params.get("intent") for f in decision.facts if f.code == "need_details")
            if intent in ("surge", "distance", "trip_payment"):
                return ("Which trip is it? Please send the trip ID (like T123456) so we can check." if en else
                        "Kis order ki baat hai? Trip ID (jaise T123456) bhejiye, hum turant check karenge.")
            return ("Sorry about that. To check, please send the trip ID (like T123456) or the date, and what "
                    "looks wrong (surge, incentive, penalty or a missing trip)." if en else
                    "Pareshani ke liye sorry. Check karne ke liye trip ID (jaise T123456) ya date bhejiye, aur kya "
                    "galat laga: surge, incentive, penalty ya koi order ka paisa nahi aaya?")
        return " ".join(lines) or ("Please send the trip ID or date so we can check." if en else
                                   "Trip ID ya date bhejiye, hum check karenge.")
    if o == "escalate":
        if "escalate_safety" in codes:
            return ("Your safety comes first. We've passed your message to our ops team and someone will contact "
                    "you soon." if en else
                    "Aapki safety sabse zaroori hai. Aapka message ops team ko bhej diya hai, woh jaldi aapse baat "
                    "karenge.")
        if "no_data_for_day" in codes:
            day = _d(next(f.params["day"] for f in decision.facts if f.code == "no_data_for_day"))
            return (f"The payout for {day} isn't final in our system yet. We've passed your message to our ops team "
                    f"and they'll check it." if en else
                    f"{day} ka payout abhi system mein final nahi hua hai. Aapka message ops team ko bhej diya hai, "
                    f"woh check karke batayenge.")
        if "escalate_identity" in codes:
            return ("We can only discuss the account linked to this phone number. We've passed your message to our "
                    "ops team." if en else
                    "Is number se sirf isi account ka payout check ho sakta hai. Aapka message ops team ko bhej diya "
                    "hai, woh dekh lenge.")
        return ("We've passed your message to our ops team. They'll review it and get back to you soon." if en else
                "Aapka message ops team ko bhej diya hai. Woh check karke jaldi aapse baat karenge.")
    head = "We checked your payout." if en else "Humne aapka payout check kiya."
    return " ".join([head] + lines) if lines else (
        head + (" Everything was paid correctly." if en else " Sab sahi paid hua hai."))
