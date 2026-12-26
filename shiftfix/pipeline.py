from dataclasses import dataclass, field
from typing import Optional

from .checker import check
from .explain import change_reasons, describe_option, explain_conflict
from .llm import Timer
from .parser import ParseResult, parse_message
from .requests import Absence, ParsedMessage, describe, ground, is_yes, merge_accepted, only_a_name
from .solver import RepairResult, repair

NOT_UNDERSTOOD = "I couldn't find a roster change in that message. Who, which day, and what should change?"
CAN_DO = ("I can handle absences, late arrivals, early leaves, extra or fewer staff, "
          "and putting someone on a shift.")


@dataclass
class Result:
    message: str
    status: str = "error"
    parsed: Optional[ParsedMessage] = None
    new_requests: list = field(default_factory=list)
    requests: list = field(default_factory=list)
    request_lines: list = field(default_factory=list)
    unsupported: list = field(default_factory=list)
    clarification: Optional[str] = None
    if_yes: Optional[ParsedMessage] = None
    wrong_name: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    attempts: int = 0
    repair: Optional[RepairResult] = None
    reasons: list = field(default_factory=list)
    violations: list = field(default_factory=list)
    conflict_lines: list = field(default_factory=list)
    options: list = field(default_factory=list)
    trace: list = field(default_factory=list)
    error: Optional[str] = None

    def log(self, step, short, detail, ms=0):
        self.trace.append({"step": step, "short": short, "detail": detail, "ms": ms})


def understand(message, store, client=None, parsed_override=None, history=None, next_store=None):
    result = Result(message=message)

    if parsed_override is not None:
        parse = ParseResult(parsed=parsed_override)
        result.log("Parse", "offline", "Offline demo: used pre-parsed constraints (LLM skipped)")
    elif client is None:
        result.error = "No LLM configured. Set GROQ_API_KEY (free) in .env, or switch on offline demo mode."
        return result
    else:
        parse = parse_message(message, store, client, history)
        result.log("Parse", client.model.split("/")[-1], f"{client.model}: {parse.attempts} attempt(s)", parse.ms)
    result.attempts = parse.attempts
    result.parsed = parse.parsed
    if parse.parsed is None:
        result.error = parse.error or "parse failed"
        return result

    with Timer() as timer:
        requests, issues, notes = ground(parse.parsed, store, next_store)
    result.notes = notes
    result.unsupported = parse.parsed.unsupported
    result.log("Ground", f"{len(requests)} request{'' if len(requests) == 1 else 's'}",
               f"{len(requests)} matched to real people and days, {len(issues)} question(s)", timer.ms)

    if issues:
        result.status = "clarify"
        result.clarification = " ".join(dict.fromkeys(issue.message for issue in issues))
        names = {getattr(parse.parsed.requests[issue.request_index], "employee", "").lower() for issue in issues}
        if len(names) == 1 and all(issue.about_name for issue in issues):
            result.wrong_name = [issue.request_index for issue in issues]
        if all(issue.if_yes for issue in issues):
            result.if_yes = parse.parsed.model_copy(deep=True)
            for issue in issues:
                request = result.if_yes.requests[issue.request_index]
                for name, value in issue.if_yes.items():
                    setattr(request, name, value)
    elif parse.parsed.clarification and not result.unsupported:
        result.status = "clarify"
        result.clarification = parse.parsed.clarification
    elif requests:
        result.status = "ready"
        result.new_requests = requests
        result.request_lines = [describe(request, store) for request in requests]
    elif result.unsupported:
        result.status = "unsupported"
        result.clarification = f"I can't do this yet: {'; '.join(result.unsupported)}. {CAN_DO}"
    else:
        result.status = "clarify"
        result.clarification = NOT_UNDERSTOOD
    return result


def simple_answer(text, question, store, next_store=None):
    corrected = None
    name = only_a_name(text, store) if question.wrong_name else None
    if question.if_yes and is_yes(text):
        corrected = question.if_yes
    elif name:
        corrected = question.parsed.model_copy(deep=True)
        for index in question.wrong_name:
            corrected.requests[index].employee = name
    if corrected is None:
        return None
    result = understand(text, store, parsed_override=corrected, next_store=next_store)
    result.trace[0].update(short="not needed", detail="A simple answer, so the AI was not asked again")
    return result


