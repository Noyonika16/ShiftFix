import copy

from .checker import check
from .domain import (DAYS, OPEN_HOUR, hour_label, shift_covers, shift_hours, shift_label, shift_name, shift_span,
                     staff_on, weekly_hours)
from .requests import Absence, describe, first_name, required_headcount


def shift_text(code):
    return f"{shift_name(code)} {shift_label(code)}" if code else "off"


def join_hours(hours):
    ranges = []
    for hour in sorted(set(hours)):
        if ranges and ranges[-1][1] == hour:
            ranges[-1] = (ranges[-1][0], hour + 1)
        else:
            ranges.append((hour, hour + 1))
    return ranges


def hours_text(hours):
    return ", ".join(hour_label(start, end) for start, end in join_hours(hours))


def plural(count, word):
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def change_reasons(store, before, after, changes, requests, approvals=None):
    def key(violation):
        return violation.rule, violation.employee, violation.day, violation.hour

    known = {key(violation) for violation in check(store, after, requests, approvals)}
    reasons = []
    for change in changes:
        undone = copy.deepcopy(after)
        undone[change.emp][change.day] = change.old
        broken = [violation for violation in check(store, undone, requests, approvals) if key(violation) not in known]
        why = why_needed(store, change, broken, requests)
        lost = lost_hours_note(store, change, before, after, requests)
        name = first_name(change.emp, store)
        reasons.append({
            "day": change.day, "emp": change.emp, "name": name, "kind": change.kind, "old": change.old, "new": change.new,
            "text": f"{change.day}, {name}: {shift_text(change.old)} → {shift_text(change.new)}",
            "why": f"{why}; {lost}" if lost else why,
            "hours": f"{weekly_hours(before, change.emp)}h → {weekly_hours(after, change.emp)}h"})
    return reasons


def why_needed(store, change, broken, requests):
    name = first_name(change.emp, store)
    by_rule = {}
    for violation in broken:
        by_rule.setdefault(violation.rule, []).append(violation)

    if "absence" in by_rule:
        for request in requests:
            if (isinstance(request, Absence) and request.employee == change.emp and change.day in request.days
                    and request.reason):
                return f"{name} is unavailable ({request.reason})"
        return f"{name} is unavailable"
    if "assign" in by_rule:
        return "you asked for this shift"
    for rule in ("late_arrival", "early_leave"):
        if rule in by_rule:
            request = next(r for r in requests if r.kind == rule and r.employee == change.emp and r.day == change.day)
            if rule == "late_arrival":
                text = f"{name} arrives late, from {request.available_from:02d}:00"
            else:
                text = f"{name} leaves early, at {request.available_until:02d}:00"
            return f"{text} ({request.reason})" if request.reason else text

    parts = []
    for day in DAYS:
        missing = [violation for violation in by_rule.get("coverage", []) if violation.day == day]
        if missing:
            asked = any(violation.category == "request" for violation in missing)
            what = "your extra-staff request" if asked else "forecast cover"
            parts.append(f"fills {what} {day} {hours_text([violation.hour for violation in missing])}")
    if "pos_cover" in by_rule:
        hours = hours_text([violation.hour for violation in by_rule["pos_cover"]])
        parts.append(f"only POS cashier on {by_rule['pos_cover'][0].day} {hours}")
    if "keyholder_open" in by_rule:
        parts.append(f"opens the store on {by_rule['keyholder_open'][0].day}")
    if "keyholder_close" in by_rule:
        parts.append(f"closes the store on {by_rule['keyholder_close'][0].day}")
    for rule, start, end in (("max_hours", "keeps ", " within weekly hours"),
                             ("min_rest", "keeps ", "'s 11h rest between shifts"),
                             ("days_off", "keeps ", "'s weekly day off")):
        if rule in by_rule:
            names = sorted({first_name(violation.employee, store) for violation in by_rule[rule]})
            parts.append(start + ", ".join(names) + end)
    if not parts:
        return "part of a swap chain that makes the other changes legal"
    return "; ".join(parts[:2])


def lost_hours_note(store, change, before, after, requests):
    if not change.old or not change.new:
        return ""
    old_start, old_end = shift_span(change.old)
    new_start, new_end = shift_span(change.new)
    only_shorter = old_start <= new_start and new_end <= old_end
    if not only_shorter or (old_start, old_end) == (new_start, new_end):
        return ""

    lost = [hour for hour in range(old_start, old_end) if not new_start <= hour < new_end]
    need = required_headcount(store, requests)
    alone = copy.deepcopy(before)
    alone[change.emp][change.day] = change.new
    if all(staff_on(alone, change.day, hour) >= need[change.day, hour] for hour in lost):
        return f"{hours_text(lost)} still has enough staff without them, so nobody else was needed"

    helpers = set()
    for emp_id, days in after.items():
        shift = days.get(change.day)
        is_new = shift and shift != before[emp_id].get(change.day)
        if emp_id != change.emp and is_new and any(shift_covers(shift, hour) for hour in lost):
            helpers.add(first_name(emp_id, store))
    if helpers:
        verb = "fills" if len(helpers) == 1 else "fill"
        return f"{hours_text(lost)} would be short without cover, so {', '.join(sorted(helpers))} {verb} it"
    return f"{hours_text(lost)} is short after this change"


