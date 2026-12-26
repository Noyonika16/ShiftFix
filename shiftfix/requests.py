import difflib
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from .domain import (CLOSE_HOUR, DAY_NAMES, DAYS, HOURS, MIN_SHIFT_HOURS, OPEN_HOUR,
                     SHIFTS, shift_span)

SAME_NAME = 0.85
SIMILAR_NAME = 0.60

DAY_ALIASES = {"tues": "Tue", "thurs": "Thu"}
for short_name, long_name in DAY_NAMES.items():
    DAY_ALIASES[short_name.lower()] = short_name
    DAY_ALIASES[long_name.lower()] = short_name


def read_day(value):
    key = str(value).strip().lower().rstrip(".")
    if key not in DAY_ALIASES:
        raise ValueError(f"unknown day {value!r}; use one of {DAYS}")
    return DAY_ALIASES[key]


class BaseRequest(BaseModel):
    week: Literal["this", "next"] = "this"
    reason: Optional[str] = None


class OneDayRequest(BaseRequest):
    day: str

    @field_validator("day")
    @classmethod
    def clean_day(cls, value):
        return read_day(value)


class Absence(BaseRequest):
    """Employee cannot work (sick, leave, wedding...)."""
    kind: Literal["absence"] = "absence"
    employee: str
    days: list[str]
    start_hour: Optional[int] = Field(None, description="Only for a gap in the day (24h). Else null.")
    end_hour: Optional[int] = Field(None, description="Only for a gap in the day (24h). Else null.")
    permanent: bool = Field(False, description="True if the person has left the job for good.")

    @field_validator("days")
    @classmethod
    def clean_days(cls, value):
        if not value:
            raise ValueError("absence needs at least one day")
        return sorted({read_day(day) for day in value}, key=DAYS.index)

    @model_validator(mode="after")
    def check_hours(self):
        if self.start_hour is None and self.end_hour is None:
            return self
        if self.start_hour is None:
            self.start_hour = OPEN_HOUR
        if self.end_hour is None:
            self.end_hour = CLOSE_HOUR
        if not OPEN_HOUR <= self.start_hour < self.end_hour <= CLOSE_HOUR:
            raise ValueError(f"absence window must be within {OPEN_HOUR}-{CLOSE_HOUR} and start<end")
        return self

    def blocks(self, shift_code):
        if self.start_hour is None:
            return True
        start, end = shift_span(shift_code)
        return start < self.end_hour and self.start_hour < end


class StaffingChange(OneDayRequest):
    """Change how many people are needed for some hours on one day."""
    kind: Literal["staffing"] = "staffing"
    start_hour: int
    end_hour: int
    extra: Optional[int] = Field(None, description="People ON TOP of the forecast, e.g. 2")
    min_total: Optional[int] = Field(None, description="Minimum total people in the window")

    @model_validator(mode="after")
    def check_values(self):
        if not OPEN_HOUR <= self.start_hour < self.end_hour <= CLOSE_HOUR:
            raise ValueError(f"window must be within {OPEN_HOUR}-{CLOSE_HOUR} and start<end")
        if (self.extra is None) == (self.min_total is None):
            raise ValueError("set exactly one of extra / min_total")
        if self.extra is not None and not -5 <= self.extra <= 10:
            raise ValueError("extra must be between -5 and 10")
        if self.min_total is not None and not 0 <= self.min_total <= 50:
            raise ValueError("min_total must be between 0 and 50")
        return self

    def target(self, base):
        if self.extra is not None:
            return max(0, base + self.extra)
        return max(base, self.min_total)


class AssignShift(OneDayRequest):
    """Manager wants a person on a given shift."""
    kind: Literal["assign"] = "assign"
    employee: str
    shift: Literal["M", "D", "E", "P"]