def find_fix(result, store, standing=None, minimize_changes=True):
    result.requests = merge_accepted(standing or [], result.new_requests)
    requests = result.requests

    fix = repair(store, requests, minimize_changes=minimize_changes)
    result.repair = fix
    for step in fix.trace:
        result.log(step["step"].capitalize(), step["short"], step["detail"], step["ms"])

    if fix.status == "error":
        result.status = "error"
        result.error = "The solver ran out of time without finding a legal roster. Try a smaller change."
    elif fix.status == "ok":
        check_and_explain(result, store)
    else:
        explain_options(result, store)
    return result


def check_and_explain(result, store):
    fix, requests = result.repair, result.requests
    with Timer() as timer:
        result.violations = check(store, fix.roster, requests, base=store.roster)
    result.log("Verify", f"{len(result.violations)} violations",
               f"Independent checker: {len(result.violations)} violation(s)", timer.ms)
    if result.violations:
        result.status = "blocked"
        result.error = "The safety check disagreed with this plan, so it can't be applied."
        return

    with Timer() as timer:
        result.reasons = change_reasons(store, store.roster, fix.roster, fix.changes, requests)
    result.log("Explain", f"{len(result.reasons)} reasons", f"{len(result.reasons)} counterfactual reason(s)", timer.ms)

    with Timer() as timer:
        solves = add_fairness_notes(result, store)
    if solves:
        result.log("Fairness", f"{solves} re-solve{'' if solves == 1 else 's'}",
                   f"{solves} extra solve(s) to explain why a heavily loaded person was called in", timer.ms)
    result.status = "ok"


def explain_options(result, store):
    fix, requests = result.repair, result.requests
    result.status = "infeasible"
    result.conflict_lines = explain_conflict(store, requests, fix.core, store.roster)
    safe_options = []
    for option in fix.options:
        kept = [request for i, request in enumerate(requests) if i not in option.dropped]
        violations = check(store, option.roster, kept, option.approvals, base=store.roster)
        if violations:
            continue
        details = describe_option(store, requests, option)
        details["index"] = len(safe_options)
        details["violations"] = violations
        details["reasons"] = change_reasons(store, store.roster, option.roster, option.changes, kept, option.approvals)
        result.options.append(details)
        safe_options.append(option)
    fix.options = safe_options
    result.log("Verify", f"{len(safe_options)} safe", f"{len(safe_options)} option(s) passed the independent checker")


def add_fairness_notes(result, store, max_checks=3):
    burdens = [store.burden(e.id) for e in store.employees]
    average = sum(burdens) / max(1, len(burdens))
    changes = len(result.repair.changes)
    solves = 0
    for reason in result.reasons:
        burden = store.burden(reason["emp"])
        if reason["kind"] != "call_in" or solves >= max_checks or burden < max(2, average + 1):
            continue
        solves += 1
        name = reason["name"]
        without = Absence(employee=reason["emp"], days=[reason["day"]], reason="fairness check")
        other = repair(store, result.requests + [without], explain=False)
        if other.status != "ok":
            ending = "nobody else can legally cover this"
        elif len(other.changes) != changes:
            ending = f"the best fix without {name} needs {len(other.changes)} changes instead of {changes}"
        else:
            ending = f"leaving {name} out needs just as many changes, and scores no better overall"
        reason["why"] += (f"; {name} has covered {burden} emergencies recently (team average {average:.1f}), "
                          f"but {ending}")
    return solves


def run(message, store, client=None, parsed_override=None, standing=None, history=None, next_store=None):
    result = understand(message, store, client, parsed_override, history, next_store)
    if result.status == "ready":
        if next_store and all(request.week == "next" for request in result.new_requests):
            store = next_store
        find_fix(result, store, standing)
    return result


def run_update(store, standing=None, label="Team updated", rebuild=False):
    requests = list(standing or [])
    result = Result(message=label, requests=requests)
    result.log("Edit", "no LLM", label)
    if not rebuild:
        with Timer() as timer:
            broken = check(store, store.roster, requests)
        result.log("Check", f"{len(broken)} broken", f"{len(broken)} rule(s) broken by the edit", timer.ms)
        if not broken:
            result.status = "ok"
            result.repair = RepairResult(status="ok", roster=store.roster, changes=[])
            return result
    return find_fix(result, store, requests, minimize_changes=not rebuild)
