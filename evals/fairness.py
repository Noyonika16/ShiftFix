import os
import random
import statistics
from pathlib import Path

import shiftfix.solver as solver
from shiftfix.checker import check, is_rule_clean
from shiftfix.domain import Store
from shiftfix.requests import Absence, StaffingChange, merge_accepted

HERE = Path(__file__).parent
MODES = ("fewest_changes", "spread_load")


def load_store():
    return Store.load(HERE.parent / "data" / "store.json")


def sick(emp_id, day):
    return Absence(employee=emp_id, days=[day])


def rush(day):
    return StaffingChange(day=day, start_hour=17, end_hour=21, extra=1)


ONE_WEEK = [sick("E01", "Thu"), sick("E08", "Thu"), sick("E06", "Fri"), rush("Fri"), sick("E03", "Fri"), sick("E04", "Sat"),
            rush("Sat"), sick("E05", "Sat"), sick("E02", "Sun"), sick("E07", "Sun"), rush("Sun"), sick("E09", "Sun")]


def random_week(seed):
    dice = random.Random(seed)
    store = load_store()
    events = []
    for _ in range(12):
        day = dice.choice(["Thu", "Fri", "Sat", "Sun"])
        if dice.random() < 0.75:
            working = [employee for employee in store.employees if store.roster[employee.id][day]]
            events.append(sick(dice.choice(working).id, day))
        else:
            events.append(rush(day))
    return events


def pick_option(options):
    for option in options:
        if option.kind == "overtime":
            return option
    return min(options, key=lambda option: (option.short_person_hours, len(option.changes)))


def replay(mode, events):
    store = load_store()
    store.fairness = mode
    accepted, changes, broken = [], 0, 0
    for event in events:
        requests = merge_accepted(accepted, [event])
        plan = solver.repair(store, requests, explain=False)
        approvals = None
        if plan.status != "ok":
            if not plan.options:
                continue
            plan = pick_option(plan.options)
            approvals = plan.approvals
        if not is_rule_clean(check(store, plan.roster, requests, approvals, base=store.roster)):
            broken += 1
        changes += len(plan.changes)
        for change in plan.changes:
            if change.kind == "call_in":
                store.covers_this_week[change.emp] = store.covers_this_week.get(change.emp, 0) + 1
        store.roster = plan.roster
        accepted = requests
        if approvals:
            for emp_id, hours in approvals.overtime.items():
                store.overtime_approved[emp_id] = store.overtime_approved.get(emp_id, 0) + hours
            for key, people in approvals.shortfall.items():
                store.shortfall_approved[key] = store.shortfall_approved.get(key, 0) + people
    covers = [store.burden(employee.id) for employee in store.employees]
    return {"changes": changes, "broken": broken, "most": max(covers), "uneven": statistics.pstdev(covers)}


def main():
    os.environ.setdefault("SHIFTFIX_DETERMINISTIC", "1")
    lines = ["# Fairness experiment", "",
             "The same emergencies are repaired twice: once with the fewest changes, once spreading the load.",
             "Made-up shop, no AI. Unevenness is the standard deviation of emergency shifts per person.", "",
             "## One week, different fairness weights", "",
             "| Weight | Changes | Most emergencies on one person | Unevenness |", "|---|---|---|---|"]
    plain = replay("fewest_changes", ONE_WEEK)
    lines.append(f"| 0 (ties only) | {plain['changes']} | {plain['most']} | {plain['uneven']:.2f} |")
    normal = solver.COST_PER_PAST_COVER["spread_load"]
    for weight in (3_000, 6_000, 12_000):
        solver.COST_PER_PAST_COVER["spread_load"] = weight
        fair = replay("spread_load", ONE_WEEK)
        name = f"{weight / 10_000:.1f}" + (" (used in the app)" if weight == normal else "")
        lines.append(f"| {name} | {fair['changes']} | {fair['most']} | {fair['uneven']:.2f} |")
    solver.COST_PER_PAST_COVER["spread_load"] = normal

    weeks = [[replay(mode, random_week(seed)) for mode in MODES] for seed in range(1, 51)]
    uneven = [fair["uneven"] - plain["uneven"] for plain, fair in weeks]
    better = sum(difference < -1e-9 for difference in uneven)
    worse = sum(difference > 1e-9 for difference in uneven)
    extra = statistics.mean(fair["changes"] - plain["changes"] for plain, fair in weeks)
    most = statistics.mean(fair["most"] - plain["most"] for plain, fair in weeks)
    lines += ["", "## 50 random weeks, 12 emergencies each", "", "| Spreading the load | Result |", "|---|---|",
              f"| More even | {better}/50 |", f"| No difference | {50 - better - worse}/50 |", f"| Less even | {worse}/50 |",
              f"| Extra roster changes per week | {extra:+.1f} |", f"| Most emergencies on one person | {most:+.1f} |",
              f"| Plans that broke a rule | {sum(plain['broken'] + fair['broken'] for plain, fair in weeks)} |"]
    text = "\n".join(lines) + "\n"
    (HERE / "fairness_results.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
