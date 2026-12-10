"""Typed manager requests: the ONLY thing the LLM is allowed to produce.

The LLM never writes a roster. It translates a message into a list of these
requests, which are then grounded (names resolved, hours validated) by
deterministic code before the solver ever sees them.
"""
from __future__ import annotations

import difflib
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from .domain import CLOSE_HOUR, DAYS, HOURS, MIN_SHIFT_HOURS, OPEN_HOUR, SHIFTS, Store, shift_span

_DAY_ALIASES = {
    **{d.lower(): d for d in DAYS},
    "monday": "Mon", "tuesday": "Tue", "tues": "Tue", "wednesday": "Wed",
    "thursday": "Thu", "thurs": "Thu", "friday": "Fri", "saturday": "Sat",
    "sunday": "Sun",
}


def _norm_day(v: str) -> str:
    key = str(v).strip().lower().rstrip(".")
    if key in _DAY_ALIASES:
        return _DAY_ALIASES[key]
    raise ValueError(f"unknown day {v!r}; use one of {DAYS}")


class Absence(BaseModel):
    """Employee cannot work (sick, leave, wedding...). Optional partial window."""
    kind: Literal["absence"] = "absence"
    employee: str
    days: list[str]
    start_hour: Optional[int] = Field(None, description="Only unavailable from this hour (24h). Omit for whole day.")
    end_hour: Optional[int] = Field(None, description="Only unavailable until this hour (24h). Omit for whole day.")
    reason: Optional[str] = None
    permanent: bool = Field(False, description="True if the person has left for good (resigned, quit, fired, "
                                               "passed away). Code then marks them off for every remaining day.")

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("absence needs at least one day")
        return sorted({_norm_day(d) for d in v}, key=DAYS.index)

    @model_validator(mode="after")
    def _window(self):
        if (self.start_hour is None) != (self.end_hour is None):
            # One side given: fill the other with the store boundary.
            self.start_hour = OPEN_HOUR if self.start_hour is None else self.start_hour
            self.end_hour = CLOSE_HOUR if self.end_hour is None else self.end_hour
        if self.start_hour is not None:
            if not (OPEN_HOUR <= self.start_hour < self.end_hour <= CLOSE_HOUR):
                raise ValueError(f"absence window must be within {OPEN_HOUR}-{CLOSE_HOUR} and start<end")
        return self

    def blocks(self, shift_code: str) -> bool:
        """True if this absence makes the employee unable to work the given shift."""
        if self.start_hour is None:
            return True
        a, b = shift_span(shift_code)
        return a < self.end_hour and self.start_hour < b


class StaffingChange(BaseModel):
    """Change the required headcount for a time window on one day."""
    kind: Literal["staffing"] = "staffing"
    day: str
    start_hour: int
    end_hour: int
    extra: Optional[int] = Field(None, description="People needed ON TOP of the forecast (e.g. +2)")
    min_total: Optional[int] = Field(None, description="Absolute minimum headcount in the window")
    reason: Optional[str] = None

    @field_validator("day")
    @classmethod
    def _day(cls, v: str) -> str:
        return _norm_day(v)

    @model_validator(mode="after")
    def _check(self):
        if not (OPEN_HOUR <= self.start_hour < self.end_hour <= CLOSE_HOUR):
            raise ValueError(f"window must be within {OPEN_HOUR}-{CLOSE_HOUR} and start<end")
        if (self.extra is None) == (self.min_total is None):
            raise ValueError("set exactly one of extra / min_total")
        if self.extra is not None and not (-5 <= self.extra <= 10):
            raise ValueError("extra must be between -5 and 10")
        if self.min_total is not None and not (0 <= self.min_total <= 12):
            raise ValueError("min_total must be between 0 and 12")
        return self

    def target(self, base: int) -> int:
        if self.extra is not None:
            return max(0, base + self.extra)
        return max(base, self.min_total)  # an absolute floor never lowers the forecast


class AssignShift(BaseModel):
    """Manager explicitly wants a person on a given shift."""
    kind: Literal["assign"] = "assign"
    employee: str
    day: str
    shift: Literal["M", "D", "E", "P"]
    reason: Optional[str] = None

    @field_validator("day")
    @classmethod
    def _day(cls, v: str) -> str:
        return _norm_day(v)


class LateArrival(BaseModel):
    """Person comes in late but still works the rest of the day: NOT an absence.
    Give either a clock time (available_from) or a duration (hours_late); code resolves the
    duration against the person's actual shift that day."""
    kind: Literal["late_arrival"] = "late_arrival"
    employee: str
    day: str
    available_from: Optional[int] = Field(None, description="24h hour they can start, e.g. 16 for '4 baje ke baad'")
    hours_late: Optional[int] = Field(None, description="Use instead of available_from when only a duration is given")
    reason: Optional[str] = None

    @field_validator("day")
    @classmethod
    def _day(cls, v: str) -> str:
        return _norm_day(v)

    @model_validator(mode="after")
    def _check(self):
        if (self.available_from is None) == (self.hours_late is None):
            raise ValueError("set exactly one of available_from / hours_late")
        if self.available_from is not None and not (OPEN_HOUR <= self.available_from < CLOSE_HOUR):
            raise ValueError(f"available_from must be a 24h hour within store hours {OPEN_HOUR}-{CLOSE_HOUR - 1}")
        if self.hours_late is not None and not (1 <= self.hours_late <= 8):
            raise ValueError("hours_late must be between 1 and 8")
        return self

    def window(self) -> tuple[int, int]:
        return self.available_from, CLOSE_HOUR


