import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Optional

from ortools.sat.python import cp_model

from .checker import Approvals
from .domain import (CLOSE_HOUR, DAYS, HOURS, MIN_SHIFT_HOURS, OPEN_HOUR, SHIFTS, custom_code, rest_ok,
                     shift_covers, shift_hours, shift_span)
from .requests import PARTIAL, Absence, AssignShift, StaffingChange, asks_about_today, required_headcount

COST_CALL_IN = 12_000
COST_CANCEL = 11_000
COST_MOVE = 10_000
COST_BEND_RULE = 100_000_000
COST_PER_PAST_COVER = {"spread_load": 6_000, "fewest_changes": 50}

CAN_BEND = {"hours", "cover", "staffing", "assign"}


@dataclass(frozen=True)
class Tag:
    kind: str
    emp: Optional[str] = None
    day: Optional[str] = None
    hour: Optional[int] = None
    req: Optional[int] = None


@dataclass
class Change:
    emp: str
    day: str
    old: Optional[str]
    new: Optional[str]

    @property
    def kind(self):
        if self.old is None:
            return "call_in"
        if self.new is None:
            return "cancel"
        return "move"


@dataclass
class Option:
    kind: str
    approvals: Approvals
    roster: dict
    changes: list
    dropped: list
    overtime_hours: int
    short_person_hours: int
    proven_minimal: bool


@dataclass
class RepairResult:
    status: str
    roster: Optional[dict] = None
    changes: list = field(default_factory=list)
    core: list = field(default_factory=list)
    options: list = field(default_factory=list)
    trace: list = field(default_factory=list)
    error: Optional[str] = None
    proven: bool = True


def diff(old, new):
    changes = []
    for emp_id in new:
        for day in DAYS:
            before = old.get(emp_id, {}).get(day)
            after = new[emp_id].get(day)
            if before != after:
                changes.append(Change(emp_id, day, before, after))
    changes.sort(key=lambda change: (DAYS.index(change.day), change.emp))
    return changes


