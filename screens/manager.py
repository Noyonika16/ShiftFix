from datetime import date, timedelta

import streamlit as st

from shiftfix.bot import ask_bot
from shiftfix.checker import already_over
from shiftfix.database import ChangedByOther, hide_names
from shiftfix.domain import DAY_NAMES, DAYS, shift_label
from shiftfix.examples import make_examples, ready_answer
from shiftfix.llm import SafeClient, friendly_error, has_llm_key
from shiftfix.pipeline import Result, find_fix, simple_answer, understand
from shiftfix.requests import Absence, AssignShift, describe
from shiftfix.shop import apply_plan, split_by_week

from . import shop_settings
from .common import answer_offer, audit, count, load_shop, log_out
from .look import LOCK, bubble, bullet_list, changes_html, esc, grid_html, steps_html

ss = st.session_state
VERSION = "3.1"
MESSAGES_PER_MINUTE = 10
BOT_HELP = """**Hi, I'm the roster bot.** Ask me in English, Hindi or Hinglish. For example:
- Who could cover Saturday evening?
- Is anyone doing overtime this week?
- Who is working on Sunday?

**What I can't do**
- I can't change the roster. Type changes in the "What changed?" box.
- I only know this shop's roster, for this week and next week.
- I don't remember your earlier questions.
- I can make mistakes, so check important answers against the roster."""


def show():
    ss.setdefault("result", None)
    ss.setdefault("history", [])
    ss.setdefault("first_try", None)
    ss.setdefault("names_typed", [])
    ss.setdefault("queue", [])
    ss.setdefault("week", "this")

    side_panel()
    shop, version = load_shop()
    page_header(shop)
    with st.container():
        for note in ss.pop("flash", []):
            st.info(note)

    fix, replies, settings, history = st.tabs(["Fix the roster", "Staff replies", "My shop", "History and health"])
    with fix:
        fix_tab(shop)
    with replies:
        replies_tab(shop)
    with settings:
        shop_settings.show(shop, version)
    with history:
        shop_settings.show_history(shop)


def side_panel():
    with st.sidebar:
        st.button("Log out", on_click=log_out)
        st.caption(f"ShiftFix version {VERSION}")
        ss.offline = st.toggle("Offline mode (example messages only)", value=not has_llm_key(),
                               help="Skips the AI. The solver and checker still run for real.")
        if ss.demo:
            st.selectbox("Pretend today is", ["Real date"] + DAYS, key="clock", on_change=start_over)


def page_header(shop):
    rules = shop.this_week.rules
    chips = [f"Full-time {rules.max_weekly_hours['FT']}h, part-time {rules.max_weekly_hours['PT']}h a week",
             f"Overtime only if you approve it, max {rules.max_overtime_hours}h",
             f"{rules.min_rest_hours}h rest between shifts", f"{rules.min_days_off} day off a week"]
    if rules.pos_every_open_hour:
        chips.append("A cashier every open hour")
    if rules.keyholder_open_close:
        chips.append("A keyholder to open and close")
    data = "simulated data" if shop.this_week.simulated else "your data"
    st.markdown(f"<div class='band'><div><div class='mark'>ShiftFix</div><p>Tell it what changed. It finds a legal "
                f"roster with few changes. Nothing changes until you say yes.</p></div><div class='store'>"
                f"<b>{esc(shop.this_week.name)}</b><br>{DAY_NAMES[shop.this_week.today]}<br>"
                f"<span class='sim'>{data}</span></div></div><div class='rules'>"
                + "".join(f"<span>{LOCK}{esc(chip)}</span>" for chip in chips) + "</div>", unsafe_allow_html=True)


def start_over():
    ss.result, ss.history, ss.first_try, ss.names_typed = None, [], None, []
    ss.queue, ss.week = [], "this"


def fix_tab(shop):
    result = ss.result
    over = already_over(shop.this_week)
    if over:
        with st.expander(f"{len(over)} people are already over a weekly limit"):
            st.write("Those days are finished, so I can't undo them. I won't give these people more shifts this week.")
            st.write("\n".join(f"- {line}" for line in over))
    if result is None or result.status in ("clarify", "unsupported", "error"):
        message_box(shop)
    elif result.status == "ready":
        confirm_box(shop)
    elif result.status == "infeasible":
        options_box(shop)
    else:
        plan_box(shop)

    if ss.result is not None and ss.result.trace:
        with st.expander("How it decided"):
            st.markdown(steps_html(ss.result.trace), unsafe_allow_html=True)
            st.caption("The AI only reads the message. A solver changes the roster and a separate checker audits it.")
    if ss.result is None:
        show_rosters(shop)


