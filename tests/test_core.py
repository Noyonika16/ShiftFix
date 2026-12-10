import copy
import json
from pathlib import Path

import pytest

from shiftfix.agent import run
from shiftfix.checker import Approvals, check, is_rule_clean
from shiftfix.domain import DAYS, Store, weekly_hours
from shiftfix.llm import extract_json
from shiftfix.parser import parse_message
from shiftfix.presets import expected_parse, make_presets
from shiftfix.requests import Absence, AssignShift, LateArrival, ParsedMessage, StaffingChange, ground
from shiftfix.solver import repair

ROOT = Path(__file__).parent.parent


@pytest.fixture
def store():
    return Store.load(ROOT / "data" / "store.json")


def rules(v):
    return {x.rule for x in v}


# ----------------------------------------------------------------- checker
def test_baseline_roster_is_clean(store):
    assert check(store, store.roster) == []


def test_checker_catches_rest_violation(store):
    r = copy.deepcopy(store.roster)
    r["E05"]["Fri"], r["E05"]["Sat"] = "E", "M"   # close 23:00 then open 08:00 = 9h rest
    assert "min_rest" in rules(check(store, r))


def test_checker_catches_hours_and_days_off(store):
    r = copy.deepcopy(store.roster)
    r["E01"] = {d: "M" for d in r["E01"]}           # 7 x 8h
    got = rules(check(store, r))
    assert {"max_hours", "days_off"} <= got


def test_checker_catches_availability_pos_and_keyholder(store):
    r = copy.deepcopy(store.roster)
    r["E11"]["Sun"] = "M"                            # Rohan never works Sun
    assert "availability" in rules(check(store, r))
    empty = {e: {d: None for d in days} for e, days in store.roster.items()}
    got = rules(check(store, empty))
    assert {"pos_cover", "keyholder_open", "keyholder_close", "coverage"} <= got


def test_approved_overtime_is_respected_but_capped(store):
    r = copy.deepcopy(store.roster)
    off_day = next(d for d, s in r["E03"].items() if s is None)
    r["E03"][off_day] = "P"                          # +4h for Amit
    assert "max_hours" in rules(check(store, r))
    assert "max_hours" not in rules(check(store, r, approvals=Approvals(overtime={"E03": 4})))
    assert "overtime_cap" in rules(check(store, r, approvals=Approvals(overtime={"E03": 12})))


# ----------------------------------------------------------------- solver
def test_absence_repair_is_minimal_and_clean(store):
    reqs = [Absence(employee="E01", days=["Thu"])]
    res = repair(store, reqs)
    assert res.status == "ok"
    assert check(store, res.roster, reqs) == []
    assert res.roster["E01"]["Thu"] is None
    assert len(res.changes) <= 3


def test_illegal_request_is_refused_with_rest_in_core(store):
    reqs = [AssignShift(employee="E05", day="Fri", shift="E"), AssignShift(employee="E05", day="Sat", shift="M")]
    res = repair(store, reqs)
    assert res.status == "infeasible"
    assert {t.kind for t in res.core} == {"rest", "assign"}
    assert {o.kind for o in res.options} == {"drop_request"}
    for o in res.options:
        keep = [r for i, r in enumerate(reqs) if i not in o.dropped]
        assert check(store, o.roster, keep) == []


def test_hours_squeeze_offers_overtime_and_shortfall(store):
    reqs = [Absence(employee="E01", days=["Thu"]),
            StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=2),
            StaffingChange(day="Sun", start_hour=17, end_hour=21, extra=2)]
    res = repair(store, reqs)
    assert res.status == "infeasible"
    kinds = {o.kind for o in res.options}
    assert {"overtime", "shortfall"} <= kinds
    for o in res.options:
        v = check(store, o.roster, reqs, o.approvals)
        assert is_rule_clean(v), v
        assert not v, v   # with the approved exception, nothing else is violated
        for e, h in o.approvals.overtime.items():
            assert h <= store.rules.max_overtime_hours


