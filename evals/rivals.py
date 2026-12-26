import json
from dataclasses import dataclass, field
from typing import Optional

from shiftfix.checker import check
from shiftfix.domain import DAY_NAMES, DAYS, HOURS, SHIFTS
from shiftfix.llm import extract_json, friendly_error
from shiftfix.parser import GLOSSARY, day_words


def rival_prompt(store):
    rules = store.rules
    staff = "\n".join(
        f"- {e.id} {e.name}: {e.contract} (max {rules.max_weekly_hours[e.contract]}h/week), "
        f"POS={'yes' if e.pos else 'no'}, keyholder={'yes' if e.keyholder else 'no'}, "
        f"never works: {', '.join(e.unavailable_days) or '-'}" for e in store.employees)
    shifts = "\n".join(f"- {s.code}: {s.name} {s.start:02d}:00-{s.end:02d}:00 ({s.hours}h)" for s in SHIFTS.values())
    demand = "\n".join(f"- {day}: " + ", ".join(f"{hour}:00={people}" for hour, people in zip(HOURS, store.demand[day]))
                       for day in DAYS)
    past = ", ".join(DAYS[:DAYS.index(store.today)]) or "none"
    last_sunday = ", ".join(f"{emp_id}={shift or 'off'}" for emp_id, shift in store.last_week_sunday.items())
    return f"""You are a retail roster assistant. Today is {DAY_NAMES[store.today]} ({store.today}); the roster covers Mon..Sun.

HARD RULES (never break any of these):
1. At most one shift per person per day.
2. Weekly hours <= contract max (FT {rules.max_weekly_hours['FT']}h, PT {rules.max_weekly_hours['PT']}h). No overtime unless the manager explicitly approves it.
3. At least {rules.min_rest_hours}h rest between the end of one shift and the start of the next day's shift.
4. At least {rules.min_days_off} day off per person per week.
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

WORDS THE MANAGER USES
- {day_words(store)}
{GLOSSARY}

LAST SUNDAY'S SHIFTS (rest also counts from there into Monday): {last_sunday or "none"}

Apply the manager's message to the CURRENT roster with as few changes as possible.
A cell is one of the shift codes above, null for off, or an adjusted shift written "start-end" in 24h
hours (3 to 8 hours inside opening hours, e.g. "16-23") for someone arriving late or leaving early.
Return ONLY JSON: {{"status": "ok" | "impossible", "roster": {{"E01": {{"Mon": "M" | "D" | "E" | "P" | "16-23" | null, ...}}, ...}}, "note": "<one sentence>"}}
If the request cannot be met without breaking a hard rule, set status "impossible", roster null, and explain in note."""


@dataclass
class RivalAnswer:
    status: str = "error"
    roster: Optional[dict] = None
    raw: list = field(default_factory=list)
    error: Optional[str] = None


def ask_rival(message, store, client, max_tries=1):
    messages = [{"role": "system", "content": rival_prompt(store)},
                {"role": "user", "content": f"CURRENT ROSTER:\n{json.dumps(store.roster)}\n\nMANAGER MESSAGE:\n{message}"}]
    answer = RivalAnswer()
    for _ in range(max_tries):
        try:
            text = client.chat(messages)
        except Exception as error:
            return RivalAnswer(error=friendly_error(error), raw=answer.raw)
        answer = read_answer(text, answer.raw + [text])
        if answer.status == "impossible":
            break
        if answer.status == "error":
            problems = [answer.error]
        else:
            problems = [violation.message for violation in check(store, answer.roster, [], base=store.roster)]
        if not problems:
            break
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": "A rule checker found these problems:\n- " + "\n- ".join(problems[:20])
                         + "\nFix them, still apply the manager's message, and return the full JSON again."})
    return answer


def read_answer(text, raw):
    try:
        data = extract_json(text)
    except ValueError as error:
        return RivalAnswer(error=f"unparseable output: {error}", raw=raw)
    if data.get("status") == "impossible":
        return RivalAnswer(status="impossible", raw=raw)
    if not isinstance(data.get("roster"), dict):
        return RivalAnswer(error="no roster in output", raw=raw)
    roster = {}
    for emp_id, days in data["roster"].items():
        if isinstance(days, dict):
            roster[emp_id] = {day: None if days.get(day) in (None, "", "off", "OFF", "-") else days[day] for day in DAYS}
    return RivalAnswer(status="ok", roster=roster, raw=raw)
