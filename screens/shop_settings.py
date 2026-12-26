import json

import pandas as pd
import streamlit as st

from shiftfix.checker import check
from shiftfix.database import ChangedByOther, health_numbers
from shiftfix.pipeline import run_update
from shiftfix.roster_file import read_roster_file, write_roster_file
from shiftfix.shop import link_weeks, new_shop
from shiftfix.team import apply_demand, apply_team, demand_rows, team_rows

from .common import audit, now

ss = st.session_state


def may_save_corrections():
    return ss.get("save_corrections", False)


def save(shop, what):
    link_weeks(shop)
    try:
        ss.db.save_shop(ss.user["shop_id"], shop, ss.loaded_version)
        audit("edited shop", what)
        ss.flash = ["Saved."]
    except ChangedByOther as error:
        ss.flash = [str(error)]
    st.rerun()


def save_and_recheck(shop, what, rebuild=False):
    link_weeks(shop)
    try:
        ss.db.save_shop(ss.user["shop_id"], shop, ss.loaded_version)
    except ChangedByOther as error:
        ss.flash = [str(error)]
        st.rerun()
    audit("edited shop", what)
    result = run_update(shop.this_week, shop.accepted_this, what, rebuild)
    ss.flash = ["Saved."]
    if result.status != "ok" or result.repair.changes:
        ss.result, ss.week, ss.queue, ss.history = result, "this", [], []
        ss.plan_version = ss.db.load_shop(ss.user["shop_id"])[1]
        ss.flash = ["Saved. That edit needs roster changes: see 'Fix the roster'."]
    st.rerun()


def show(shop, version):
    ss.loaded_version = version
    team, needed, rules, files, logins, rebuild = st.tabs(
        ["Team", "Staff needed", "Rules", "Excel in and out", "Staff logins", "Rebuild"])
    with team:
        team_tab(shop)
    with needed:
        needed_tab(shop)
    with rules:
        rules_tab(shop)
    with files:
        files_tab(shop)
    with logins:
        logins_tab(shop)
    with rebuild:
        st.write("Plans the rest of this week from scratch. Past days stay as they are.")
        if st.button("Rebuild from today", type="primary"):
            save_and_recheck(shop, "Rebuild the rest of the week", rebuild=True)


def team_tab(shop):
    st.caption("Add people in the empty row. To remove someone, write 'Rahul has left' in the message box, "
               "so their shifts get covered.")
    table = st.data_editor(
        pd.DataFrame(team_rows(shop.this_week)), num_rows="dynamic", hide_index=True, width="stretch",
        key=f"team{ss.loaded_version}",
        column_config={"id": None, "Name": st.column_config.TextColumn(required=True),
                       "Contract": st.column_config.SelectboxColumn(options=["FT", "PT"], required=True, default="PT"),
                       "POS certified": st.column_config.CheckboxColumn(default=False),
                       "Keyholder": st.column_config.CheckboxColumn(default=False),
                       "Never works": st.column_config.TextColumn(help="Days like Mon, Tue")})
    if st.button("Save team", type="primary"):
        errors, notes = apply_team(shop.this_week, table.to_dict("records"))
        for error in errors:
            st.error(error)
        if not errors:
            save_and_recheck(shop, "Team edited. " + " ".join(notes))


def needed_tab(shop):
    st.caption("How many people you need each hour, 08:00 to 23:00. Used for both weeks.")
    table = st.data_editor(pd.DataFrame(demand_rows(shop.this_week)), hide_index=True, disabled=["Day"],
                           width="stretch", key=f"needed{ss.loaded_version}")
    if st.button("Save staff needed", type="primary"):
        errors = apply_demand(shop.this_week, table.to_dict("records"))
        for error in errors:
            st.error(error)
        if not errors:
            shop.next_week.demand = {day: list(hours) for day, hours in shop.this_week.demand.items()}
            save_and_recheck(shop, "Staff needed edited")