def explain_conflict(store, requests, core, base):
    if not core:
        return explain_hours_squeeze(store, requests, base)

    lines = []
    for kind in ("cover", "pos"):
        hours_by_day = {}
        for tag in core:
            if tag.kind == kind:
                hours_by_day.setdefault(tag.day, []).append(tag.hour)
        for day, hours in hours_by_day.items():
            if kind == "pos":
                lines.append(f"Policy: a POS-certified cashier must be on duty {day} {hours_text(hours)}.")
                continue
            for start, end in join_hours(hours):
                need = max(store.demand[day][hour - OPEN_HOUR] for hour in range(start, end))
                lines.append(f"Forecast: {day} {hour_label(start, end)} needs at least {need} staff on the floor.")

    for tag in core:
        if tag.kind in ("absence", "staffing", "assign", "partial"):
            lines.append(f"Your request: {describe(requests[tag.req], store)}.")
        elif tag.kind == "key_open":
            lines.append(f"Policy: a keyholder must open the store on {tag.day}.")
        elif tag.kind == "key_close":
            lines.append(f"Policy: a keyholder must close the store on {tag.day}.")
        elif tag.kind not in ("cover", "pos"):
            lines.append(explain_person_rule(store, tag))

    if any(tag.kind in ("cover", "staffing", "pos", "key_open", "key_close") for tag in core):
        days = {tag.day for tag in core if tag.day}
        for tag in core:
            if tag.req is not None:
                request = requests[tag.req]
                days |= set(request.days if isinstance(request, Absence) else [request.day])
        for day in sorted(days, key=DAYS.index):
            lines.append(f"Context: {count_available(store, requests, day)} of {len(store.employees)} staff can work {day}.")
    return lines


def explain_person_rule(store, tag):
    name = first_name(tag.emp, store)
    rules = store.rules
    if tag.kind == "avail":
        return f"Availability: {name} never works {tag.day}."
    if tag.kind == "hours":
        contract = store.emp(tag.emp).contract
        return (f"Contract: {name} ({contract}) is capped at {rules.max_weekly_hours[contract]}h/week "
                "without approved overtime.")
    if tag.kind == "rest":
        return (f"Labour rule: {name} needs ≥{rules.min_rest_hours}h rest between shifts "
                "(a 23:00 close followed by an 08:00 open gives only 9h).")
    return f"Labour rule: {name} needs at least {rules.min_days_off} day off this week."


def explain_hours_squeeze(store, requests, base):
    lines = []
    need = required_headcount(store, requests)
    extra = sum(max(0, people - store.demand[day][hour - OPEN_HOUR]) for (day, hour), people in need.items())
    if extra:
        lines.append(f"Your requests add {extra} person-hours of floor cover on top of the forecast.")
    limit = sum(store.max_hours(employee.id) for employee in store.employees)
    used = sum(weekly_hours(base, employee.id) for employee in store.employees)
    lines.append(f"The team has {limit - used} contract hours left this week "
                 f"({limit}h contracted, {used}h already rostered).")
    for request in requests:
        if isinstance(request, Absence):
            shifts = [base[request.employee].get(day) for day in request.days]
            lost = sum(shift_hours(shift) for shift in shifts if shift and request.blocks(shift))
            text = f"Absent: {describe(request, store)}."
            lines.append(text + (f" That leaves {lost}h of their shifts to cover." if lost else ""))
    lines.append("Shifts come in fixed 4h and 8h blocks and every labour rule still applies, so there is no "
                 "legal roster within contract hours. The options below are the smallest way out.")
    return lines


def count_available(store, requests, day):
    away = {request.employee for request in requests
            if isinstance(request, Absence) and day in request.days and request.start_hour is None}
    return sum(1 for employee in store.employees if day not in employee.unavailable_days and employee.id not in away)


def describe_option(store, requests, option):
    overtime, shortfall = option.approvals.overtime, option.approvals.shortfall
    if option.kind == "overtime":
        title = f"Approve {option.overtime_hours}h overtime"
        details = [f"{first_name(emp_id, store)}: +{hours}h overtime ({weekly_hours(option.roster, emp_id)}h this week)"
                   for emp_id, hours in sorted(overtime.items())]
    elif option.kind == "shortfall":
        title = f"Run {plural(option.short_person_hours, 'person-hour')} short"
        groups = {}
        for key, people in shortfall.items():
            day, hour = key.split("-")
            groups.setdefault((day, people), []).append(int(hour))
        details = []
        for (day, people), hours in sorted(groups.items(), key=lambda group: DAYS.index(group[0][0])):
            for start, end in join_hours(hours):
                details.append(f"{day} {hour_label(start, end)}: {people} person short")
    elif option.kind == "drop_request":
        title = f"Skip: {describe(requests[option.dropped[0]], store)}"
        details = ["Everything else you asked for still happens."]
    else:
        title = "Overtime + run short"
        details = [f"{first_name(emp_id, store)}: +{hours}h overtime" for emp_id, hours in overtime.items()]
        details += [f"{key}: {people} short" for key, people in shortfall.items()]
    proof = "proven minimal by the solver" if option.proven_minimal else "best found within the time limit"
    details.append(f"{plural(len(option.changes), 'roster change')}, {proof}")
    return {"title": title, "details": details}
