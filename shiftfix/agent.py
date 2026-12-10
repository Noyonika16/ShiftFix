"""The ShiftFix pipeline: parse -> ground -> solve -> verify -> explain.

The LLM touches only step 1. Every later step is deterministic and every step is
recorded in a trace for the UI (agent observability).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .checker import Violation, check
from .domain import Store
from .explain import change_reasons, describe_option, explain_conflict
from .llm import ChatClient, Timer
from .parser import parse_message
from .requests import ParsedMessage, describe, ground
from .solver import RepairResult, repair


@dataclass
class AgentResult:
    message: str
    status: str                                   # ok | infeasible | clarify | error
    parsed: Optional[ParsedMessage] = None
    requests: list = field(default_factory=list)  # grounded requests (employee ids)
    request_lines: list[str] = field(default_factory=list)
    clarification: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    repair: Optional[RepairResult] = None
    reasons: list[dict] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)
    conflict_lines: list[str] = field(default_factory=list)
    options: list[dict] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    error: Optional[str] = None


def run(message: str, store: Store, client: Optional[ChatClient] = None,
        parsed_override: Optional[ParsedMessage] = None, standing: Optional[list] = None) -> AgentResult:
    """standing: grounded absences already accepted earlier this week; they keep applying."""
    standing = list(standing or [])
    res = AgentResult(message=message, status="error")

    # 1. parse (the only LLM step)
    if parsed_override is not None:
        res.parsed = parsed_override
        res.trace.append({"step": "Parse", "short": "offline", "detail": "Offline demo: used pre-parsed constraints (LLM skipped)", "ms": 0})
    else:
        if client is None:
            res.error = "No LLM configured. Set GROQ_API_KEY (free) in .env, or switch on offline demo mode."
            return res
        pr = parse_message(message, store, client)
        res.trace.append({"step": "Parse", "short": client.model.split("/")[-1],
                          "detail": f"{client.model}: {len(pr.parsed.requests) if pr.parsed else 0} request(s), "
                                    f"{pr.attempts} attempt(s)" + (f" — {pr.error}" if pr.error else ""),
                          "ms": pr.ms})
        if pr.parsed is None:
            res.error = pr.error or "parse failed"
            return res
        res.parsed = pr.parsed

    # 2. ground: names -> ids, validation. Anything unresolved => ask, never guess.
    with Timer() as t:
        reqs, issues, notes = ground(res.parsed, store)
    res.notes = notes
    res.trace.append({"step": "Ground", "short": f"{len(reqs)} request{'s' if len(reqs) != 1 else ''}", "detail": f"{len(reqs)} grounded, {len(issues)} issue(s)"
                      + (f"; {'; '.join(notes)}" if notes else ""), "ms": t.ms})
    if issues or res.parsed.clarification or not reqs:
        res.status = "clarify"
        res.clarification = " ".join(i.message for i in issues) or res.parsed.clarification or \
            "I couldn't find a roster change in that message. Who, which day, and what should change?"
        return res
    res.request_lines = [describe(r, store) for r in reqs]
    reqs = standing + reqs        # earlier absences still hold
    res.requests = reqs

    return _solve_verify_explain(res, store, reqs)


def run_update(store: Store, standing: Optional[list] = None, label: str = "Team updated",
               rebuild: bool = False) -> AgentResult:
    """After the manager edits the team or the hourly demand (or asks for a rebuild), re-check the
    roster from today on and repair it if needed. No LLM involved."""
    reqs = list(standing or [])
    res = AgentResult(message=label, status="error", requests=reqs)
    res.trace.append({"step": "Edit", "short": "no LLM", "detail": label, "ms": 0})
    if not rebuild:
        with Timer() as t:
            broken = [v for v in check(store, store.roster, reqs) if v.category != "format"]
        res.trace.append({"step": "Check", "short": f"{len(broken)} broken",
                          "detail": f"Current roster vs the edited setup: {len(broken)} rule(s) broken", "ms": t.ms})
        if not broken:
            res.status = "ok"
            from .solver import RepairResult
            res.repair = RepairResult(status="ok", roster=store.roster, changes=[])
            return res
    return _solve_verify_explain(res, store, reqs, minimize_changes=not rebuild)


def _fairness_notes(res: AgentResult, store: Store, reqs: list, rr, max_checks: int = 3) -> int:
    """For call-ins of people who already carry a heavy emergency load, re-solve WITHOUT them and say
    what that would cost. Grounded: every number comes from an actual solve."""
    from .requests import Absence
    burdens = [store.burden(e.id) for e in store.employees]
    avg = sum(burdens) / max(1, len(burdens))
    checked = 0
    for r in res.reasons:
        if r["kind"] != "call_in" or checked >= max_checks:
            continue
        b = store.burden(r["emp"])
        if b < max(2, avg + 1):
            continue
        checked += 1
        alt = repair(store, reqs + [Absence(employee=r["emp"], days=[r["day"]], reason="fairness check")],
                     explain=False)
        name = r["name"]
        if alt.status == "ok":
            tail = (f"the best fix without {name} needs {len(alt.changes)} changes instead of {len(rr.changes)}"
                    if len(alt.changes) != len(rr.changes) else
                    f"leaving {name} out costs the same, so this is a tie the solver broke this way")
        else:
            tail = f"nobody else can legally cover this"
        r["why"] += f"; {name} has covered {b} emergencies recently (team average {avg:.1f}), but {tail}"
    return checked


def _solve_verify_explain(res: AgentResult, store: Store, reqs: list, minimize_changes: bool = True) -> AgentResult:
    # 3. solve
    rr = repair(store, reqs, minimize_changes=minimize_changes)
    res.repair = rr
    res.trace.extend({"step": x["step"].capitalize(), "short": x.get("short", ""), "detail": x["detail"], "ms": x["ms"]}
                     for x in rr.trace)
    if rr.status == "error":
        res.error = rr.error
        return res

    # 4. verify + explain
    if rr.status == "ok":
        with Timer() as t:
            res.violations = check(store, rr.roster, reqs, base=store.roster)
        res.trace.append({"step": "Verify", "short": f"{len(res.violations)} violations",
                          "detail": f"Independent checker: {len(res.violations)} violation(s)",
                          "ms": t.ms})
        with Timer() as t:
            res.reasons = change_reasons(store, store.roster, rr.roster, rr.changes, reqs)
        res.trace.append({"step": "Explain", "short": f"{len(res.reasons)} reasons",
                          "detail": f"{len(res.reasons)} counterfactual reason(s)", "ms": t.ms})
        with Timer() as t:
            n_checks = _fairness_notes(res, store, reqs, rr)
        if n_checks:
            res.trace.append({"step": "Fairness", "short": f"{n_checks} re-solve{'s' if n_checks != 1 else ''}",
                              "detail": f"{n_checks} extra CP-SAT solve(s) to explain why a heavily loaded person "
                                        "was still called in", "ms": t.ms})
        res.status = "ok"
    else:
        res.conflict_lines = explain_conflict(store, reqs, rr.core, store.roster)
        for i, o in enumerate(rr.options):
            keep = [r for j, r in enumerate(reqs) if j not in o.dropped]
            d = describe_option(store, reqs, store.roster, o)
            d["index"] = i
            d["violations"] = check(store, o.roster, keep, o.approvals, base=store.roster)
            d["reasons"] = change_reasons(store, store.roster, o.roster, o.changes, keep, o.approvals)
            res.options.append(d)
        res.trace.append({"step": "Verify", "short": f"{sum(len(o['violations']) for o in res.options)} violations",
                          "detail": "Independent checker on each option: "
                          + ", ".join(str(len(o["violations"])) for o in res.options) + " violation(s)", "ms": 0})
        res.status = "infeasible"
    return res
