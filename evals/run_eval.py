"""ShiftFix eval harness.

  python -m evals.run_eval --offline        # solver + checker only, gold parses (no API key needed)
  python -m evals.run_eval                  # full: LLM parse + solver, AND the LLM-only baseline
  python -m evals.run_eval --no-baseline    # skip the baseline to save tokens

Writes evals/results.md (+ results.json). Report whatever numbers come out.
"""
from __future__ import annotations

try:  # optional: load GROQ_API_KEY / OPENROUTER_API_KEY etc. from a local .env
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path

from shiftfix.agent import run
from shiftfix.checker import check, is_rule_clean
from shiftfix.domain import Store
from shiftfix.requests import (Absence, AssignShift, EarlyLeave, LateArrival, ParsedMessage, StaffingChange, ground,
                               required_headcount)

HERE = Path(__file__).parent
STORE = Store.load(HERE.parent / "data" / "store.json")


def atoms(requests: list, store: Store) -> Counter:
    """Semantic fingerprint of a request list, so equivalent phrasings compare equal
    (e.g. one absence for Fri+Sat == two one-day absences)."""
    out: Counter = Counter()
    for r in requests:
        if isinstance(r, Absence):
            for d in r.days:
                out[("absent", r.employee, d, r.start_hour, r.end_hour)] += 1
        elif isinstance(r, AssignShift):
            out[("assign", r.employee, r.day, r.shift)] += 1
        elif isinstance(r, LateArrival):     # grounding has already turned "1 hour late" into a clock time
            out[("from", r.employee, r.day, r.available_from)] += 1
        elif isinstance(r, EarlyLeave):
            out[("until", r.employee, r.day, r.available_until)] += 1
    need = required_headcount(store, [r for r in requests if isinstance(r, StaffingChange)])
    base = required_headcount(store, [])
    for k in need:
        if need[k] != base[k]:
            out[("need", k[0], k[1], need[k])] += 1
    # dedupe repeated absences of the same atom
    return Counter({k: 1 for k in out})


