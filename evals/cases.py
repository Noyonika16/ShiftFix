from dataclasses import dataclass
from pathlib import Path

from shiftfix.domain import Store
from shiftfix.requests import ParsedMessage, ground
from shiftfix.shop import new_shop

from .messages import DEV, HOLDOUT

DATA = Path(__file__).parent.parent / "data"
STORES = {"A": Store.load(DATA / "store.json"), "B": Store.load(DATA / "store_b.json")}


@dataclass
class Case:
    id: str
    shop_name: str
    today: str
    lang: str
    message: str
    requests: list
    expected: str
    has_unsupported: bool

    def shop(self):
        store = STORES[self.shop_name].model_copy(deep=True)
        store.today = self.today
        return new_shop(store)

    def correct_answer(self):
        return ParsedMessage.model_validate({"requests": self.requests})

    def correct_requests(self, shop):
        requests, issues, _ = ground(self.correct_answer(), shop.this_week, shop.next_week)
        return [] if issues else requests

    def to_solve(self):
        shop = self.shop()
        requests = self.correct_requests(shop)
        this_week = [request for request in requests if request.week == "this"]
        if this_week:
            return shop.this_week, this_week
        return shop.next_week, requests


def load_cases(rows, letter):
    cases = []
    for number, (shop, today, lang, message, requests, expected) in enumerate(rows, start=1):
        cases.append(Case(f"{letter}{number:02d}", shop, today, lang, message, requests, expected.split("+")[0],
                          "unsupported" in expected))
    return cases


def get_cases(name):
    dev, holdout = load_cases(DEV, "c"), load_cases(HOLDOUT, "h")
    return {"dev": dev, "holdout": holdout, "all": dev + holdout}[name]