def message_box(shop):
    result = ss.result
    for speaker, text in ss.history:
        side, who = ("me", "You") if speaker == "Manager" else ("bot", "ShiftFix")
        st.markdown(bubble(side, who, text), unsafe_allow_html=True)
    if result is not None and result.status == "unsupported":
        st.warning(result.clarification)
    if result is not None and result.status == "error":
        st.error(result.error)

    with st.form("message", clear_on_submit=True):
        label = "Your answer" if ss.history else "What changed?"
        text = st.text_area(label, height=90, max_chars=1000,
                            placeholder="For example: Rahul kal 2 baje ke baad aayega")
        if st.form_submit_button("Send", type="primary", disabled=ss.offline):
            if text.strip():
                read_message(text.strip(), shop)
    if ss.history:
        st.button("Start over", on_click=start_over)
        return
    if ss.offline:
        st.caption("Offline mode: pick an example below. Add a GROQ_API_KEY to write your own messages.")

    examples = make_examples(shop.this_week)
    if ss.demo and examples:
        st.caption("Examples")
        for column, example in zip(st.columns(len(examples)), examples):
            if column.button(example["label"], help=example["message"], width="stretch"):
                read_message(example["message"], shop)


def read_message(text, shop):
    db, user = ss.db, ss.user
    if db.count_recent("message", user["username"], minutes=1) >= MESSAGES_PER_MINUTE:
        st.error("That's a lot of messages in one minute. Please wait a moment.")
        return
    count("message")

    question = ss.result
    if question is not None and question.status == "clarify" and question.parsed:
        result = simple_answer(text, question, shop.this_week, shop.next_week)
        if result:
            show_reading(result, text)
    example = ready_answer(text, shop.this_week) if ss.offline else None
    client = None if ss.offline else SafeClient()
    with st.spinner("Reading your message…"):
        result = understand(text, shop.this_week, client, example, ss.history, shop.next_week)
    show_reading(result, text)


def show_reading(result, text):
    count("read_ms", result.trace[0]["ms"] if result.trace else 0)
    if result.parsed:
        ss.names_typed = ss.names_typed + [r.employee for r in result.parsed.requests if hasattr(r, "employee")]
    if result.attempts > 1:
        count("retry")
    for item in result.unsupported:
        count("unsupported", detail=item[:200])
    if result.status == "clarify":
        count("question")
        ss.history = ss.history + [("Manager", text), ("App", result.clarification)]
    elif result.status == "unsupported":
        ss.history = []
    ss.result = result
    st.rerun()


def confirm_box(shop):
    result = ss.result
    st.subheader("Did I understand you?")
    st.markdown(bubble("me", "You", result.message) + bullet_list(result.request_lines), unsafe_allow_html=True)
    for note in result.notes:
        st.warning(f"Please check: {note}.")
    if result.unsupported:
        st.warning(f"I can't do this part: {'; '.join(result.unsupported)}.")

    yes, no, _ = st.columns([1.2, 1.2, 3])
    if yes.button("Yes, find a fix", type="primary", width="stretch"):
        confirmed(shop)
    if no.button("No, that's wrong", width="stretch"):
        count("misunderstood")
        if ss.first_try is None:
            ss.first_try = (result.message, result.parsed.model_dump())
        understood = "; ".join(result.request_lines)
        ss.history = ss.history + [("Manager", result.message), ("App", f"I understood: {understood}. Is that right?"),
                                   ("Manager", "No, that's wrong."), ("App", "Sorry. What should I change?")]
        result.status = "clarify"
        st.rerun()


def confirmed(shop):
    result = ss.result
    count("confirmed")
    if ss.first_try and shop_settings.may_save_corrections():
        save_correction(shop, result)
    ss.history, ss.first_try, ss.names_typed = [], None, []

    this, following = split_by_week(result.new_requests)
    ss.week = "this" if this else "next"
    if this and following:
        ss.queue = following
    result.new_requests = this or following
    find_and_show_fix(result, shop)


def save_correction(shop, result):
    names = [e.name for e in shop.this_week.employees] + ss.names_typed
    _, first = ss.first_try
    said = "\n".join([text for speaker, text in ss.history if speaker == "Manager"] + [result.message])

    def clean(data):
        if isinstance(data, dict):
            return {key: "hidden" if key == "reason" and value else clean(value) for key, value in data.items()}
        if isinstance(data, list):
            return [clean(item) for item in data]
        return hide_names(data, names) if isinstance(data, str) else data

    ss.db.add_correction(ss.user["shop_id"], hide_names(said, names), clean(first), clean(result.parsed.model_dump()))


