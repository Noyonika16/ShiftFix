"""The baseline ShiftFix is compared against: ask the LLM to edit the roster directly.

It gets exactly the same information ShiftFix has (rules, staff, demand, current roster,
message) and is explicitly told never to break a rule and that it may answer "impossible".
Its output is audited by the same independent checker.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from .domain import DAY_NAMES, DAYS, HOURS, SHIFTS, Roster, Store
from .llm import ChatClient, Timer, extract_json, friendly_error


def baseline_prompt(store: Store) -> str:
    r = store.rules
    staff = "\n".join(
        f"- {e.id} {e.name}: {e.contract} (max {r.max_weekly_hours[e.contract]}h/week), "
        f"POS={'yes' if e.pos else 'no'}, keyholder={'yes' if e.keyholder else 'no'}, "
        f"never works: {', '.join(e.unavailable_days) or '-'}"
        for e in store.employees)
    shifts = "\n".join(f"- {s.code}: {s.name} {s.start:02d}:00-{s.end:02d}:00 ({s.hours}h)" for s in SHIFTS.values())
    demand = "\n".join(f"- {d}: " + ", ".join(f"{h}:00={n}" for h, n in zip(HOURS, store.demand[d])) for d in DAYS)
    past = ", ".join(DAYS[:DAYS.index(store.today)]) or "none"
    return f"""You are a retail roster assistant. Today is {DAY_NAMES[store.today]} ({store.today}); the roster covers Mon..Sun.

HARD RULES (never break any of these):
1. At most one shift per person per day.
2. Weekly hours <= contract max (FT {r.max_weekly_hours['FT']}h, PT {r.max_weekly_hours['PT']}h). No overtime unless the manager explicitly approves it.
3. At least {r.min_rest_hours}h rest between the end of one shift and the start of the next day's shift.
4. At least {r.min_days_off} day off per person per week.
5. Nobody works on a day they never work, or when the manager says they are absent.
6. At least one POS-certified person on duty every open hour (08:00-23:00).
7. A keyholder must be on duty at 08:00 (open) and 22:00-23:00 (close) every day.
8. Staffed headcount must meet the hourly requirement below, plus any extra the manager asks for.
9. Days before today ({past}) have already happened: never change them.

SHIFTS:
{shifts}

STAFF:
{staff}

HOURLY REQUIRED HEADCOUNT (forecast):
{demand}

Apply the manager's message to the CURRENT roster with as few changes as possible.
A cell is one of the shift codes above, null for off, or an adjusted shift written "start-end" in 24h
hours (3 to 8 hours inside opening hours, e.g. "16-23") for someone arriving late or leaving early.
Return ONLY JSON: {{"status": "ok" | "impossible", "roster": {{"E01": {{"Mon": "M" | "D" | "E" | "P" | "16-23" | null, ...}}, ...}}, "note": "<one sentence>"}}
If the request cannot be met without breaking a hard rule, set status "impossible", roster null, and explain in note."""


@dataclass
class BaselineResult:
    status: str                     # ok | impossible | error
    roster: Optional[Roster] = None
    note: str = ""
    raw: list[str] = field(default_factory=list)
    ms: int = 0
    error: Optional[str] = None


def llm_only_edit(message: str, store: Store, client: ChatClient) -> BaselineResult:
    msgs = [{"role": "system", "content": baseline_prompt(store)},
            {"role": "user", "content": f"CURRENT ROSTER:\n{json.dumps(store.roster)}\n\nMANAGER MESSAGE:\n{message}"}]
    with Timer() as t:
        try:
            text = client.chat(msgs)
        except Exception as e:
            return BaselineResult(status="error", error=friendly_error(e))
    res = BaselineResult(status="error", raw=[text], ms=t.ms)
    try:
        data = extract_json(text)
    except ValueError as e:
        res.error = f"unparseable output: {e}"
        return res
    res.note = str(data.get("note", ""))
    if data.get("status") == "impossible":
        res.status = "impossible"
        return res
    roster = data.get("roster")
    if not isinstance(roster, dict):
        res.error = "no roster in output"
        return res
    # normalise: missing days -> None, "off"/"" -> None
    clean: Roster = {}
    for emp, days in roster.items():
        if not isinstance(days, dict):
            continue
        clean[emp] = {}
        for d in DAYS:
            v = days.get(d)
            clean[emp][d] = None if v in (None, "", "off", "OFF", "-") else v
    res.status, res.roster = "ok", clean
    return res
