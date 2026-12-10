"""LLM parser: manager message -> ParsedMessage (typed requests). Nothing else.

Reliability tricks:
* The JSON schema is generated from the Pydantic models, so prompt and validator never drift.
* Validation errors are fed back to the model for ONE repair attempt.
* Temperature 0; few-shot examples are deliberately different from the eval set.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from pydantic import ValidationError

from .domain import DAY_NAMES, DAYS, SHIFTS, Store
from .llm import ChatClient, Timer, extract_json, friendly_error
from .requests import ParsedMessage

FEW_SHOT = [
    ("Karan Monday ko 2 ghante late aayega, bus nahi mili",
     {"requests": [{"kind": "late_arrival", "employee": "Karan", "day": "Mon", "available_from": None,
                    "hours_late": 2, "reason": "bus"}], "clarification": None}),
    ("Pooja ko Sunday 7 baje nikalna hai",
     {"requests": [{"kind": "early_leave", "employee": "Pooja", "day": "Sun", "available_until": 19,
                    "hours_early": None, "reason": None}], "clarification": None}),
    ("Sunday closing pe ek aur banda chahiye, and put Pooja on Tuesday mid shift",
     {"requests": [{"kind": "staffing", "day": "Sun", "start_hour": 20, "end_hour": 23, "extra": 1,
                    "min_total": None, "reason": "closing"},
                   {"kind": "assign", "employee": "Pooja", "day": "Tue", "shift": "D", "reason": None}],
      "clarification": None}),
    ("Karan ne naukri chhod di, ab nahi aayega",
     {"requests": [{"kind": "absence", "employee": "Karan", "days": ["Wed"], "start_hour": None, "end_hour": None,
                    "reason": "resigned", "permanent": True}], "clarification": None}),
    ("kuch log kam hai, dekh lo",
     {"requests": [], "clarification": "Which day and time are you short, and how many extra people do you need?"}),
]


def system_prompt(store: Store) -> str:
    today = store.today
    i = DAYS.index(today)
    tomorrow = DAYS[(i + 1) % 7]
    day_after = DAYS[(i + 2) % 7]
    staff = ", ".join(e.name.split()[0] for e in store.employees)
    shifts = "; ".join(f"{s.code} = {s.name} {s.label}" for s in SHIFTS.values())
    schema = json.dumps(ParsedMessage.model_json_schema(), separators=(",", ":"))
    return f"""You convert a retail store manager's message (English, Hindi, Hinglish, typos, voice-note style)
into structured roster requests. You NEVER edit or propose a roster yourself; a solver does that.

STORE CONTEXT
- Today is {DAY_NAMES[today]} ({today}). The roster covers this week, Mon..Sun.
- "aaj"/"today" = {today}; "kal"/"tomorrow" = {tomorrow}; "parso"/"day after tomorrow" = {day_after}.
  "weekend" = Sat and Sun.
- Store hours 08:00-23:00. Shift codes: {shifts}.
- Staff first names: {staff}.

INTERPRETATION RULES
- Time words: subah/morning = 8-12; dopahar/afternoon = 12-16; shaam/evening = 17-21; raat/night/closing = 20-23.
- CLOCK: the store is open 08:00-23:00, so convert every time to a 24h hour inside that range.
  A bare "X baje" / "X o'clock" with X from 1 to 7 is always PM (4 baje = 16, 6 baje = 18).
  8 to 11 is AM unless shaam/raat/pm/evening/night is said (then add 12). 12 = 12.
  Output exactly the number you resolved; the code double-checks ambiguous mornings.
- "X se Y baje" / "X to Y" is a window [X, Y) on a 24h clock ("shaam 6 se 10" = 18-22, "5 to 9 pm" = 17-21).
- LATE ARRIVAL is NOT an absence. "X baje ke baad aayega / aa sakta hai", "after X", "will be late",
  "der se aayega", "1 ghanta late" -> kind "late_arrival" with available_from (24h) when a clock time is
  given, or hours_late when only a duration is given. The person still works the rest of their shift.
- EARLY LEAVE is NOT an absence. "X baje jaana hai / nikalna hai", "has to leave at X", "jaldi jaana hai",
  "2 ghante pehle jaana" -> kind "early_leave" with available_until (24h) or hours_early.
- "open karega / kholega / opening" means the Morning shift M; "close karega / band karega / closing shift" means Evening E.
- "log"/"bande"/"people"/"staff" are headcount. "2 log extra" -> extra=2. "kam se kam 6 log" / "at least 6" -> min_total=6.
- ABSENCE = cannot come at all that day (sick, tabiyat kharab, leave, chutti, shaadi, exam, emergency).
  Whole day. Use start_hour/end_hour ONLY for a gap in the middle of the day ("10 se 12 doctor ke paas").
- Leaving for good (resigned, quit, naukri chhod di, fired, absconding, passed away / died / guzar gaye):
  ONE absence with permanent=true and days=[today]. The code expands it to the rest of the week.
- One absence request per person (it may list several days). One staffing request per day+window.
- Never invent requests that the message does not state. Ignore greetings and chit-chat.
- Write names as the manager wrote them; do not "correct" unknown names to staff names.
- If nothing actionable can be extracted, return requests=[] and ONE short clarification question.
- reason: 1-3 words from the message (e.g. "sick", "wedding", "sale"), or null.

OUTPUT: only a JSON object valid against this JSON Schema:
{schema}"""


@dataclass
class ParseResult:
    parsed: Optional[ParsedMessage]
    raw: list[str] = field(default_factory=list)
    attempts: int = 0
    ms: int = 0
    error: Optional[str] = None


def parse_message(message: str, store: Store, client: ChatClient, max_attempts: int = 2) -> ParseResult:
    msgs = [{"role": "system", "content": system_prompt(store)}]
    for q, a in FEW_SHOT:
        msgs.append({"role": "user", "content": q})
        msgs.append({"role": "assistant", "content": json.dumps(a)})
    msgs.append({"role": "user", "content": message})
    res = ParseResult(parsed=None)
    with Timer() as t:
        for attempt in range(1, max_attempts + 1):
            res.attempts = attempt
            try:
                text = client.chat(msgs)
            except Exception as e:  # network / auth
                res.error = friendly_error(e)
                break
            res.raw.append(text)
            try:
                res.parsed = ParsedMessage.model_validate(extract_json(text))
                res.error = None
                break
            except (ValueError, ValidationError) as e:
                res.error = f"invalid output: {str(e)[:500]}"
                msgs.append({"role": "assistant", "content": text})
                msgs.append({"role": "user", "content":
                             f"That JSON failed validation:\n{str(e)[:800]}\nReturn the corrected JSON object only."})
    res.ms = t.ms
    return res