class EarlyLeave(BaseModel):
    """Person has to leave early but works the first part of the day: NOT an absence."""
    kind: Literal["early_leave"] = "early_leave"
    employee: str
    day: str
    available_until: Optional[int] = Field(None, description="24h hour they must leave by, e.g. 18 for 'leave at 6 pm'")
    hours_early: Optional[int] = Field(None, description="Use instead of available_until when only a duration is given")
    reason: Optional[str] = None

    @field_validator("day")
    @classmethod
    def _day(cls, v: str) -> str:
        return _norm_day(v)

    @model_validator(mode="after")
    def _check(self):
        if (self.available_until is None) == (self.hours_early is None):
            raise ValueError("set exactly one of available_until / hours_early")
        if self.available_until is not None and not (OPEN_HOUR < self.available_until <= CLOSE_HOUR):
            raise ValueError(f"available_until must be a 24h hour within store hours {OPEN_HOUR + 1}-{CLOSE_HOUR}")
        if self.hours_early is not None and not (1 <= self.hours_early <= 8):
            raise ValueError("hours_early must be between 1 and 8")
        return self

    def window(self) -> tuple[int, int]:
        return OPEN_HOUR, self.available_until


PARTIAL = (LateArrival, EarlyLeave)

Request = Annotated[Union[Absence, StaffingChange, AssignShift, LateArrival, EarlyLeave],
                    Field(discriminator="kind")]


class ParsedMessage(BaseModel):
    """What the LLM must return."""
    requests: list[Request] = Field(default_factory=list)
    clarification: Optional[str] = Field(
        None, description="If the message is ambiguous or names an unknown person, a short question for the manager.")


def required_headcount(store: Store, requests) -> dict[tuple[str, int], int]:
    """Required headcount per (day, hour): the forecast, overridden by any staffing
    request covering that hour (max over overlapping requests). Shared by solver and checker
    so both agree on what the manager asked for."""
    t = {(d, h): store.demand[d][h - OPEN_HOUR] for d in DAYS for h in HOURS}
    asked: dict[tuple[str, int], list[int]] = {}
    for r in requests:
        if isinstance(r, StaffingChange):
            for h in range(r.start_hour, r.end_hour):
                asked.setdefault((r.day, h), []).append(r.target(store.demand[r.day][h - OPEN_HOUR]))
    for k, vals in asked.items():
        t[k] = max(vals)
    return t


# --------------------------------------------------------------------------- grounding

class GroundingIssue(BaseModel):
    request_index: int
    message: str


def resolve_employee(name: str, store: Store) -> tuple[Optional[str], Optional[str]]:
    """Map a free-text name to an employee id. Returns (emp_id, note)."""
    raw = name.strip().lower()
    by_first = {e.name.split()[0].lower(): e.id for e in store.employees}
    by_full = {e.name.lower(): e.id for e in store.employees}
    by_id = {e.id.lower(): e.id for e in store.employees}
    for table in (by_id, by_full, by_first):
        if raw in table:
            return table[raw], None
    first = raw.split()[0] if raw.split() else raw
    if first in by_first:
        return by_first[first], None
    close = difflib.get_close_matches(first, list(by_first), n=2, cutoff=0.75)
    if len(close) == 1:
        return by_first[close[0]], f"interpreted '{name}' as {close[0].title()}"
    return None, None


def ground(parsed: ParsedMessage, store: Store) -> tuple[list, list[GroundingIssue], list[str]]:
    """Resolve names to ids. Returns (grounded_requests, issues, notes).

    Any issue means we must NOT solve: we ask the manager instead.
    """
    out, issues, notes = [], [], []
    for i, r in enumerate(parsed.requests):
        r = r.model_copy(deep=True)
        if hasattr(r, "employee"):
            emp_id, note = resolve_employee(r.employee, store)
            if emp_id is None:
                known = ", ".join(e.name.split()[0] for e in store.employees)
                issues.append(GroundingIssue(
                    request_index=i,
                    message=f"I don't know anyone called '{r.employee}' at this store. Staff: {known}."))
                continue
            if note:
                notes.append(note)
            r.employee = emp_id
        past = set(DAYS[:DAYS.index(store.today)])
        if isinstance(r, Absence) and r.permanent:
            r.days = DAYS[DAYS.index(store.today):]          # the code decides the days, not the LLM
            r.start_hour = r.end_hour = None
        if isinstance(r, Absence):
            future = [d for d in r.days if d not in past]
            if not future:
                issues.append(GroundingIssue(request_index=i, message=(
                    f"{', '.join(r.days)} comes before today ({store.today}) in this week's roster, so it already "
                    "happened. I can only change the rest of this week; next week's roster isn't open here yet.")))
                continue
            if len(future) < len(r.days):
                notes.append(f"skipped {', '.join(d for d in r.days if d in past)} (already happened)")
                r.days = future
        elif r.day in past:
            issues.append(GroundingIssue(request_index=i, message=(
                f"{r.day} comes before today ({store.today}) in this week's roster, so it already happened. "
                "I can only change the rest of this week; next week's roster isn't open here yet.")))
            continue
        if isinstance(r, PARTIAL):
            problem = _resolve_partial(r, store, notes)
            if problem:
                issues.append(GroundingIssue(request_index=i, message=problem))
                continue
        out.append(r)
    return out, issues, notes


