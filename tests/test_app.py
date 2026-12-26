import json

import pytest
from streamlit.testing.v1 import AppTest

import shiftfix.llm as llm
from shiftfix.bot import BotAnswer


def press(app, label):
    button = next(b for b in app.button if b.label == label)
    return button.click().run()


def page(app):
    parts = [app.markdown, app.success, app.error, app.warning, app.info, app.caption, app.subheader]
    return "\n".join(str(item.value) for part in parts for item in part)


@pytest.fixture
def app(monkeypatch, tmp_path):
    for name in ("GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHIFTFIX_DB", str(tmp_path / "test.db"))
    import streamlit as st
    st.cache_resource.clear()
    test = AppTest.from_file("../app.py", default_timeout=60)
    test.run()
    assert not test.exception
    return test


def open_demo(app, answers=None, monkeypatch=None):
    if answers is not None:
        class Fake:
            model = "fake"

            def chat(self, messages, schema=None):
                return json.dumps(answers.pop(0))
        monkeypatch.setenv("GROQ_API_KEY", "test")
        import screens.manager as manager
        monkeypatch.setattr(manager, "SafeClient", Fake)
        monkeypatch.setattr(llm, "ANSWERS", {})
    press(app, "Open the demo")
    app.sidebar.selectbox[0].set_value("Wed").run()
    assert not app.exception
    return app


def say(app, text):
    app.text_area[0].set_value(text)
    return press(app, "Send")


def test_example_confirm_apply_and_staff_reply(app):
    open_demo(app)
    press(app, "Sick tomorrow")
    assert "Did I understand you?" in page(app) and "Priya unavailable Thu" in page(app)
    press(app, "Yes, find a fix")
    assert "Fixed for this week: 2 changes" in page(app)
    press(app, "Apply these changes")
    assert not app.exception and "Rohan: Thu 17–21" in page(app)
    press(app, "Said no")
    assert "said no" in page(app)
    press(app, "Find another fix")
    assert not app.exception and "Fixed for this week" in page(app)
    press(app, "Apply these changes")
    db, user = app.session_state.db, app.session_state.user
    shop, _ = db.load_shop(user["shop_id"])
    assert shop.this_week.roster["E11"]["Thu"] is None and shop.this_week.roster["E01"]["Thu"] is None
    assert db.offers(user["shop_id"], "declined") == []


def test_impossible_request_offers_choices(app):
    open_demo(app)
    press(app, "Close Fri, open Sat")
    press(app, "Yes, find a fix")
    assert "without breaking a rule" in page(app) and "11h rest" in page(app)
    press(app, "Approve: Skip: Put Vikram on Sat Morning (08–16)")
    assert not app.exception


def test_conversation_and_correction(app, monkeypatch):
    absent = lambda name: {"requests": [{"kind": "absence", "employee": name, "days": ["Thu"], "reason": "sick"}]}
    open_demo(app, [absent("Mohan"), absent("Rahul")], monkeypatch)
    next(c for c in app.checkbox if c.label.startswith("Save messages")).set_value(True).run()
    say(app, "Mohan kal nahi aayega")
    assert "Did you mean Rohan?" in page(app)
    say(app, "haa")
    assert "Rohan unavailable Thu" in page(app)
    press(app, "No, that's wrong")
    assert "What should I change?" in page(app)
    say(app, "I meant Rahul")
    press(app, "Yes, find a fix")
    assert not app.exception and "Fixed for this week" in page(app)
    saved = app.session_state.db.corrections(app.session_state.user["shop_id"])
    text = json.dumps(saved)
    assert len(saved) == 1 and "PERSON_" in text
    assert not any(word in text for word in ("Rahul", "Rohan", "Mohan", "sick"))


def test_ramesh_then_rahul(app, monkeypatch):
    ramesh = {"requests": [{"kind": "absence", "employee": "ramesh", "days": ["Thu"]}]}
    open_demo(app, [ramesh], monkeypatch)
    say(app, "ramesh kal nahi ayega")
    assert "know anyone called" in page(app)
    say(app, "rahul")
    assert "Rahul unavailable Thu" in page(app)


