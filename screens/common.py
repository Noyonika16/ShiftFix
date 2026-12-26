import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st

from shiftfix.database import Database
from shiftfix.domain import DAYS, Store
from shiftfix.shop import new_shop, roll_forward

IST = timezone(timedelta(hours=5, minutes=30))
DEMO_FILE = Path(__file__).parent.parent / "data" / "store.json"


@st.cache_resource
def main_database():
    return Database(os.getenv("SHIFTFIX_DB", "shiftfix.db"))


def now():
    return datetime.now(IST)


def demo_store():
    store = Store.load(DEMO_FILE)
    store.today = DAYS[now().weekday()]
    return store


def start_demo():
    db = Database(":memory:")
    shop_id = db.create_shop(new_shop(demo_store(), now().date()), "demo", "demo-password")
    st.session_state.db = db
    st.session_state.user = {"username": "demo", "shop_id": shop_id, "role": "manager", "emp_id": None}
    st.session_state.demo = True


def log_in(user):
    st.session_state.db = main_database()
    st.session_state.user = user
    st.session_state.demo = False


def log_out():
    st.session_state.clear()


def load_shop():
    db, shop_id = st.session_state.db, st.session_state.user["shop_id"]
    shop, version = db.load_shop(shop_id)
    if roll_forward(shop, now().date()):
        version = db.save_shop(shop_id, shop, version)

    demo_day = st.session_state.get("clock", "Real date")
    real = demo_day == "Real date"
    shop.this_week.today = DAYS[now().weekday()] if real else demo_day
    shop.this_week.now_hour = now().hour if real else None
    return shop, version


def audit(action, detail=""):
    user = st.session_state.user
    st.session_state.db.audit(user["shop_id"], user["username"], action, detail)


def count(kind, value=1, detail=""):
    user = st.session_state.user
    st.session_state.db.event(user["shop_id"], user["username"], kind, value, detail)


def answer_offer(offer, accepted):
    db, user = st.session_state.db, st.session_state.user
    own_id = user["emp_id"] if user["role"] == "staff" else None
    status = "accepted" if accepted else "declined"
    if not db.reply_offer(user["shop_id"], offer["id"], status, user["username"], own_id):
        return
    audit(f"shift {status}", f"{offer['emp_id']} {offer['day']} {offer['shift']}")
    if accepted and offer["kind"] == "call_in":
        db.add_cover(user["shop_id"], offer["emp_id"], offer["week_start"])