def _resolve_partial(r, store: Store, notes: list[str]) -> Optional[str]:
    """Turn durations into clock times using the person's real shift, and catch AM/PM ambiguity.
    Returns a question for the manager if we shouldn't guess, else None (r is updated in place)."""
    who = _name(r.employee, store)
    code = store.roster.get(r.employee, {}).get(r.day)
    span = shift_span(code) if code else None
    if isinstance(r, LateArrival):
        if r.hours_late is not None:
            if not span:
                return (f"{who} isn't rostered on {r.day}, so there's no shift to be late for. "
                        "Did you mean another day?")
            r.available_from = min(span[0] + r.hours_late, CLOSE_HOUR - 1)
            r.hours_late = None
        h = r.available_from
        # "9 baje ke baad": 09:00 wouldn't affect a shift starting later, 21:00 would -> ask, don't guess.
        if span and h < 12 and h <= span[0] and span[0] < h + 12 < span[1]:
            return (f"Did you mean {h:02d}:00 or {h + 12:02d}:00? {who}'s {r.day} shift is "
                    f"{span[0]:02d}:00–{span[1]:02d}:00, so {h:02d}:00 wouldn't change anything.")
        if span and h <= span[0]:
            notes.append(f"{who} is available from {h:02d}:00, before their {span[0]:02d}:00 start, so nothing changes")
        if span and span[1] - max(h, span[0]) < MIN_SHIFT_HOURS and h < span[1]:
            notes.append(f"from {h:02d}:00 only {span[1] - max(h, span[0])}h of {who}'s shift would be left, "
                         f"below the {MIN_SHIFT_HOURS}h minimum, so they may be taken off that day")
    else:
        if r.hours_early is not None:
            if not span:
                return (f"{who} isn't rostered on {r.day}, so there's no shift to leave early from. "
                        "Did you mean another day?")
            r.available_until = max(span[1] - r.hours_early, OPEN_HOUR + 1)
            r.hours_early = None
        h = r.available_until
        if span and h <= 12 and h + 12 <= CLOSE_HOUR and h <= span[0] and span[0] < h + 12 <= span[1]:
            return (f"Did you mean {h:02d}:00 or {h + 12:02d}:00? {who}'s {r.day} shift is "
                    f"{span[0]:02d}:00–{span[1]:02d}:00.")
        if span and span[1] <= h:
            notes.append(f"{who} leaves at {h:02d}:00, after their {span[1]:02d}:00 finish, so nothing changes")
    return None


def describe(r, store: Store) -> str:
    """One-line human description of a grounded request."""
    if isinstance(r, Absence) and r.permanent:
        why = f" ({r.reason})" if r.reason else ""
        return f"{_name(r.employee, store)} has left{why}: off for the rest of the week ({r.days[0]}–{r.days[-1]})"
    if isinstance(r, Absence):
        who = _name(r.employee, store)
        days = ", ".join(r.days)
        win = "" if r.start_hour is None else f" {r.start_hour:02d}:00–{r.end_hour:02d}:00"
        why = f" ({r.reason})" if r.reason else ""
        return f"{who} unavailable {days}{win}{why}"
    if isinstance(r, StaffingChange):
        amt = f"+{r.extra}" if r.extra is not None and r.extra >= 0 else (
            f"{r.extra}" if r.extra is not None else f"at least {r.min_total}")
        why = f" ({r.reason})" if r.reason else ""
        return f"{r.day} {r.start_hour:02d}:00–{r.end_hour:02d}:00: {amt} staff{why}"
    if isinstance(r, AssignShift):
        s = SHIFTS[r.shift]
        return f"Put {_name(r.employee, store)} on {r.day} {s.name} ({s.label})"
    if isinstance(r, LateArrival):
        why = f" ({r.reason})" if r.reason else ""
        when = f"{r.available_from:02d}:00" if r.available_from is not None else f"{r.hours_late}h late"
        return f"{_name(r.employee, store)} arrives late on {r.day}: available from {when}{why} (not an absence)"
    if isinstance(r, EarlyLeave):
        why = f" ({r.reason})" if r.reason else ""
        when = f"{r.available_until:02d}:00" if r.available_until is not None else f"{r.hours_early}h early"
        return f"{_name(r.employee, store)} leaves early on {r.day}: available until {when}{why} (not an absence)"
    return str(r)


def _name(emp_id: str, store: Store) -> str:
    try:
        return store.emp(emp_id).name.split()[0]
    except KeyError:
        return emp_id
