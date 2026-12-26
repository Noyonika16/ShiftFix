from .domain import DAYS, HOURS, OPEN_HOUR, Employee
from .requests import read_day


def team_rows(store):
    return [{"id": e.id, "Name": e.name, "Contract": e.contract, "POS certified": e.pos, "Keyholder": e.keyholder,
             "Never works": ", ".join(e.unavailable_days)} for e in store.employees]


def is_blank(value):
    return value is None or value != value


def is_ticked(value):
    if is_blank(value):
        return False
    return value == 1 or str(value).strip().lower() in ("true", "yes", "y", "1")


def read_days(text):
    if is_blank(text) or isinstance(text, float):
        return []
    parts = str(text).replace(";", ",").replace("/", ",").split(",")
    return sorted({read_day(part) for part in parts if part.strip()}, key=DAYS.index)


def apply_team(store, rows):
    errors, notes, team, first_names = [], [], [], set()
    rows = [{key: None if is_blank(value) else value for key, value in row.items()} for row in rows]
    for row in rows:
        emp_id = row.get("id")
        row["id"] = emp_id if isinstance(emp_id, str) and emp_id.strip() else None

    kept_ids = {row["id"] for row in rows}
    removed = [employee.name.split()[0] for employee in store.employees if employee.id not in kept_ids]
    if removed:
        errors.append(f"To remove {', '.join(removed)}, tell ShiftFix in the chat (for example '{removed[0]} "
                      "has left'), so their remaining shifts get covered. Rows can't be deleted here.")

    numbers = [int(employee.id[1:]) for employee in store.employees if employee.id[1:].isdigit()]
    next_number = max(numbers + [0]) + 1
    for number, row in enumerate(rows, start=1):
        name = str(row.get("Name") or "").strip()
        if not name:
            if row["id"]:
                errors.append(f"Row {number}: name can't be empty.")
            continue

        first = name.split()[0]
        if first.lower() in first_names:
            errors.append(f"Row {number}: two people with the first name {first}. Managers refer to staff by "
                          "first name, so give one a distinct first name or nickname (for example 'PriyaS').")
        first_names.add(first.lower())

        contract = str(row.get("Contract") or "FT").upper()
        if contract not in ("FT", "PT"):
            errors.append(f"Row {number} ({name}): contract must be FT or PT.")
            continue
        try:
            never_works = read_days(row.get("Never works"))
        except ValueError:
            errors.append(f"Row {number} ({name}): 'Never works' should be days like Mon, Tue.")
            continue
        if len(never_works) == 7:
            errors.append(f"Row {number} ({name}): can't be unavailable every day.")
            continue

        emp_id = row["id"]
        if not emp_id:
            emp_id = f"E{next_number:02d}"
            next_number += 1
            notes.append(f"Added {name} (off all week until a roster change needs them).")
        team.append(Employee(id=emp_id, name=name, contract=contract, pos=is_ticked(row.get("POS certified")),
                             keyholder=is_ticked(row.get("Keyholder")), unavailable_days=never_works))
    if errors:
        return errors, []

    old_ids = {employee.id for employee in store.employees}
    for employee in team:
        if employee.id not in old_ids:
            store.roster[employee.id] = {day: None for day in DAYS}
    store.employees = team
    return [], notes


def demand_rows(store):
    return [{"Day": day, **{f"{hour:02d}": store.demand[day][hour - OPEN_HOUR] for hour in HOURS}} for day in DAYS]


def apply_demand(store, rows):
    errors, new_demand = [], {}
    for row in rows:
        day = row.get("Day")
        if day not in DAYS:
            continue
        new_demand[day] = []
        for hour in HOURS:
            value = row.get(f"{hour:02d}")
            try:
                people = int(value)
            except (TypeError, ValueError):
                errors.append(f"{day} {hour:02d}:00: '{value}' isn't a whole number.")
                continue
            if not 0 <= people <= 20:
                errors.append(f"{day} {hour:02d}:00: staff needed must be between 0 and 20.")
            new_demand[day].append(people)
    if not errors:
        store.demand.update(new_demand)
    return errors