class LateArrival(OneDayRequest):
    """Person comes late but still works. NOT an absence."""
    kind: Literal["late_arrival"] = "late_arrival"
    employee: str
    available_from: Optional[int] = Field(None, description="24h hour they can start, e.g. 16")
    hours_late: Optional[int] = Field(None, description="Use only when a duration is given")

    @model_validator(mode="after")
    def check_values(self):
        if (self.available_from is None) == (self.hours_late is None):
            raise ValueError("set exactly one of available_from / hours_late")
        if self.available_from is not None and not OPEN_HOUR <= self.available_from < CLOSE_HOUR:
            raise ValueError(f"available_from must be within store hours {OPEN_HOUR}-{CLOSE_HOUR - 1}")
        if self.hours_late is not None and not 1 <= self.hours_late <= 8:
            raise ValueError("hours_late must be between 1 and 8")
        return self

    def window(self):
        return self.available_from, CLOSE_HOUR


class EarlyLeave(OneDayRequest):
    """Person leaves early but works the first part. NOT an absence."""
    kind: Literal["early_leave"] = "early_leave"
    employee: str
    available_until: Optional[int] = Field(None, description="24h hour they must leave by, e.g. 18")
    hours_early: Optional[int] = Field(None, description="Use only when a duration is given")

    @model_validator(mode="after")
    def check_values(self):
        if (self.available_until is None) == (self.hours_early is None):
            raise ValueError("set exactly one of available_until / hours_early")
        if self.available_until is not None and not OPEN_HOUR < self.available_until <= CLOSE_HOUR:
            raise ValueError(f"available_until must be within store hours {OPEN_HOUR + 1}-{CLOSE_HOUR}")
        if self.hours_early is not None and not 1 <= self.hours_early <= 8:
            raise ValueError("hours_early must be between 1 and 8")
        return self

    def window(self):
        return OPEN_HOUR, self.available_until


PARTIAL = (LateArrival, EarlyLeave)

Request = Annotated[Union[Absence, StaffingChange, AssignShift, LateArrival, EarlyLeave],
                    Field(discriminator="kind")]


class ParsedMessage(BaseModel):
    """What the LLM must return."""
    requests: list[Request] = []
    unsupported: list[str] = Field([], description="Things asked for that fit no request type, in a few words each")
    clarification: Optional[str] = Field(None, description="One short question, only if nothing clear can be extracted")


def asks_about_today(request, today):
    if isinstance(request, StaffingChange):
        return False
    return today in (request.days if isinstance(request, Absence) else [request.day])


def required_headcount(store, requests):
    need = {}
    for day in DAYS:
        for hour in HOURS:
            need[day, hour] = store.demand[day][hour - OPEN_HOUR]

    asked = {}
    for request in requests:
        if isinstance(request, StaffingChange):
            for hour in range(request.start_hour, request.end_hour):
                key = (request.day, hour)
                forecast = store.demand[request.day][hour - OPEN_HOUR]
                asked.setdefault(key, []).append(request.target(forecast))
    for key, targets in asked.items():
        need[key] = max(targets)

    for key, missing in store.shortfall_approved.items():
        day, hour = key.split("-")
        need[day, int(hour)] = max(0, need[day, int(hour)] - missing)
    return need


def merge_accepted(old_requests, new_requests):
    kept = list(old_requests)
    for new in new_requests:
        kept = [old for old in kept if not replaces(new, old)]
        kept.append(new)
    return kept


def replaces(new, old):
    if new == old:
        return True
    if isinstance(new, StaffingChange):
        return (isinstance(old, StaffingChange) and old.day == new.day
                and old.start_hour == new.start_hour and old.end_hour == new.end_hour)
    if isinstance(old, StaffingChange) or new.employee != old.employee:
        return False

    if isinstance(new, Absence):
        return new.start_hour is None and not isinstance(old, Absence) and old.day in new.days
    if isinstance(old, Absence):
        return False
    if isinstance(new, AssignShift) and isinstance(old, AssignShift):
        return new.day == old.day
    return type(new) is type(old) and new.day == old.day


class GroundingIssue(BaseModel):
    request_index: int
    message: str
    if_yes: dict = {}
    about_name: bool = False


YES_WORDS = {"yes", "y", "ya", "yaa", "yah", "yeah", "yep", "yup", "yess", "ok", "okay", "k", "correct", "right", "sure",
             "ha", "haa", "haaa", "han", "haan", "haann", "haanji", "hanji", "ji", "jee", "hn", "hmm", "sahi", "bilkul",
             "theek", "thik", "हाँ", "हां", "हा", "जी", "सही"}
