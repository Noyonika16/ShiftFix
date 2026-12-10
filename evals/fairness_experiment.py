"""Fairness experiment: does 'spread the load' distribute emergency work more evenly,
and what does it cost in extra roster changes?

Replays the same sequence of emergencies (absences, a rush) through ShiftFix twice:
once with fairness only breaking ties ("fewest_changes"), once with "spread_load".
Each repair is applied before the next emergency, like a real week. When an emergency is
impossible, the overtime option is approved if offered, else the smallest shortfall.
No LLM involved: the constraints are given directly, so this isolates the optimiser.

  python -m evals.fairness_experiment        -> writes evals/fairness_results.md

Part 1 replays one hand-written sequence (readable event log). Part 2 replays 10 randomly
generated sequences with fixed seeds, so the result doesn't rest on one hand-picked story.
"""
from __future__ import annotations

import os
import random
import statistics
import time
from pathlib import Path

from shiftfix.checker import check, is_rule_clean
from shiftfix.domain import Store
from shiftfix.requests import Absence, StaffingChange
from shiftfix.solver import repair

HERE = Path(__file__).parent
os.environ.setdefault("SHIFTFIX_DETERMINISTIC", "1")   # reproducible: single-worker CP-SAT

# The same emergencies, in order, for both modes (store clock pinned to Wednesday).
EVENTS = [
    ("Priya sick Thu", [Absence(employee="E01", days=["Thu"])]),
    ("Karan sick Thu", [Absence(employee="E08", days=["Thu"])]),
    ("Neha sick Fri", [Absence(employee="E06", days=["Fri"])]),
    ("Rush Fri 17-21 +1", [StaffingChange(day="Fri", start_hour=17, end_hour=21, extra=1)]),
    ("Amit sick Fri", [Absence(employee="E03", days=["Fri"])]),
    ("Sneha sick Sat", [Absence(employee="E04", days=["Sat"])]),
    ("Rush Sat 17-21 +1", [StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=1)]),
    ("Vikram sick Sat", [Absence(employee="E05", days=["Sat"])]),
    ("Rahul sick Sun", [Absence(employee="E02", days=["Sun"])]),
    ("Arjun sick Sun", [Absence(employee="E07", days=["Sun"])]),
    ("Rush Sun 17-21 +1", [StaffingChange(day="Sun", start_hour=17, end_hour=21, extra=1)]),
    ("Pooja sick Sun", [Absence(employee="E09", days=["Sun"])]),
]


def random_events(seed: int, n: int = 12) -> list:
    """Deterministic random emergencies on the days still ahead (store clock: Wednesday)."""
    rng = random.Random(seed)
    base = Store.load(HERE.parent / "data" / "store.json")
    days = ["Thu", "Fri", "Sat", "Sun"]
    events = []
    for _ in range(n):
        day = rng.choice(days)
        if rng.random() < 0.75:
            working = [e for e in base.employees if base.roster[e.id][day]]
            e = rng.choice(working)
            events.append((f"{e.name.split()[0]} sick {day}", [Absence(employee=e.id, days=[day])]))
        else:
            events.append((f"Rush {day} 17-21 +1", [StaffingChange(day=day, start_hour=17, end_hour=21, extra=1)]))
    return events


def replay(mode: str, events: list = None) -> dict:
    events = events or EVENTS
    store = Store.load(HERE.parent / "data" / "store.json")
    store.fairness = mode
    standing: list = []
    log, changes, callins, violations, short, overtime, times = [], 0, 0, 0, 0, 0, []
    for name, reqs in events:
        all_reqs = standing + reqs
        t0 = time.time()
        res = repair(store, all_reqs, explain=False)   # the conflict core isn't needed to pick an option
        times.append(time.time() - t0)
        if res.status == "ok":
            new, chosen, approvals = res.roster, "fixed", None
        elif res.options:
            o = next((o for o in res.options if o.kind == "overtime"), None) or \
                min(res.options, key=lambda o: (o.short_person_hours, len(o.changes)))
            new, chosen, approvals = o.roster, o.kind, o.approvals
            for e, h in o.approvals.overtime.items():
                store.overtime_approved[e] = store.overtime_approved.get(e, 0) + h
            overtime += o.overtime_hours
            short += o.short_person_hours
        else:
            log.append((name, "no legal option", 0, ""))
            continue
        v = check(store, new, all_reqs, approvals, base=store.roster)
        violations += 0 if is_rule_clean(v) else 1
        diff = [(e, d) for e in new for d in new[e] if new[e][d] != store.roster[e][d]]
        ins = [(e, d) for e, d in diff if store.roster[e][d] is None and new[e][d] is not None]
        for e, _ in ins:
            store.covers_this_week[e] = store.covers_this_week.get(e, 0) + 1
        changes += len(diff)
        callins += len(ins)
        who = ", ".join(sorted({store.emp(e).name.split()[0] for e, _ in ins})) or "-"
        log.append((name, chosen, len(diff), who))
        store.roster = new
        standing += [r for r in reqs if isinstance(r, Absence)]
    burdens = {e.name.split()[0]: store.burden(e.id) for e in store.employees}
    week = {e.name.split()[0]: store.covers_this_week.get(e.id, 0) for e in store.employees}
    return {"mode": mode, "log": log, "changes": changes, "callins": callins, "violations": violations,
            "overtime": overtime, "short": short, "burdens": burdens, "week": week,
            "max_burden": max(burdens.values()), "stdev": statistics.pstdev(burdens.values()),
            "heavy": sum(1 for b in burdens.values() if b >= 3),
            "ms_mean": 1000 * statistics.mean(times), "ms_max": 1000 * max(times)}


