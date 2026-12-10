"""Generate the SIMULATED demo store: 12 employees, a week of hourly demand, and a
baseline roster built by the solver (so the starting roster is itself rule-clean).

Run:  python -m data.generate_store
"""
from __future__ import annotations

from pathlib import Path

from shiftfix.checker import check
from shiftfix.domain import DAYS, Employee, Rules, Store
from shiftfix.solver import generate_roster

EMPLOYEES = [
    # id, name, contract, POS-certified, keyholder, unavailable days
    ("E01", "Priya Sharma", "FT", True, False, []),
    ("E02", "Rahul Verma", "FT", True, True, []),
    ("E03", "Amit Patel", "FT", False, False, []),
    ("E04", "Sneha Iyer", "FT", True, True, []),
    ("E05", "Vikram Singh", "FT", False, True, []),
    ("E06", "Neha Gupta", "FT", True, False, []),
    ("E07", "Arjun Nair", "FT", False, False, []),
    ("E08", "Karan Mehta", "FT", False, True, []),
    ("E09", "Pooja Reddy", "PT", True, False, ["Mon", "Tue"]),
    ("E10", "Ananya Das", "PT", False, False, ["Mon", "Tue", "Wed"]),
    ("E11", "Rohan Joshi", "PT", False, False, ["Sun"]),
    ("E12", "Fatima Shaikh", "PT", False, False, ["Thu"]),
]

# Required headcount for hours 08..22 (15 values). Shaped like a mid-size apparel /
# convenience store: lunch bump, strong evening peak, heavier weekends.
WEEKDAY = [2, 2, 2, 3, 4, 4, 3, 2, 2, 3, 4, 4, 3, 2, 2]
FRIDAY = [2, 2, 2, 3, 3, 3, 3, 3, 3, 4, 4, 4, 4, 3, 2]
WEEKEND = [2, 3, 3, 4, 4, 4, 4, 3, 3, 4, 5, 5, 5, 3, 2]

DEMAND = {d: list(WEEKDAY) for d in DAYS}
DEMAND["Fri"] = list(FRIDAY)
DEMAND["Sat"] = list(WEEKEND)
DEMAND["Sun"] = list(WEEKEND)


def build() -> Store:
    store = Store(
        name="Store #14 — Andheri West (SIMULATED)",
        city="Mumbai",
        simulated=True,
        today="Wed",
        employees=[Employee(id=i, name=n, contract=c, pos=p, keyholder=k, unavailable_days=u)
                   for i, n, c, p, k, u in EMPLOYEES],
        rules=Rules(),
        demand=DEMAND,
        roster={e[0]: {d: None for d in DAYS} for e in EMPLOYEES},
    )
    store.roster = generate_roster(store)
    # Simulated history for the fairness objective: emergency covers in the last 4 weeks.
    store.cover_history = {"E11": 4, "E12": 2, "E06": 2, "E08": 1, "E07": 1, "E09": 1}
    # Last week's Sunday shifts, chosen to respect 11h rest into this Monday.
    from shiftfix.domain import rest_ok
    for i, e in enumerate(store.employees):
        mon = store.roster[e.id]["Mon"]
        for c in (["E", "D", "P", None] if i % 2 == 0 else ["M", None, "D"]):
            if c is None or mon is None or rest_ok(c, mon, store.rules.min_rest_hours):
                store.last_week_sunday[e.id] = c
                break
    problems = check(store, store.roster)
    assert not problems, problems
    return store


if __name__ == "__main__":
    out = Path(__file__).parent / "store.json"
    s = build()
    s.save(out)
    from shiftfix.domain import weekly_hours
    print(f"wrote {out}")
    for e in s.employees:
        row = " ".join(f"{(s.roster[e.id][d] or '-'):>2}" for d in DAYS)
        print(f"{e.name:<15} {e.contract} {row}  {weekly_hours(s.roster, e.id)}h")
