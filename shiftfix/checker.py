import re
from typing import Optional

from pydantic import BaseModel

from .domain import CLOSE_HOUR, DAYS, HOURS, OPEN_HOUR, SHIFTS
from .requests import Absence, AssignShift, EarlyLeave, LateArrival, StaffingChange


class Violation(BaseModel):
    category: str
    rule: str
    message: str
    employee: Optional[str] = None
    day: Optional[str] = None
    hour: Optional[int] = None


class Approvals(BaseModel):
    overtime: dict[str, int] = {}
    shortfall: dict[str, int] = {}


def span(code):
    if code in SHIFTS:
        return SHIFTS[code].start, SHIFTS[code].end
    match = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", str(code))
    if not match:
        return None
    start, end = int(match[1]), int(match[2])
    if OPEN_HOUR <= start < end <= CLOSE_HOUR and 3 <= end - start <= 8:
        return start, end
    return None


def label(code):
    start, end = span(code)
    return f"{start:02d}:00–{end:02d}:00"


def hours_of(shifts):
    return sum(span(shift)[1] - span(shift)[0] for shift in shifts)


def rest_hours(first, second):
    return 24 - span(first)[1] + span(second)[0]


def on_duty(roster, day, hour, people=None):
    count = 0
    for emp_id, days in roster.items():
        shift = days.get(day)
        if shift and span(shift)[0] <= hour < span(shift)[1] and (people is None or emp_id in people):
            count += 1
    return count


def staff_needed(store, requests):
    need = {(day, hour): store.demand[day][hour - OPEN_HOUR] for day in DAYS for hour in HOURS}
    asked = {}
    for request in requests:
        if not isinstance(request, StaffingChange):
            continue
        for hour in range(request.start_hour, request.end_hour):
            forecast = store.demand[request.day][hour - OPEN_HOUR]
            if request.extra is not None:
                target = max(0, forecast + request.extra)
            else:
                target = max(forecast, request.min_total)
            asked[request.day, hour] = max(asked.get((request.day, hour), target), target)
    need.update(asked)
    return need


def absence_blocks(request, shift):
    if request.start_hour is None:
        return True
    start, end = span(shift)
    return start < request.end_hour and request.start_hour < end


def hour_passed(store, day, hour):
    return day == store.today and store.now_hour is not None and hour < store.now_hour


def already_over(store):
    notes = []
    past_days = DAYS[:DAYS.index(store.today)]
    for employee in store.employees:
        days = store.roster[employee.id]
        shifts = [days.get(day) for day in past_days if days.get(day)]
        today = days.get(store.today)
        if today and hour_passed(store, store.today, span(today)[0]):
            shifts.append(today)
        hours = hours_of(shifts)
        limit = store.rules.max_weekly_hours[employee.contract] + store.overtime_approved.get(employee.id, 0)
        if hours > limit:
            notes.append(f"{employee.name}: {hours}h worked, limit {limit}h")
        elif len(shifts) > 7 - store.rules.min_days_off:
            notes.append(f"{employee.name}: {len(shifts)} days worked, no day off")
    return notes