def main():
    a, b = replay("fewest_changes"), replay("spread_load")
    out = ["# Fairness experiment", "",
           f"{len(EVENTS)} emergencies replayed in order on the simulated store (clock pinned to Wednesday), "
           "each repair applied before the next. Burden = emergency covers in the last 4 weeks (simulated "
           "history) + covers this week. No LLM: constraints are given directly.", "",
           "| Metric | Fewest changes | Spread the load |", "|---|---|---|"]
    for label, k in [("Total roster changes", "changes"), ("Call-ins on a day off", "callins"),
                     ("Overtime hours approved", "overtime"), ("Person-hours run short", "short"),
                     ("Highest individual burden", "max_burden"), ("People with burden 3+", "heavy"),
                     ("Outputs breaking a hard rule", "violations")]:
        out.append(f"| {label} | {a[k]} | {b[k]} |")
    out.append(f"| Spread of burden (std dev, lower = fairer) | {a['stdev']:.2f} | {b['stdev']:.2f} |")
    out += ["", "## Burden per person after the week (history + this week)", "",
            "| Person | Fewest changes | Spread the load |", "|---|---|---|"]
    for n in a["burdens"]:
        out.append(f"| {n} | {a['burdens'][n]} ({a['week'][n]} this week) | {b['burdens'][n]} ({b['week'][n]} this week) |")
    for r in (a, b):
        out += ["", f"## Event log: {r['mode']}", "", "| Emergency | Outcome | Changes | Called in |", "|---|---|---|---|"]
        out += [f"| {n} | {c} | {k} | {w} |" for n, c, k, w in r["log"]]
    # Weight sweep: how the trade-off moves with the fairness weight.
    import shiftfix.solver as sv
    default = sv.W_FAIR["spread_load"]
    out += ["", "## Weight sweep (spread the load)", "",
            "Weight = cost of one recent emergency cover, in roster changes (one change is about 10,000 "
            "in the objective). The default is marked. One sequence of emergencies, so treat this as an "
            "indication, not a tuned optimum.", "",
            "| Weight | Changes | Highest burden | Burden 3+ | Std dev | Short (person-h) | Hard-rule breaks |",
            "|---|---|---|---|---|---|---|",
            f"| 0 (fewest changes) | {a['changes']} | {a['max_burden']} | {a['heavy']} | {a['stdev']:.2f} | {a['short']} | {a['violations']} |"]
    for w in (3_000, 6_000, 12_000):
        sv.W_FAIR["spread_load"] = w
        r = replay("spread_load")
        mark = " (default)" if w == default else ""
        out.append(f"| {w / 10_000:.1f}{mark} | {r['changes']} | {r['max_burden']} | {r['heavy']} | "
                   f"{r['stdev']:.2f} | {r['short']} | {r['violations']} |")
    sv.W_FAIR["spread_load"] = default

    # Part 2: many generated sequences.
    seeds = list(range(1, 11))
    rows = []
    for sd in seeds:
        ev = random_events(sd)
        rows.append((sd, replay("fewest_changes", ev), replay("spread_load", ev)))
    d_std = [b["stdev"] - a["stdev"] for _, a, b in rows]
    d_chg = [b["changes"] - a["changes"] for _, a, b in rows]
    d_max = [b["max_burden"] - a["max_burden"] for _, a, b in rows]
    d_heavy = [b["heavy"] - a["heavy"] for _, a, b in rows]
    fairer = sum(1 for x in d_std if x < -1e-9)
    same = sum(1 for x in d_std if abs(x) <= 1e-9)
    viol = sum(a["violations"] + b["violations"] for _, a, b in rows)
    ms_a = statistics.mean(a["ms_mean"] for _, a, _ in rows)
    ms_b = statistics.mean(b["ms_mean"] for _, _, b in rows)
    worst = max(max(a["ms_max"], b["ms_max"]) for _, a, b in rows)
    out += ["", f"## {len(seeds)} generated sequences (fixed seeds {seeds[0]}–{seeds[-1]}, 12 emergencies each)", "",
            "Each sequence: random days Thu–Sun, 75% absences of someone rostered that day, 25% evening rushes "
            "(+1 staff). Same sequence for both modes. Differences are *spread the load* minus *fewest changes* "
            "(negative = lower).", "",
            "| Metric | Result |", "|---|---|",
            f"| Sequences where the burden became more even (std dev lower) | {fairer}/{len(seeds)} "
            f"({same} unchanged, {len(seeds) - fairer - same} less even) |",
            f"| Mean change in burden std dev | {statistics.mean(d_std):+.2f} |",
            f"| Mean change in total roster changes | {statistics.mean(d_chg):+.1f} "
            f"(range {min(d_chg):+d} to {max(d_chg):+d}) |",
            f"| Mean change in highest individual burden | {statistics.mean(d_max):+.1f} |",
            f"| Mean change in people carrying 3+ covers | {statistics.mean(d_heavy):+.1f} |",
            f"| Outputs breaking a hard rule (both modes, all sequences) | {viol} |",
            f"| Mean solve time per emergency | {ms_a:.0f} ms fewest changes, {ms_b:.0f} ms spread the load "
            f"(single-worker CP-SAT; the app uses 8 workers) |",
            f"| Slowest single solve | {worst:.0f} ms |", "",
            "| Seed | Changes (fewest / spread) | Std dev (fewest / spread) | Max burden | Burden 3+ |",
            "|---|---|---|---|---|"]
    for sd, a, b in rows:
        out.append(f"| {sd} | {a['changes']} / {b['changes']} | {a['stdev']:.2f} / {b['stdev']:.2f} | "
                   f"{a['max_burden']} / {b['max_burden']} | {a['heavy']} / {b['heavy']} |")
    md = "\n".join(out) + "\n"
    (HERE / "fairness_results.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