def test_unavailable_person_is_never_scheduled(store):
    res = repair(store, [AssignShift(employee="E11", day="Sun", shift="M")])  # Rohan never works Sun
    assert res.status == "infeasible"
    assert any(t.kind == "avail" for t in res.core)


def test_past_days_are_locked(store):
    # Today is Wed: Mon/Tue already happened and must never change, even under pressure.
    reqs = [Absence(employee="E02", days=["Thu", "Fri", "Sat"])]
    res = repair(store, reqs)
    assert res.status == "ok"
    assert all(c.day not in ("Mon", "Tue") for c in res.changes)
    assert check(store, res.roster, reqs, base=store.roster) == []


def test_checker_flags_past_day_edits(store):
    r = copy.deepcopy(store.roster)
    r["E01"]["Mon"] = None
    assert "past_day" in rules(check(store, r, base=store.roster))


def test_requests_about_the_past_are_questioned(store):
    pm = ParsedMessage.model_validate({"requests": [{"kind": "absence", "employee": "Amit", "days": ["Mon"]}]})
    _, issues, _ = ground(pm, store)
    assert issues and "already happened" in issues[0].message
    pm = ParsedMessage.model_validate({"requests": [{"kind": "absence", "employee": "Amit", "days": ["Tue", "Thu"]}]})
    reqs, issues, notes = ground(pm, store)
    assert not issues and reqs[0].days == ["Thu"] and notes


# ----------------------------------------------------------------- requests / grounding
def test_day_and_name_normalisation(store):
    pm = ParsedMessage.model_validate({"requests": [
        {"kind": "absence", "employee": "priyaa", "days": ["thursday", "Thu"]},
        {"kind": "staffing", "day": "saturday", "start_hour": 17, "end_hour": 21, "extra": 2}]})
    reqs, issues, notes = ground(pm, store)
    assert not issues and reqs[0].employee == "E01" and reqs[0].days == ["Thu"]
    assert reqs[1].day == "Sat" and notes


def test_leaving_for_good_covers_rest_of_week(store):
    pm = ParsedMessage.model_validate({"requests": [
        {"kind": "absence", "employee": "Amit", "days": ["Wed"], "permanent": True, "reason": "passed away"}]})
    reqs, issues, _ = ground(pm, store)
    assert not issues and reqs[0].days == ["Wed", "Thu", "Fri", "Sat", "Sun"]
    res = run("x", store, parsed_override=pm)
    assert res.status in ("ok", "infeasible")
    roster = res.repair.roster if res.status == "ok" else res.repair.options[0].roster
    assert all(roster["E03"][d] is None for d in ["Wed", "Thu", "Fri", "Sat", "Sun"])


def test_unknown_name_asks_instead_of_guessing(store):
    pm = ParsedMessage.model_validate({"requests": [{"kind": "absence", "employee": "Ramesh", "days": ["Thu"]}]})
    _, issues, _ = ground(pm, store)
    assert issues and "Ramesh" in issues[0].message


def test_staffing_validation():
    with pytest.raises(Exception):
        StaffingChange(day="Sat", start_hour=21, end_hour=17, extra=1)
    with pytest.raises(Exception):
        StaffingChange(day="Sat", start_hour=17, end_hour=21)          # neither extra nor min_total
    with pytest.raises(Exception):
        StaffingChange(day="Funday", start_hour=17, end_hour=21, extra=1)


