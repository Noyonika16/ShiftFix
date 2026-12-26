import os

import streamlit as st
from dotenv import load_dotenv

from screens import look, manager, staff
from screens.common import demo_store, load_shop, log_in, main_database, now, start_demo
from shiftfix.domain import DAYS
from shiftfix.pipeline import run_update
from shiftfix.roster_file import read_roster_file, write_roster_file
from shiftfix.shop import new_shop

SETTINGS = ("GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_REASONING_EFFORT",
            "LLM_BASE_URL", "LLM_API_KEY", "SHIFTFIX_DB")


def load_settings():
    load_dotenv()
    try:
        for name in SETTINGS:
            if name in st.secrets and not os.getenv(name):
                os.environ[name] = str(st.secrets[name])
    except Exception:
        pass


def welcome():
    st.markdown("<div class='band'><div><div class='mark'>ShiftFix</div><p>When someone can't come to work, "
                "send one message. Get a legal roster back, with the reasons.</p></div></div>", unsafe_allow_html=True)
    st.write("")
    demo, login, sign_up = st.tabs(["Try the demo", "Log in", "Set up my shop"])

    with demo:
        st.write("Uses a made-up shop with 12 staff. Nothing you do is saved.")
        if st.button("Open the demo", type="primary"):
            start_demo()
            st.rerun()

    with login:
        with st.form("login"):
            username = st.text_input("Username")
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Log in", type="primary"):
                check_login(username, password)

    with sign_up:
        st.write("Upload your current roster as Excel or CSV: one row per person, one column per day.")
        st.download_button("Download an example file", write_roster_file(demo_store()), "roster-example.xlsx")
        with st.form("sign_up"):
            shop_name = st.text_input("Shop name")
            username = st.text_input("Choose a username")
            password = st.text_input("Choose a password (8 or more characters)", type="password")
            file = st.file_uploader("Your roster", type=["xlsx", "csv"])
            if st.form_submit_button("Create my shop", type="primary"):
                create_shop(shop_name, username, password, file)


def check_login(username, password):
    try:
        user = main_database().login(username, password)
    except ValueError as error:
        st.error(str(error))
        return
    if user is None:
        st.error("Wrong username or password.")
        return
    log_in(user)
    st.rerun()


def create_shop(shop_name, username, password, file):
    if not shop_name.strip() or file is None:
        st.error("I need a shop name and a roster file.")
        return
    store, errors, notes = read_roster_file(file.getvalue(), file.name)
    if errors:
        for error in errors[:15]:
            st.error(error)
        return
    store.name = shop_name.strip()[:80]
    store.today = DAYS[now().weekday()]
    db = main_database()
    try:
        db.create_shop(new_shop(store, now().date()), username, password)
    except ValueError as error:
        st.error(str(error))
        return
    log_in(db.login(username, password))
    st.session_state.flash = ["Your shop is ready."] + notes + first_fix()
    st.rerun()


def first_fix():
    shop, version = load_shop()
    result = run_update(shop.this_week, [], "Your uploaded roster")
    if result.status == "ok" and not result.repair.changes:
        return []
    ss = st.session_state
    ss.result, ss.week, ss.plan_version = result, "this", version
    return ["Your roster breaks some rules from today on. Here is the smallest fix. Nothing changes until you apply it."]


st.set_page_config(page_title="ShiftFix: roster repair", page_icon="🗓️", layout="wide",
                   initial_sidebar_state="collapsed")
load_settings()
st.markdown(look.CSS, unsafe_allow_html=True)
user = st.session_state.get("user")
if user is None:
    welcome()
elif user["role"] == "staff":
    staff.show()
else:
    manager.show()
