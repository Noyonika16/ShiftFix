import statistics
import time
from pathlib import Path

from ortools.linear_solver import pywraplp
from ortools.sat.python import cp_model

from shiftfix.checker import check, span as read_span, staff_needed
from shiftfix.domain import DAYS, HOURS, SHIFTS, Store
from shiftfix.requests import Absence, AssignShift, EarlyLeave, LateArrival
from shiftfix.solver import repair, solve

from .cases import get_cases

HERE = Path(__file__).parent
FAIR = {"spread_load": 6000, "fewest_changes": 50}


def person_window(requests, emp_id, day):
    start, end = 8, 23
    for r in requests:
        if isinstance(r, LateArrival) and (r.employee, r.day) == (emp_id, day):
            start = max(start, r.available_from)
        if isinstance(r, EarlyLeave) and (r.employee, r.day) == (emp_id, day):
            end = min(end, r.available_until)
    return start, end


def trim(span, window):
    start, end = max(span[0], window[0]), min(span[1], window[1])
    return (start, end) if end - start >= 3 else None


def plan_cost(store, requests, roster):
    total = 0
    for e in store.employees:
        for day in DAYS:
            old, new = store.roster[e.id][day], roster[e.id][day]
            new_span = read_span(new) if new else None
            if new_span:
                total += new_span[1] - new_span[0]
            if old is None:
                if new:
                    total += 12000 + FAIR[store.fairness] * store.burden(e.id)
                continue
            expected = trim(read_span(old), person_window(requests, e.id, day))
            if new is None:
                total += 11000
            elif new_span != expected:
                total += 10000
    return total


def milp_repair(store, requests, time_limit=60):
    solver = pywraplp.Solver.CreateSolver("SCIP")
    solver.SetTimeLimit(int(time_limit * 1000))
    rules, today = store.rules, DAYS.index(store.today)
    x = {}
    for e in store.employees:
        for day in DAYS:
            window = person_window(requests, e.id, day)
            old = store.roster[e.id][day]
            spans = {(s.start, s.end) for s in SHIFTS.values()} | ({read_span(old)} if old else set())
            spans = {trim(span, window) for span in spans} - {None}
            for span in spans:
                x[e.id, day, span] = solver.BoolVar("")

    def works(emp_id, day):
        return [(span, var) for (person, d, span), var in x.items() if person == emp_id and d == day]

    week = {(e.id, day): works(e.id, day) for e in store.employees for day in DAYS}
    cost = []
    for e in store.employees:
        for i, day in enumerate(DAYS):
            options = week[e.id, day]
            solver.Add(sum(v for _, v in options) <= 1)
            old = store.roster[e.id][day]
            if i < today:
                for span, v in options:
                    solver.Add(v == int(bool(old) and span == read_span(old)))
            elif day in e.unavailable_days:
                for _, v in options:
                    solver.Add(v == 0)
            if i > 0 and i >= today:
                for span_a, a in week[e.id, DAYS[i - 1]]:
                    for span_b, b in options:
                        if 24 - span_a[1] + span_b[0] < rules.min_rest_hours:
                            solver.Add(a + b <= 1)
            for span, v in options:
                cost.append((span[1] - span[0]) * v)
                if old is None:
                    cost.append((12000 + FAIR[store.fairness] * store.burden(e.id)) * v)
                else:
                    same = span == trim(read_span(old), person_window(requests, e.id, day))
                    cost.append(((0 if same else 10000) - 11000) * v)
        done = [read_span(store.roster[e.id][day]) for day in DAYS[:today] if store.roster[e.id][day]]
        contract = rules.max_weekly_hours[e.contract] + store.overtime_approved.get(e.id, 0)
        solver.Add(sum((s[1] - s[0]) * v for day in DAYS for s, v in week[e.id, day])
                   <= max(contract, sum(end - start for start, end in done)))
        solver.Add(sum(v for day in DAYS for _, v in week[e.id, day]) <= max(7 - rules.min_days_off, len(done)))
        for day, code, at_start in (("Mon", store.last_week_sunday.get(e.id), True), ("Sun", store.next_monday.get(e.id), False)):
            if not code or DAYS.index(day) < today:
                continue
            for span, v in week[e.id, day]:
                rest = 24 - read_span(code)[1] + span[0] if at_start else 24 - span[1] + read_span(code)[0]
                if rest < rules.min_rest_hours:
                    solver.Add(v == 0)

    for r in requests:
        if isinstance(r, Absence):
            for day in r.days:
                for span, v in week[r.employee, day]:
                    if r.start_hour is None or (span[0] < r.end_hour and r.start_hour < span[1]):
                        solver.Add(v == 0)
        elif isinstance(r, AssignShift):
            wanted = (SHIFTS[r.shift].start, SHIFTS[r.shift].end)
            solver.Add(sum(v for span, v in week[r.employee, r.day] if span == wanted) == 1)

    need = staff_needed(store, requests)
    cashiers = {e.id for e in store.employees if e.pos}
    keyholders = {e.id for e in store.employees if e.keyholder}
    for day in DAYS[today:]:
        for hour in HOURS:
            on = [(p, v) for (p, d, span), v in x.items() if d == day and span[0] <= hour < span[1]]
            missing_ok = store.shortfall_approved.get(f"{day}-{hour}", 0)
            solver.Add(sum(v for _, v in on) >= need[day, hour] - missing_ok)
            if rules.pos_every_open_hour:
                solver.Add(sum(v for p, v in on if p in cashiers) >= 1)
            if rules.keyholder_open_close and hour in (HOURS[0], HOURS[-1]):
                solver.Add(sum(v for p, v in on if p in keyholders) >= 1)

    solver.Minimize(sum(cost))
    status = solver.Solve()
    if status == pywraplp.Solver.INFEASIBLE:
        return "infeasible", None
    if status not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
        return "unknown", None
    roster = {e.id: {day: None for day in DAYS} for e in store.employees}
    names = {(s.start, s.end): code for code, s in SHIFTS.items()}
    for (person, day, span), v in x.items():
        if v.solution_value() > 0.5:
            roster[person][day] = names.get(span, f"{span[0]}-{span[1]}")
    return ("ok" if status == pywraplp.Solver.OPTIMAL else "feasible"), roster