def rules_tab(shop):
    st.caption("Set these to match your contracts and local law. ShiftFix is not legal advice.")
    rules = shop.this_week.rules
    full = st.number_input("Full-time hours a week", 8, 60, rules.max_weekly_hours["FT"])
    part = st.number_input("Part-time hours a week", 4, 60, rules.max_weekly_hours["PT"])
    overtime = st.number_input("Most overtime you can approve, per person", 0, 20, rules.max_overtime_hours)
    rest = st.number_input("Hours of rest between shifts", 8, 16, rules.min_rest_hours)
    days_off = st.number_input("Days off a week", 1, 3, rules.min_days_off)
    cashier = st.checkbox("A cashier every open hour", rules.pos_every_open_hour)
    keys = st.checkbox("A keyholder to open and close", rules.keyholder_open_close)
    if st.button("Save rules", type="primary"):
        rules.max_weekly_hours = {"FT": int(full), "PT": int(part)}
        rules.max_overtime_hours, rules.min_rest_hours, rules.min_days_off = int(overtime), int(rest), int(days_off)
        rules.pos_every_open_hour, rules.keyholder_open_close = cashier, keys
        save_and_recheck(shop, "Rules edited")


def files_tab(shop):
    st.download_button("Download my roster (Excel)", write_roster_file(shop.this_week, shop.next_week), "roster.xlsx")
    st.write("**Upload a new roster.** It replaces this week's roster, your team, all remembered requests and staff logins.")
    file = st.file_uploader("Excel or CSV", type=["xlsx", "csv"], key=f"file{ss.loaded_version}")
    if file is None:
        return
    store, errors, notes = read_roster_file(file.getvalue(), file.name, shop.this_week.today)
    for error in errors[:15]:
        st.error(error)
    if errors:
        return
    for note in notes:
        st.warning(note)
    problems = check(store, store.roster)
    if problems:
        st.warning(f"This roster breaks {len(problems)} rule(s) from today on. After you replace it, I'll suggest a fix.")
        for problem in problems[:10]:
            st.write(f"- {problem.message}")
    else:
        st.success(f"Read {len(store.employees)} people. No rule is broken.")
    if st.button("Replace my roster", type="primary"):
        store.name, store.city = shop.this_week.name, shop.this_week.city
        store.fairness = shop.this_week.fairness
        ss.db.remove_staff_logins(ss.user["shop_id"])
        save_and_recheck(new_shop(store, now().date()), f"Roster uploaded from {file.name}")


def logins_tab(shop):
    names = {e.id: e.name for e in shop.this_week.employees}
    for user in ss.db.users(ss.user["shop_id"]):
        who = f" ({names.get(user['emp_id'], 'no longer on the team')})" if user["emp_id"] else ""
        st.write(f"- {user['username']}: {user['role']}{who}")
    with st.form("new_login", clear_on_submit=True):
        role = st.radio("Who is this for?", ["staff", "manager"], horizontal=True)
        emp_id = st.selectbox("Staff member", list(names), format_func=lambda i: names[i])
        username = st.text_input("Username")
        password = st.text_input("Password (8 or more characters)", type="password")
        if st.form_submit_button("Add login"):
            try:
                ss.db.add_user(ss.user["shop_id"], username, password, role, emp_id if role == "staff" else None)
                audit("added login", f"{username} ({role})")
                ss.flash = [f"Added {username}."]
                st.rerun()
            except ValueError as error:
                st.error(str(error))


def show_history(shop):
    db, shop_id = ss.db, ss.user["shop_id"]
    numbers = health_numbers(db.event_rows(shop_id), db.offers(shop_id))
    st.dataframe([{"Measure": name, "Value": str(value)} for name, value in numbers.items()],
                 hide_index=True, width="stretch")
    st.write("**Things people asked for that ShiftFix can't do yet**")
    wishes = [row["detail"] for row in db.event_rows(shop_id) if row["kind"] == "unsupported"]
    st.write("\n".join(f"- {wish}" for wish in wishes[-20:]) if wishes else "None so far.")

    st.write("**Learning from mistakes**")
    st.checkbox("Save messages ShiftFix misread, without names or reasons, to improve it", key="save_corrections")
    corrections = db.corrections(shop_id)
    if corrections:
        st.download_button(f"Download {len(corrections)} corrected message(s)",
                           json.dumps(corrections, indent=2, ensure_ascii=False), "corrections.json")

    st.write("**Who changed what**")
    st.dataframe(db.audit_rows(shop_id), hide_index=True, width="stretch")