def test_extract_json_handles_fences_and_chatter():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```\nthanks') == {"a": 1}
    assert extract_json('blah {"a": {"b": 2}} blah') == {"a": {"b": 2}}


# ----------------------------------------------------------------- parser (fake LLM)
class FakeLLM:
    model = "fake"

    def __init__(self, outputs):
        self.outputs, self.calls = list(outputs), []

    def chat(self, messages, json_mode=True):
        self.calls.append(messages)
        return self.outputs.pop(0)


def test_parser_repairs_invalid_json_once(store):
    bad = '{"requests":[{"kind":"staffing","day":"Sat","start_hour":17,"end_hour":21}]}'
    good = '{"requests":[{"kind":"staffing","day":"Sat","start_hour":17,"end_hour":21,"extra":2}]}'
    fake = FakeLLM([bad, good])
    res = parse_message("Saturday shaam 5 se 9 2 log extra", store, fake)
    assert res.parsed is not None and res.attempts == 2
    assert "failed validation" in fake.calls[1][-1]["content"]


def test_agent_never_solves_on_unknown_name(store):
    fake = FakeLLM(['{"requests":[{"kind":"absence","employee":"Ramesh","days":["Thu"]}]}'])
    res = run("Ramesh kal nahi aayega", store, fake)
    assert res.status == "clarify" and res.repair is None


def test_standing_absence_persists(store):
    first = run("x", store, parsed_override=ParsedMessage.model_validate(
        {"requests": [{"kind": "absence", "employee": "Priya", "days": ["Thu"]}]}))
    store.roster = first.repair.roster
    standing = [r for r in first.requests if isinstance(r, Absence)]
    second = run("y", store, parsed_override=ParsedMessage.model_validate(
        {"requests": [{"kind": "staffing", "day": "Thu", "start_hour": 17, "end_hour": 21, "extra": 1}]}),
        standing=standing)
    assert second.status == "ok"
    assert second.repair.roster["E01"]["Thu"] is None   # sick Priya not pulled back in


# ----------------------------------------------------------------- presets + eval labels
def test_presets_on_the_pinned_wednesday(store):
    labels = [p["label"] for p in make_presets(store)]
    assert labels == ["Sick tomorrow", "Sick + rush", "Weekend sale", "Late tomorrow", "Close Fri, open Sat"]
    p = make_presets(store)[0]
    assert p["message"] == "Priya ki tabiyat kharab hai, kal nahi aa payegi"


@pytest.mark.parametrize("today", DAYS)
def test_presets_work_on_every_weekday(store, today):
    """Whatever day the app is opened, every enabled example runs and every output is legal."""
    store.today = today
    for p in make_presets(store):
        if p["disabled"]:
            continue
        res = run(p["message"], store, parsed_override=expected_parse(p["message"], store))
        assert res.status in ("ok", "infeasible"), (today, p["label"], res.clarification, res.error)
        if res.status == "ok":
            assert res.violations == [], (today, p["label"])
        else:
            assert res.options and all(is_rule_clean(o["violations"]) for o in res.options), (today, p["label"])


def test_eval_labels_still_hold(store):
    cases = [json.loads(l) for l in (ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(cases) == 29
    for c in cases:
        res = run(c["message"], store, parsed_override=ParsedMessage.model_validate(c["gold"]))
        assert res.status == c["expected"], c["id"]


# ----------------------------------------------------------------- LLM client (no network)
class _Err(Exception):
    def __init__(self, status, msg="err"):
        super().__init__(f"Error code: {status} - {msg}")
        self.status_code = status
        self.response = None


class _Resp:
    def __init__(self, text):
        self.choices = [type("C", (), {"message": type("M", (), {"content": text})()})()]


def _client_with(monkeypatch, outcomes, **env):
    import shiftfix.llm as llm
    for k in ("GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    c = llm.LLMClient(verbose=False)
    calls = []

    def create(**kw):
        calls.append(kw)
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return _Resp(o)
    c._client.chat.completions.create = create
    return c, calls


def test_groq_key_selects_groq_with_low_effort(monkeypatch):
    c, calls = _client_with(monkeypatch, ['{"ok": 1}'], GROQ_API_KEY="gsk_test", OPENROUTER_API_KEY="sk-or-x")
    assert c.provider == "groq" and c.effort == "low"
    assert "groq.com" in str(c._client.base_url)
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert calls[0]["extra_body"] == {"reasoning_effort": "low"}


def test_rate_limits_are_retried(monkeypatch):
    c, calls = _client_with(monkeypatch, [_Err(429), _Err(429), '{"ok": 1}'], GROQ_API_KEY="gsk_test")
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert len(calls) == 3


def test_unsupported_param_is_dropped(monkeypatch):
    c, calls = _client_with(monkeypatch, [_Err(400, "unknown param reasoning_effort"), '{"ok": 1}'],
                            GROQ_API_KEY="gsk_test")
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert "extra_body" not in calls[1]


def test_out_of_credit_message_is_actionable():
    from shiftfix.llm import friendly_error
    assert "Groq" in friendly_error(_Err(402))


# ----------------------------------------------------------------- team + demand editing
def test_team_edit_adds_people_and_repairs_broken_rules(store):
    from shiftfix.agent import run_update
    from shiftfix.team import apply_team, team_rows
    store.today = "Thu"
    rows = team_rows(store)
    for r in rows:
        if r["Name"].startswith(("Priya", "Neha")):
            r["POS certified"] = False          # fewer cashiers -> some hours lose POS cover
    rows.append({"id": float("nan"), "Name": "Zoya Khan", "Contract": "PT", "POS certified": True,
                 "Keyholder": float("nan"), "Never works": "sun"})   # blank cells arrive as NaN
    errors, notes = apply_team(store, rows)
    assert not errors and notes
    zoya = next(e for e in store.employees if e.name == "Zoya Khan")
    assert zoya.pos and not zoya.keyholder and zoya.unavailable_days == ["Sun"]
    res = run_update(store, [], "Updated the team")
    assert res.status == "ok" and res.repair.changes
    assert check(store, res.repair.roster, [], base=store.roster) == []
    assert all(c.day not in ("Mon", "Tue", "Wed") for c in res.repair.changes)


def test_team_edit_refuses_deletes_and_duplicate_first_names(store):
    from shiftfix.team import apply_team, team_rows
    before = [e.model_copy() for e in store.employees]
    errors, _ = apply_team(store, team_rows(store)[1:])
    assert errors and "has left" in errors[0]
    rows = team_rows(store) + [{"Name": "Priya K", "Contract": "FT"}]
    errors, _ = apply_team(store, rows)
    assert errors and "first name" in errors[0]
    assert store.employees == before            # nothing applied on error


def test_rebuild_only_touches_today_onwards(store):
    from shiftfix.agent import run_update
    store.today = "Thu"
    res = run_update(store, [], "Rebuild", rebuild=True)
    assert res.status == "ok"
    assert all(c.day in ("Thu", "Fri", "Sat", "Sun") for c in res.repair.changes)
    assert check(store, res.repair.roster, [], base=store.roster) == []


def test_daily_rules_ignore_days_that_already_happened(store):
    store.today = "Thu"
    r = copy.deepcopy(store.roster)
    store.demand["Mon"] = [9] * len(store.demand["Mon"])   # Monday is over: can't become "understaffed"
    assert check(store, r) == []


def test_eval_report_renders_for_online_runs():
    """Guards the eval script itself (a broken report line once slipped through)."""
    import types
    from evals import run_eval
    rows = [{"id": "c01", "lang": "en", "message": "m", "expected": "ok", "sf_status": "ok", "sf_outcome_ok": True,
             "parse_ok": True, "sf_ms": 10, "sf_rule_clean": True, "sf_request_met": True, "sf_changes": 2,
             "bl_status": "ok", "bl_ms": 10, "bl_rule_clean": False, "bl_request_met": True, "bl_changes": 5}]
    args = types.SimpleNamespace(offline=False)
    client = types.SimpleNamespace(model="openai/gpt-oss-120b", provider="groq", effort="low")
    md = run_eval.report(rows, args, client)
    assert "via groq" in md and "LLM-only baseline" in md


# ----------------------------------------------------------------- independence, cross-week rest, fairness
def test_checker_helpers_agree_with_solver_side_helpers(store):
    """Differential test: the checker re-derives rest/coverage itself; it must agree with the shared helpers."""
    import itertools
    from shiftfix import checker
    from shiftfix.domain import SHIFTS, rest_ok, staff_on
    from shiftfix.requests import required_headcount
    for a, b in itertools.product(SHIFTS, SHIFTS):
        assert (checker._rest_hours(a, b) >= 11) == rest_ok(a, b, 11)
    for d in DAYS:
        for h in range(8, 23):
            assert checker._on_duty(store.roster, d, h) == staff_on(store.roster, d, h)
    reqs = [StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=2),
            StaffingChange(day="Sat", start_hour=19, end_hour=22, min_total=6),
            StaffingChange(day="Sun", start_hour=8, end_hour=11, extra=-1)]
    assert checker._required(store, reqs) == required_headcount(store, reqs)
    for code in SHIFTS:
        for win in [(8, 10), (14, 18), (20, 23)]:
            r = Absence(employee="E01", days=["Thu"], start_hour=win[0], end_hour=win[1])
            assert checker._absence_blocks(r, code) == r.blocks(code)


def test_rest_is_checked_across_the_week_boundary(store):
    store.today = "Mon"
    store.last_week_sunday["E05"] = "E"                      # Vikram closed last Sunday at 23:00
    res = repair(store, [AssignShift(employee="E05", day="Mon", shift="M")])  # ...then opens Monday 08:00?
    assert res.status == "infeasible" and any(t.kind == "rest" for t in res.core)
    r = copy.deepcopy(store.roster)
    r["E05"]["Mon"] = "M"
    assert "min_rest" in rules(check(store, r))


def test_spread_load_protects_overloaded_staff_when_an_alternative_exists(store):
    reqs = [Absence(employee="E01", days=["Thu"])]
    store.fairness = "fewest_changes"
    a = repair(store, reqs)
    called = {c.emp for c in a.changes if c.kind == "call_in"}
    assert "E11" in called                                   # Rohan is the cheapest pick
    store.fairness = "spread_load"
    store.cover_history["E11"] = 20                          # ...but he's been covering everything
    b = repair(store, reqs)
    assert "E11" not in {c.emp for c in b.changes if c.kind == "call_in"}
    assert check(store, b.roster, reqs, base=store.roster) == []   # fairness never costs a hard rule


def test_heavy_call_ins_get_a_counterfactual_explanation(store):
    p = make_presets(store)[0]
    res = run(p["message"], store, parsed_override=expected_parse(p["message"], store))
    rohan = next(r for r in res.reasons if r["name"] == "Rohan")
    assert "covered 4 emergencies" in rohan["why"] and ("without Rohan" in rohan["why"] or "nobody else" in rohan["why"])


def test_store_file_round_trip(store):
    """The 'Save or load' file must restore everything, including approvals and fairness history."""
    store.overtime_approved["E05"] = 4
    store.covers_this_week["E11"] = 2
    store.fairness = "fewest_changes"
    again = Store.model_validate(json.loads(store.model_dump_json()))
    assert again == store


def test_fairness_checks_are_timed_in_the_trace(store):
    """Extra solves behind fairness explanations must show up as their own timed step."""
    p = make_presets(store)[0]
    res = run(p["message"], store, parsed_override=expected_parse(p["message"], store))
    steps = {t["step"]: t for t in res.trace}
    assert "Fairness" in steps and steps["Fairness"]["short"].endswith(("re-solve", "re-solves"))


# ----------------------------------------------------------------- late arrival / early leave (regression)
def _late(store, msg, req):
    return run(msg, store, parsed_override=ParsedMessage.model_validate({"requests": [req]}))


def test_late_arrival_trims_the_shift_instead_of_removing_it(store):
    """'Vikram kal 4 baje ke baad aayega' with Vikram on Fri 15-23 must give 16-23, not an absence."""
    store.today = "Thu"
    assert store.roster["E05"]["Fri"] == "E"
    sat_before = store.roster["E05"]["Sat"]
    for mode in ("spread_load", "fewest_changes"):
        store.fairness = mode
        res = _late(store, "Vikram kal 4 baje ke baad aayega",
                    {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 16})
        assert res.status == "ok", res.clarification
        new = res.repair.roster
        assert new["E05"]["Fri"] == "16-23"                       # shift kept, start moved
        assert new["E05"]["Sat"] == sat_before                   # not pushed to another day
        assert weekly_hours(new, "E05") == weekly_hours(store.roster, "E05") - 1   # 7h Friday, not 0
        assert check(store, new, res.requests, base=store.roster) == []
        assert any("arrives late" in r["why"] for r in res.reasons)
        assert "not an absence" in res.request_lines[0]


def test_hours_late_is_resolved_from_the_real_shift(store):
    store.today = "Thu"
    res = _late(store, "Vikram will be one hour late tomorrow",
                {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "hours_late": 1})
    assert res.status == "ok" and res.repair.roster["E05"]["Fri"] == "16-23"


def test_ambiguous_morning_hour_asks_instead_of_guessing(store):
    store.today = "Thu"
    res = _late(store, "Vikram kal 9 baje ke baad aayega",
                {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 9})
    assert res.status == "clarify" and "09:00 or 21:00" in res.clarification


def test_late_on_a_day_off_asks(store):
    store.today = "Thu"
    res = _late(store, "Rahul will be an hour late on Friday",
                {"kind": "late_arrival", "employee": "Rahul", "day": "Fri", "hours_late": 1})
    assert res.status == "clarify" and "isn't rostered" in res.clarification


def test_early_leave_keeps_them_working_until_they_leave(store):
    store.today = "Thu"
    res = _late(store, "Rahul has to leave at 6 PM on Saturday",
                {"kind": "early_leave", "employee": "Rahul", "day": "Sat", "available_until": 18})
    assert res.status == "ok"
    sat = res.repair.roster["E02"]["Sat"]
    from shiftfix.domain import shift_span
    assert sat is None or shift_span(sat)[1] <= 18           # never scheduled past 18:00
    assert check(store, res.repair.roster, res.requests, base=store.roster) == []


def test_sick_is_still_a_full_day_absence(store):
    store.today = "Thu"
    res = _late(store, "Sneha kal nahi aa payegi", {"kind": "absence", "employee": "Sneha", "days": ["Fri"]})
    assert res.status == "ok" and res.repair.roster["E04"]["Fri"] is None


def test_checker_validates_adjusted_shifts_independently(store):
    from shiftfix.checker import _span
    from shiftfix.domain import shift_span
    for code in ["M", "E", "16-23", "12-19", "8-11", "16-18", "7-12", "15-24", "x", "16-25"]:
        assert _span(code) == shift_span(code), code
    r = copy.deepcopy(store.roster)
    r["E05"]["Fri"] = "16-18"                                  # 2h: below the 3h minimum
    assert "bad_shift" in rules(check(store, r))
    store.today = "Thu"
    r = copy.deepcopy(store.roster)
    late = LateArrival(employee="E05", day="Fri", available_from=16)
    assert "late_arrival" in rules(check(store, r, [late]))     # still 15-23 -> starts before 16:00


def test_lost_hours_are_covered_only_when_demand_needs_it(store):
    """Trimming a shift repairs staffing gaps; it doesn't replace hours for their own sake."""
    from shiftfix.domain import staff_on
    pm = ParsedMessage.model_validate({"requests": [
        {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 18}]})
    store.today = "Thu"
    # 1) existing staff already meet demand 15-18: only Vikram's cell changes
    res = run("Vikram kal 6 baje ke baad aayega", store, parsed_override=pm)
    assert res.status == "ok" and len(res.repair.changes) == 1
    assert res.repair.roster["E05"]["Fri"] == "18-23"
    assert "nobody else was needed" in res.reasons[0]["why"]
    # 2) demand 15-18 is exactly what's rostered: losing Vikram creates a gap that must be covered
    for h in (15, 16, 17):
        store.demand["Fri"][h - 8] = staff_on(store.roster, "Fri", h)
    res = run("Vikram kal 6 baje ke baad aayega", store, parsed_override=pm)
    assert res.status == "ok" and len(res.repair.changes) >= 2
    for h in (15, 16, 17):
        assert staff_on(res.repair.roster, "Fri", h) >= store.demand["Fri"][h - 8]
    assert check(store, res.repair.roster, res.requests, base=store.roster) == []
    vik = next(r for r in res.reasons if r["name"] == "Vikram")
    assert "would be short without cover" in vik["why"]
