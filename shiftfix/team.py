"""Editing a store's own team and hourly demand, safely.

Rows come from the UI's table editor as plain dicts. Everything is validated before
the store changes; nothing here touches the roster except giving new people an empty row.
If an edit makes the current roster break a rule from today on, the caller runs a repair.
"""
from __future__ import annotations

from .domain import DAYS, HOURS, OPEN_HOUR, Employee, Store
from .requests import _norm_day

TEAM_COLUMNS = ["Name", "Contract", "POS certified", "Keyholder", "Never works"]


def team_rows(store: Store) -> list[dict]:
    return [{"id": e.id, "Name": e.name, "Contract": e.contract, "POS certified": e.pos,
             "Keyholder": e.keyholder, "Never works": ", ".join(e.unavailable_days)}
            for e in store.employees]


def _clean(v):
    """Table editors send NaN/None for blank cells."""
    if v is None or (isinstance(v, float) and v != v):
        return None
    return v


def _truthy(v) -> bool:
    v = _clean(v)
    return v is True or v == 1 or str(v).strip().lower() in ("true", "yes", "y", "1")


def _parse_days(text) -> list[str]:
    if text is None or (isinstance(text, float)) or not str(text).strip():
        return []
    parts = [p for p in str(text).replace(";", ",").replace("/", ",").split(",") if p.strip()]
    return sorted({_norm_day(p) for p in parts}, key=DAYS.index)


def apply_team(store: Store, rows: list[dict]) -> tuple[list[str], list[str]]:
    """Validate and apply team edits. Returns (errors, notes). On any error, the store is unchanged."""
    errors, notes, new_emps = [], [], []
    rows = [{k: _clean(v) for k, v in r.items()} for r in rows]
    for r in rows:
        if not isinstance(r.get("id"), str) or not r["id"].strip():
            r["id"] = None
    seen_ids = {r.get("id") for r in rows if r.get("id")}
    removed = [e for e in store.employees if e.id not in seen_ids]
    if removed:
        names = ", ".join(e.name.split()[0] for e in removed)
        errors.append(f"To remove {names}, tell ShiftFix in the chat (for example '{removed[0].name.split()[0]} "
                      "has left'), so their remaining shifts get covered. Rows can't be deleted here.")
    existing = {e.id: e for e in store.employees}
    next_n = max([int(e.id[1:]) for e in store.employees if e.id[1:].isdigit()] + [0]) + 1
    firsts: set[str] = set()
    for i, r in enumerate(rows, 1):
        name = str(r.get("Name") or "").strip()
        if not name:
            if not r.get("id"):
                continue  # an empty new row: ignore
            errors.append(f"Row {i}: name can't be empty.")
            continue
        first = name.split()[0].lower()
        if first in firsts:
            errors.append(f"Row {i}: two people with the first name {name.split()[0]}. Managers refer to staff by "
                          "first name, so give one a distinct first name or nickname (for example 'PriyaS').")
        firsts.add(first)
        contract = str(r.get("Contract") or "FT").upper()
        if contract not in ("FT", "PT"):
            errors.append(f"Row {i} ({name}): contract must be FT or PT.")
            continue
        try:
            days = _parse_days(r.get("Never works"))
        except ValueError:
            errors.append(f"Row {i} ({name}): 'Never works' should be days like Mon, Tue.")
            continue
        if len(days) == 7:
            errors.append(f"Row {i} ({name}): can't be unavailable every day.")
            continue
        emp = Employee(id=r.get("id") or f"E{next_n:02d}", name=name, contract=contract,
                       pos=_truthy(r.get("POS certified")), keyholder=_truthy(r.get("Keyholder")),
                       unavailable_days=days)
        if not r.get("id"):
            next_n += 1
            notes.append(f"Added {name} (off all week until a roster change needs them).")
        new_emps.append(emp)
    if errors:
        return errors, []
    for e in new_emps:
        if e.id not in existing:
            store.roster[e.id] = {d: None for d in DAYS}
    store.employees = new_emps
    return [], notes


def demand_rows(store: Store) -> list[dict]:
    """One row per day, one column per opening hour."""
    return [{"Day": d, **{f"{h:02d}": store.demand[d][h - OPEN_HOUR] for h in HOURS}} for d in DAYS]


def apply_demand(store: Store, rows: list[dict]) -> list[str]:
    errors, new = [], {}
    for r in rows:
        d = r.get("Day")
        if d not in DAYS:
            continue
        vals = []
        for h in HOURS:
            v = r.get(f"{h:02d}")
            try:
                n = int(v)
            except (TypeError, ValueError):
                errors.append(f"{d} {h:02d}:00: '{v}' isn't a whole number.")
                continue
            if not 0 <= n <= 20:
                errors.append(f"{d} {h:02d}:00: staff needed must be between 0 and 20.")
            vals.append(n)
        new[d] = vals
    if errors:
        return errors
    for d, vals in new.items():
        if len(vals) == len(HOURS):
            store.demand[d] = vals
    return []