class RosterModel:
    def __init__(self, store, requests, base, name_rules, bend_hours=False, bend_cover=False, skip=(),
                 minimize_changes=True):
        self.store = store
        self.rules = store.rules
        self.base = base
        self.name_rules = name_rules
        self.requests = [(i, request) for i, request in enumerate(requests) if i not in skip]
        self.people = [employee.id for employee in store.employees]
        self.today = store.today
        self.open_days = DAYS[DAYS.index(self.today):]
        self.model = cp_model.CpModel()
        self.switches_by_rule = {}
        self.overtime = {}
        self.short = {}

        self.list_possible_shifts()
        self.make_switches()
        self.lock_finished_shifts()
        self.add_people_rules()
        self.add_hour_limits(bend_hours)
        self.add_rest_rules()
        self.add_days_off()
        self.add_shop_rules()
        self.add_staff_needed(bend_cover)
        self.add_cost(minimize_changes)

    def add_rule(self, rule, tag):
        if not self.name_rules:
            return
        if tag not in self.switches_by_rule:
            self.switches_by_rule[tag] = self.model.NewBoolVar(f"rule_{len(self.switches_by_rule)}")
        rule.OnlyEnforceIf(self.switches_by_rule[tag])

    def list_possible_shifts(self):
        windows = {}
        for _, request in self.requests:
            if isinstance(request, PARTIAL):
                key = (request.employee, request.day)
                start, end = request.window()
                old_start, old_end = windows.get(key, (OPEN_HOUR, CLOSE_HOUR))
                windows[key] = (max(start, old_start), min(end, old_end))

        self.shifts = {}
        self.same_shift = {}
        for emp_id in self.people:
            for day in DAYS:
                current = self.base[emp_id].get(day)
                shifts = list(SHIFTS)
                if current and current not in shifts:
                    shifts.append(current)
                same = current
                if (emp_id, day) in windows:
                    shifts, same = self.trim_shifts(shifts, current, windows[emp_id, day])
                self.shifts[emp_id, day] = shifts
                self.same_shift[emp_id, day] = same

    def trim_shifts(self, shifts, current, window):
        result = list(shifts)
        same = current
        for shift in shifts:
            start, end = shift_span(shift)
            new_start, new_end = max(start, window[0]), min(end, window[1])
            long_enough = new_end - new_start >= MIN_SHIFT_HOURS
            if long_enough and (new_start, new_end) != (start, end):
                trimmed = custom_code(new_start, new_end)
                if trimmed not in result:
                    result.append(trimmed)
                if shift == current:
                    same = trimmed
        if current and same == current:
            start, end = shift_span(current)
            if start < window[0] or end > window[1]:
                same = None
        return result, same

    def make_switches(self):
        self.switch = {}
        for emp_id in self.people:
            for day in DAYS:
                for shift in self.shifts[emp_id, day]:
                    self.switch[emp_id, day, shift] = self.model.NewBoolVar(f"{emp_id}_{day}_{shift}")
        self.works = {}
        for emp_id in self.people:
            for day in DAYS:
                switches = [self.switch[emp_id, day, shift] for shift in self.shifts[emp_id, day]]
                self.works[emp_id, day] = sum(switches)
                self.model.AddAtMostOne(switches)

    def hour_passed(self, day, hour):
        return day == self.today and self.store.now_hour is not None and hour < self.store.now_hour

    def keep_shift(self, emp_id, day):
        for shift in self.shifts[emp_id, day]:
            wanted = 1 if self.base[emp_id].get(day) == shift else 0
            self.model.Add(self.switch[emp_id, day, shift] == wanted)

    def lock_finished_shifts(self):
        past_days = [day for day in DAYS if day not in self.open_days]
        for day in past_days:
            for emp_id in self.people:
                self.keep_shift(emp_id, day)

        asked_today = {request.employee for _, request in self.requests if asks_about_today(request, self.today)}
        self.started = set()
        for emp_id in self.people:
            current = self.base[emp_id].get(self.today)
            if emp_id in asked_today:
                continue
            if current and self.hour_passed(self.today, shift_span(current)[0]):
                self.started.add(emp_id)
                self.keep_shift(emp_id, self.today)
                continue
            for shift in self.shifts[emp_id, self.today]:
                if self.hour_passed(self.today, shift_span(shift)[0]):
                    self.model.Add(self.switch[emp_id, self.today, shift] == 0)

        self.finished = {}
        for emp_id in self.people:
            days = past_days + ([self.today] if emp_id in self.started else [])
            self.finished[emp_id] = [self.base[emp_id][day] for day in days if self.base[emp_id].get(day)]

    def is_locked(self, emp_id, day):
        return day == self.today and emp_id in self.started

    def add_people_rules(self):
        for employee in self.store.employees:
            for day in employee.unavailable_days:
                if day in self.open_days and not self.is_locked(employee.id, day):
                    self.add_rule(self.model.Add(self.works[employee.id, day] == 0),
                                  Tag("avail", emp=employee.id, day=day))

        for i, request in self.requests:
            if isinstance(request, Absence):
                for day in request.days:
                    for shift in self.shifts[request.employee, day]:
                        if request.blocks(shift):
                            self.add_rule(self.model.Add(self.switch[request.employee, day, shift] == 0),
                                          Tag("absence", emp=request.employee, req=i))

        for i, request in self.requests:
            if isinstance(request, PARTIAL):
                earliest, latest = request.window()
                for shift in self.shifts[request.employee, request.day]:
                    start, end = shift_span(shift)
                    if start < earliest or end > latest:
                        self.add_rule(self.model.Add(self.switch[request.employee, request.day, shift] == 0),
                                      Tag("partial", emp=request.employee, day=request.day, req=i))

        for i, request in self.requests:
            if isinstance(request, AssignShift):
                self.add_rule(self.model.Add(self.switch[request.employee, request.day, request.shift] == 1),
                              Tag("assign", emp=request.employee, day=request.day, req=i))

    def add_hour_limits(self, bend_hours):
        self.hours = {}
        for emp_id in self.people:
            hours = sum(shift_hours(shift) * self.switch[emp_id, day, shift]
                        for day in DAYS for shift in self.shifts[emp_id, day])
            self.hours[emp_id] = hours
            finished_hours = sum(shift_hours(shift) for shift in self.finished[emp_id])
            limit = max(self.store.max_hours(emp_id), finished_hours)
            if bend_hours:
                already_approved = self.store.overtime_approved.get(emp_id, 0)
                most = max(0, self.rules.max_overtime_hours - already_approved)
                self.overtime[emp_id] = self.model.NewIntVar(0, most, f"overtime_{emp_id}")
                self.model.Add(hours <= limit + self.overtime[emp_id])
            else:
                self.add_rule(self.model.Add(hours <= limit), Tag("hours", emp=emp_id))

    def add_rest_rules(self):
        min_rest = self.rules.min_rest_hours
        if "Mon" in self.open_days:
            for emp_id in self.people:
                last_sunday = self.store.last_week_sunday.get(emp_id)
                if not last_sunday or self.is_locked(emp_id, "Mon"):
                    continue
                for shift in self.shifts[emp_id, "Mon"]:
                    if not rest_ok(last_sunday, shift, min_rest):
                        self.add_rule(self.model.Add(self.switch[emp_id, "Mon", shift] == 0), Tag("rest", emp=emp_id))

        for emp_id in self.people:
            for day, next_day in zip(DAYS, DAYS[1:]):
                if next_day not in self.open_days or self.is_locked(emp_id, next_day):
                    continue
                for first in self.shifts[emp_id, day]:
                    for second in self.shifts[emp_id, next_day]:
                        if not rest_ok(first, second, min_rest):
                            not_first = self.switch[emp_id, day, first].Not()
                            not_second = self.switch[emp_id, next_day, second].Not()
                            self.add_rule(self.model.AddBoolOr([not_first, not_second]), Tag("rest", emp=emp_id))

        for emp_id in self.people:
            next_monday = self.store.next_monday.get(emp_id)
            if not next_monday or self.is_locked(emp_id, "Sun"):
                continue
            for shift in self.shifts[emp_id, "Sun"]:
                if not rest_ok(shift, next_monday, min_rest):
                    self.add_rule(self.model.Add(self.switch[emp_id, "Sun", shift] == 0), Tag("rest", emp=emp_id))

    def add_days_off(self):
        for emp_id in self.people:
            most_days = max(7 - self.rules.min_days_off, len(self.finished[emp_id]))
            days_worked = sum(self.works[emp_id, day] for day in DAYS)
            self.add_rule(self.model.Add(days_worked <= most_days), Tag("dayoff", emp=emp_id))

    def on_duty(self, day, hour, people=None):
        return sum(self.switch[emp_id, day, shift]
                   for emp_id in self.people if people is None or emp_id in people
                   for shift in self.shifts[emp_id, day] if shift_covers(shift, hour))

    def add_shop_rules(self):
        cashiers = {employee.id for employee in self.store.employees if employee.pos}
        keyholders = {employee.id for employee in self.store.employees if employee.keyholder}
        for day in self.open_days:
            if self.rules.pos_every_open_hour:
                for hour in HOURS:
                    if not self.hour_passed(day, hour):
                        self.add_rule(self.model.Add(self.on_duty(day, hour, cashiers) >= 1),
                                      Tag("pos", day=day, hour=hour))
            if self.rules.keyholder_open_close:
                if not self.hour_passed(day, OPEN_HOUR):
                    self.add_rule(self.model.Add(self.on_duty(day, OPEN_HOUR, keyholders) >= 1),
                                  Tag("key_open", day=day))
                self.add_rule(self.model.Add(self.on_duty(day, CLOSE_HOUR - 1, keyholders) >= 1),
                              Tag("key_close", day=day))

    def add_staff_needed(self, bend_cover):
        need = required_headcount(self.store, [request for _, request in self.requests])
        for day in self.open_days:
            for hour in HOURS:
                if self.hour_passed(day, hour):
                    continue
                needed = need[day, hour]
                on_duty = self.on_duty(day, hour)
                if bend_cover:
                    self.short[day, hour] = self.model.NewIntVar(0, needed, f"short_{day}_{hour}")
                    self.model.Add(on_duty + self.short[day, hour] >= needed)
                    continue
                forecast = self.store.demand[day][hour - OPEN_HOUR]
                normal = min(forecast, needed)
                self.add_rule(self.model.Add(on_duty >= normal), Tag("cover", day=day, hour=hour))
                approved_short = self.store.shortfall_approved.get(f"{day}-{hour}", 0)
                for i, request in self.requests:
                    if not isinstance(request, StaffingChange) or request.day != day:
                        continue
                    if request.start_hour <= hour < request.end_hour:
                        target = max(0, request.target(forecast) - approved_short)
                        if target > normal:
                            self.add_rule(self.model.Add(on_duty >= target), Tag("staffing", day=day, req=i))

    def add_cost(self, minimize_changes):
        cost = []
        past_cover_cost = COST_PER_PAST_COVER.get(self.store.fairness, 0)
        if minimize_changes:
            for emp_id in self.people:
                call_in_cost = COST_CALL_IN + past_cover_cost * self.store.burden(emp_id)
                for day in DAYS:
                    works = self.works[emp_id, day]
                    same = self.same_shift[emp_id, day]
                    if self.base[emp_id].get(day) is None:
                        cost.append(call_in_cost * works)
                        continue
                    keeps_shift = self.switch[emp_id, day, same] if same else 0
                    cost.append(COST_CANCEL * (1 - works) + COST_MOVE * (works - keeps_shift))
        cost.append(sum(self.hours.values()))
        cost.append(COST_BEND_RULE * (sum(self.overtime.values()) + sum(self.short.values())))
        if self.overtime and past_cover_cost:
            cost.append(sum(10 * self.store.burden(emp_id) * hours for emp_id, hours in self.overtime.items()))
        self.model.Minimize(sum(cost))

    def read_roster(self, solver):
        roster = {}
        for emp_id in self.people:
            roster[emp_id] = {}
            for day in DAYS:
                roster[emp_id][day] = None
                for shift in self.shifts[emp_id, day]:
                    if solver.Value(self.switch[emp_id, day, shift]):
                        roster[emp_id][day] = shift
        return roster


