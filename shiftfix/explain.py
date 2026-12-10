"""Grounded explanations. No LLM here: every sentence is derived from solver output
and the independent checker, so the explanation can't hallucinate.

* change_reasons(): for each changed cell, revert JUST that cell and ask the checker
  what would break. That counterfactual is the reason for the change.
* explain_conflict(): turn a minimal conflicting set of constraint groups into
  manager-readable sentences, plus context facts (who is available that day).
* describe_option(): one title + detail lines per legal way out.
"""
from __future__ import annotations

import copy
from collections import defaultdict
from typing import Optional

from .checker import Approvals, Violation, check
from .domain import (DAYS, OPEN_HOUR, SHIFTS, Roster, Store, hour_label, shift_hours, shift_label, shift_name,
                     shift_covers, shift_span, staff_on, weekly_hours)
from .requests import Absence, AssignShift, StaffingChange, describe, required_headcount
from .solver import Change, Option, Tag


def first(store: Store, emp_id: str) -> str:
    return store.emp(emp_id).name.split()[0]


def cell(code: Optional[str]) -> str:
    if not code:
        return "off"
    return f"{shift_name(code)} {shift_label(code)}"


def _ranges(hours: list[int]) -> list[tuple[int, int]]:
    hours = sorted(set(hours))
    out: list[tuple[int, int]] = []
    for h in hours:
        if out and out[-1][1] == h:
            out[-1] = (out[-1][0], h + 1)
        else:
            out.append((h, h + 1))
    return out


def _vkey(v: Violation) -> tuple:
    return (v.rule, v.employee, v.day, v.hour)


def _summarise(store: Store, c: Change, broken: list[Violation], requests: list) -> str:
    """Turn 'what would break if this cell were reverted' into one reason line."""
    parts: list[str] = []
    by_rule: dict[str, list[Violation]] = defaultdict(list)
    for v in broken:
        by_rule[v.rule].append(v)
    if "absence" in by_rule:
        reason = next((r.reason for r in requests if isinstance(r, Absence) and r.employee == c.emp
                       and c.day in r.days and r.reason), None)
        parts.append(f"{first(store, c.emp)} is unavailable{f' ({reason})' if reason else ''}")
    if "assign" in by_rule:
        parts.append("you asked for this shift")
    if "late_arrival" in by_rule:
        r = next((q for q in requests if getattr(q, "kind", "") == "late_arrival" and q.employee == c.emp
                  and q.day == c.day), None)
        parts.append(f"{first(store, c.emp)} arrives late, from {r.available_from:02d}:00"
                     + (f" ({r.reason})" if r and r.reason else "") if r else f"{first(store, c.emp)} arrives late")
    if "early_leave" in by_rule:
        r = next((q for q in requests if getattr(q, "kind", "") == "early_leave" and q.employee == c.emp
                  and q.day == c.day), None)
        parts.append(f"{first(store, c.emp)} leaves early, at {r.available_until:02d}:00"
                     + (f" ({r.reason})" if r and r.reason else "") if r else f"{first(store, c.emp)} leaves early")
    cov = [v for v in by_rule.get("coverage", [])]
    if cov:
        for day in DAYS:
            hrs = [v.hour for v in cov if v.day == day]
            if not hrs:
                continue
            asked = any(v.category == "request" for v in cov if v.day == day)
            spans = ", ".join(hour_label(a, b) for a, b in _ranges(hrs))
            parts.append(f"fills {'your extra-staff request' if asked else 'forecast cover'} {day} {spans}")
    if "pos_cover" in by_rule:
        hrs = [v.hour for v in by_rule["pos_cover"]]
        spans = ", ".join(hour_label(a, b) for a, b in _ranges(hrs))
        parts.append(f"only POS cashier on {by_rule['pos_cover'][0].day} {spans}")
    if "keyholder_open" in by_rule:
        parts.append(f"opens the store on {by_rule['keyholder_open'][0].day}")
    if "keyholder_close" in by_rule:
        parts.append(f"closes the store on {by_rule['keyholder_close'][0].day}")
    for rule, text in (("max_hours", "keeps {who} within weekly hours"),
                       ("min_rest", "keeps {who}'s 11h rest between shifts"),
                       ("days_off", "keeps {who}'s weekly day off")):
        if rule in by_rule:
            who = ", ".join(sorted({first(store, v.employee) for v in by_rule[rule] if v.employee}))
            parts.append(text.format(who=who))
    if not parts:
        return "part of a swap chain that makes the other changes legal"
    # Most important reason first; a manager wants one or two, not five.
    who = first(store, c.emp)
    if parts[0] == "you asked for this shift" or any(
            parts[0].startswith(who + x) for x in (" is unavailable", " arrives late", " leaves early")):
        return parts[0]
    return "; ".join(parts[:2])