def bigger(store, times):
    big = store.model_copy(deep=True)
    big.employees, big.roster, big.last_week_sunday, big.cover_history = [], {}, {}, {}
    for n in range(times):
        for e in store.employees:
            new_id = f"{e.id}_{n}"
            big.employees.append(e.model_copy(update={"id": new_id, "name": f"{e.name.split()[0]}{n}"}))
            big.roster[new_id] = dict(store.roster[e.id])
            big.last_week_sunday[new_id] = store.last_week_sunday.get(e.id)
            big.cover_history[new_id] = store.cover_history.get(e.id, 0)
    big.demand = {day: [n * times for n in hours] for day, hours in store.demand.items()}
    return big


def compare_answers():
    rows, cp_times, milp_times = [], [], []
    for case in get_cases("all"):
        store, requests = case.to_solve()
        if not requests:
            continue
        plan = repair(store, requests, explain=False)
        start = time.time()
        status, roster = milp_repair(store, requests)
        milp_times.append(1000 * (time.time() - start))
        cp_times.append(plan.trace[0]["ms"])
        same_cost = None
        if status == "ok" and plan.status == "ok":
            same_cost = plan_cost(store, requests, roster) == plan_cost(store, requests, plan.roster)
            assert check(store, roster, requests, base=store.roster) == [], case.id
        rows.append((case.id, plan.status, status, case.expected, same_cost))

    costs = [row[4] for row in rows if row[4] is not None]
    different = [row for row in rows if not row[1] == row[2] == row[3] or row[4] is False]
    return ["| Check | Result |", "|---|---|",
            f"| Same answer (possible / impossible) | {sum(row[1] == row[2] for row in rows)}/{len(rows)} |",
            f"| Same best cost, when possible | {sum(costs)}/{len(costs)} |",
            f"| CP-SAT agrees with the expected label | {sum(row[1] == row[3] for row in rows)}/{len(rows)} |",
            f"| Middle solve time, CP-SAT | {statistics.median(cp_times):.0f} ms |",
            f"| Middle solve time, MILP | {statistics.median(milp_times):.0f} ms |", "",
            f"Differences: {different or 'none.'}"]


def compare_speed():
    lines = ["| Staff | CP-SAT | MILP |", "|---|---|---|"]
    shop = Store.load(HERE.parent / "data" / "store.json")
    for times in (1, 5, 10, 25):
        store = bigger(shop, times)
        requests = [Absence(employee=f"E01_{number}", days=["Thu"]) for number in range(max(1, times // 5))]
        start = time.time()
        _, cp_status, _ = solve(store, requests, store.roster, time_limit=60)
        cp_time = time.time() - start
        start = time.time()
        milp_status, _ = milp_repair(store, requests)
        milp_time = time.time() - start
        cp_note = "" if cp_status == cp_model.OPTIMAL else ", not proven best"
        milp_note = "" if milp_status == "ok" else f", {milp_status}"
        lines.append(f"| {12 * times} | {cp_time:.1f} s{cp_note} | {milp_time:.1f} s{milp_note} |")
    return lines


def main():
    lines = ["# CP-SAT compared with MILP (SCIP)", "",
             "All test messages that need solving. The MILP model is separate code with different maths.", ""]
    lines += compare_answers()
    lines += ["", "## Bigger shops", "",
              "Copies of the demo shop, 1 absence per 5 copies, one run each, 60 second limit, 2 CPU cores.", ""]
    lines += compare_speed()
    text = "\n".join(lines) + "\n"
    (HERE / "solver_comparison.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
