"""Independent rule checker.

Deliberately written WITHOUT importing the solver, and without sharing its helper
logic: rest hours, on-duty counts, required headcount and absence overlap are all
re-derived here from the raw data (shift start/end hours, the forecast table, the
request fields). It shares only data definitions with the rest of the code, so a
bug in a shared helper can't silently fool both the solver and the checker.
tests/test_core.py cross-checks these against the solver-side helpers.
"""
from __future__ import annotations

import re
from typing import Iterable, Literal, Optional

from pydantic import BaseModel, Field

from .domain import CLOSE_HOUR, DAYS, HOURS, OPEN_HOUR, SHIFTS, Roster, Store
from .requests import Absence, AssignShift, EarlyLeave, LateArrival, StaffingChange

# ------------------------------------------------------------------ checker-local re-derivations


def _span(code) -> Optional[tuple[int, int]]:
    """Checker's own reading of a roster cell: a template code, or an adjusted 'start-end' shift
    (3 to 8 hours, inside opening hours). Deliberately not domain.shift_span."""
    if code in SHIFTS:
        t = SHIFTS[code]
        return t.start, t.end
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", str(code))
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    if OPEN_HOUR <= a < b <= CLOSE_HOUR and 3 <= b - a <= 8:
        return a, b
    return None


def _label(code) -> str:
    a, b = _span(code)
    return f"{a:02d}:00–{b:02d}:00"


def _rest_hours(prev_code: str, next_code: str) -> int:
    """Hours between the end of prev_code (day d) and the start of next_code (day d+1)."""
    return (24 - _span(prev_code)[1]) + _span(next_code)[0]


def _on_duty(roster: Roster, day: str, hour: int, who: Optional[set] = None) -> int:
    n = 0
    for emp_id, days in roster.items():
        code = days.get(day)
        if code and _span(code)[0] <= hour < _span(code)[1] and (who is None or emp_id in who):
            n += 1
    return n


def _required(store: Store, requests: list) -> dict[tuple[str, int], int]:
    """Forecast headcount, overridden per hour by the highest staffing request covering it."""
    need = {(d, h): store.demand[d][h - OPEN_HOUR] for d in DAYS for h in HOURS}
    asked: dict[tuple[str, int], int] = {}
    for r in requests:
        if not isinstance(r, StaffingChange):
            continue
        for h in range(r.start_hour, r.end_hour):
            base = store.demand[r.day][h - OPEN_HOUR]
            if r.extra is not None:
                target = max(0, base + r.extra)
            else:
                target = max(base, r.min_total)
            asked[(r.day, h)] = max(asked.get((r.day, h), target), target)
    need.update(asked)
    return need


def _absence_blocks(r: Absence, code: str) -> bool:
    if r.start_hour is None:
        return True
    a, b = _span(code)
    return a < r.end_hour and r.start_hour < b

Category = Literal["labour", "policy", "coverage", "request", "format"]


class Violation(BaseModel):
    category: Category
    rule: str
    message: str
    employee: Optional[str] = None
    day: Optional[str] = None
    hour: Optional[int] = None


class Approvals(BaseModel):
    """Exceptions a manager explicitly approved (never invented by the system)."""
    overtime: dict[str, int] = Field(default_factory=dict)    # emp_id -> extra hours this week
    shortfall: dict[str, int] = Field(default_factory=dict)   # "Sat-18" -> people short accepted

    def is_empty(self) -> bool:
        return not self.overtime and not self.shortfall


