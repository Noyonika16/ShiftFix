from datetime import date, timedelta

import streamlit as st

from shiftfix.domain import DAY_NAMES, DAYS, shift_label

from .common import answer_offer, load_shop, log_out
from .look import esc


def show():
    db, user = st.session_state.db, st.session_state.user
    shop, _ = load_shop()
    try:
        person = shop.this_week.emp(user["emp_id"])
    except KeyError:
        st.error("You are no longer on this shop's staff list.")
        st.button("Log out", on_click=log_out)
        return

    st.markdown(f"<div class='band'><div><div class='mark'>Hi {esc(person.name.split()[0])}</div>"
                f"<p>{esc(shop.this_week.name)}</p></div></div>", unsafe_allow_html=True)
    st.button("Log out", on_click=log_out)

    waiting = db.offers(user["shop_id"], "waiting", person.id)
    if waiting:
        st.subheader("Can you work this?")
    for offer in waiting:
        when = date.fromisoformat(offer["week_start"]) + timedelta(days=DAYS.index(offer["day"]))
        st.write(f"**{DAY_NAMES[offer['day']]} {when.day} {when:%b}, {shift_label(offer['shift'])}** "
                 f"(you were {shift_label(offer['old_shift'])})")
        yes, no, _ = st.columns([1, 1, 4])
        if yes.button("Yes, I can", key=f"yes{offer['id']}", type="primary"):
            answer_offer(offer, True)
            st.rerun()
        if no.button("No, I can't", key=f"no{offer['id']}"):
            answer_offer(offer, False)
            st.rerun()

    open_days = {(offer["week_start"], offer["day"]) for offer in waiting}
    next_start = (date.fromisoformat(shop.week_start) + timedelta(days=7)).isoformat()
    for title, store, start in (("This week", shop.this_week, shop.week_start), ("Next week", shop.next_week, next_start)):
        st.subheader(title)
        rows = []
        for i, day in enumerate(DAYS):
            when = date.fromisoformat(start) + timedelta(days=i)
            shift = shift_label(store.roster[person.id][day])
            if (start, day) in open_days:
                shift += " (waiting for your answer)"
            rows.append({"Day": f"{DAY_NAMES[day]} {when.day} {when:%b}", "Shift": shift})
        st.dataframe(rows, hide_index=True, width="stretch")