def test_day_first_then_name(app, monkeypatch):
    for days in (["Thu"], ["Thu", "Fri"]):
        ramesh = {"requests": [{"kind": "absence", "employee": "Ramesh", "days": [day]} for day in days]}
        open_demo(app, [{"requests": [], "clarification": "Which day?"}, ramesh], monkeypatch)
        say(app, "ramesh nahi ayega")
        say(app, "kal")
        assert page(app).count("know anyone called") == 1
        say(app, "rahul")
        for day in days:
            assert f"Rahul unavailable {day}" in page(app)
        press(app, "Log out")


def test_person_leaving_plans_both_weeks(app, monkeypatch):
    answer = {"requests": [{"kind": "absence", "employee": "Ananya", "days": ["Wed"], "permanent": True}]}
    open_demo(app, [answer], monkeypatch)
    say(app, "Ananya has left")
    press(app, "Yes, find a fix")
    label = next(b.label for b in app.button if b.label.startswith(("Apply these", "Approve")))
    press(app, label)
    assert "about next week" in page(app) and not app.exception
    label = next(b.label for b in app.button if b.label.startswith(("Apply these", "Approve")))
    press(app, label)
    shop, _ = app.session_state.db.load_shop(app.session_state.user["shop_id"])
    assert not any(shop.next_week.roster["E10"].values())
    assert not any(shop.this_week.roster["E10"][day] for day in ("Wed", "Thu", "Fri", "Sat", "Sun"))


def test_ai_failure_is_shown_not_crashed(app, monkeypatch):
    open_demo(app, [{"nonsense": 1, "requests": "x"}, {"requests": "y"}], monkeypatch)
    say(app, "hello")
    assert not app.exception and "couldn't read that message" in page(app)


def test_staff_login_sees_only_their_shifts(app):
    from shiftfix.requests import Absence
    from shiftfix.shop import new_shop
    from shiftfix.solver import repair
    import screens.common as common

    db = common.main_database()
    store = common.demo_store()
    store.today = "Mon"
    shop = new_shop(store, common.now().date())
    shop_id = db.create_shop(shop, "boss", "boss-password")
    db.add_user(shop_id, "rohan", "rohan-password", "staff", "E11")
    plan = repair(shop.this_week, [Absence(employee="E01", days=["Sun"])])
    change = plan.changes[0]
    change.emp, change.day, change.old, change.new = "E11", "Thu", None, "P"
    db.add_offers(shop_id, shop.week_start, [change])

    app.text_input[0].set_value("rohan")
    app.text_input[1].set_value("rohan-password")
    press(app, "Log in")
    assert "Hi Rohan" in page(app) and "Can you work this?" in page(app)
    assert not any(b.label in ("Send", "Save team") for b in app.button)
    press(app, "Yes, I can")
    assert db.offers(shop_id, "accepted")[0]["replied_by"] == "rohan"
    assert db.load_shop(shop_id)[0].this_week.covers_this_week == {"E11": 1}


def test_second_manager_change_is_not_overwritten(app):
    open_demo(app)
    press(app, "Sick tomorrow")
    press(app, "Yes, find a fix")
    db, user = app.session_state.db, app.session_state.user
    shop, version = db.load_shop(user["shop_id"])
    shop.this_week.city = "Changed by someone else"
    db.save_shop(user["shop_id"], shop, version)
    press(app, "Apply these changes")
    assert "Someone else changed this shop" in page(app)
    saved, _ = db.load_shop(user["shop_id"])
    assert saved.this_week.city == "Changed by someone else" and saved.this_week.roster["E01"]["Thu"] == "P"


def test_bot_explains_its_limits_and_answers(app, monkeypatch):
    open_demo(app, [], monkeypatch)
    assert "I can't change the roster" in page(app)
    answer = BotAnswer(text="Nobody is doing overtime.", steps=[("show_hours", {})])
    monkeypatch.setattr("screens.manager.ask_bot", lambda question, shop, client: answer)
    next(box for box in app.text_input if box.label == "Your question").set_value("overtime?")
    press(app, "Ask")
    assert "Nobody is doing overtime." in page(app) and "Looked up: show hours" in page(app)