EXTRA_WORDS = {"hai", "h", "he", "sir", "bhai", "please", "pls", "that", "is", "thats", "it", "है"}
AROUND_NAME = {"i", "meant", "mean", "matlab", "mera", "sorry", "no", "nahi", "nahin", "nhi", "na", "it", "its", "is", "hai",
               "ko", "wo", "woh", "name", "naam", "sir", "actually", "arre", "are", "its", "bola", "tha", "the", "one"}


def only_a_name(text, store):
    for mark in ".,!?'’":
        text = text.replace(mark, " " if mark == "," else "")
    words = [word for word in text.split() if word.lower() not in AROUND_NAME]
    name = " ".join(words)
    if 1 <= len(words) <= 2 and find_employee(name, store)[0]:
        return name
    return None


def is_yes(text):
    for mark in ".,!?'’":
        text = text.replace(mark, "")
    words = text.lower().split()
    return bool(words) and words[0] in YES_WORDS and all(word in YES_WORDS | EXTRA_WORDS for word in words)


def first_name(emp_id, store):
    try:
        return store.emp(emp_id).name.split()[0]
    except KeyError:
        return emp_id


def find_employee(name, store):
    words = name.strip().lower().split()
    if not words:
        return None, None, "Who do you mean?"
    text = " ".join(words)
    by_first = {}
    for employee in store.employees:
        if text in (employee.id.lower(), employee.name.lower()):
            return employee.id, None, None
        by_first[employee.name.split()[0].lower()] = employee

    first = words[0]
    if first in by_first:
        employee = by_first[first]
        real_words = employee.name.lower().split()
        if len(words) > 1 and len(real_words) > 1 and not real_words[1].startswith(words[1].rstrip(".")):
            return None, None, f"I know {employee.name}, but not {name}. Did you mean {employee.name}?"
        return employee.id, None, None

    scores = []
    for known in by_first:
        score = difflib.SequenceMatcher(None, first, known).ratio()
        scores.append((score, known))
    scores.sort(reverse=True)
    typos = [known for score, known in scores if score >= SAME_NAME]
    similar = [known.title() for score, known in scores if score >= SIMILAR_NAME][:2]

    if len(typos) == 1:
        return by_first[typos[0]].id, f"read '{name}' as {typos[0].title()}", None
    if similar:
        return None, None, f"I don't know anyone called '{name}'. Did you mean {' or '.join(similar)}?"
    known_names = ", ".join(e.name.split()[0] for e in store.employees)
    return None, None, f"I don't know anyone called '{name}' at this store. Staff: {known_names}."


def ground(parsed, store, next_store=None):
    grounded, issues, notes = [], [], []

    for index, original in enumerate(parsed.requests):
        request = original.model_copy(deep=True)
        problem = ground_one(request, store, next_store, notes)
        if problem:
            if_yes = meaning_of_yes(original, problem, store, next_store)
            issues.append(GroundingIssue(request_index=index, message=problem, if_yes=if_yes,
                                         about_name=name_is_wrong(original, store)))
        else:
            grounded.append(request)
    return grounded, issues, notes


def name_is_wrong(request, store):
    return hasattr(request, "employee") and find_employee(request.employee, store)[0] is None


def meaning_of_yes(request, problem, store, next_store):
    if problem.endswith("next week?") and next_store is not None:
        return {"week": "next"}
    if "Did you mean " not in problem or " or " in problem:
        return {}
    suggested = problem.split("Did you mean ")[1].rstrip("?")
    if find_employee(suggested, store)[0]:
        return {"employee": suggested}
    return {}


def ground_one(request, store, next_store, notes):
    if hasattr(request, "employee"):
        emp_id, note, question = find_employee(request.employee, store)
        if question:
            return question
        if note:
            notes.append(note)
        request.employee = emp_id

    week_store = store
    past_days = DAYS[:DAYS.index(store.today)]
    if request.week == "next":
        if next_store is None:
            return "Next week's roster isn't open here yet. I can only change this week."
        week_store = next_store
        past_days = []

    if isinstance(request, Absence):
        if request.permanent:
            request.week = "this"
            request.days = DAYS[DAYS.index(store.today):]
            request.start_hour = request.end_hour = None
            return None
        future_days = [day for day in request.days if day not in past_days]
        if not future_days:
            return past_message(", ".join(request.days), store, next_store)
        if len(future_days) < len(request.days):
            skipped = [day for day in request.days if day in past_days]
            notes.append(f"skipped {', '.join(skipped)} (already happened)")
            request.days = future_days
        return None

    if request.day in past_days:
        return past_message(request.day, store, next_store)
    if isinstance(request, PARTIAL):
        return set_clock_time(request, week_store, notes)
    return None


