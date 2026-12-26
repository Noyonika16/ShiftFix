import html
from datetime import timedelta
from pathlib import Path

from shiftfix.domain import DAYS, HOURS, SHIFTS, shift_label, staff_on, weekly_hours
from shiftfix.requests import Absence, required_headcount
from shiftfix.solver import diff

esc = html.escape
CSS = "<style>\n" + (Path(__file__).parent / "style.css").read_text(encoding="utf-8") + "</style>"
COLORS = ["#3B82C4", "#2E9E6B", "#7B5CC4", "#E08A2E", "#C2477A", "#1F8A9E", "#8A6D2E", "#5D6B8A"]
LOCK = ("<svg width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='#2B3A63' stroke-width='2.4' "
        "stroke-linecap='round' stroke-linejoin='round'><rect x='4' y='11' width='16' height='10' rx='2'/>"
        "<path d='M8 11V7a4 4 0 0 1 8 0v4'/></svg>")


def bullet_list(lines):
    return "<ul class='reqs'>" + "".join(f"<li>{esc(line)}</li>" for line in lines) + "</ul>"


def bubble(side, who, text):
    return f"<div class='thread'><div class='msg {side}'><div class='who'>{who}</div><p>{esc(text)}</p></div></div>"


def shift_color(shift):
    return shift if shift in SHIFTS else "X"


def avatar(number, name):
    letters = "".join(word[0] for word in name.split()[:2]).upper()
    return f"<span class='av' style='background:{COLORS[number % len(COLORS)]}'>{esc(letters)}</span>"


def absent_days(requests):
    return {(request.employee, day) for request in requests if isinstance(request, Absence) for day in request.days}


def day_style(day, store, week):
    today, position = DAYS.index(store.today), DAYS.index(day)
    if week == "next" or position > today + 1:
        return "", "&nbsp;"
    if position == today + 1:
        return "", "tomorrow"
    if position == today:
        return "today", "today"
    return "past", "done"


def grid_html(store, before, after, requests, monday, week):
    changes = diff(before, after)
    old_shifts = {(change.emp, change.day): change.old for change in changes}
    order = {(change.emp, change.day): number for number, change in enumerate(changes)}
    absent = absent_days(requests)
    styles = {day: day_style(day, store, week) for day in DAYS}

    head = ""
    for number, day in enumerate(DAYS):
        style, note = styles[day]
        date = (monday + timedelta(days=number)).day
        head += (f"<th class='{style}'>{day} <span style='font-weight:400;font-size:.8rem'>{date}</span>"
                 f"<small>{note}</small></th>")

    rows = ""
    for number, employee in enumerate(store.employees):
        cells = ""
        for day in DAYS:
            key = (employee.id, day)
            shift = after[employee.id][day]
            text = shift_label(shift)
            if key in absent and not shift:
                text = "absent"
            extra = ""
            if key in old_shifts:
                text = f"<s>{shift_label(old_shifts[key])}</s>{text}"
                style = f"c chg {shift_color(shift) if shift else ''}"
                extra = f" style='--i:{order[key]}'"
            elif day in employee.unavailable_days:
                text, style = "n/a", "c na"
            elif shift:
                style = f"c {shift_color(shift)}"
            else:
                style = "c abs" if key in absent else "c off"
            cells += f"<td class='{styles[day][0]}'><span class='{style}'{extra}>{text}</span></td>"
        rows += person_row(store, employee, number, before, after, cells)

    rows += cover_row(store, after, requests, styles)
    return (f"<div class='sheet'><table class='roster'><thead><tr><th style='text-align:left'>Staff</th>{head}"
            f"<th>Hours</th></tr></thead><tbody>{rows}</tbody></table>{legend()}</div>")