def gold_requests(case) -> tuple[list, bool]:
    pm = ParsedMessage.model_validate(case["gold"])
    reqs, issues, _ = ground(pm, STORE)
    return reqs, bool(issues or not reqs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="use gold parses; no LLM calls")
    ap.add_argument("--no-baseline", action="store_true")
    ap.add_argument("--model", default=None)
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    cases = [json.loads(l) for l in (HERE / "cases.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.limit:
        cases = cases[: args.limit]
    client = None
    if not args.offline:
        from shiftfix.llm import LLMClient
        client = LLMClient(model=args.model)
        print(f"Using {client.model} via {client.provider}, reasoning effort: {client.effort or 'provider default'}")

    rows = []
    for c in cases:
        gold_reqs, gold_is_clarify = gold_requests(c)
        row = {"id": c["id"], "lang": c["lang"], "message": c["message"], "expected": c["expected"]}

        # ---------------- ShiftFix
        t = time.time()
        override = ParsedMessage.model_validate(c["gold"]) if args.offline else None
        r = run(c["message"], STORE, client, parsed_override=override)
        row["sf_ms"] = int((time.time() - t) * 1000)
        row["sf_status"] = r.status
        row["sf_outcome_ok"] = r.status == c["expected"]
        if r.status in ("ok", "infeasible") and not gold_is_clarify:
            row["parse_ok"] = atoms(r.requests, STORE) == atoms(gold_reqs, STORE)
        else:
            row["parse_ok"] = (r.status == "clarify") == gold_is_clarify
        if r.status == "ok":
            v = check(STORE, r.repair.roster, gold_reqs, base=STORE.roster)  # audited against what the manager ACTUALLY asked
            row["sf_rule_clean"] = is_rule_clean(v)
            row["sf_request_met"] = not any(x.category in ("request", "coverage") for x in v)
            row["sf_changes"] = len(r.repair.changes)
            row["sf_violations"] = [x.message for x in v]
        elif r.status == "infeasible":
            row["sf_rule_clean"] = all(is_rule_clean(o["violations"]) for o in r.options)
            row["sf_options"] = [o["title"] for o in r.options]
        if r.error:
            row["sf_error"] = r.error

        # ---------------- LLM-only baseline
        if client is not None and not args.no_baseline and not gold_is_clarify:
            from shiftfix.baseline import llm_only_edit
            b = llm_only_edit(c["message"], STORE, client)
            row["bl_status"], row["bl_ms"] = b.status, b.ms
            if b.status == "ok":
                v = check(STORE, b.roster, gold_reqs, base=STORE.roster)
                row["bl_rule_clean"] = is_rule_clean(v)
                row["bl_request_met"] = not any(x.category in ("request", "coverage") for x in v)
                row["bl_violations"] = [x.message for x in v][:8]
                row["bl_changes"] = sum(1 for e in STORE.roster for d in STORE.roster[e]
                                        if b.roster.get(e, {}).get(d) != STORE.roster[e][d])
            if b.error:
                row["bl_error"] = b.error
        rows.append(row)
        print(f"{c['id']} expected={c['expected']:<10} shiftfix={r.status:<10} parse={'ok' if row['parse_ok'] else 'MISS'}"
              + (f" baseline={row.get('bl_status')} clean={row.get('bl_rule_clean')}" if "bl_status" in row else ""))

    (HERE / ("results_offline.json" if args.offline else "results.json")).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    md = report(rows, args, client)
    (HERE / ("results_offline.md" if args.offline else "results.md")).write_text(md, encoding="utf-8")
    print("\n" + md)


def pct(a, b):
    return f"{a}/{b}" + (f" ({100 * a / b:.0f}%)" if b else "")


def report(rows, args, client) -> str:
    n = len(rows)
    feas = [r for r in rows if r["expected"] == "ok"]
    infe = [r for r in rows if r["expected"] == "infeasible"]
    if args.offline:
        mode = "OFFLINE (gold parses, LLM skipped)"
    else:
        effort = client.effort or "default"
        mode = (f"online, model `{client.model}` via {client.provider}, reasoning effort {effort} "
                "(same for ShiftFix and baseline)")
    out = ["# ShiftFix eval results", "",
           f"- Cases: {n} ({len(feas)} feasible, {len(infe)} impossible, {n - len(feas) - len(infe)} need clarification)",
           f"- Mode: {mode}",
           f"- Date: {time.strftime('%Y-%m-%d %H:%M')}", "",
           "## ShiftFix", "", "| Metric | Result |", "|---|---|"]
    if not args.offline:
        out.append(f"| Parse correct (semantic match to gold) | {pct(sum(r['parse_ok'] for r in rows), n)} |")
    out.append(f"| Outcome correct (fixed / flagged impossible / asked) | {pct(sum(r['sf_outcome_ok'] for r in rows), n)} |")
    sf_out = [r for r in rows if r["sf_status"] in ("ok", "infeasible")]
    out.append(f"| Outputs with 0 labour/policy violations (independent checker) | "
               f"{pct(sum(bool(r.get('sf_rule_clean')) for r in sf_out), len(sf_out))} |")
    ok_rows = [r for r in rows if r["sf_status"] == "ok"]
    if ok_rows:
        out.append(f"| Fixed rosters that fully meet the manager's request | {pct(sum(r['sf_request_met'] for r in ok_rows), len(ok_rows))} |")
        out.append(f"| Median changes per fix | {statistics.median(r['sf_changes'] for r in ok_rows)} |")
    out.append(f"| Impossible requests correctly refused, with legal options | "
               f"{pct(sum(r['sf_status'] == 'infeasible' and bool(r.get('sf_options')) for r in infe), len(infe))} |")
    out.append(f"| Median latency | {statistics.median(r['sf_ms'] for r in rows) / 1000:.1f}s |")
    bl = [r for r in rows if "bl_status" in r]
    if bl:
        bl_ros = [r for r in bl if r["bl_status"] == "ok"]
        out += ["", "## LLM-only baseline (same model edits the roster directly)", "",
                "| Metric | Result |", "|---|---|",
                f"| Returned a roster | {pct(len(bl_ros), len(bl))} |",
                f"| Rosters with 1+ labour/policy violations | {pct(sum(not r['bl_rule_clean'] for r in bl_ros), len(bl_ros))} |",
                f"| Rosters that fully meet the request | {pct(sum(r['bl_request_met'] for r in bl_ros), len(bl_ros))} |",
                f"| Impossible requests correctly refused | {pct(sum(r['bl_status'] == 'impossible' for r in bl if r['expected'] == 'infeasible'), sum(r['expected'] == 'infeasible' for r in bl))} |",
                f"| Feasible requests wrongly refused | {pct(sum(r['bl_status'] == 'impossible' for r in bl if r['expected'] == 'ok'), sum(r['expected'] == 'ok' for r in bl))} |",
                f"| Unparseable / error outputs | {pct(sum(r['bl_status'] == 'error' for r in bl), len(bl))} |"]
        if bl_ros:
            out.append(f"| Median cells changed | {statistics.median(r['bl_changes'] for r in bl_ros)} |")
    out += ["", "## Per case", "", "| id | lang | expected | ShiftFix | parse | baseline |", "|---|---|---|---|---|---|"]
    for r in rows:
        blc = ""
        if "bl_status" in r:
            blc = r["bl_status"] + ("" if r["bl_status"] != "ok" else (" clean" if r["bl_rule_clean"] else " **breaks rules**"))
        out.append(f"| {r['id']} | {r['lang']} | {r['expected']} | {r['sf_status']} | "
                   f"{'ok' if r['parse_ok'] else '**miss**'} | {blc} |")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    main()