def find_and_show_fix(result, shop, minimize_changes=True):
    with st.spinner("Finding a legal roster and checking every rule…"):
        find_fix(result, shop.store(ss.week), shop.accepted(ss.week), minimize_changes)
    count("solve_ms", sum(step["ms"] for step in result.trace if step["step"] != "Parse"))
    kinds = {"ok": "fixed", "infeasible": "impossible", "blocked": "checker_failed", "error": "solver_timeout"}
    count(kinds[result.status])
    if result.status == "blocked":
        audit("safety check stopped a plan", "; ".join(v.message for v in result.violations)[:500])
    ss.result = result
    ss.plan_version = ss.db.load_shop(ss.user["shop_id"])[1]
    st.rerun()


def plan_box(shop):
    result = ss.result
    if result.status == "blocked":
        st.error(result.error)
        for violation in result.violations:
            st.write(f"- {violation.message}")
        st.button("Start over", on_click=start_over, type="primary")
        return

    plan = result.repair
    which = "this week" if ss.week == "this" else "next week"
    if plan.changes:
        st.success(f"Fixed for {which}: {len(plan.changes)} change{'s' if len(plan.changes) != 1 else ''}, no rule broken.")
    else:
        st.success(f"Nothing needs to change {which}, and every rule still holds.")
    if not plan.proven:
        st.caption("I ran out of time, so a plan with fewer changes may exist. This one is legal.")
    show_plan(shop, plan.roster, result.reasons, result.requests)
    apply_buttons(shop, plan.roster, plan.changes, result.requests, None, "Apply these changes")


def options_box(shop):
    result = ss.result
    st.error("I can't do all of this without breaking a rule.")
    st.markdown(bullet_list(result.conflict_lines), unsafe_allow_html=True)
    if not result.options:
        st.write("There's no legal way out with your current staff. You may need to borrow someone from another shop.")
        st.button("Start over", on_click=start_over, type="primary")
        return
    titles = [option["title"] for option in result.options]
    chosen = st.radio("Legal ways out", range(len(titles)), format_func=lambda i: titles[i], horizontal=True)
    details, option = result.options[chosen], result.repair.options[chosen]
    st.markdown(bullet_list(details["details"]), unsafe_allow_html=True)
    kept = [request for i, request in enumerate(result.requests) if i not in option.dropped]
    show_plan(shop, option.roster, details["reasons"], kept)
    apply_buttons(shop, option.roster, option.changes, kept, option.approvals, f"Approve: {titles[chosen]}")


def monday_of(shop, week):
    monday = date.fromisoformat(shop.week_start)
    return monday if week == "this" else monday + timedelta(days=7)


def show_plan(shop, roster, reasons, requests):
    store = shop.store(ss.week)
    st.markdown(changes_html(store, reasons, requests), unsafe_allow_html=True)
    st.write("")
    st.markdown(grid_html(store, store.roster, roster, requests, monday_of(shop, ss.week), ss.week), unsafe_allow_html=True)


def apply_buttons(shop, roster, changes, requests, approvals, label):
    apply, cancel, _ = st.columns([1.6, 1, 2])
    if cancel.button("Don't change anything", width="stretch"):
        audit("plan rejected", "; ".join(describe(r, shop.this_week) for r in ss.result.new_requests))
        start_over()
        st.rerun()
    if not apply.button(label, type="primary", width="stretch"):
        return

    db, shop_id, week = ss.db, ss.user["shop_id"], ss.week
    apply_plan(shop, week, roster, requests, approvals)
    try:
        db.save_shop(shop_id, shop, ss.plan_version)
    except ChangedByOther as error:
        start_over()
        ss.flash = [str(error)]
        st.rerun()
    db.add_offers(shop_id, monday_of(shop, week).isoformat(), changes)
    count("applied")
    audit("plan applied", f"{label}: " + "; ".join(
        f"{shop.this_week.emp(c.emp).name} {c.day} {shift_label(c.old)} → {shift_label(c.new)}" for c in changes))

    queue = ss.queue
    start_over()
    ss.flash = ["Saved." + (" People with new or moved shifts are waiting to reply, see 'Staff replies'."
                            if any(c.new for c in changes) else "")]
    if queue:
        ss.week = "next"
        ss.flash.append("Now the part about next week:")
        find_and_show_fix(Result(message="next week", new_requests=queue), shop)
    st.rerun()


