import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

from shiftfix.checker import check, is_rule_clean
from shiftfix.llm import LLMClient
from shiftfix.pipeline import find_fix, understand
from shiftfix.requests import Absence, AssignShift, EarlyLeave, LateArrival, StaffingChange, required_headcount

from .cases import get_cases
from .rivals import ask_rival

HERE = Path(__file__).parent
RIVALS = {"LLM alone": 1, "LLM + checker feedback (3 tries)": 3}
PRICES = {"openai/gpt-oss-120b": (0.15, 0.60), "openai/gpt-oss-20b": (0.075, 0.30)}


def facts_in(requests, shop):
    facts = set()
    for r in requests:
        if isinstance(r, Absence):
            facts |= {("absent", r.week, r.employee, d, r.start_hour, r.end_hour, r.permanent) for d in r.days}
        elif isinstance(r, AssignShift):
            facts.add(("assign", r.week, r.employee, r.day, r.shift))
        elif isinstance(r, LateArrival):
            facts.add(("from", r.week, r.employee, r.day, r.available_from))
        elif isinstance(r, EarlyLeave):
            facts.add(("until", r.week, r.employee, r.day, r.available_until))
    for week in ("this", "next"):
        store = shop.store(week)
        normal = required_headcount(store, [])
        asked = required_headcount(store, [r for r in requests if isinstance(r, StaffingChange) and r.week == week])
        facts |= {("need", week, day, hour, asked[day, hour]) for day, hour in asked if asked[day, hour] != normal[day, hour]}
    return facts


def people(requests):
    return {r.employee for r in requests if hasattr(r, "employee")}


def try_shiftfix(case, client, offline):
    shop = case.shop()
    correct = case.correct_requests(shop)
    ready_answer = None
    if offline:
        ready_answer = case.correct_answer()
        if case.has_unsupported:
            ready_answer.unsupported = ["not supported"]
    waited = getattr(client, "waited", 0)
    start = time.time()
    result = understand(case.message, shop.this_week, client, ready_answer, None, shop.next_week)
    read_seconds = time.time() - start - (getattr(client, "waited", 0) - waited)

    row = {"id": case.id, "lang": case.lang, "message": case.message, "expected": case.expected,
           "status": result.status, "seconds": read_seconds, "error": result.error,
           "parsed": result.parsed.model_dump() if result.parsed else None, "question": result.clarification}
    should_solve = case.expected in ("ok", "infeasible")
    did_solve = result.status == "ready"
    right = did_solve and facts_in(result.new_requests, shop) == facts_in(correct, shop)
    row["understood"] = right if should_solve else result.status == case.expected
    if case.has_unsupported and not result.unsupported:
        row["understood"] = False
    row["confident_wrong"] = did_solve and not (should_solve and right)
    row["wrong_person"] = did_solve and bool(people(result.new_requests) - people(correct))
    row["needless_question"] = should_solve and result.status == "clarify"
    row["failed"] = result.status == "error"

    if did_solve:
        week = "this" if any(r.week == "this" for r in result.new_requests) else "next"
        store = shop.store(week)
        result.new_requests = [r for r in result.new_requests if r.week == week]
        find_fix(result, store)
        row["status"] = result.status
        wanted = [r for r in correct if r.week == week]
        if result.status == "ok":
            found = check(store, result.repair.roster, wanted, base=store.roster)
            row["clean"], row["met"] = is_rule_clean(found), not found
            row["changes"] = len(result.repair.changes)
        elif result.status == "infeasible":
            row["clean"] = all(is_rule_clean(o["violations"]) for o in result.options)
            row["options"] = [o["title"] for o in result.options]
    row["outcome_ok"] = row["status"] == case.expected
    return row


