import io
import re

import pandas as pd

from .domain import DAYS, HOURS, OPEN_HOUR, SHIFTS, Employee, Rules, Store, custom_code, shift_label, shift_span
from .requests import read_day
from .team import is_ticked, read_days

OFF_WORDS = {"", "off", "-", "wo", "w/o", "week off", "weekoff", "leave", "none", "nan", "x", "holiday"}
MAX_ROWS = 500
MAX_BYTES = 2_000_000


def read_shift(value):
    if value is None or (isinstance(value, float) and value != value):
        return None
    text = str(value).strip().lower().replace("–", "-").replace(" to ", "-")
    if text in OFF_WORDS:
        return None
    for code, shift in SHIFTS.items():
        if text in (code.lower(), shift.name.lower()):
            return code

    match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*-\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", text)
    if not match:
        raise ValueError(f"can't read '{value}'")
    if match[2] not in (None, "00") or match[5] not in (None, "00"):
        raise ValueError(f"'{value}' must start and end on a full hour")
    start, end = to_24h(match[1], match[3]), to_24h(match[4], match[6])
    code = custom_code(start, end)
    if shift_span(code) is None:
        raise ValueError(f"'{value}' must be 3 to 8 hours long, between 08:00 and 23:00")
    for template, shift in SHIFTS.items():
        if (shift.start, shift.end) == (start, end):
            return template
    return code


def to_24h(hour, am_pm):
    hour = int(hour)
    if am_pm == "pm" and hour < 12:
        return hour + 12
    if am_pm == "am" and hour == 12:
        return 0
    return hour


def read_roster_file(data, filename, today="Mon"):
    if len(data) > MAX_BYTES:
        return None, ["That file is too big (limit 2 MB)."], []
    needed = None
    try:
        if filename.lower().endswith(".csv"):
            table = pd.read_csv(io.BytesIO(data), dtype=object)
        elif filename.lower().endswith(".xlsx"):
            sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, dtype=object)
            table = list(sheets.values())[0]
            for name, sheet in sheets.items():
                if "needed" in name.lower():
                    needed = sheet
        else:
            return None, ["Please upload an .xlsx or .csv file."], []
    except Exception:
        return None, ["I couldn't open that file. Is it a normal Excel or CSV file?"], []

    errors, notes = [], []
    columns = find_columns(table)
    missing = [name for name in ["name"] + DAYS if name not in columns]
    if missing:
        return None, [f"Missing column(s): {', '.join(missing)}. Use one row per person, with a column for each day."], []
    if len(table) > MAX_ROWS:
        return None, [f"Too many rows (limit {MAX_ROWS})."], []

    employees, roster, first_names = [], {}, set()
    for number, row in enumerate(table.to_dict("records"), start=2):
        name = row[columns["name"]]
        if name is None or name != name or not str(name).strip():
            continue
        name = str(name).strip()
        first = name.split()[0].lower()
        if first in first_names:
            errors.append(f"Row {number}: two people are called {name.split()[0]}. Give one a nickname, like 'RahulS'.")
        first_names.add(first)

        contract = cell_text(row, columns, "contract").upper() or "FT"
        contract = {"FULL-TIME": "FT", "FULL TIME": "FT", "PART-TIME": "PT", "PART TIME": "PT"}.get(contract, contract)
        if contract not in ("FT", "PT"):
            errors.append(f"Row {number} ({name}): Contract must be FT or PT.")
            continue
        try:
            never = read_days(cell_text(row, columns, "never works"))
        except ValueError:
            errors.append(f"Row {number} ({name}): 'Never works' should be days, like Mon, Tue.")
            continue

        emp_id = f"E{len(employees) + 1:02d}"
        employees.append(Employee(id=emp_id, name=name, contract=contract, unavailable_days=never,
                                  pos=is_ticked(cell_text(row, columns, "pos")),
                                  keyholder=is_ticked(cell_text(row, columns, "keyholder"))))
        roster[emp_id] = {}
        for day in DAYS:
            try:
                roster[emp_id][day] = read_shift(row[columns[day]])
            except ValueError as error:
                roster[emp_id][day] = None
                errors.append(f"Row {number} ({name}), {day}: {error}.")
    if not employees:
        errors.append("I found no staff in that file.")

    rules = Rules()
    if not any(e.pos for e in employees):
        rules.pos_every_open_hour = False
        notes.append("Nobody is marked as POS certified, so the cashier rule is off.")
    if not any(e.keyholder for e in employees):
        rules.keyholder_open_close = False
        notes.append("Nobody is marked as a keyholder, so the open/close rule is off.")

    demand = read_needed(needed, errors)
    if demand is None:
        demand = {day: [1] * len(HOURS) for day in DAYS}
        notes.append("There was no 'Staff needed' sheet, so I assumed 1 person every hour. Please set the real numbers.")
    if errors:
        return None, errors, notes
    store = Store(name="My shop", city="", simulated=False, today=today, employees=employees,
                  rules=rules, demand=demand, roster=roster)
    return store, [], notes


def find_columns(table):
    found = {}
    for column in table.columns:
        text = str(column).strip().lower()
        if text in ("name", "employee", "staff", "employee name"):
            found["name"] = column
        elif text.startswith("contract"):
            found["contract"] = column
        elif text.startswith(("pos", "cashier")):
            found["pos"] = column
        elif text.startswith("key"):
            found["keyholder"] = column
        elif text.startswith("never"):
            found["never works"] = column
        else:
            try:
                found[read_day(text)] = column
            except ValueError:
                pass
    return found


def cell_text(row, columns, name):
    value = row.get(columns.get(name))
    if value is None or value != value:
        return ""
    return str(value).strip()


def read_needed(sheet, errors):
    if sheet is None:
        return None
    demand = {}
    for row in sheet.to_dict("records"):
        cells = {str(key).strip().lower(): value for key, value in row.items()}
        try:
            day = read_day(cells.get("day"))
        except ValueError:
            continue
        try:
            demand[day] = [int(cells[f"{hour:02d}"] if f"{hour:02d}" in cells else cells[str(hour)]) for hour in HOURS]
        except (KeyError, TypeError, ValueError):
            errors.append(f"'Staff needed' sheet, {day}: I need a whole number for every hour from 08 to 22.")
            continue
        if min(demand[day]) < 0:
            errors.append(f"'Staff needed' sheet, {day}: numbers can't be negative.")
    absent = [day for day in DAYS if day not in demand]
    if absent and not errors:
        errors.append(f"'Staff needed' sheet: missing {', '.join(absent)}.")
    return demand


def write_roster_file(store, next_store=None):
    def table(one_store):
        rows = []
        for e in one_store.employees:
            row = {"Name": e.name, "Contract": e.contract, "POS certified": "yes" if e.pos else "no",
                   "Keyholder": "yes" if e.keyholder else "no", "Never works": ", ".join(e.unavailable_days)}
            for day in DAYS:
                row[day] = shift_label(one_store.roster[e.id][day]).replace("–", "-")
            rows.append(row)
        return pd.DataFrame(rows)

    needed = [{"Day": day, **{f"{h:02d}": store.demand[day][h - OPEN_HOUR] for h in HOURS}} for day in DAYS]
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        table(store).to_excel(writer, sheet_name="Roster", index=False)
        pd.DataFrame(needed).to_excel(writer, sheet_name="Staff needed", index=False)
        if next_store:
            table(next_store).to_excel(writer, sheet_name="Next week", index=False)
        for sheet in writer.sheets.values():
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.data_type == "f":
                        cell.data_type = "s"
            sheet.column_dimensions["A"].width = 18
    return output.getvalue()