def make_solver(time_limit, workers=8):
    if os.getenv("SHIFTFIX_DETERMINISTIC"):
        workers, time_limit = 1, max(time_limit, 30.0)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = 7
    return solver


def solve(store, requests, base, time_limit=10.0, workers=8, **settings):
    model = RosterModel(store, requests, base, name_rules=False, **settings)
    solver = make_solver(time_limit, workers)
    status = solver.Solve(model.model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, status, solver
    return model, status, solver


def find_conflict(store, requests, base, time_limit=6.0, minimize_changes=True):
    model = RosterModel(store, requests, base, name_rules=True, minimize_changes=minimize_changes)
    model.model.ClearObjective()
    switches = model.switches_by_rule
    tag_of = {switch.Index(): tag for tag, switch in switches.items()}
    deadline = time.time() + time_limit

    def clashing(tags, workers=1):
        model.model.ClearAssumptions()
        model.model.AddAssumptions([switches[tag] for tag in tags])
        solver = make_solver(max(0.5, min(5.0, deadline - time.time())), workers)
        if solver.Solve(model.model) != cp_model.INFEASIBLE:
            return None
        found = [tag_of[i] for i in solver.SufficientAssumptionsForInfeasibility() if i in tag_of]
        return found or tags

    core = clashing(list(switches), workers=8)
    if core is None:
        return []

    core.sort(key=lambda tag: (tag.kind not in ("cover", "pos"), tag.kind in CAN_BEND))
    size = max(1, len(core) // 2)
    while size >= 1 and time.time() < deadline:
        i = 0
        while i < len(core) and time.time() < deadline:
            without = core[:i] + core[i + size:]
            smaller = clashing(without) if without else None
            if smaller is None:
                i += size
            else:
                core = [tag for tag in without if tag in smaller]
        size //= 2
    return core


def compute_options(store, requests, base, time_limit=6.0, minimize_changes=True):
    def try_option(kind, settings, dropped):
        model, status, solver = solve(store, requests, base, time_limit, workers=3,
                                      minimize_changes=minimize_changes, **settings)
        if model is None:
            return None
        roster = model.read_roster(solver)
        overtime = {emp_id: solver.Value(hours) for emp_id, hours in model.overtime.items() if solver.Value(hours) > 0}
        short = {f"{day}-{hour}": solver.Value(people) for (day, hour), people in model.short.items()
                 if solver.Value(people) > 0}
        return Option(kind=kind, approvals=Approvals(overtime=overtime, shortfall=short), roster=roster,
                      changes=diff(base, roster), dropped=dropped, overtime_hours=sum(overtime.values()),
                      short_person_hours=sum(short.values()), proven_minimal=status == cp_model.OPTIMAL)

    ideas = [("overtime", {"bend_hours": True}, []), ("shortfall", {"bend_cover": True}, [])]
    for i, request in enumerate(requests):
        if isinstance(request, AssignShift):
            ideas.append(("drop_request", {"skip": (i,)}, [i]))

    with ThreadPoolExecutor(max_workers=len(ideas)) as pool:
        options = list(pool.map(lambda idea: try_option(*idea), ideas))
    options = [option for option in options if option]
    options.sort(key=lambda option: (option.short_person_hours + option.overtime_hours, len(option.changes)))
    if not options:
        both = try_option("combined", {"bend_hours": True, "bend_cover": True}, [])
        options = [both] if both else []
    return options


def repair(store, requests, base=None, minimize_changes=True, explain=True):
    base = base or store.roster
    trace = []

    def log(step, short, detail, start):
        trace.append({"step": step, "short": short, "detail": detail, "ms": int((time.time() - start) * 1000)})

    start = time.time()
    model, status, solver = solve(store, requests, base, minimize_changes=minimize_changes)
    status_name = solver.StatusName(status)
    log("solve", status_name.lower(), f"CP-SAT minimum-change repair: {status_name}", start)
    if model is not None:
        roster = model.read_roster(solver)
        return RepairResult(status="ok", roster=roster, changes=diff(base, roster), trace=trace,
                            proven=status == cp_model.OPTIMAL)
    if status != cp_model.INFEASIBLE:
        return RepairResult(status="error", error=f"solver returned {status_name}", trace=trace)

    start = time.time()
    core = find_conflict(store, requests, base, minimize_changes=minimize_changes) if explain else []
    log("conflict", f"{len(core)} rules" if core else "hours squeeze",
        f"Minimal conflicting set: {len(core)} constraint groups", start)

    start = time.time()
    options = compute_options(store, requests, base, minimize_changes=minimize_changes)
    log("options", f"{len(options)} options", f"{len(options)} legal way(s) out computed", start)
    return RepairResult(status="infeasible", core=core, options=options, trace=trace)