def past_message(days, store, next_store):
    text = f"{days} comes before today ({store.today}) in this week's roster, so it already happened."
    if next_store is not None:
        return text + f" Did you mean {days} next week?"
    return text + " I can only change the rest of this week; next week's roster isn't open here yet."


def set_clock_time(request, store, notes):
    who = first_name(request.employee, store)
    code = store.roster.get(request.employee, {}).get(request.day)
    span = shift_span(code) if code else None
    late = isinstance(request, LateArrival)
    hours = request.hours_late if late else request.hours_early

    if hours is not None and span is None:
        what = "be late for" if late else "leave early from"
        return f"{who} isn't rostered on {request.day}, so there's no shift to {what}. Did you mean another day?"
    if hours is not None and late:
        request.available_from = min(span[0] + hours, CLOSE_HOUR - 1)
        request.hours_late = None
    elif hours is not None:
        request.available_until = max(span[1] - hours, OPEN_HOUR + 1)
        request.hours_early = None

    if span is None:
        return None
    start, end = span
    hour = request.available_from if late else request.available_until
    evening = hour + 12
    if late:
        if hour < 12 and hour <= start < evening < end:
            return (f"Did you mean {hour:02d}:00 or {evening:02d}:00? {who}'s {request.day} shift is "
                    f"{start:02d}:00–{end:02d}:00, so {hour:02d}:00 wouldn't change anything.")
        if hour <= start:
            notes.append(f"{who} is available from {hour:02d}:00, before their {start:02d}:00 start, so nothing changes")
        elif hour < end and end - hour < MIN_SHIFT_HOURS:
            notes.append(f"from {hour:02d}:00 only {end - hour}h of {who}'s shift would be left, below the "
                         f"{MIN_SHIFT_HOURS}h minimum, so they may be taken off that day")
    else:
        if hour <= start and evening <= CLOSE_HOUR and start < evening <= end:
            return (f"Did you mean {hour:02d}:00 or {evening:02d}:00? {who}'s {request.day} shift is "
                    f"{start:02d}:00–{end:02d}:00.")
        if end <= hour:
            notes.append(f"{who} leaves at {hour:02d}:00, after their {end:02d}:00 finish, so nothing changes")
    return None


def describe(request, store):
    why = f" ({request.reason})" if request.reason else ""
    week = " next week" if request.week == "next" else ""

    if isinstance(request, StaffingChange):
        if request.extra is not None:
            amount = f"{request.extra:+d}"
        else:
            amount = f"at least {request.min_total}"
        return f"{request.day}{week} {request.start_hour:02d}:00–{request.end_hour:02d}:00: {amount} staff{why}"

    who = first_name(request.employee, store)
    if isinstance(request, Absence):
        if request.permanent:
            return f"{who} has left{why}: off for the rest of the week ({request.days[0]}–{request.days[-1]})"
        hours = ""
        if request.start_hour is not None:
            hours = f" {request.start_hour:02d}:00–{request.end_hour:02d}:00"
        return f"{who} unavailable {', '.join(request.days)}{week}{hours}{why}"
    if isinstance(request, AssignShift):
        shift = SHIFTS[request.shift]
        return f"Put {who} on {request.day}{week} {shift.name} ({shift.label})"
    if isinstance(request, LateArrival):
        when = f"{request.available_from:02d}:00" if request.available_from is not None else f"{request.hours_late}h late"
        return f"{who} arrives late on {request.day}{week}: available from {when}{why} (not an absence)"
    when = f"{request.available_until:02d}:00" if request.available_until is not None else f"{request.hours_early}h early"
    return f"{who} leaves early on {request.day}{week}: available until {when}{why} (not an absence)"