def _lost_hours_note(store: Store, c: Change, base: Roster, new: Roster, requests: list) -> str:
    """When a shift is trimmed (late start / early finish), say what happened to the hours it lost.
    Measured with ONLY this change applied, so other changes can't hide a gap they filled.
    ShiftFix repairs staffing gaps; it doesn't replace hours for their own sake."""
    if not (c.old and c.new):
        return ""
    a0, z0 = shift_span(c.old)
    a1, z1 = shift_span(c.new)
    if not (a0 <= a1 and z1 <= z0 and (a1, z1) != (a0, z0)):
        return ""
    lost = [h for h in range(a0, z0) if not (a1 <= h < z1)]
    need = required_headcount(store, requests)
    alone = copy.deepcopy(base)
    alone[c.emp][c.day] = c.new
    spare = min(staff_on(alone, c.day, h) - need[(c.day, h)] for h in lost)
    spans = ", ".join(hour_label(a, b) for a, b in _ranges(lost))
    if spare >= 0:
        return f"{spans} still has enough staff without them, so nobody else was needed"
    fillers = sorted({first(store, e) for e in new if e != c.emp and new[e].get(c.day) != base[e].get(c.day)
                      and new[e].get(c.day) and any(shift_covers(new[e][c.day], h) for h in lost)})
    if fillers:
        return f"{spans} would be short without cover, so {', '.join(fillers)} fill{'s' if len(fillers) == 1 else ''} it"
    return f"{spans} is short after this change"


def change_reasons(store: Store, base: Roster, new: Roster, changes: list[Change], requests: list,
                   approvals: Optional[Approvals] = None) -> list[dict]:
    """Counterfactual reason for every change."""
    baseline = {_vkey(v) for v in check(store, new, requests, approvals)}
    out = []
    for c in changes:
        cf = copy.deepcopy(new)
        cf[c.emp][c.day] = c.old
        broken = [v for v in check(store, cf, requests, approvals) if _vkey(v) not in baseline]
        why = _summarise(store, c, broken, requests)
        gap = _lost_hours_note(store, c, base, new, requests)
        if gap:
            why += f"; {gap}"
        out.append({
            "day": c.day, "emp": c.emp, "name": first(store, c.emp), "kind": c.kind,
            "old": c.old, "new": c.new,
            "text": f"{c.day}, {first(store, c.emp)}: {cell(c.old)} → {cell(c.new)}",
            "why": why,
            "hours": f"{weekly_hours(base, c.emp)}h → {weekly_hours(new, c.emp)}h",
        })
    return out


# --------------------------------------------------------------------------- conflicts

