"""CP-SAT roster repair.

Three jobs:
1. repair():   apply the manager's requests to the CURRENT roster with the fewest,
               least-disruptive changes, never breaking a labour rule.
2. conflict(): if that is impossible, find a minimal set of rules/requests that
               collide (via assumption literals + SufficientAssumptionsForInfeasibility,
               then deletion-based shrinking to a minimal core).
3. options():  compute the legal ways out (approve overtime, accept understaffing,
               drop one of the manager's explicit requests) with exact numbers.

Labour rules (rest, days off, availability, absences) are never offered as relaxable.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Optional

from ortools.sat.python import cp_model

from .checker import Approvals
from .domain import (CLOSE_HOUR, DAYS, HOURS, MIN_SHIFT_HOURS, OPEN_HOUR, SHIFTS, Roster, Store, custom_code,
                     rest_ok, shift_covers, shift_hours, shift_span)
from .requests import PARTIAL, Absence, AssignShift, StaffingChange, required_headcount

W_RELAX = 100_000_000   # every hour of overtime / person-hour short is far worse than any reshuffle
W_CHANGE = 1_000      # per unit of disruption
# Disruption cost of one roster cell change. Primary goal: fewest changed cells (10 each);
# tie-break by how much the change hurts the employee.
COST_CALL_IN = 12     # day off -> working (ruins a planned day off)
COST_CANCEL = 11      # working -> off (they lose a paid shift)
COST_MOVE = 10        # shift -> different shift, same day

# Fairness (soft only): each recent emergency cover someone has done makes calling them in again cost
# extra. "spread_load": one cover = 0.6 of a roster change (a change is ~10,000), so the solver will
# accept extra changes to protect someone who has covered a lot. "fewest_changes": fairness only breaks
# ties. See evals/fairness_results.md for the weight sweep behind this default.
W_FAIR = {"spread_load": 6_000, "fewest_changes": 50}

RELAXABLE = {"hours", "cover", "staffing", "assign"}  # "partial" (late/early) is a fact, like an absence


@dataclass(frozen=True)
class Tag:
    """A named group of constraints that can appear in a conflict explanation."""
    kind: str                     # avail|absence|assign|hours|rest|dayoff|pos|key_open|key_close|cover|staffing
    emp: Optional[str] = None
    day: Optional[str] = None
    hour: Optional[int] = None
    req: Optional[int] = None

    @property
    def relaxable(self) -> bool:
        return self.kind in RELAXABLE


@dataclass
class Change:
    emp: str
    day: str
    old: Optional[str]
    new: Optional[str]

    @property
    def kind(self) -> str:
        if self.old is None:
            return "call_in"
        if self.new is None:
            return "cancel"
        return "move"


@dataclass
class Option:
    kind: str                       # overtime | shortfall | drop_request | combined
    approvals: Approvals
    roster: Roster
    changes: list[Change]
    dropped: list[int] = field(default_factory=list)
    overtime_hours: int = 0
    short_person_hours: int = 0
    proven_minimal: bool = False    # solver proved no smaller overtime/shortfall/disruption exists


@dataclass
class RepairResult:
    status: str                     # "ok" | "infeasible" | "error"
    roster: Optional[Roster] = None
    changes: list[Change] = field(default_factory=list)
    core: list[Tag] = field(default_factory=list)
    options: list[Option] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    error: Optional[str] = None


def diff(old: Roster, new: Roster) -> list[Change]:
    out = []
    for e in new:
        for d in DAYS:
            a, b = old.get(e, {}).get(d), new[e].get(d)
            if a != b:
                out.append(Change(e, d, a, b))
    out.sort(key=lambda c: (DAYS.index(c.day), c.emp))
    return out


class _Model:
    def __init__(self, store: Store, requests: list, base: Optional[Roster], *, assume: bool,
                 relax_hours: bool = False, relax_cover: bool = False, drop: frozenset = frozenset(),
                 minimize_changes: bool = True):
        self.store, self.requests, self.base = store, requests, base
        self.assume = assume
        self.m = cp_model.CpModel()
        self.lits: dict[Tag, cp_model.IntVar] = {}
        self.ot: dict[str, cp_model.IntVar] = {}
        self.short: dict[tuple[str, int], cp_model.IntVar] = {}
        m, rules = self.m, store.rules
        E = [e.id for e in store.employees]
        active = [(i, r) for i, r in enumerate(requests) if i not in drop]

        # Allowed shift codes per (person, day): the 4 templates, plus ADJUSTED versions where someone
        # arrives late / leaves early (e.g. 15-23 trimmed to 16-23), plus any adjusted shift already on
        # the roster. Late/early is never treated as an absence.
        windows: dict[tuple[str, str], tuple[int, int]] = {}
        for _, r in active:
            if isinstance(r, PARTIAL):
                lo, hi = r.window()
                plo, phi = windows.get((r.employee, r.day), (OPEN_HOUR, CLOSE_HOUR))
                windows[r.employee, r.day] = (max(lo, plo), min(hi, phi))
        self.codes: dict[tuple[str, str], list[str]] = {}
        self.equiv: dict[tuple[str, str], Optional[str]] = {}   # the "same shift, adjusted as asked"
        for e in E:
            for d in DAYS:
                codes = list(SHIFTS)
                b = base[e].get(d) if base is not None else None
                if b and b not in codes:
                    codes.append(b)
                eq = b
                if (e, d) in windows:
                    lo, hi = windows[e, d]
                    for c in list(SHIFTS) + ([b] if b and b not in SHIFTS else []):
                        a, z = shift_span(c)
                        ta, tz = max(a, lo), min(z, hi)
                        if tz - ta >= MIN_SHIFT_HOURS and (ta, tz) != (a, z):
                            cc = custom_code(ta, tz)
                            if cc not in codes:
                                codes.append(cc)
                            if c == b:
                                eq = cc
                    if b and eq == b and not (lo <= shift_span(b)[0] and shift_span(b)[1] <= hi):
                        eq = None      # nothing of their shift survives the window
                self.codes[e, d] = codes
                self.equiv[e, d] = eq
        C = self.codes
        self.x = x = {(e, d, c): m.NewBoolVar(f"x_{e}_{d}_{c}") for e in E for d in DAYS for c in C[e, d]}
        work = {(e, d): sum(x[e, d, c] for c in C[e, d]) for e in E for d in DAYS}
        for e in E:
            for d in DAYS:
                m.AddAtMostOne(x[e, d, c] for c in C[e, d])
        # Days before today already happened: they are fixed, not repairable, and daily rules are
        # only enforced from today on (a rule edited mid-week can't make Monday retroactively illegal).
        # Weekly totals (hours, days off) still count the whole week.
        live = DAYS[DAYS.index(store.today):] if base is not None else list(DAYS)
        if base is not None:
            for d in DAYS[:DAYS.index(store.today)]:
                for e in E:
                    for c in C[e, d]:
                        m.Add(x[e, d, c] == (1 if base[e].get(d) == c else 0))

        def on(d, h, who=None):
            return sum(x[e, d, c] for e in E if who is None or e in who for c in C[e, d] if shift_covers(c, h))

        # standing availability
        for emp in store.employees:
            for d in emp.unavailable_days:
                if d in live:
                    self._en(m.Add(work[emp.id, d] == 0), Tag("avail", emp=emp.id, day=d))
        # absences from the message
        for i, r in active:
            if isinstance(r, Absence):
                for d in r.days:
                    for c in C[r.employee, d]:
                        if r.blocks(c):
                            self._en(m.Add(x[r.employee, d, c] == 0), Tag("absence", emp=r.employee, req=i))
        # late arrival / early leave: only shifts inside the window
        for i, r in active:
            if isinstance(r, PARTIAL):
                lo, hi = r.window()
                for c in C[r.employee, r.day]:
                    a, z = shift_span(c)
                    if a < lo or z > hi:
                        self._en(m.Add(x[r.employee, r.day, c] == 0), Tag("partial", emp=r.employee, day=r.day, req=i))
        # explicit assignments
        for i, r in active:
            if isinstance(r, AssignShift):
                self._en(m.Add(x[r.employee, r.day, r.shift] == 1),
                         Tag("assign", emp=r.employee, day=r.day, req=i))
        # weekly hours
        self.hours = {}
        for e in E:
            hrs = sum(shift_hours(c) * x[e, d, c] for d in DAYS for c in C[e, d])
            self.hours[e] = hrs
            cap = store.max_hours(e)
            if relax_hours:
                room = max(0, rules.max_overtime_hours - store.overtime_approved.get(e, 0))
                self.ot[e] = m.NewIntVar(0, room, f"ot_{e}")
                m.Add(hrs <= cap + self.ot[e])
            else:
                self._en(m.Add(hrs <= cap), Tag("hours", emp=e))
        # minimum rest across the week boundary (last week's Sunday -> Monday)
        if "Mon" in live:
            for e in E:
                prev = store.last_week_sunday.get(e)
                for b in C[e, "Mon"]:
                    if prev and not rest_ok(prev, b, rules.min_rest_hours):
                        self._en(m.Add(x[e, "Mon", b] == 0), Tag("rest", emp=e))
        # minimum rest between consecutive days
        for e in E:
            for i in range(len(DAYS) - 1):
                d1, d2 = DAYS[i], DAYS[i + 1]
                if d2 not in live:
                    continue
                for a in C[e, d1]:
                    for b in C[e, d2]:
                        if not rest_ok(a, b, rules.min_rest_hours):
                            self._en(m.AddBoolOr([x[e, d1, a].Not(), x[e, d2, b].Not()]), Tag("rest", emp=e))
        # days off
        for e in E:
            self._en(m.Add(sum(work[e, d] for d in DAYS) <= 7 - rules.min_days_off), Tag("dayoff", emp=e))
        # store policy
        pos = {e.id for e in store.employees if e.pos}
        keys = {e.id for e in store.employees if e.keyholder}
        for d in live:
            if rules.pos_every_open_hour:
                for h in HOURS:
                    self._en(m.Add(on(d, h, pos) >= 1), Tag("pos", day=d, hour=h))
            if rules.keyholder_open_close:
                self._en(m.Add(on(d, OPEN_HOUR, keys) >= 1), Tag("key_open", day=d))
                self._en(m.Add(on(d, CLOSE_HOUR - 1, keys) >= 1), Tag("key_close", day=d))
        # coverage: forecast + staffing requests
        need = required_headcount(store, [r for _, r in active])
        covering: dict[tuple[str, int], list[int]] = {}
        for i, r in active:
            if isinstance(r, StaffingChange):
                for h in range(r.start_hour, r.end_hour):
                    covering.setdefault((r.day, h), []).append(i)
        for d in live:
            for h in HOURS:
                fc = store.demand[d][h - OPEN_HOUR]
                if relax_cover:
                    self.short[d, h] = m.NewIntVar(0, need[d, h], f"short_{d}_{h}")
                    m.Add(on(d, h) + self.short[d, h] >= need[d, h])
                    continue
                self._en(m.Add(on(d, h) >= min(fc, need[d, h])), Tag("cover", day=d, hour=h))
                for i in covering.get((d, h), []):
                    tgt = requests[i].target(fc)
                    if tgt > min(fc, need[d, h]):
                        self._en(m.Add(on(d, h) >= tgt), Tag("staffing", day=d, req=i))

        # objective
        obj = []
        w_fair = W_FAIR.get(store.fairness, 0)
        if base is not None and minimize_changes:
            for e in E:
                burden = store.burden(e)
                for d in DAYS:
                    b = base[e].get(d)
                    eq = self.equiv[e, d]
                    if b is None:
                        obj.append((W_CHANGE * COST_CALL_IN + w_fair * burden) * work[e, d])
                    elif eq is None:   # their whole shift falls outside a late/early window
                        obj.append(W_CHANGE * (COST_CANCEL * (1 - work[e, d]) + COST_MOVE * work[e, d]))
                    else:              # keeping their shift (adjusted as asked) costs nothing
                        obj.append(W_CHANGE * (COST_CANCEL * (1 - work[e, d]) + COST_MOVE * (work[e, d] - x[e, d, eq])))
        obj.append(sum(self.hours.values()))  # tie-break: cheaper labour
        obj.append(W_RELAX * (sum(self.ot.values()) + sum(self.short.values())))
        if self.ot and w_fair:   # among equal overtime totals, give it to people who've carried less
            obj.append(sum(10 * store.burden(e) * v for e, v in self.ot.items()))
        m.Minimize(sum(obj))

    def _en(self, ct, tag: Tag):
        if not self.assume:
            return
        lit = self.lits.get(tag)
        if lit is None:
            lit = self.m.NewBoolVar(f"a_{tag.kind}_{len(self.lits)}")
            self.lits[tag] = lit
        ct.OnlyEnforceIf(lit)

    def roster(self, solver: cp_model.CpSolver) -> Roster:
        out: Roster = {}
        for e in self.store.employees:
            out[e.id] = {}
            for d in DAYS:
                out[e.id][d] = next((c for c in self.codes[e.id, d] if solver.Value(self.x[e.id, d, c])), None)
        return out


def _solver(time_limit: float, workers: int = 8) -> cp_model.CpSolver:
    if os.getenv("SHIFTFIX_DETERMINISTIC"):   # experiments: single worker = same answer every run
        workers, time_limit = 1, max(time_limit, 30.0)
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = time_limit
    s.parameters.num_workers = workers
    s.parameters.random_seed = 7
    return s


def _optimize(store, requests, base, *, time_limit=10.0, workers=8, **kw):
    mdl = _Model(store, requests, base, assume=False, **kw)
    solver = _solver(time_limit, workers)
    st = solver.Solve(mdl.m)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, st, solver
    return mdl, st, solver


def generate_roster(store: Store, time_limit: float = 60.0) -> Roster:
    """Build a baseline roster from scratch (used only to create the demo store).
    Single worker + fixed seed -> deterministic output."""
    mdl, st, solver = _optimize(store, [], None, time_limit=time_limit, workers=1)
    if mdl is None:
        raise RuntimeError(f"baseline infeasible: {solver.StatusName(st)}")
    return mdl.roster(solver)


def find_conflict(store: Store, requests: list, base: Roster, time_limit: float = 6.0,
                  minimize_changes: bool = True) -> list[Tag]:
    """Minimal set of constraint groups that cannot all hold together."""
    mdl = _Model(store, requests, base, assume=True, minimize_changes=minimize_changes)
    mdl.m.ClearObjective()  # pure feasibility: much faster, and the core doesn't depend on cost
    tags = list(mdl.lits)
    idx = {mdl.lits[t].Index(): t for t in tags}
    deadline = time.time() + time_limit

    def infeasible(subset: list[Tag], workers: int = 1) -> Optional[list[Tag]]:
        mdl.m.ClearAssumptions()
        mdl.m.AddAssumptions([mdl.lits[t] for t in subset])
        s = _solver(max(0.5, min(5.0, deadline - time.time())), workers=workers)
        st = s.Solve(mdl.m)
        if st != cp_model.INFEASIBLE:
            return None
        core = [idx[i] for i in s.SufficientAssumptionsForInfeasibility() if i in idx]
        return core or subset

    core = infeasible(tags, workers=8)
    if core is None:
        return []
    # Chunked deletion (QuickXplain-style) -> minimal unsatisfiable subset.
    # Background facts (forecast cover, POS) are tried first so the final core keeps the
    # levers a manager can actually pull (hours, their own requests).
    core.sort(key=lambda t: (t.kind not in ("cover", "pos"), t.relaxable))
    chunk = max(1, len(core) // 2)
    while chunk >= 1 and time.time() < deadline:
        i = 0
        while i < len(core) and time.time() < deadline:
            trial = core[:i] + core[i + chunk:]
            smaller = infeasible(trial) if trial else None
            if smaller is not None:
                keep = set(smaller)
                core = [t for t in trial if t in keep]
            else:
                i += chunk
        chunk //= 2
    return core


def compute_options(store: Store, requests: list, base: Roster, core: list[Tag],
                    time_limit: float = 6.0, minimize_changes: bool = True) -> list[Option]:
    """Elastic solves: let ONE family of soft things give way and minimise how much.

    Options do not depend on the core (the core may be unprovable in the time box);
    labour rules stay hard in every option.
    """
    from concurrent.futures import ThreadPoolExecutor

    jobs: list[tuple[str, dict, list[int]]] = [
        ("overtime", {"relax_hours": True}, []),
        ("shortfall", {"relax_cover": True}, []),
    ]
    for i, r in enumerate(requests):
        if isinstance(r, AssignShift):
            jobs.append(("drop_request", {"drop": frozenset({i})}, [i]))

    def run(job):
        kind, kw, dropped = job
        mdl, st, s = _optimize(store, requests, base, time_limit=time_limit, workers=3,
                               minimize_changes=minimize_changes, **kw)
        if mdl is None:
            return None
        roster = mdl.roster(s)
        ot = {e: s.Value(v) for e, v in mdl.ot.items() if s.Value(v) > 0}
        sh = {f"{d}-{h}": s.Value(v) for (d, h), v in mdl.short.items() if s.Value(v) > 0}
        return Option(kind=kind, approvals=Approvals(overtime=ot, shortfall=sh), roster=roster,
                      changes=diff(base, roster), dropped=list(dropped),
                      overtime_hours=sum(ot.values()), short_person_hours=sum(sh.values()),
                      proven_minimal=(st == cp_model.OPTIMAL))

    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        opts = [o for o in ex.map(run, jobs) if o is not None]
    opts.sort(key=lambda o: (o.short_person_hours + o.overtime_hours, len(o.changes)))  # least disruptive first
    if not opts:
        o = run(("combined", {"relax_hours": True, "relax_cover": True}, []))
        if o:
            opts.append(o)
    return opts


def repair(store: Store, requests: list, base: Optional[Roster] = None, minimize_changes: bool = True,
           explain: bool = True) -> RepairResult:
    """minimize_changes=False rebuilds the rest of the week from scratch (past days stay locked)."""
    base = base or store.roster
    trace = []
    t0 = time.time()
    mdl, st, solver = _optimize(store, requests, base, minimize_changes=minimize_changes)
    trace.append({"step": "solve", "short": solver.StatusName(st).lower(),
                  "detail": f"CP-SAT minimum-change repair: {solver.StatusName(st)}",
                  "ms": int((time.time() - t0) * 1000),
                  "vars": len(mdl.x) if mdl else None})
    if mdl is not None:
        roster = mdl.roster(solver)
        return RepairResult(status="ok", roster=roster, changes=diff(base, roster), trace=trace)
    if st != cp_model.INFEASIBLE:
        return RepairResult(status="error", error=f"solver returned {solver.StatusName(st)}", trace=trace)

    t1 = time.time()
    core = find_conflict(store, requests, base, minimize_changes=minimize_changes) if explain else []
    trace.append({"step": "conflict", "short": f"{len(core)} rules" if core else "hours squeeze",
                  "detail": f"Minimal conflicting set: {len(core)} constraint groups",
                  "ms": int((time.time() - t1) * 1000)})
    t2 = time.time()
    opts = compute_options(store, requests, base, core, minimize_changes=minimize_changes)
    trace.append({"step": "options", "short": f"{len(opts)} options",
                  "detail": f"{len(opts)} legal way(s) out computed",
                  "ms": int((time.time() - t2) * 1000)})
    return RepairResult(status="infeasible", core=core, options=opts, trace=trace)