def try_rival(case, client, tries):
    store, requests = case.to_solve()
    answer = ask_rival(case.message, store, client, tries)
    row = {"id": case.id, "expected": case.expected, "status": answer.status, "raw": answer.raw, "error": answer.error}
    if answer.status == "ok":
        found = check(store, answer.roster, requests, base=store.roster)
        row["clean"], row["met"] = is_rule_clean(found), not found
        row["broken_rules"] = sorted({v.rule for v in found if v.category in ("labour", "policy", "format")})
    return row


def wilson(good, total):
    if not total:
        return "–"
    z, share = 1.96, good / total
    middle = share + z * z / (2 * total)
    spread = z * (share * (1 - share) / total + z * z / (4 * total * total)) ** 0.5
    low, high = (middle - spread) / (1 + z * z / total), (middle + spread) / (1 + z * z / total)
    return f"{100 * max(0, low):.0f}–{100 * min(1, high):.0f}%"


def every_run(rows, key):
    cases = {}
    for row in rows:
        cases[row["id"]] = cases.get(row["id"], True) and bool(row.get(key))
    return sum(cases.values()), len(cases)


def report(name, rows, rivals, info, offline=False):
    runs = sorted({row["run"] for row in rows})
    out = [f"# Results: {name}", "", *[f"- {line}" for line in info], "", "## ShiftFix", "",
           "| Measure | Each run | Right in every run | 95% range |", "|---|---|---|---|"]

    def add(label, key, chosen):
        if not chosen:
            return
        each = []
        for run in runs:
            now = [row for row in chosen if row["run"] == run]
            each.append(f"{sum(bool(r.get(key)) for r in now)}/{len(now)}")
        good, total = every_run(chosen, key)
        out.append(f"| {label} | {', '.join(each)} | {good}/{total} | {wilson(good, total)} |")

    if not offline:
        add("Understood the message", "understood", rows)
    add("Right outcome", "outcome_ok", rows)
    add("Plans with no broken rule", "clean", [r for r in rows if "clean" in r])
    add("Possible requests fully met", "met", [r for r in rows if r["expected"] == "ok"])

    if not offline:
        out += reading_mistakes(rows)

    for rival, results in rivals.items():
        rosters = [r for r in results if r["status"] == "ok"]
        possible = [r for r in results if r["expected"] == "ok"]
        impossible = [r for r in results if r["expected"] == "infeasible"]
        rules = Counter(rule for r in rosters for rule in r["broken_rules"])
        out += ["", f"## Rival: {rival}", "", "| Measure | Result |", "|---|---|",
                f"| Returned a roster | {len(rosters)}/{len(results)} |",
                f"| Of those, broke a labour or policy rule | {sum(not r['clean'] for r in rosters)}/{len(rosters)} |",
                f"| Of those, fully did what was asked | {sum(r['met'] for r in rosters)}/{len(rosters)} |",
                f"| Refused something possible | {sum(r['status'] == 'impossible' for r in possible)}/{len(possible)} |",
                f"| Refused something impossible (correct) | {sum(r['status'] == 'impossible' for r in impossible)}/{len(impossible)} |",
                f"| No usable answer | {sum(r['status'] == 'error' for r in results)}/{len(results)} |",
                f"| Rules broken | {', '.join(f'{rule} ×{n}' for rule, n in rules.most_common()) or 'none'} |"]

    wrong = [r for r in rows if not r["understood"] or not r["outcome_ok"]]
    out += ["", "## Every miss", ""]
    out += [f"- run {r['run']}, {r['id']} ({r['lang']}): \"{r['message']}\" → {r['status']}, expected {r['expected']}"
            for r in wrong] or ["None."]
    return "\n".join(out) + "\n"


