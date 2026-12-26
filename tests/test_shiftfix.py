import copy
import itertools
import json
import sys
from datetime import date

import pytest

import evals.run_eval as run_eval
import shiftfix.checker as checker
import shiftfix.llm as llm
import shiftfix.pipeline as pipeline
from evals.cases import get_cases
from evals.milp import milp_repair, plan_cost
from evals.rivals import ask_rival
from shiftfix.bot import ask_bot, show_hours, who_can_work
from shiftfix.checker import Approvals, already_over, check, is_rule_clean
from shiftfix.database import ChangedByOther, Database, health_numbers, hide_names
from shiftfix.domain import DAYS, HOURS, SHIFTS, Employee, Rules, Store, rest_ok, shift_span, staff_on, weekly_hours
from shiftfix.examples import make_examples, ready_answer
from shiftfix.llm import extract_json, friendly_error, strict_schema
from shiftfix.parser import parse_message, with_conversation
from shiftfix.pipeline import find_fix, run, run_update, simple_answer, understand
from shiftfix.requests import (Absence, AssignShift, LateArrival, ParsedMessage, StaffingChange, find_employee, ground,
                               is_yes, merge_accepted, required_headcount)
from shiftfix.roster_file import read_roster_file, write_roster_file
from shiftfix.shop import apply_plan, new_shop, roll_forward, split_by_week
from shiftfix.solver import repair
from shiftfix.team import apply_team, team_rows


@pytest.fixture
def store():
    return Store.load("data/store.json")


def rules(v):
    return {x.rule for x in v}


def test_baseline_roster_is_clean(store):
    assert check(store, store.roster) == []


def test_checker_catches_rest_violation(store):
    r = copy.deepcopy(store.roster)
    r["E05"]["Fri"], r["E05"]["Sat"] = "E", "M"
    assert "min_rest" in rules(check(store, r))


def test_checker_catches_hours_and_days_off(store):
    r = copy.deepcopy(store.roster)
    r["E01"] = {d: "M" for d in r["E01"]}
    got = rules(check(store, r))
    assert {"max_hours", "days_off"} <= got


def test_checker_catches_availability_pos_and_keyholder(store):
    r = copy.deepcopy(store.roster)
    r["E11"]["Sun"] = "M"
    assert "availability" in rules(check(store, r))
    empty = {e: {d: None for d in days} for e, days in store.roster.items()}
    got = rules(check(store, empty))
    assert {"pos_cover", "keyholder_open", "keyholder_close", "coverage"} <= got


def test_approved_overtime_is_respected_but_capped(store):
    r = copy.deepcopy(store.roster)
    off_day = next(d for d, s in r["E03"].items() if s is None)
    r["E03"][off_day] = "P"
    assert "max_hours" in rules(check(store, r))
    assert "max_hours" not in rules(check(store, r, approvals=Approvals(overtime={"E03": 4})))
    assert "overtime_cap" in rules(check(store, r, approvals=Approvals(overtime={"E03": 12})))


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
        assert not v, v
        for e, h in o.approvals.overtime.items():
            assert h <= store.rules.max_overtime_hours


def test_unavailable_person_is_never_scheduled(store):
    res = repair(store, [AssignShift(employee="E11", day="Sun", shift="M")])
    assert res.status == "infeasible"
    assert any(t.kind == "avail" for t in res.core)


def test_past_days_are_locked(store):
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
        StaffingChange(day="Sat", start_hour=17, end_hour=21)
    with pytest.raises(Exception):
        StaffingChange(day="Funday", start_hour=17, end_hour=21, extra=1)


