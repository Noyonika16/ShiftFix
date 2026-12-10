"""One-click demo messages, generated from TODAY and the current roster, each with the
constraints we expect the LLM to extract.

Because "kal" means a different day depending on when you open the app, the examples are
built on the fly: who is sick tomorrow, which weekend days are still ahead, which two
consecutive days are left for the close-then-open trap. Examples that no longer fit the
week (e.g. "weekend sale" on a Sunday) are returned disabled.

The expected parse powers "offline demo mode" (clearly labelled in the UI) so the app
still works for a reviewer if the API key is missing or rate-limited.
"""
from __future__ import annotations

from .domain import DAY_NAMES, DAYS, Store, shift_span
from .requests import ParsedMessage


def _first(store: Store, emp_id: str) -> str:
    return store.emp(emp_id).name.split()[0]


def make_presets(store: Store) -> list[dict]:
    t = DAYS.index(store.today)
    future = DAYS[t + 1:]                      # days after today, still repairable
    tomorrow = future[0] if future else None
    out: list[dict] = []

    # Who is "sick tomorrow"? Prefer a POS-certified full-timer who is actually rostered tomorrow.
    sick = None
    if tomorrow:
        working = [e for e in store.employees if store.roster[e.id].get(tomorrow)]
        working.sort(key=lambda e: (not e.pos, e.contract != "FT", e.id))
        sick = working[0].id if working else None
    rush_day = next((d for d in ("Sat", "Sun") if d in future), None)
    sale_days = [d for d in ("Sat", "Sun") if d in future]
    pair = None
    for d in ["Fri"] + future:
        i = DAYS.index(d)
        if d in future and i + 1 < 7 and DAYS[i + 1] in future:
            pair = (d, DAYS[i + 1])
            break
    closer = next((e.id for e in store.employees if e.keyholder and e.name.startswith("Vikram")), None) or \
        next((e.id for e in store.employees if e.keyholder), None)

    def add(label, message, expect, disabled_reason=None):
        out.append({"label": label, "message": message, "expect": expect, "disabled": disabled_reason})

    if sick:
        n = _first(store, sick)
        absence = {"kind": "absence", "employee": n, "days": [tomorrow], "reason": "sick"}
        add("Sick tomorrow", f"{n} ki tabiyat kharab hai, kal nahi aa payegi", {"requests": [absence]})
        if rush_day:
            add("Sick + rush",
                f"{n} kal nahi aayegi, tabiyat kharab hai. Aur {DAY_NAMES[rush_day]} shaam 5 se 9 rush hoga, "
                f"2 log extra chahiye",
                {"requests": [absence, {"kind": "staffing", "day": rush_day, "start_hour": 17, "end_hour": 21,
                                        "extra": 2, "reason": "rush"}]})
        else:
            add("Sick + rush", "", None, "No weekend day left this week")
        if sale_days:
            days_txt = " aur ".join(DAY_NAMES[d] for d in sale_days)
            both = " dono din" if len(sale_days) == 2 else ""
            add("Weekend sale",
                f"{n} kal chutti pe hai. Weekend pe sale hai, {days_txt}{both} shaam 5 se 9 do log extra chahiye",
                {"requests": [{**absence, "reason": "leave"}] + [
                    {"kind": "staffing", "day": d, "start_hour": 17, "end_hour": 21, "extra": 2, "reason": "sale"}
                    for d in sale_days]})
        else:
            add("Weekend sale", "", None, "No weekend day left this week")
    else:
        for label in ("Sick tomorrow", "Sick + rush", "Weekend sale"):
            add(label, "", None, "No days left in this week")

    # Late tomorrow: someone with a later start arrives an hour late -> their shift is trimmed, not removed.
    late = None
    if tomorrow:
        cands = [e for e in store.employees if store.roster[e.id].get(tomorrow)
                 and shift_span(store.roster[e.id][tomorrow])[0] >= 11
                 and shift_span(store.roster[e.id][tomorrow])[1] - shift_span(store.roster[e.id][tomorrow])[0] >= 5]
        cands.sort(key=lambda e: (not e.name.startswith("Vikram"), e.id))
        late = cands[0].id if cands else None
    if late:
        n = _first(store, late)
        start = shift_span(store.roster[late][tomorrow])[0]
        h = start + 1
        spoken = h - 12 if h > 12 else h
        add("Late tomorrow", f"{n} kal {spoken} baje ke baad aayega",
            {"requests": [{"kind": "late_arrival", "employee": n, "day": tomorrow, "available_from": h}]})
    else:
        add("Late tomorrow", "", None, "No later shift tomorrow to be late for")

    if pair and closer:
        n = _first(store, closer)
        d1, d2 = pair
        add(f"Close {d1}, open {d2}",
            f"{n} ko {DAY_NAMES[d1]} raat close karwa do, aur {DAY_NAMES[d2]} subah store bhi wahi kholega",
            {"requests": [{"kind": "assign", "employee": n, "day": d1, "shift": "E", "reason": "close"},
                          {"kind": "assign", "employee": n, "day": d2, "shift": "M", "reason": "open"}]})
    else:
        add("Close + open", "", None, "Needs two days left in the week")
    return out


def expected_parse(message: str, store: Store):
    for p in make_presets(store):
        if p["expect"] and p["message"].strip() == message.strip():
            return ParsedMessage.model_validate(p["expect"])
    return None