def show_rosters(shop):
    week = st.radio("Roster", ["this", "next"], horizontal=True, label_visibility="collapsed",
                    format_func=lambda w: "This week" if w == "this" else "Next week")
    store = shop.store(week)
    st.markdown(grid_html(store, store.roster, store.roster, shop.accepted(week), monday_of(shop, week), week),
                unsafe_allow_html=True)
    accepted = shop.accepted(week)
    if accepted:
        with st.expander(f"What I'm remembering for {week} week ({len(accepted)})"):
            st.caption("These stay true for every later fix. Forgetting one doesn't change the roster by itself.")
            for i, request in enumerate(accepted):
                text, button = st.columns([5, 1])
                text.write(describe(request, store))
                if button.button("Forget", key=f"forget{week}{i}"):
                    kept = accepted[:i] + accepted[i + 1:]
                    shop.set_accepted(week, kept)
                    shop_settings.save(shop, f"forgot: {describe(request, store)}")
    if not ss.offline:
        with st.popover("Ask anything about the roster", icon="🤖"):
            bot_box(shop)


def bot_box(shop):
    st.markdown(BOT_HELP)
    question = st.text_input("Your question", max_chars=1000)
    if not st.button("Ask") or not question.strip():
        return
    if ss.db.count_recent("message", ss.user["username"], minutes=1) >= MESSAGES_PER_MINUTE:
        st.error("Please wait a moment.")
        return
    count("message")
    try:
        with st.spinner("Looking it up…"):
            answer = ask_bot(question.strip(), shop, SafeClient())
    except Exception as error:
        st.error(friendly_error(error))
        return
    st.info(answer.text)
    if answer.steps:
        st.caption("Looked up: " + ", ".join(name.replace("_", " ") for name, _ in answer.steps))


def replies_tab(shop):
    offers = ss.db.offers(ss.user["shop_id"])
    next_start = monday_of(shop, "next").isoformat()
    current = [o for o in offers if o["week_start"] in (shop.week_start, next_start)]
    names = {e.id: e.name.split()[0] for e in shop.this_week.employees}

    def line(offer):
        week = "" if offer["week_start"] == shop.week_start else " next week"
        return f"{names.get(offer['emp_id'], '?')}: {offer['day']}{week} {shift_label(offer['shift'])}"

    declined = [o for o in current if o["status"] == "declined"]
    for offer in declined:
        st.markdown(f"<div class='waiting no'>{esc(line(offer))}: <b>said no</b>. This shift needs someone else.</div>",
                    unsafe_allow_html=True)
        if st.button("Find another fix", key=f"refix{offer['id']}", type="primary"):
            start_over()
            ss.week = "this" if offer["week_start"] == shop.week_start else "next"
            result = Result(message=line(offer) + " said no", new_requests=[request_after_no(offer, ss.week)])
            ss.flash = ["Here's a new plan. It's in the 'Fix the roster' tab."]
            find_and_show_fix(result, shop)

    waiting = [o for o in current if o["status"] == "waiting"]
    if waiting:
        st.caption("They can answer from their own login, or you can record a phone reply here.")
    for offer in waiting:
        text, yes, no = st.columns([4, 1, 1])
        text.write(f"{line(offer)} (was {shift_label(offer['old_shift'])})")
        if yes.button("Said yes", key=f"y{offer['id']}"):
            answer_offer(offer, True)
            st.rerun()
        if no.button("Said no", key=f"n{offer['id']}"):
            answer_offer(offer, False)
            st.rerun()
    if waiting:
        st.caption("Message to paste into your staff group")
        st.code("Shift changes, please reply yes or no:\n" + "\n".join(line(o) for o in waiting), language=None)

    accepted = [o for o in current if o["status"] == "accepted"]
    if accepted:
        st.write("**Said yes:** " + ", ".join(line(o) for o in accepted))
    if not (declined or waiting or accepted):
        st.write("Nobody is waiting to reply.")


def request_after_no(offer, week):
    if offer["kind"] == "move" and offer["old_shift"] in ("M", "D", "E", "P"):
        return AssignShift(employee=offer["emp_id"], day=offer["day"], shift=offer["old_shift"], week=week)
    return Absence(employee=offer["emp_id"], days=[offer["day"]], reason="said no to this shift", week=week)
