import json
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_NAMES = {
    "Mon": "Monday",
    "Tue": "Tuesday",
    "Wed": "Wednesday",
    "Thu": "Thursday",
    "Fri": "Friday",
    "Sat": "Saturday",
    "Sun": "Sunday",
}

OPEN_HOUR = 8
CLOSE_HOUR = 23
HOURS = list(range(OPEN_HOUR, CLOSE_HOUR))

MIN_SHIFT_HOURS = 3
MAX_SHIFT_HOURS = 8

Day = Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ShiftCode = Literal["M", "D", "E", "P"]

Roster = dict[str, dict[str, Optional[str]]]


class ShiftTemplate(BaseModel):
    code: str
    name: str
    start: int
    end: int

    @property
    def hours(self):
        return self.end - self.start

    @property
    def label(self):
        return f"{self.start:02d}–{self.end:02d}"

    def covers(self, hour):
        return self.start <= hour < self.end


SHIFTS = {
    "M": ShiftTemplate(code="M", name="Morning", start=8, end=16),
    "D": ShiftTemplate(code="D", name="Mid", start=11, end=19),
    "E": ShiftTemplate(code="E", name="Evening", start=15, end=23),
    "P": ShiftTemplate(code="P", name="Peak", start=17, end=21),
}


class Employee(BaseModel):
    id: str
    name: str
    contract: Literal["FT", "PT"]
    pos: bool
    keyholder: bool
    unavailable_days: list[Day] = []


class Rules(BaseModel):
    max_weekly_hours: dict[str, int] = {"FT": 40, "PT": 24}
    max_overtime_hours: int = 8
    min_rest_hours: int = 11
    min_days_off: int = 1
    pos_every_open_hour: bool = True
    keyholder_open_close: bool = True


class Store(BaseModel):
    name: str
    city: str
    simulated: bool = True
    today: Day = "Wed"
    now_hour: Optional[int] = None
    employees: list[Employee]
    rules: Rules = Rules()
    demand: dict[str, list[int]]
    roster: Roster
    overtime_approved: dict[str, int] = {}
    last_week_sunday: dict[str, Optional[str]] = {}
    cover_history: dict[str, int] = {}
    covers_this_week: dict[str, int] = {}
    fairness: Literal["fewest_changes", "spread_load"] = "spread_load"
    shortfall_approved: dict[str, int] = {}
    next_monday: dict[str, Optional[str]] = {}

    def burden(self, emp_id):
        old_covers = self.cover_history.get(emp_id, 0)
        new_covers = self.covers_this_week.get(emp_id, 0)
        return old_covers + new_covers

    def emp(self, emp_id):
        for employee in self.employees:
            if employee.id == emp_id:
                return employee
        raise KeyError(emp_id)

    def max_hours(self, emp_id):
        contract = self.emp(emp_id).contract
        normal_hours = self.rules.max_weekly_hours[contract]
        overtime = self.overtime_approved.get(emp_id, 0)
        return normal_hours + overtime

    @classmethod
    def load(cls, path):
        text = Path(path).read_text(encoding="utf-8")
        return cls.model_validate(json.loads(text))

    def save(self, path):
        text = self.model_dump_json(indent=2)
        Path(path).write_text(text, encoding="utf-8")


def custom_code(start, end):
    return f"{start}-{end}"


def shift_span(code):
    if code in SHIFTS:
        shift = SHIFTS[code]
        return shift.start, shift.end

    parts = str(code).split("-")
    if len(parts) != 2:
        return None
    if not parts[0].strip().isdigit() or not parts[1].strip().isdigit():
        return None

    start = int(parts[0])
    end = int(parts[1])
    inside_store_hours = OPEN_HOUR <= start < end <= CLOSE_HOUR
    good_length = MIN_SHIFT_HOURS <= end - start <= MAX_SHIFT_HOURS

    if inside_store_hours and good_length:
        return start, end
    return None


def is_shift(code):
    return bool(code) and shift_span(code) is not None


def shift_hours(code):
    start, end = shift_span(code)
    return end - start


def shift_covers(code, hour):
    start, end = shift_span(code)
    return start <= hour < end


def shift_label(code):
    if not code:
        return "off"
    start, end = shift_span(code)
    return f"{start:02d}–{end:02d}"


def shift_name(code):
    if code in SHIFTS:
        return SHIFTS[code].name
    return "Adjusted"


def rest_ok(prev_shift, next_shift, min_rest):
    prev_end = shift_span(prev_shift)[1]
    next_start = shift_span(next_shift)[0]
    rest = (24 - prev_end) + next_start
    return rest >= min_rest


def weekly_hours(roster, emp_id):
    total = 0
    for shift in roster[emp_id].values():
        if shift:
            total += shift_hours(shift)
    return total


def staff_on(roster, day, hour, who=None):
    count = 0
    for emp_id, days in roster.items():
        if who is not None and emp_id not in who:
            continue
        shift = days.get(day)
        if shift and shift_covers(shift, hour):
            count += 1
    return count


def hour_label(start, end):
    return f"{start:02d}:00–{end:02d}:00"


def next_day(day):
    position = DAYS.index(day)
    return DAYS[(position + 1) % 7]