class Checker:
    def __init__(self, store, roster, requests, approvals, base):
        self.store = store
        self.rules = store.rules
        self.roster = roster
        self.requests = list(requests)
        self.approvals = approvals or Approvals()
        self.base = base
        self.names = {employee.id: employee.name.split()[0] for employee in store.employees}
        self.open_days = DAYS[DAYS.index(store.today):]
        self.found = []
        self.asked_today = set()
        for request in self.requests:
            if isinstance(request, StaffingChange):
                continue
            days = request.days if isinstance(request, Absence) else [request.day]
            if store.today in days:
                self.asked_today.add(request.employee)

    def report(self, category, rule, message, employee=None, day=None, hour=None):
        self.found.append(Violation(category=category, rule=rule, message=message, employee=employee, day=day, hour=hour))

    def run(self):
        self.check_format()
        if self.found:
            return self.found
        if self.base is not None:
            self.check_past()
        for employee in self.store.employees:
            self.check_person(employee)
        self.check_shop()
        self.check_staffing()
        self.check_requests()
        return self.found

    def check_format(self):
        for emp_id, name in self.names.items():
            if emp_id not in self.roster:
                self.report("format", "missing_employee", f"{name} missing from roster", emp_id)
                continue
            for day in DAYS:
                shift = self.roster[emp_id].get(day)
                if shift is not None and span(shift) is None:
                    self.report("format", "bad_shift", f"{name} {day}: unknown shift {shift!r}", emp_id, day)
        if self.found:
            return
        for emp_id in self.roster:
            if emp_id not in self.names:
                self.report("format", "unknown_employee", f"unknown employee id {emp_id!r} in roster", emp_id)

    def check_past(self):
        for emp_id, name in self.names.items():
            for day in DAYS:
                if day in self.open_days:
                    break
                if self.roster[emp_id].get(day) != self.base.get(emp_id, {}).get(day):
                    self.report("policy", "past_day",
                                f"{name}'s {day} shift was changed, but {day} already happened", emp_id, day)
        today = self.store.today
        for emp_id, name in self.names.items():
            old = self.base.get(emp_id, {}).get(today)
            new = self.roster[emp_id].get(today)
            if emp_id in self.asked_today or old == new:
                continue
            if any(shift and hour_passed(self.store, today, span(shift)[0]) for shift in (old, new)):
                self.report("policy", "already_started", f"{name}'s shift today was changed after it began", emp_id, today)

    def check_person(self, employee):
        emp_id, name = employee.id, self.names[employee.id]
        days = self.roster[emp_id]
        today = self.store.today
        shift_today = days.get(today)
        started = bool(shift_today) and emp_id not in self.asked_today and hour_passed(
            self.store, today, span(shift_today)[0])
        must_check = [day for day in self.open_days if not (started and day == today)]
        finished = [days[day] for day in DAYS if days.get(day) and day not in must_check]

        for day in employee.unavailable_days:
            if day in must_check and days.get(day):
                self.report("labour", "availability", f"{name} is not available on {day}", emp_id, day)

        shifts = [shift for shift in days.values() if shift]
        hours = hours_of(shifts)
        most_overtime = self.rules.max_overtime_hours
        overtime = self.approvals.overtime.get(emp_id, 0) + self.store.overtime_approved.get(emp_id, 0)
        if overtime > most_overtime:
            self.report("labour", "overtime_cap", f"{name}: approved overtime {overtime}h exceeds cap {most_overtime}h", emp_id)
        limit = self.rules.max_weekly_hours[employee.contract] + min(overtime, most_overtime)
        if hours > max(limit, hours_of(finished)):
            self.report("labour", "max_hours", f"{name} scheduled {hours}h > limit {limit}h", emp_id)

        if "Mon" in must_check:
            self.check_rest(emp_id, "Mon", self.store.last_week_sunday.get(emp_id), days.get("Mon"),
                            "last Sunday's", "Monday")
        for day, next_day in zip(DAYS, DAYS[1:]):
            if next_day in must_check:
                self.check_rest(emp_id, next_day, days.get(day), days.get(next_day), day, next_day)
        if "Sun" in must_check:
            self.check_rest(emp_id, "Sun", days.get("Sun"), self.store.next_monday.get(emp_id), "Sunday", "next Monday")

        most_days = max(7 - self.rules.min_days_off, len(finished))
        if len(shifts) > most_days:
            self.report("labour", "days_off",
                        f"{name} works {len(shifts)} days, needs {self.rules.min_days_off} day(s) off", emp_id)

    def check_rest(self, emp_id, day, first, second, first_day, second_day):
        if not first or not second:
            return
        rest = rest_hours(first, second)
        if rest < self.rules.min_rest_hours:
            self.report("labour", "min_rest",
                        f"{self.names[emp_id]}: only {rest}h rest between {first_day} {label(first)} "
                        f"and {second_day} {label(second)} (min {self.rules.min_rest_hours}h)", emp_id, day)

    def check_shop(self):
        cashiers = {employee.id for employee in self.store.employees if employee.pos}
        keyholders = {employee.id for employee in self.store.employees if employee.keyholder}
        last_hour = CLOSE_HOUR - 1
        for day in self.open_days:
            if self.rules.pos_every_open_hour:
                for hour in HOURS:
                    if not hour_passed(self.store, day, hour) and on_duty(self.roster, day, hour, cashiers) < 1:
                        self.report("policy", "pos_cover", f"{day} {hour:02d}:00 has no POS-certified cashier", day=day, hour=hour)
            if self.rules.keyholder_open_close:
                if not hour_passed(self.store, day, OPEN_HOUR) and on_duty(self.roster, day, OPEN_HOUR, keyholders) < 1:
                    self.report("policy", "keyholder_open", f"{day}: no keyholder to open at {OPEN_HOUR:02d}:00",
                                day=day, hour=OPEN_HOUR)
                if on_duty(self.roster, day, last_hour, keyholders) < 1:
                    self.report("policy", "keyholder_close", f"{day}: no keyholder to close at {CLOSE_HOUR:02d}:00",
                                day=day, hour=last_hour)

    def check_staffing(self):
        asked = set()
        for request in self.requests:
            if isinstance(request, StaffingChange):
                asked |= {(request.day, hour) for hour in range(request.start_hour, request.end_hour)}
        for (day, hour), need in staff_needed(self.store, self.requests).items():
            if day not in self.open_days or hour_passed(self.store, day, hour):
                continue
            have = on_duty(self.roster, day, hour)
            key = f"{day}-{hour}"
            allowed_short = self.approvals.shortfall.get(key, 0) + self.store.shortfall_approved.get(key, 0)
            if have + allowed_short < need:
                category = "request" if (day, hour) in asked else "coverage"
                self.report(category, "coverage", f"{day} {hour:02d}:00 has {have} staff, needs {need}", day=day, hour=hour)

    def check_requests(self):
        for request in self.requests:
            if isinstance(request, StaffingChange):
                continue
            emp_id = request.employee
            name = self.names.get(emp_id, emp_id)
            days = self.roster.get(emp_id, {})
            if isinstance(request, Absence):
                for day in request.days:
                    shift = days.get(day)
                    if shift and absence_blocks(request, shift):
                        self.report("request", "absence", f"{name} is absent on {day} but scheduled {label(shift)}", emp_id, day)
                continue

            day = request.day
            shift = days.get(day)
            if isinstance(request, AssignShift):
                if shift != request.shift:
                    got = label(shift) if shift else "off"
                    self.report("request", "assign", f"{name} should be on {day} {label(request.shift)}, got {got}", emp_id, day)
            elif shift and day in self.open_days:
                start, end = span(shift)
                if isinstance(request, LateArrival) and start < request.available_from:
                    self.report("request", "late_arrival", f"{name} arrives at {request.available_from:02d}:00 on {day} "
                                f"but is scheduled {label(shift)}", emp_id, day)
                if isinstance(request, EarlyLeave) and end > request.available_until:
                    self.report("request", "early_leave", f"{name} leaves at {request.available_until:02d}:00 on {day} "
                                f"but is scheduled {label(shift)}", emp_id, day)


def check(store, roster, requests=(), approvals=None, base=None):
    return Checker(store, roster, requests, approvals, base).run()


def is_rule_clean(violations):
    return not any(violation.category in ("labour", "policy", "format") for violation in violations)
