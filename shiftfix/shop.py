from datetime import date, timedelta

from pydantic import BaseModel

from .checker import check
from .domain import DAYS, Store
from .requests import Absence, Request, merge_accepted
from .solver import repair


class Shop(BaseModel):
    this_week: Store
    next_week: Store
    accepted_this: list[Request] = []
    accepted_next: list[Request] = []
    usual_roster: dict
    week_start: str
    past_covers: list[dict[str, int]] = []

    def store(self, week):
        return self.this_week if week == "this" else self.next_week

    def accepted(self, week):
        return self.accepted_this if week == "this" else self.accepted_next

    def set_accepted(self, week, requests):
        if week == "this":
            self.accepted_this = requests
        else:
            self.accepted_next = requests


def monday_of(day):
    return day - timedelta(days=day.weekday())


def new_shop(store, today=None):
    today = today or date.today()
    week_start = monday_of(today).isoformat()
    shop = Shop(this_week=store, next_week=store.model_copy(deep=True),
                usual_roster=store.model_copy(deep=True).roster, week_start=week_start,
                past_covers=[dict(store.cover_history)])
    shop.next_week = plan_next_week(shop)
    link_weeks(shop)
    return shop


def plan_next_week(shop):
    store = shop.this_week.model_copy(deep=True)
    store.today = "Mon"
    store.now_hour = None
    store.overtime_approved = {}
    store.shortfall_approved = {}
    store.covers_this_week = {}
    store.next_monday = {}
    store.last_week_sunday = {e.id: shop.this_week.roster[e.id]["Sun"] for e in store.employees}
    empty_week = {day: None for day in DAYS}
    store.roster = {e.id: dict(shop.usual_roster.get(e.id, empty_week)) for e in store.employees}

    if check(store, store.roster, shop.accepted_next):
        result = repair(store, shop.accepted_next, explain=False)
        if result.status == "ok":
            store.roster = result.roster
    return store


def link_weeks(shop):
    this, following = shop.this_week, shop.next_week
    following.employees = [e.model_copy(deep=True) for e in this.employees]
    following.rules = this.rules.model_copy(deep=True)
    following.fairness = this.fairness
    following.name, following.city, following.simulated = this.name, this.city, this.simulated
    for employee in this.employees:
        for roster in (following.roster, shop.usual_roster):
            roster.setdefault(employee.id, {day: None for day in DAYS})

    following.last_week_sunday = {e.id: this.roster[e.id]["Sun"] for e in this.employees}
    this.next_monday = {e.id: following.roster[e.id]["Mon"] for e in this.employees}
    following.cover_history = {e.id: this.burden(e.id) for e in this.employees}


def roll_forward(shop, today):
    moved = False
    while monday_of(today).isoformat() > shop.week_start:
        shop.past_covers = (shop.past_covers + [dict(shop.this_week.covers_this_week)])[-4:]
        shop.this_week = shop.next_week
        shop.accepted_this = [r.model_copy(update={"week": "this"}) for r in shop.accepted_next]
        gone = [r for r in shop.accepted_this if isinstance(r, Absence) and r.permanent]
        shop.accepted_next = [r.model_copy(update={"week": "next", "days": list(DAYS)}) for r in gone]

        totals = {}
        for week in shop.past_covers:
            for emp_id, count in week.items():
                totals[emp_id] = totals.get(emp_id, 0) + count
        shop.this_week.cover_history = totals
        shop.this_week.covers_this_week = {}
        shop.week_start = (date.fromisoformat(shop.week_start) + timedelta(days=7)).isoformat()
        shop.next_week = plan_next_week(shop)
        link_weeks(shop)
        moved = True
    return moved


def split_by_week(requests):
    this = [r for r in requests if r.week == "this"]
    following = [r for r in requests if r.week == "next"]
    for request in this:
        if isinstance(request, Absence) and request.permanent:
            following.append(request.model_copy(update={"week": "next", "days": list(DAYS)}))
    return this, following


def apply_plan(shop, week, roster, requests, approvals=None):
    store = shop.store(week)
    store.roster = roster
    if approvals:
        for emp_id, hours in approvals.overtime.items():
            store.overtime_approved[emp_id] = store.overtime_approved.get(emp_id, 0) + hours
        for key, people in approvals.shortfall.items():
            store.shortfall_approved[key] = store.shortfall_approved.get(key, 0) + people
    shop.set_accepted(week, merge_accepted([], requests))
    link_weeks(shop)
