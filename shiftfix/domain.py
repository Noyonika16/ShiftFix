"""Core domain model: days, shift templates, employees, labour rules, store.

Everything here is plain data. No solver and no LLM code lives in this module,
so both the solver and the independent checker can depend on it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

DAYS: list[str] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_NAMES = {
    "Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday", "Thu": "Thursday",
    "Fri": "Friday", "Sat": "Saturday", "Sun": "Sunday",
}
OPEN_HOUR = 8     # store opens 08:00
CLOSE_HOUR = 23   # store closes 23:00
HOURS: list[int] = list(range(OPEN_HOUR, CLOSE_HOUR))  # hour h = [h:00, h+1:00)

Day = Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ShiftCode = Literal["M", "D", "E", "P"]

# A roster maps employee id -> day -> shift code (or None = day off).
Roster = dict[str, dict[str, Optional[str]]]


class ShiftTemplate(BaseModel):
    code: str
    name: str
    start: int
    end: int

    @property
    def hours(self) -> int:
        return self.end - self.start

    def covers(self, hour: int) -> bool:
        return self.start <= hour < self.end

    @property
    def label(self) -> str:
        return f"{self.start:02d}–{self.end:02d}"


SHIFTS: dict[str, ShiftTemplate] = {
    "M": ShiftTemplate(code="M", name="Morning", start=8, end=16),
    "D": ShiftTemplate(code="D", name="Mid", start=11, end=19),
    "E": ShiftTemplate(code="E", name="Evening", start=15, end=23),
    "P": ShiftTemplate(code="P", name="Peak", start=17, end=21),
}


class Employee(BaseModel):
    id: str
    name: str
    contract: Literal["FT", "PT"]
    pos: bool = Field(description="POS / cash-counter certified")
    keyholder: bool = Field(description="Allowed to open and close the store")
    unavailable_days: list[Day] = Field(default_factory=list)


class Rules(BaseModel):
    """Labour rules and store policy. Configurable; defaults are a plausible store policy,
    not legal advice for any specific state's Shops & Establishments Act."""
    max_weekly_hours: dict[str, int] = Field(default_factory=lambda: {"FT": 40, "PT": 24})
    max_overtime_hours: int = 8          # manager-approved extra hours per person per week (40 contract + 8 = 48 cap)
    min_rest_hours: int = 11             # between the end of one shift and the start of the next
    min_days_off: int = 1                # per week
    pos_every_open_hour: bool = True     # at least one POS-certified person on every open hour
    keyholder_open_close: bool = True    # a keyholder must open and close


class Store(BaseModel):
    name: str
    city: str
    simulated: bool = True
    today: Day = "Wed"
    employees: list[Employee]
    rules: Rules = Field(default_factory=Rules)
    # demand[day] = required headcount for each hour in HOURS (len 15)
    demand: dict[str, list[int]]
    roster: Roster
    # Exceptions the manager has approved this week (persist across messages).
    overtime_approved: dict[str, int] = Field(default_factory=dict)
    # Each person's last shift of the PREVIOUS week (Sunday), so Sunday-close -> Monday-open rest
    # is checked across the week boundary. None/missing = was off.
    last_week_sunday: dict[str, Optional[str]] = Field(default_factory=dict)
    # Fairness: emergency covers (called in on a day off) in the last 4 weeks (simulated history),
    # plus covers accepted this week. Used as a soft objective only; never relaxes a hard rule.
    cover_history: dict[str, int] = Field(default_factory=dict)
    covers_this_week: dict[str, int] = Field(default_factory=dict)
    fairness: Literal["fewest_changes", "spread_load"] = "spread_load"

    def burden(self, emp_id: str) -> int:
        return self.cover_history.get(emp_id, 0) + self.covers_this_week.get(emp_id, 0)

    def emp(self, emp_id: str) -> Employee:
        for e in self.employees:
            if e.id == emp_id:
                return e
        raise KeyError(emp_id)

    def max_hours(self, emp_id: str) -> int:
        """Contract hours plus any overtime the manager already approved this week."""
        return self.rules.max_weekly_hours[self.emp(emp_id).contract] + self.overtime_approved.get(emp_id, 0)

    @classmethod
    def load(cls, path: str | Path) -> "Store":
        return cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- shift codes
# A roster cell holds either a template code ("M", "D", "E", "P") or an ADJUSTED shift written
# "start-end" in 24h hours, e.g. "16-23" when someone arrives an hour late for 15-23.
MIN_SHIFT_HOURS = 3     # an adjusted shift shorter than this isn't worth calling someone in for
MAX_SHIFT_HOURS = 8


def custom_code(start: int, end: int) -> str:
    return f"{start}-{end}"


def shift_span(code: str) -> Optional[tuple[int, int]]:
    """(start, end) for a template or adjusted code; None if the code is invalid."""
    if code in SHIFTS:
        return SHIFTS[code].start, SHIFTS[code].end
    parts = str(code).split("-")
    if len(parts) == 2 and all(p.strip().isdigit() for p in parts):
        a, b = int(parts[0]), int(parts[1])
        if OPEN_HOUR <= a < b <= CLOSE_HOUR and MIN_SHIFT_HOURS <= b - a <= MAX_SHIFT_HOURS:
            return a, b
    return None


def is_shift(code) -> bool:
    return bool(code) and shift_span(code) is not None


def shift_hours(code: str) -> int:
    a, b = shift_span(code)
    return b - a


def shift_covers(code: str, hour: int) -> bool:
    a, b = shift_span(code)
    return a <= hour < b


def shift_label(code: Optional[str]) -> str:
    if not code:
        return "off"
    a, b = shift_span(code)
    return f"{a:02d}–{b:02d}"


def shift_name(code: str) -> str:
    return SHIFTS[code].name if code in SHIFTS else "Adjusted"


def rest_ok(prev_shift: str, next_shift: str, min_rest: int) -> bool:
    """Rest between prev_shift (day d) and next_shift (day d+1)."""
    rest = (24 - shift_span(prev_shift)[1]) + shift_span(next_shift)[0]
    return rest >= min_rest


def weekly_hours(roster: Roster, emp_id: str) -> int:
    return sum(shift_hours(s) for s in roster[emp_id].values() if s)


def staff_on(roster: Roster, day: str, hour: int, who: Optional[set[str]] = None) -> int:
    n = 0
    for emp_id, days in roster.items():
        s = days.get(day)
        if s and shift_covers(s, hour) and (who is None or emp_id in who):
            n += 1
    return n


def hour_label(start: int, end: int) -> str:
    return f"{start:02d}:00–{end:02d}:00"


def next_day(day: str) -> str:
    return DAYS[(DAYS.index(day) + 1) % 7]