def explain_conflict(store: Store, requests: list, core: list[Tag], base: Optional[Roster] = None) -> list[str]:
    lines: list[str] = []
    cover = defaultdict(list)
    pos = defaultdict(list)
    for t in core:
        if t.kind == "cover":
            cover[t.day].append(t.hour)
        elif t.kind == "pos":
            pos[t.day].append(t.hour)
    for day, hrs in cover.items():
        for a, b in _ranges(hrs):
            need = max(store.demand[day][h - OPEN_HOUR] for h in range(a, b))
            lines.append(f"Forecast: {day} {hour_label(a, b)} needs at least {need} staff on the floor.")
    for day, hrs in pos.items():
        spans = ", ".join(hour_label(a, b) for a, b in _ranges(hrs))
        lines.append(f"Policy: a POS-certified cashier must be on duty {day} {spans}.")
    for t in core:
        if t.kind in ("cover", "pos"):
            continue
        if t.kind in ("absence", "staffing", "assign", "partial"):
            lines.append(f"Your request: {describe(requests[t.req], store)}.")
        elif t.kind == "avail":
            lines.append(f"Availability: {first(store, t.emp)} never works {t.day}.")
        elif t.kind == "hours":
            e = store.emp(t.emp)
            lines.append(f"Contract: {first(store, t.emp)} ({e.contract}) is capped at "
                         f"{store.rules.max_weekly_hours[e.contract]}h/week without approved overtime.")
        elif t.kind == "rest":
            lines.append(f"Labour rule: {first(store, t.emp)} needs ≥{store.rules.min_rest_hours}h rest between shifts "
                         f"(a 23:00 close followed by an 08:00 open gives only 9h).")
        elif t.kind == "dayoff":
            lines.append(f"Labour rule: {first(store, t.emp)} needs at least {store.rules.min_days_off} day off this week.")
        elif t.kind == "key_open":
            lines.append(f"Policy: a keyholder must open the store on {t.day}.")
        elif t.kind == "key_close":
            lines.append(f"Policy: a keyholder must close the store on {t.day}.")
    if not core:
        # Team-wide hours squeeze: the proof is too big to list, so show the arithmetic instead.
        from .requests import required_headcount
        need = required_headcount(store, requests)
        extra = sum(max(0, need[(d, h)] - store.demand[d][h - OPEN_HOUR]) for (d, h) in need)
        cap = sum(store.max_hours(e.id) for e in store.employees)
        used = sum(weekly_hours(base, e.id) for e in store.employees) if base else None
        if extra:
            lines.append(f"Your requests add {extra} person-hours of floor cover on top of the forecast.")
        if used is not None:
            lines.append(f"The team has {cap - used} contract hours left this week ({cap}h contracted, {used}h already rostered).")
        for r in (q for q in requests if isinstance(q, Absence)):
            lost = sum(shift_hours(base[r.employee][d]) for d in r.days
                       if base and base[r.employee].get(d) and r.blocks(base[r.employee][d]))
            lines.append(f"Absent: {describe(r, store)}."
                         + (f" That leaves {lost}h of their shifts to cover." if lost else ""))
        lines.append("Shifts come in fixed 4h and 8h blocks and every labour rule still applies, so there is no "
                     "legal roster within contract hours. The options below are the smallest way out.")
        return lines
    # context: how many people can work the days involved (only when headcount matters)
    if not any(t.kind in ("cover", "staffing", "pos", "key_open", "key_close") for t in core):
        return lines
    days = sorted({t.day for t in core if t.day} |
                  {d for t in core if t.req is not None for d in _req_days(requests[t.req])}, key=DAYS.index)
    for d in days:
        avail = available_staff(store, requests, d)
        lines.append(f"Context: {len(avail)} of {len(store.employees)} staff can work {d}.")
    return lines


def _req_days(r) -> list[str]:
    if isinstance(r, Absence):
        return list(r.days)
    return [r.day]


def available_staff(store: Store, requests: list, day: str) -> list[str]:
    out = []
    for e in store.employees:
        if day in e.unavailable_days:
            continue
        if any(isinstance(r, Absence) and r.employee == e.id and day in r.days and r.start_hour is None
               for r in requests):
            continue
        out.append(e.id)
    return out


def describe_option(store: Store, requests: list, base: Roster, o: Option) -> dict:
    if o.kind == "overtime":
        details = [f"{first(store, e)}: +{h}h overtime ({weekly_hours(o.roster, e)}h this week)"
                   for e, h in sorted(o.approvals.overtime.items())]
        title = f"Approve {o.overtime_hours}h overtime"
    elif o.kind == "shortfall":
        by_day = defaultdict(list)
        for key, n in o.approvals.shortfall.items():
            d, h = key.split("-")
            by_day[(d, n)].append(int(h))
        details = []
        for (d, n), hrs in sorted(by_day.items(), key=lambda x: DAYS.index(x[0][0])):
            for a, b in _ranges(hrs):
                details.append(f"{d} {hour_label(a, b)}: {n} person short")
        title = f"Run {o.short_person_hours} person-hour{'s' if o.short_person_hours != 1 else ''} short"
    elif o.kind == "drop_request":
        r = requests[o.dropped[0]]
        title = f"Skip: {describe(r, store)}"
        details = ["Everything else you asked for still happens."]
    else:
        title = "Overtime + run short"
        details = [f"{first(store, e)}: +{h}h overtime" for e, h in o.approvals.overtime.items()]
        details += [f"{k}: {n} short" for k, n in o.approvals.shortfall.items()]
    details.append(f"{len(o.changes)} roster change{'s' if len(o.changes) != 1 else ''}, "
                   + ("proven minimal by the solver" if o.proven_minimal else "best found within the time limit"))
    return {"title": title, "details": details}