def check(store: Store, roster: Roster, requests: Iterable = (), approvals: Optional[Approvals] = None,
          base: Optional[Roster] = None) -> list[Violation]:
    """base: the roster before the change. If given, edits to days before today are violations."""
    requests = list(requests)
    approvals = approvals or Approvals()
    rules = store.rules
    v: list[Violation] = []
    names = {e.id: e.name.split()[0] for e in store.employees}

    # ---- format: every employee present, every day present, valid codes
    for e in store.employees:
        if e.id not in roster:
            v.append(Violation(category="format", rule="missing_employee", employee=e.id,
                               message=f"{names[e.id]} missing from roster"))
            continue
        for d in DAYS:
            s = roster[e.id].get(d)
            if s is not None and _span(s) is None:
                v.append(Violation(category="format", rule="bad_shift", employee=e.id, day=d,
                                   message=f"{names[e.id]} {d}: unknown shift {s!r}"))
    if any(x.category == "format" for x in v):
        return v
    for emp_id in roster:
        if emp_id not in names:
            v.append(Violation(category="format", rule="unknown_employee", employee=emp_id,
                               message=f"unknown employee id {emp_id!r} in roster"))
    if v:
        return v

    # ---- the past is fixed
    if base is not None:
        for e in store.employees:
            for d in DAYS[:DAYS.index(store.today)]:
                if roster[e.id].get(d) != base.get(e.id, {}).get(d):
                    v.append(Violation(category="policy", rule="past_day", employee=e.id, day=d,
                                       message=f"{names[e.id]}'s {d} shift was changed, but {d} already happened"))

    # Daily rules apply from today on: days before today already happened (and are locked).
    # Weekly totals (hours, days off) always count the whole week.
    live = set(DAYS[DAYS.index(store.today):])

    # ---- labour rules
    for e in store.employees:
        days = roster[e.id]
        # standing availability
        for d in e.unavailable_days:
            if d in live and days.get(d):
                v.append(Violation(category="labour", rule="availability", employee=e.id, day=d,
                                   message=f"{names[e.id]} is not available on {d}"))
        # weekly hours (+ approved overtime, itself capped)
        hrs = sum(_span(s)[1] - _span(s)[0] for s in days.values() if s)
        ot = approvals.overtime.get(e.id, 0) + store.overtime_approved.get(e.id, 0)
        if ot > rules.max_overtime_hours:
            v.append(Violation(category="labour", rule="overtime_cap", employee=e.id,
                               message=f"{names[e.id]}: approved overtime {ot}h exceeds cap {rules.max_overtime_hours}h"))
        limit = rules.max_weekly_hours[e.contract] + min(ot, rules.max_overtime_hours)
        if hrs > limit:
            v.append(Violation(category="labour", rule="max_hours", employee=e.id,
                               message=f"{names[e.id]} scheduled {hrs}h > limit {limit}h"))
        # rest across the week boundary: last week's Sunday -> this Monday
        prev = store.last_week_sunday.get(e.id)
        mon = days.get("Mon")
        if "Mon" in live and prev and mon and _rest_hours(prev, mon) < rules.min_rest_hours:
            v.append(Violation(category="labour", rule="min_rest", employee=e.id, day="Mon",
                               message=f"{names[e.id]}: only {_rest_hours(prev, mon)}h rest between last Sunday's "
                                       f"{_label(prev)} and Monday {_label(mon)} (min {rules.min_rest_hours}h)"))
        # rest between consecutive days (within the week)
        for i in range(len(DAYS) - 1):
            a, b = days.get(DAYS[i]), days.get(DAYS[i + 1])
            if DAYS[i + 1] in live and a and b and _rest_hours(a, b) < rules.min_rest_hours:
                rest = _rest_hours(a, b)
                v.append(Violation(category="labour", rule="min_rest", employee=e.id, day=DAYS[i + 1],
                                   message=f"{names[e.id]}: only {rest}h rest between {DAYS[i]} {_label(a)} "
                                           f"and {DAYS[i + 1]} {_label(b)} (min {rules.min_rest_hours}h)"))
        # days off
        worked = sum(1 for s in days.values() if s)
        if 7 - worked < rules.min_days_off:
            v.append(Violation(category="labour", rule="days_off", employee=e.id,
                               message=f"{names[e.id]} works {worked} days, needs {rules.min_days_off} day(s) off"))

    # ---- store policy
    pos = {e.id for e in store.employees if e.pos}
    keys = {e.id for e in store.employees if e.keyholder}
    for d in DAYS:
        if d not in live:
            continue
        if rules.pos_every_open_hour:
            for h in HOURS:
                if _on_duty(roster, d, h, pos) < 1:
                    v.append(Violation(category="policy", rule="pos_cover", day=d, hour=h,
                                       message=f"{d} {h:02d}:00 has no POS-certified cashier"))
        if rules.keyholder_open_close:
            if _on_duty(roster, d, OPEN_HOUR, keys) < 1:
                v.append(Violation(category="policy", rule="keyholder_open", day=d, hour=OPEN_HOUR,
                                   message=f"{d}: no keyholder to open at {OPEN_HOUR:02d}:00"))
            if _on_duty(roster, d, CLOSE_HOUR - 1, keys) < 1:
                v.append(Violation(category="policy", rule="keyholder_close", day=d, hour=CLOSE_HOUR - 1,
                                   message=f"{d}: no keyholder to close at {CLOSE_HOUR:02d}:00"))

    # ---- coverage (forecast + staffing requests)
    req_hours = {(r.day, h) for r in requests if isinstance(r, StaffingChange) for h in range(r.start_hour, r.end_hour)}
    for (d, h), need in _required(store, requests).items():
        if d not in live:
            continue
        have = _on_duty(roster, d, h)
        allowed_short = approvals.shortfall.get(f"{d}-{h}", 0)
        if have + allowed_short < need:
            cat = "request" if (d, h) in req_hours else "coverage"
            v.append(Violation(category=cat, rule="coverage", day=d, hour=h,
                               message=f"{d} {h:02d}:00 has {have} staff, needs {need}"))

    # ---- explicit requests
    for r in requests:
        if isinstance(r, Absence):
            for d in r.days:
                s = roster.get(r.employee, {}).get(d)
                if s and _absence_blocks(r, s):
                    v.append(Violation(category="request", rule="absence", employee=r.employee, day=d,
                                       message=f"{names.get(r.employee, r.employee)} is absent on {d} but scheduled {_label(s)}"))
        elif isinstance(r, (LateArrival, EarlyLeave)):
            s = roster.get(r.employee, {}).get(r.day)
            if s and r.day in live:
                lo = r.available_from if isinstance(r, LateArrival) else OPEN_HOUR
                hi = r.available_until if isinstance(r, EarlyLeave) else CLOSE_HOUR
                a, b = _span(s)
                if a < lo or b > hi:
                    when = f"arrives at {lo:02d}:00" if isinstance(r, LateArrival) else f"leaves at {hi:02d}:00"
                    v.append(Violation(category="request", rule="late_arrival" if isinstance(r, LateArrival)
                                       else "early_leave", employee=r.employee, day=r.day,
                                       message=f"{names.get(r.employee, r.employee)} {when} on {r.day} but is "
                                               f"scheduled {_label(s)}"))
        elif isinstance(r, AssignShift):
            s = roster.get(r.employee, {}).get(r.day)
            if s != r.shift:
                v.append(Violation(category="request", rule="assign", employee=r.employee, day=r.day,
                                   message=f"{names.get(r.employee, r.employee)} should be on {r.day} {_label(r.shift)}, got {_label(s) if s else 'off'}"))
    return v


def is_rule_clean(violations: list[Violation]) -> bool:
    """No labour / policy / format violations (the things that must never break)."""
    return not any(x.category in ("labour", "policy", "format") for x in violations)