def test_extract_json_handles_fences_and_chatter():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```\nthanks') == {"a": 1}
    assert extract_json('blah {"a": {"b": 2}} blah') == {"a": {"b": 2}}


def test_parser_repairs_invalid_json_once(store):
    bad = '{"requests":[{"kind":"staffing","day":"Sat","start_hour":17,"end_hour":21}]}'
    good = '{"requests":[{"kind":"staffing","day":"Sat","start_hour":17,"end_hour":21,"extra":2}]}'
    fake = FakeLLM(bad, good)
    res = parse_message("Saturday shaam 5 se 9 2 log extra", store, fake)
    assert res.parsed is not None and res.attempts == 2
    assert "failed validation" in fake.calls[1][-1]["content"]


def test_agent_never_solves_on_unknown_name(store):
    fake = FakeLLM({"requests": [{"kind": "absence", "employee": "Ramesh", "days": ["Thu"]}]})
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
    assert second.repair.roster["E01"]["Thu"] is None


def test_presets_on_the_pinned_wednesday(store):
    labels = [p["label"] for p in make_examples(store)]
    assert labels == ["Sick tomorrow", "Sick + rush", "Weekend sale", "Late tomorrow", "Close Fri, open Sat"]
    p = make_examples(store)[0]
    assert p["message"] == "Priya ki tabiyat kharab hai, kal nahi aa payegi"


@pytest.mark.parametrize("today", DAYS)
def test_presets_work_on_every_weekday(store, today):
    store.today = today
    for p in make_examples(store):
        res = run(p["message"], store, parsed_override=ready_answer(p["message"], store))
        assert res.status in ("ok", "infeasible"), (today, p["label"], res.clarification, res.error)
        if res.status == "ok":
            assert res.violations == [], (today, p["label"])
        else:
            assert res.options and all(is_rule_clean(o["violations"]) for o in res.options), (today, p["label"])


def test_eval_labels_still_hold():
    cases = get_cases("all")
    assert len(cases) == 89
    for case in cases:
        store, requests = case.to_solve()
        if case.expected in ("ok", "infeasible"):
            assert repair(store, requests, explain=False).status == case.expected, case.id
        elif case.requests:
            assert requests == [], case.id


class FakeError(Exception):
    def __init__(self, status, msg="err"):
        super().__init__(f"Error code: {status} - {msg}")
        self.status_code = status
        self.response = None


class FakeReply:
    def __init__(self, text):
        self.choices = [type("C", (), {"message": type("M", (), {"content": text})()})()]


def make_client(monkeypatch, outcomes, **env):
    for k in ("GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    c = llm.LLMClient()
    calls = []

    def create(**kw):
        calls.append(kw)
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return FakeReply(o)
    c._client.chat.completions.create = create
    return c, calls


def test_groq_key_selects_groq_with_low_effort(monkeypatch):
    c, calls = make_client(monkeypatch, ['{"ok": 1}'], GROQ_API_KEY="gsk_test", OPENROUTER_API_KEY="sk-or-x")
    assert c.provider == "groq" and c.effort == "low"
    assert "groq.com" in str(c._client.base_url)
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert calls[0]["extra_body"] == {"reasoning_effort": "low"}


def test_rate_limits_are_retried(monkeypatch):
    c, calls = make_client(monkeypatch, [FakeError(429), FakeError(429), '{"ok": 1}'], GROQ_API_KEY="gsk_test")
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert len(calls) == 3


def test_unsupported_param_is_dropped(monkeypatch):
    c, calls = make_client(monkeypatch, [FakeError(400, "unknown param reasoning_effort"), '{"ok": 1}'],
                            GROQ_API_KEY="gsk_test")
    assert c.chat([{"role": "user", "content": "hi"}]) == '{"ok": 1}'
    assert "extra_body" not in calls[1]


def test_out_of_credit_message_is_actionable():
    assert "Groq" in friendly_error(FakeError(402))


def test_team_edit_adds_people_and_repairs_broken_rules(store):
    store.today = "Thu"
    rows = team_rows(store)
    for r in rows:
        if r["Name"].startswith(("Priya", "Neha")):
            r["POS certified"] = False
    rows.append({"id": float("nan"), "Name": "Zoya Khan", "Contract": "PT", "POS certified": True,
                 "Keyholder": float("nan"), "Never works": "sun"})
    errors, notes = apply_team(store, rows)
    assert not errors and notes
    zoya = next(e for e in store.employees if e.name == "Zoya Khan")
    assert zoya.pos and not zoya.keyholder and zoya.unavailable_days == ["Sun"]
    res = run_update(store, [], "Updated the team")
    assert res.status == "ok" and res.repair.changes
    assert check(store, res.repair.roster, [], base=store.roster) == []
    assert all(c.day not in ("Mon", "Tue", "Wed") for c in res.repair.changes)


def test_team_edit_refuses_deletes_and_duplicate_first_names(store):
    before = [e.model_copy() for e in store.employees]
    errors, _ = apply_team(store, team_rows(store)[1:])
    assert errors and "has left" in errors[0]
    rows = team_rows(store) + [{"Name": "Priya K", "Contract": "FT"}]
    errors, _ = apply_team(store, rows)
    assert errors and "first name" in errors[0]
    assert store.employees == before


def test_rebuild_only_touches_today_onwards(store):
    store.today = "Thu"
    res = run_update(store, [], "Rebuild", rebuild=True)
    assert res.status == "ok"
    assert all(c.day in ("Thu", "Fri", "Sat", "Sun") for c in res.repair.changes)
    assert check(store, res.repair.roster, [], base=store.roster) == []


def test_daily_rules_ignore_days_that_already_happened(store):
    store.today = "Thu"
    r = copy.deepcopy(store.roster)
    store.demand["Mon"] = [9] * len(store.demand["Mon"])
    assert check(store, r) == []


def test_checker_helpers_agree_with_solver_side_helpers(store):
    for a, b in itertools.product(SHIFTS, SHIFTS):
        assert (checker.rest_hours(a, b) >= 11) == rest_ok(a, b, 11)
    for d in DAYS:
        for h in range(8, 23):
            assert checker.on_duty(store.roster, d, h) == staff_on(store.roster, d, h)
    reqs = [StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=2),
            StaffingChange(day="Sat", start_hour=19, end_hour=22, min_total=6),
            StaffingChange(day="Sun", start_hour=8, end_hour=11, extra=-1)]
    assert checker.staff_needed(store, reqs) == required_headcount(store, reqs)
    for code in SHIFTS:
        for win in [(8, 10), (14, 18), (20, 23)]:
            r = Absence(employee="E01", days=["Thu"], start_hour=win[0], end_hour=win[1])
            assert checker.absence_blocks(r, code) == r.blocks(code)


def test_rest_is_checked_across_the_week_boundary(store):
    store.today = "Mon"
    store.last_week_sunday["E05"] = "E"
    res = repair(store, [AssignShift(employee="E05", day="Mon", shift="M")])
    assert res.status == "infeasible" and any(t.kind == "rest" for t in res.core)
    r = copy.deepcopy(store.roster)
    r["E05"]["Mon"] = "M"
    assert "min_rest" in rules(check(store, r))


def test_spread_load_protects_overloaded_staff_when_an_alternative_exists(store):
    reqs = [Absence(employee="E01", days=["Thu"])]
    store.fairness = "fewest_changes"
    a = repair(store, reqs)
    called = {c.emp for c in a.changes if c.kind == "call_in"}
    assert "E11" in called
    store.fairness = "spread_load"
    store.cover_history["E11"] = 20
    b = repair(store, reqs)
    assert "E11" not in {c.emp for c in b.changes if c.kind == "call_in"}
    assert check(store, b.roster, reqs, base=store.roster) == []


def test_heavy_call_ins_get_a_counterfactual_explanation(store):
    p = make_examples(store)[0]
    res = run(p["message"], store, parsed_override=ready_answer(p["message"], store))
    rohan = next(r for r in res.reasons if r["name"] == "Rohan")
    assert "covered 4 emergencies" in rohan["why"] and ("without Rohan" in rohan["why"] or "nobody else" in rohan["why"])


def test_store_file_round_trip(store):
    store.overtime_approved["E05"] = 4
    store.covers_this_week["E11"] = 2
    store.fairness = "fewest_changes"
    again = Store.model_validate(json.loads(store.model_dump_json()))
    assert again == store


def test_fairness_checks_are_timed_in_the_trace(store):
    p = make_examples(store)[0]
    res = run(p["message"], store, parsed_override=ready_answer(p["message"], store))
    steps = {t["step"]: t for t in res.trace}
    assert "Fairness" in steps and steps["Fairness"]["short"].endswith(("re-solve", "re-solves"))


def late_run(store, msg, req):
    return run(msg, store, parsed_override=ParsedMessage.model_validate({"requests": [req]}))


def test_late_arrival_trims_the_shift_instead_of_removing_it(store):
    store.today = "Thu"
    assert store.roster["E05"]["Fri"] == "E"
    sat_before = store.roster["E05"]["Sat"]
    for mode in ("spread_load", "fewest_changes"):
        store.fairness = mode
        res = late_run(store, "Vikram kal 4 baje ke baad aayega",
                    {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 16})
        assert res.status == "ok", res.clarification
        new = res.repair.roster
        assert new["E05"]["Fri"] == "16-23"
        assert new["E05"]["Sat"] == sat_before
        assert weekly_hours(new, "E05") == weekly_hours(store.roster, "E05") - 1
        assert check(store, new, res.requests, base=store.roster) == []
        assert any("arrives late" in r["why"] for r in res.reasons)
        assert "not an absence" in res.request_lines[0]


def test_hours_late_is_resolved_from_the_real_shift(store):
    store.today = "Thu"
    res = late_run(store, "Vikram will be one hour late tomorrow",
                {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "hours_late": 1})
    assert res.status == "ok" and res.repair.roster["E05"]["Fri"] == "16-23"


def test_ambiguous_morning_hour_asks_instead_of_guessing(store):
    store.today = "Thu"
    res = late_run(store, "Vikram kal 9 baje ke baad aayega",
                {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 9})
    assert res.status == "clarify" and "09:00 or 21:00" in res.clarification


def test_late_on_a_day_off_asks(store):
    store.today = "Thu"
    res = late_run(store, "Rahul will be an hour late on Friday",
                {"kind": "late_arrival", "employee": "Rahul", "day": "Fri", "hours_late": 1})
    assert res.status == "clarify" and "isn't rostered" in res.clarification


def test_early_leave_keeps_them_working_until_they_leave(store):
    store.today = "Thu"
    res = late_run(store, "Rahul has to leave at 6 PM on Saturday",
                {"kind": "early_leave", "employee": "Rahul", "day": "Sat", "available_until": 18})
    assert res.status == "ok"
    sat = res.repair.roster["E02"]["Sat"]
    assert sat is None or shift_span(sat)[1] <= 18
    assert check(store, res.repair.roster, res.requests, base=store.roster) == []


def test_sick_is_still_a_full_day_absence(store):
    store.today = "Thu"
    res = late_run(store, "Sneha kal nahi aa payegi", {"kind": "absence", "employee": "Sneha", "days": ["Fri"]})
    assert res.status == "ok" and res.repair.roster["E04"]["Fri"] is None


def test_checker_validates_adjusted_shifts_independently(store):
    for code in ["M", "E", "16-23", "12-19", "8-11", "16-18", "7-12", "15-24", "x", "16-25"]:
        assert checker.span(code) == shift_span(code), code
    r = copy.deepcopy(store.roster)
    r["E05"]["Fri"] = "16-18"
    assert "bad_shift" in rules(check(store, r))
    store.today = "Thu"
    r = copy.deepcopy(store.roster)
    late = LateArrival(employee="E05", day="Fri", available_from=16)
    assert "late_arrival" in rules(check(store, r, [late]))


def test_lost_hours_are_covered_only_when_demand_needs_it(store):
    pm = ParsedMessage.model_validate({"requests": [
        {"kind": "late_arrival", "employee": "Vikram", "day": "Fri", "available_from": 18}]})
    store.today = "Thu"
    res = run("Vikram kal 6 baje ke baad aayega", store, parsed_override=pm)
    assert res.status == "ok" and len(res.repair.changes) == 1
    assert res.repair.roster["E05"]["Fri"] == "18-23"
    assert "nobody else was needed" in res.reasons[0]["why"]
    for h in (15, 16, 17):
        store.demand["Fri"][h - 8] = staff_on(store.roster, "Fri", h)
    res = run("Vikram kal 6 baje ke baad aayega", store, parsed_override=pm)
    assert res.status == "ok" and len(res.repair.changes) >= 2
    for h in (15, 16, 17):
        assert staff_on(res.repair.roster, "Fri", h) >= store.demand["Fri"][h - 8]
    assert check(store, res.repair.roster, res.requests, base=store.roster) == []
    vik = next(r for r in res.reasons if r["name"] == "Vikram")
    assert "would be short without cover" in vik["why"]


WEDNESDAY = date(2026, 12, 9)


@pytest.fixture
def shop(store):
    return new_shop(store, WEDNESDAY)


def parsed(*requests, **other):
    return ParsedMessage.model_validate({"requests": list(requests), **other})


class FakeLLM:
    model = "fake"

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def chat(self, messages, schema=None):
        self.calls.append(copy.deepcopy(messages))
        answer = self.answers.pop(0)
        return answer if isinstance(answer, str) else json.dumps(answer)


EXTRA = StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=1)


def test_extra_staff_is_never_lost_by_later_absences(store):
    first = repair(store, [EXTRA])
    store.roster = first.roster
    for employee in store.employees:
        for day in ["Thu", "Fri", "Sat", "Sun"]:
            later = run("x", store, standing=[EXTRA], parsed_override=parsed(
                {"kind": "absence", "employee": employee.name, "days": [day]}))
            assert later.status in ("ok", "infeasible")
            if later.status == "ok":
                for hour in range(17, 21):
                    assert staff_on(later.repair.roster, "Sat", hour) >= store.demand["Sat"][hour - 8] + 1


def test_newer_request_replaces_older_one_about_the_same_thing():
    more = StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=2)
    assert merge_accepted([EXTRA], [more]) == [more]
    late = LateArrival(employee="E05", day="Thu", available_from=16)
    sick = Absence(employee="E05", days=["Thu"])
    assert merge_accepted([late], [sick]) == [sick]
    assign = AssignShift(employee="E05", day="Thu", shift="M")
    assert merge_accepted([sick], [assign]) == [sick, assign]


def test_approved_shortfall_is_remembered_with_the_request(shop):
    requests = [Absence(employee="E01", days=["Thu"]),
                StaffingChange(day="Sat", start_hour=17, end_hour=21, extra=2),
                StaffingChange(day="Sun", start_hour=17, end_hour=21, extra=2)]
    plan = repair(shop.this_week, requests)
    option = next(o for o in plan.options if o.kind == "shortfall")
    apply_plan(shop, "this", option.roster, requests, option.approvals)
    assert check(shop.this_week, shop.this_week.roster, shop.accepted_this) == []
    assert repair(shop.this_week, shop.accepted_this).changes == []


def test_short_reply_reaches_the_llm_with_its_context(store):
    llm = FakeLLM({"requests": [{"kind": "absence", "employee": "Ramesh", "days": ["Thu"]}]},
                  {"requests": [{"kind": "absence", "employee": "Rahul", "days": ["Thu"]}]})
    first = understand("Ramesh kal nahi aayega", store, llm)
    assert first.status == "clarify"
    history = [("Manager", first.message), ("App", first.clarification)]
    second = understand("Rahul", store, llm, history=history)
    sent = llm.calls[1][-1]["content"]
    assert "Ramesh kal nahi aayega" in sent and "LAST REPLY\nRahul" in sent
    assert second.status == "ready" and second.new_requests[0].employee == "E02"
    assert with_conversation("hello", None) == "hello"


@pytest.mark.parametrize("text", ["haa", "Haan", "haan ji", "ha", "yes!", "Yes, that's right", "sahi hai", "ok sir", "हाँ", "ji"])
def test_plain_yes(text):
    assert is_yes(text)


@pytest.mark.parametrize("text", ["", "nahi", "Rahul", "haan par Rahul bhi nahi aayega", "ok Rahul", "yes but Friday", "hai"])
def test_not_a_plain_yes(text):
    assert not is_yes(text)


def test_yes_uses_the_suggestion_without_the_ai(shop):
    def ask(**request):
        return understand("x", shop.this_week, next_store=shop.next_week, parsed_override=parsed(
            {"kind": "absence", "days": ["Thu"], **request}))
    name = ask(employee="Mohan")
    assert simple_answer("haa", name, shop.this_week, shop.next_week).request_lines == ["Rohan unavailable Thu"]
    past = ask(employee="Priya", days=["Mon"])
    assert simple_answer("haa", past, shop.this_week, shop.next_week).request_lines == ["Priya unavailable Mon next week"]
    assert ask(employee="Ramesh").if_yes is None


@pytest.mark.parametrize("reply,emp_id", [("rahul", "E02"), ("I meant Rahul", "E02"), ("nahi, Priya", "E01"),
                                          ("Rahul Verma", "E02"), ("Rahul hai", "E02")])
def test_reply_with_just_a_name_needs_no_ai(shop, reply, emp_id):
    for unknown in ("Ramesh", "Mohan"):
        question = understand("x", shop.this_week, next_store=shop.next_week, parsed_override=parsed(
            {"kind": "absence", "employee": unknown, "days": ["Thu"], "reason": "sick"}))
        answer = simple_answer(reply, question, shop.this_week, shop.next_week)
        assert answer.status == "ready"
        assert (answer.new_requests[0].employee, answer.new_requests[0].days) == (emp_id, ["Thu"])


def test_longer_or_unclear_replies_still_go_to_the_ai(shop):
    question = understand("x", shop.this_week, parsed_override=parsed({"kind": "absence", "employee": "Ramesh", "days": ["Thu"]}))
    for reply in ("Rahul but on Friday", "Mohan", "Rahul aur Priya", "nahi", "haa"):
        assert simple_answer(reply, question, shop.this_week) is None
    day_question = understand("x", shop.this_week, parsed_override=parsed(clarification="Which day?"))
    assert simple_answer("Rahul", day_question, shop.this_week) is None


@pytest.mark.parametrize("name,question", [
    ("Mohan", "Rohan"), ("Varun", "Arjun"), ("Kiran", "Karan"), ("Rahul Sharma", "Rahul Verma"),
    ("Ramesh", "don't know"), ("", "Who")])
def test_unknown_names_are_questioned(store, name, question):
    emp_id, _, asked = find_employee(name, store)
    assert emp_id is None and question in asked


@pytest.mark.parametrize("name,emp_id", [("Priyaa", "E01"), ("snehaa", "E04"), ("Rahul V", "E02"), ("Rohan Joshi", "E11")])
def test_typos_and_full_names_still_work(store, name, emp_id):
    assert find_employee(name, store)[0] == emp_id


def test_understanding_stops_before_solving(store):
    result = understand("x", store, parsed_override=parsed({"kind": "absence", "employee": "Priya", "days": ["Thu"]}))
    assert result.status == "ready" and result.repair is None
    assert find_fix(result, store).status == "ok"


def test_unsupported_requests_are_said_out_loud(store):
    only = understand("x", store, parsed_override=parsed(unsupported=["close the shop at 6 on Saturday"]))
    assert only.status == "unsupported" and "close the shop" in only.clarification
    mixed = understand("x", store, parsed_override=parsed(
        {"kind": "absence", "employee": "Priya", "days": ["Thu"]}, unsupported=["raise pay"]))
    assert mixed.status == "ready" and mixed.unsupported == ["raise pay"]


def test_strict_schema_follows_the_provider_rules():
    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        if isinstance(node, dict):
            assert not {"oneOf", "const", "discriminator"} & set(node)
            if "properties" in node:
                assert node["required"] == list(node["properties"]) and node["additionalProperties"] is False
            for value in node.values():
                walk(value)
    walk(strict_schema(ParsedMessage))


def test_strict_mode_falls_back_and_second_provider_takes_over(monkeypatch):
    for name in ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "b")
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: None)
    llm.ANSWERS.clear()
    client = llm.SafeClient(max_retries=1)
    calls = []

    def groq_down(**settings):
        calls.append(("groq", settings))
        raise FakeError(503)

    def strict_refused(**settings):
        calls.append(("openrouter", settings))
        if settings["response_format"]["type"] == "json_schema":
            raise FakeError(400, "json_schema not supported")
        return FakeReply('{"ok": 1}')

    client.clients[0]._client.chat.completions.create = groq_down
    client.clients[1]._client.chat.completions.create = strict_refused
    messages = [{"role": "user", "content": "hi"}]
    assert client.chat(messages, schema={"type": "object"}) == '{"ok": 1}'
    assert [name for name, _ in calls] == ["groq", "groq", "openrouter", "openrouter"]
    client.chat(messages, schema={"type": "object"})
    assert len(calls) == 4


def test_plan_with_a_violation_is_blocked(store, monkeypatch):
    broken = copy.deepcopy(store.roster)
    broken["E05"]["Fri"], broken["E05"]["Sat"] = "E", "M"
    monkeypatch.setattr(pipeline, "repair", lambda *a, **k: pipeline.RepairResult(status="ok", roster=broken))
    result = run("x", store, parsed_override=parsed({"kind": "absence", "employee": "Priya", "days": ["Thu"]}))
    assert result.status == "blocked" and result.violations


def test_started_shifts_today_are_not_touched(store):
    store.now_hour = 12
    requests = [Absence(employee="E03", days=["Fri"])]
    plan = repair(store, requests)
    assert plan.status == "ok" and check(store, plan.roster, requests, base=store.roster) == []
    for employee in store.employees:
        old, new = store.roster[employee.id]["Wed"], plan.roster[employee.id]["Wed"]
        if old != new:
            assert old not in ("M", "D") and new not in ("M", "D")
    changed = copy.deepcopy(store.roster)
    changed["E06"]["Wed"] = None
    assert "already_started" in {v.rule for v in check(store, changed, base=store.roster)}


def test_person_already_over_the_limit_does_not_block_everyone(store):
    store.today = "Sat"
    store.now_hour = 10
    for day in DAYS[:5]:
        store.roster["E03"][day] = "M"
    store.roster["E03"]["Sat"] = "M"
    store.roster["E03"]["Sun"] = "P"
    store.demand["Sun"] = [1] * 15
    assert already_over(store) == ["Amit Patel: 48h worked, limit 40h"]
    assert {"max_hours", "days_off"} <= {v.rule for v in check(store, store.roster)}
    plan = repair(store, [])
    assert plan.status == "ok" and plan.roster["E03"]["Sun"] is None and plan.roster["E03"]["Sat"] == "M"
    assert check(store, plan.roster, base=store.roster) == []


def test_next_week_is_legal_and_linked(shop):
    assert check(shop.next_week, shop.next_week.roster) == []
    assert shop.next_week.last_week_sunday["E03"] == shop.this_week.roster["E03"]["Sun"]


def test_sunday_message_about_tomorrow_uses_next_week(shop):
    shop.this_week.today = "Sun"
    worker = next(e for e in shop.next_week.employees if shop.next_week.roster[e.id]["Mon"])
    result = understand("x", shop.this_week, next_store=shop.next_week, parsed_override=parsed(
        {"kind": "absence", "employee": worker.name, "days": ["Mon"], "week": "next"}))
    assert result.status == "ready"
    find_fix(result, shop.next_week)
    assert result.status == "ok" and result.repair.roster[worker.id]["Mon"] is None


def test_past_day_asks_about_next_week(shop):
    result = understand("x", shop.this_week, next_store=shop.next_week,
                        parsed_override=parsed({"kind": "absence", "employee": "Priya", "days": ["Mon"]}))
    assert result.status == "clarify" and "next week?" in result.clarification


def test_sunday_close_then_next_monday_open_is_refused(shop):
    shop.next_week.roster["E05"]["Mon"] = "M"
    shop.this_week.next_monday["E05"] = "M"
    request = AssignShift(employee="E05", day="Sun", shift="E")
    plan = repair(shop.this_week, [request])
    assert plan.status == "infeasible" and "rest" in {tag.kind for tag in plan.core}
    roster = copy.deepcopy(shop.this_week.roster)
    roster["E05"]["Sun"] = "E"
    assert "min_rest" in {v.rule for v in check(shop.this_week, roster)}


def test_week_rolls_forward(shop):
    request = StaffingChange(day="Tue", start_hour=17, end_hour=21, extra=1, week="next")
    plan = repair(shop.next_week, [request])
    apply_plan(shop, "next", plan.roster, [request])
    shop.this_week.covers_this_week = {"E11": 1}
    planned = copy.deepcopy(shop.next_week.roster)
    assert not roll_forward(shop, WEDNESDAY)
    assert roll_forward(shop, date(2026, 12, 14))
    assert shop.week_start == "2026-12-14" and shop.this_week.roster == planned
    assert shop.accepted_this[0].week == "this" and shop.accepted_next == []
    assert shop.this_week.burden("E11") == 5
    assert check(shop.next_week, shop.next_week.roster) == []


def test_person_who_left_is_off_in_both_weeks(shop):
    gone = Absence(employee="E03", days=["Wed", "Thu", "Fri", "Sat", "Sun"], permanent=True)
    this, following = split_by_week([gone])
    assert this == [gone] and following[0].days == DAYS and following[0].week == "next"


def test_excel_round_trip(store):
    again, errors, notes = read_roster_file(write_roster_file(store), "roster.xlsx", "Wed")
    assert errors == [] and notes == []
    assert again.roster == store.roster and again.demand == store.demand
    assert [e.model_dump() for e in again.employees] == [e.model_dump() for e in store.employees]


def test_csv_with_everyday_words(store):
    text = "Employee,Contract,Mon,Tue,Wed,Thu,Fri,Sat,Sun\nAsha K,PT,8am-4pm,Off,,Evening,16-23,WO,leave\n"
    got, errors, notes = read_roster_file(text.encode(), "r.csv")
    assert errors == [] and len(notes) == 3
    assert got.roster["E01"] == {"Mon": "M", "Tue": None, "Wed": None, "Thu": "E", "Fri": "16-23", "Sat": None, "Sun": None}


def test_bad_files_get_clear_messages():
    head = "Name,Mon,Tue,Wed,Thu,Fri,Sat,Sun\n"
    assert "Missing" in read_roster_file(b"Name,Mon\nA,M\n", "r.csv")[1][0]
    errors = read_roster_file((head + "Asha,9:30-17,abc,,,,,\nAsha,,,,,,,\n").encode(), "r.csv")[1]
    assert len(errors) == 3 and "Row 2 (Asha), Mon" in errors[0] and "two people" in errors[2]
    assert "couldn't open" in read_roster_file(b"junk", "r.xlsx")[1][0]
    assert ".xlsx or .csv" in read_roster_file(b"%PDF", "r.pdf")[1][0]


def test_imported_roster_that_breaks_rules_is_caught(store):
    store.roster["E05"]["Fri"], store.roster["E05"]["Sat"] = "E", "M"
    got, errors, _ = read_roster_file(write_roster_file(store), "r.xlsx", "Wed")
    assert not errors and "min_rest" in {v.rule for v in check(got, got.roster)}


@pytest.fixture
def db():
    return Database(":memory:")


def test_two_managers_cannot_overwrite_each_other(db, shop):
    shop_id = db.create_shop(shop, "Asha", "long-password")
    first, version = db.load_shop(shop_id)
    second, same_version = db.load_shop(shop_id)
    first.this_week.city = "Pune"
    db.save_shop(shop_id, first, version)
    with pytest.raises(ChangedByOther):
        db.save_shop(shop_id, second, same_version)
    assert db.load_shop(shop_id)[0].this_week.city == "Pune"


def test_login_and_lockout(db, shop):
    shop_id = db.create_shop(shop, "Asha", "long-password")
    assert db.login("asha", "long-password") == {"username": "asha", "shop_id": shop_id, "role": "manager", "emp_id": None}
    assert "long-password" not in str(db.read("SELECT * FROM users"))
    for _ in range(5):
        assert db.login("asha", "wrong-password") is None
    with pytest.raises(ValueError, match="Too many"):
        db.login("asha", "long-password")
    with pytest.raises(ValueError, match="taken"):
        db.add_user(shop_id, "ASHA", "other-password", "manager")
    with pytest.raises(ValueError, match="8"):
        db.add_user(shop_id, "b", "short", "staff")


def test_staff_can_only_answer_their_own_offers(db, shop):
    shop_id = db.create_shop(shop, "asha", "long-password")
    plan = repair(shop.this_week, [Absence(employee="E01", days=["Thu"])])
    db.add_offers(shop_id, shop.week_start, plan.changes)
    offer = db.offers(shop_id, "waiting")[0]
    assert offer["emp_id"] == "E11" and len(db.offers(shop_id)) == 1
    assert not db.reply_offer(shop_id, offer["id"], "accepted", "neha", emp_id="E06")
    assert not db.reply_offer(shop_id + 1, offer["id"], "accepted", "other shop")
    assert db.reply_offer(shop_id, offer["id"], "accepted", "rohan", emp_id="E11")
    assert not db.reply_offer(shop_id, offer["id"], "declined", "rohan", emp_id="E11")
    db.add_cover(shop_id, "E11", shop.week_start)
    assert db.load_shop(shop_id)[0].this_week.burden("E11") == 5


def test_monitoring_and_hidden_names(db, shop):
    shop_id = db.create_shop(shop, "asha", "long-password")
    for kind in ("message", "message", "retry", "confirmed", "misunderstood", "fixed"):
        db.event(shop_id, "asha", kind)
    db.event(shop_id, "asha", "solve_ms", 40)
    numbers = health_numbers(db.event_rows(shop_id), [])
    assert numbers["AI needed a second try"] == "1/2" and numbers["Solving time (middle)"] == "40 ms"
    assert numbers["App misunderstood (manager said so)"] == "1/2"
    hidden = hide_names("Priya aur rahul kal nahi aayenge", ["Priya Sharma", "Rahul Verma"])
    assert hidden == "PERSON_1 aur PERSON_2 kal nahi aayenge"


class FakeTools:
    def __init__(self, *steps):
        self.steps = list(steps)

    def chat_tools(self, messages, tools):
        step = self.steps.pop(0)
        thing = lambda **kw: type("Thing", (), kw)()
        if isinstance(step, str):
            return thing(content=step, tool_calls=None)
        call = thing(id="1", function=thing(name=step[0], arguments=json.dumps(step[1])))
        return thing(content=None, tool_calls=[call])


def test_tool_agent_uses_tools_but_cannot_change_the_roster(shop):
    before = shop.model_dump()
    absence = {"kind": "absence", "employee": "Priya", "days": ["Thu"]}
    answer = ask_bot("q", shop, FakeTools(("who_can_work", {"week": "this", "day": "Thu", "shift": "P"}),
                                            ("test_requests", {"requests": [absence]}),
                                            ("delete_everything", {}), "Rohan can cover."))
    assert answer.text == "Rohan can cover."
    assert "Rohan" in answer.steps[0][1]["can_work"] and answer.steps[1][1]["this"]["possible"]
    assert "error" in answer.steps[2][1]
    assert shop.model_dump() == before


def test_question_about_overtime_gets_a_sentence_not_json(shop):
    form = '{ "requests": [], "unsupported": ["overtime query"], "clarification": null }'
    answer = ask_bot("is anyone doing overtime?", shop,
                       FakeTools(form, ("show_hours", {"week": "this"}), "Nobody is doing overtime this week."))
    assert answer.text == "Nobody is doing overtime this week."
    assert answer.steps[0][1]["people_doing_overtime"] == "nobody"
    shop.this_week.roster["E03"] = {day: "M" for day in DAYS}
    assert show_hours(shop.this_week)["people_doing_overtime"] == {"Amit": 16}


def test_tool_agent_stops(shop):
    loop = [("show_day", {"week": "this", "day": "Thu"})] * 10
    assert "few steps" in ask_bot("q", shop, FakeTools(*loop)).text


def test_who_can_work_respects_rules(store):
    assert "Fatima" not in who_can_work(store, "Thu", "P")
    assert who_can_work(store, "Mon", "P") == []


def tiny(week, need=0, today="Mon", contract="FT", **other):
    rules = Rules(pos_every_open_hour=other.pop("pos_rule", False), keyholder_open_close=other.pop("key_rule", False))
    person = Employee(id="E01", name="Asha", contract=contract, pos=other.pop("pos", True),
                      keyholder=other.pop("key", True), unavailable_days=other.pop("never", []))
    return Store(name="t", city="t", today=today, employees=[person], rules=rules,
                 demand={day: [need] * len(HOURS) for day in DAYS},
                 roster={"E01": dict(zip(DAYS, week))}, **other)


def work(days, shift="M"):
    return [AssignShift(employee="E01", day=day, shift=shift) for day in days]


O = None
CASES = [
    ("40 hours", tiny(["M", "M", "M", "M", "M", O, O]), [], True),
    ("44 hours", tiny(["M", "M", "M", "M", "M", O, O]), work(DAYS[:5]) + work(["Sat"], "P"), False),
    ("part-time 24", tiny(["M", "M", "M", O, O, O, O], contract="PT"), [], True),
    ("part-time 28", tiny(["M", "M", "M", O, O, O, O], contract="PT"),
     work(DAYS[:3]) + work(["Sat"], "P"), False),
    ("11h rest is enough", tiny(["P", O, O, O, O, O, O]), [AssignShift(employee="E01", day="Tue", shift="M")], True),
    ("9h rest is not", tiny([O] * 7), [AssignShift(employee="E01", day="Mon", shift="E"),
                                      AssignShift(employee="E01", day="Tue", shift="M")], False),
    ("rest from last Sunday", tiny([O] * 7, last_week_sunday={"E01": "E"}),
     [AssignShift(employee="E01", day="Mon", shift="M")], False),
    ("rest into next Monday", tiny([O] * 7, next_monday={"E01": "M"}),
     [AssignShift(employee="E01", day="Sun", shift="E")], False),
    ("7 days", tiny(["P"] * 6 + [O]), work(DAYS, "P"), False),
    ("never works Sunday", tiny([O] * 7, never=["Sun"]), [AssignShift(employee="E01", day="Sun", shift="P")], False),
    ("absent and assigned", tiny([O] * 7), [Absence(employee="E01", days=["Tue"]),
                                           AssignShift(employee="E01", day="Tue", shift="P")], False),
    ("no cashier", tiny([O] * 7, pos_rule=True, pos=False), [], False),
    ("no keyholder", tiny([O] * 7, key_rule=True, key=False), [], False),
    ("not enough staff", tiny([O] * 7, need=1), [], False),
    ("past day", tiny(["M", O, O, O, O, O, O], today="Wed"), [AssignShift(employee="E01", day="Mon", shift="E")], False),
]


@pytest.mark.parametrize("name,store,requests,legal", CASES, ids=[case[0] for case in CASES])
def test_example(name, store, requests, legal):
    expected = "ok" if legal else "infeasible"
    plan = repair(store, requests, explain=False)
    second, roster = milp_repair(store, requests)
    assert (plan.status, second) == (expected, expected)
    if legal:
        assert check(store, plan.roster, requests, base=store.roster) == []
        assert plan_cost(store, requests, plan.roster) == plan_cost(store, requests, roster)
        return
    forced = {"E01": dict(store.roster["E01"])}
    for request in requests:
        if isinstance(request, AssignShift):
            forced["E01"][request.day] = request.shift
    assert check(store, forced, requests, base=store.roster)


def test_wilson_is_honest_about_small_tests():
    assert run_eval.wilson(29, 29) == "88–100%" and run_eval.wilson(9, 19) == "27–68%"


def test_online_eval_runs_end_to_end(monkeypatch, tmp_path):
    answers = {case.message: {"requests": case.requests} for case in get_cases("dev")}

    class Fake:
        model, provider, formats, waited, tokens_in, tokens_out = "fake", "test", ["strict"], 0, 10, 10

        def __init__(self, model=None):
            pass

        def chat(self, messages, schema=None):
            text = messages[1]["content"] if schema is None else messages[-1]["content"]
            if schema is None:
                roster = json.loads(text.split("\n")[1])
                return json.dumps({"status": "ok", "roster": roster})
            return json.dumps(answers[text])

    monkeypatch.setattr(run_eval, "LLMClient", Fake)
    monkeypatch.setattr(run_eval, "HERE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["x", "--set", "dev", "--limit", "5", "--repeats", "2"])
    run_eval.main()
    text = (tmp_path / "results_dev.md").read_text()
    assert "| Understood the message | 5/5, 5/5 | 5/5 |" in text and "LLM + checker feedback" in text
    saved = json.loads((tmp_path / "results_dev.json").read_text())
    assert len(saved["shiftfix"]) == 10 and len(saved["rivals"]["LLM alone"]) == 5


def test_rival_gets_the_checkers_errors_back():
    store = Store.load("data/store.json")
    bad = {e: dict(days) for e, days in store.roster.items()}
    bad["E05"]["Fri"], bad["E05"]["Sat"] = "E", "M"
    answers = [json.dumps({"status": "ok", "roster": r}) for r in (bad, store.roster)]
    seen = []

    class Fake:
        def chat(self, messages, schema=None):
            seen.append(messages[-1]["content"])
            return answers.pop(0)
    result = ask_rival("x", store, Fake(), max_tries=3)
    assert result.status == "ok" and result.roster == store.roster and len(result.raw) == 2
    assert "rest between Fri" in seen[1]


def test_staffing_bars_stay_small_for_a_big_team(store):
    import re

    from screens.look import cover_row
    for day in DAYS:
        store.demand[day] = [45] * 15
    html = cover_row(store, store.roster, [], {day: [""] for day in DAYS})
    assert max(float(size) for size in re.findall(r"bottom:([\d.]+)px", html)) <= 50