def person_row(store, employee, number, before, after, cells):
    tags = [employee.contract]
    if employee.pos:
        tags.append("POS")
    if employee.keyholder:
        tags.append("Key")
    covers = store.burden(employee.id)
    if covers:
        tags.append(f"{covers} recent cover{'s' if covers != 1 else ''}")
    old_hours, new_hours = weekly_hours(before, employee.id), weekly_hours(after, employee.id)
    hours = f"<b>{new_hours}h</b>" if old_hours == new_hours else f"{old_hours} → <b>{new_hours}h</b>"
    return (f"<tr><td class='who'>{avatar(number, employee.name)}<span class='nm'><b>{esc(employee.name.split()[0])}</b>"
            f"<span>{', '.join(tags)}</span></span></td>{cells}<td class='hrs'>{hours}<br>"
            f"<span style='font-size:.72rem'>of {store.max_hours(employee.id)}</span></td></tr>")


def cover_row(store, roster, requests, styles):
    need = required_headcount(store, requests)
    tallest = max(max(need[day, hour], staff_on(roster, day, hour)) for day in DAYS for hour in HOURS)
    size = min(5, 50 / max(1, tallest))
    cells = ""
    for day in DAYS:
        bars, short = "", []
        for hour in HOURS:
            have, want = staff_on(roster, day, hour), need[day, hour]
            style = "more" if have > want else ""
            if have < want:
                style = "short"
                short.append(hour)
            bars += (f"<i class='{style}' style='height:{max(2, have * size):g}px' title='{hour:02d}:00 {have} on, "
                     f"{want} needed'><b style='bottom:{want * size - 1:g}px'></b></i>")
        note = f"<span class='cv bad'>short {short[0]:02d}:00</span>" if short else "<span class='cv'>covered</span>"
        cells += f"<td class='{styles[day][0]}'><div class='spark'>{bars}</div>{note}</td>"
    return f"<tr class='cover'><td class='who'>Staff on duty vs<br>needed, 08–23</td>{cells}<td></td></tr>"


def legend():
    items = [(f"background:var(--{code})", f"{shift.name} {shift.label}") for code, shift in SHIFTS.items()]
    items += [("background:#EEF1F6; border-left:3px dashed var(--ink-2)", "adjusted hours (late start / early finish)"),
              ("background:var(--hl)", "changed, old shift struck through"),
              ("background:repeating-linear-gradient(135deg,#E3E6EC 0 3px,#fff 3px 6px)", "never works this day"),
              ("background:var(--ink); height:2px; vertical-align:3px", "staff needed that hour")]
    return "<div class='legend'>" + "".join(f"<span><i style='{style}'></i>{text}</span>" for style, text in items) + "</div>"


def changes_html(store, reasons, requests):
    if not reasons:
        return "<p class='status'>No roster changes needed.</p>"
    absent = absent_days(requests)
    numbers = {employee.id: number for number, employee in enumerate(store.employees)}
    rows = ""
    for reason in reasons:
        new = shift_label(reason["new"])
        if not reason["new"] and (reason["emp"], reason["day"]) in absent:
            new = "absent"
        picture = avatar(numbers[reason["emp"]], store.emp(reason["emp"]).name)
        rows += (f"<tr><td>{reason['day']}</td><td class='mv' style='white-space:nowrap'>{picture}{esc(reason['name'])}</td>"
                 f"<td class='mv'><s>{shift_label(reason['old'])}</s><b>{new}</b></td>"
                 f"<td class='why'>{esc(reason['why'])}</td></tr>")
    return ("<table class='changes'><thead><tr><th>Day</th><th>Who</th><th>Change</th><th>Why</th>"
            f"</tr></thead><tbody>{rows}</tbody></table>")


def steps_html(trace):
    boxes = []
    for step in trace:
        style = "done"
        if step["step"] == "Parse":
            style = "llm"
        elif step["step"] == "Conflict" or (step["step"] == "Solve" and "infeasible" in step["short"]):
            style = "bad"
        boxes.append(f"<div class='node {style}' title='{esc(step['detail'])}'><b>{esc(step['step'])}</b>"
                     f"<span>{esc(step['short'])}</span><em>{step['ms']} ms</em></div>")
    return "<div class='pipe'>" + "<div class='link'></div>".join(boxes) + "</div>"