def reading_mistakes(rows):
    out = ["", "| Mistakes (lower is better) | Count over all runs |", "|---|---|"]
    for label, key in [("**Confident but wrong** (the dangerous kind)", "confident_wrong"), ("Wrong person", "wrong_person"),
                       ("Asked when it didn't need to", "needless_question"), ("Failed to answer", "failed")]:
        out.append(f"| {label} | {sum(bool(r[key]) for r in rows)}/{len(rows)} |")
    seconds = [r["seconds"] for r in rows]
    out += ["", f"Time to read a message, without rate-limit waiting: middle {statistics.median(seconds):.2f} s, "
            f"slowest {max(seconds):.2f} s."]

    out += ["", "## By language", "", "| Language | Understood |", "|---|---|"]
    for lang in sorted({r["lang"] for r in rows}):
        chosen = [r for r in rows if r["lang"] == lang]
        out.append(f"| {lang} | {sum(bool(r['understood']) for r in chosen)}/{len(chosen)} |")
    return out


def run_model(cases, model, args):
    client = None if args.offline else LLMClient(model=model)
    rows, rivals = [], {}
    for run in range(1, args.repeats + 1):
        for case in cases:
            row = try_shiftfix(case, client, args.offline)
            rows.append({"run": run, **row})
            print(f"run {run} {case.id} {'ok  ' if row['understood'] else 'MISS'} {row['status']}", flush=True)
    tokens = (client.tokens_in, client.tokens_out) if client else (0, 0)

    if client and not args.no_rivals:
        rivals = {name: [] for name in RIVALS}
        for case in cases:
            next_week = any(request.get("week") == "next" for request in case.requests)
            if case.expected not in ("ok", "infeasible") or case.has_unsupported or next_week:
                continue
            for name, tries in RIVALS.items():
                rivals[name].append(try_rival(case, client, tries))
                print(f"{name}: {case.id} {rivals[name][-1]['status']}", flush=True)
    return client, rows, rivals, tokens


def describe_run(client, cases, rows, tokens, args):
    info = [f"Date: {time.strftime('%Y-%m-%d %H:%M')}"]
    if client:
        info.append(f"Model: `{client.model}` on {client.provider}, output format: {client.formats[0]}")
    else:
        info.append("OFFLINE: the correct answers were given. This tests the solver and checker, NOT the AI.")
    info += [f"{len(cases)} messages, {args.repeats} run(s) each",
             "Simulated shops, made-up messages. This is not a guarantee for real shops."]
    if client:
        tokens_in, tokens_out = tokens[0] / len(rows), tokens[1] / len(rows)
        cost = ""
        if client.model in PRICES:
            price_in, price_out = PRICES[client.model]
            dollars = (tokens_in * price_in + tokens_out * price_out) / 1000
            cost = f", about ${dollars:.2f} per 1,000 messages at list price"
        info.append(f"Tokens per message: {tokens_in:.0f} in, {tokens_out:.0f} out{cost}")
    return info


def main():
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--set", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--no-rivals", action="store_true")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--models", nargs="+", default=[None])
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    cases = get_cases(args.set)[:args.limit]

    comparison = ["# Model comparison", "", "| Model | Understood in every run | Confident but wrong | Middle time | Cost |",
                  "|---|---|---|---|---|"]
    for model in args.models:
        client, rows, rivals, tokens = run_model(cases, model, args)
        info = describe_run(client, cases, rows, tokens, args)
        name = args.set + ("_offline" if args.offline else "")
        if len(args.models) > 1:
            name += "_" + model.replace("/", "-")
        text = report(name, rows, rivals, info, args.offline)
        data = {"info": info, "shiftfix": rows, "rivals": rivals}
        (HERE / f"results_{name}.md").write_text(text, encoding="utf-8")
        (HERE / f"results_{name}.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        print("\n" + text)
        if client:
            good, total = every_run(rows, "understood")
            wrong = sum(row["confident_wrong"] for row in rows)
            seconds = statistics.median(row["seconds"] for row in rows)
            comparison.append(f"| {client.model} | {good}/{total} | {wrong}/{len(rows)} | {seconds:.2f} s | {info[-1]} |")
    if len(args.models) > 1:
        text = "\n".join(comparison) + "\n"
        (HERE / "model_comparison.md").write_text(text, encoding="utf-8")
        print(text)


if __name__ == "__main__":
    main()
