"""Source of truth for the eval set. `python -m evals.cases_src` writes evals/cases.jsonl,
labelling each case's expected outcome by solving the GOLD constraints with CP-SAT
(INFEASIBLE from CP-SAT is a proof, not a guess).

Gold parses were written by hand. Today is Wednesday: kal = Thu, parso = Fri.
"""
import json
from pathlib import Path

A = lambda emp, days, s=None, e=None: {"kind": "absence", "employee": emp, "days": days, "start_hour": s, "end_hour": e}
S = lambda day, s, e, extra=None, min_total=None: {"kind": "staffing", "day": day, "start_hour": s, "end_hour": e,
                                                    "extra": extra, "min_total": min_total}
G = lambda emp, day, shift: {"kind": "assign", "employee": emp, "day": day, "shift": shift}
LATE = lambda emp, day, frm=None, hrs=None: {"kind": "late_arrival", "employee": emp, "day": day,
                                              "available_from": frm, "hours_late": hrs}
EARLY = lambda emp, day, until=None, hrs=None: {"kind": "early_leave", "employee": emp, "day": day,
                                                "available_until": until, "hours_early": hrs}

CASES = [
    # --- single absences
    ("en", "Priya called in sick, she can't come tomorrow.", [A("Priya", ["Thu"])]),
    ("hinglish", "Rahul ki tabiyat kharab hai kal", [A("Rahul", ["Thu"])]),
    ("messy", "amit wont come fri, family emergency", [A("Amit", ["Fri"])]),
    ("hinglish", "Sneha ki shaadi hai Saturday ko, chutti chahiye", [A("Sneha", ["Sat"])]),
    ("en", "Karan has exams on Friday and Saturday, please give him both days off", [A("Karan", ["Fri", "Sat"])]),
    ("hinglish", "Neha parso sirf 2 baje ke baad aa sakti hai", [LATE("Neha", "Fri", frm=14)]),
    ("en", "Arjun needs to leave by 6pm on Sunday", [EARLY("Arjun", "Sun", until=18)]),
    ("messy", "Priyaa nahi aa payegi friday ko", [A("Priya", ["Fri"])]),
    ("hinglish", "Good morning sir! Bas ek update: Vikram aaj se Friday tak leave pe hai", [A("Vikram", ["Wed", "Thu", "Fri"])]),
    ("hinglish", "Amit aur Arjun dono Sunday off chahte hain", [A("Amit", ["Sun"]), A("Arjun", ["Sun"])]),
    # --- staffing
    ("hinglish", "Saturday shaam 5 se 9 ek banda extra chahiye", [S("Sat", 17, 21, extra=1)]),
    ("en", "We need at least 6 people on Sunday between 6 and 9 pm", [S("Sun", 18, 21, min_total=6)]),
    ("hinglish", "Friday ko dopahar mein 1 extra log chahiye, delivery aa rahi hai", [S("Fri", 12, 16, extra=1)]),
    ("en", "Sunday morning is dead, we can do with one person less from 8 to 11", [S("Sun", 8, 11, extra=-1)]),
    # --- explicit assignments
    ("en", "Put Rohan on Thursday morning shift", [G("Rohan", "Thu", "M")]),
    ("hinglish", "Ananya ko Sunday closing shift de do", [G("Ananya", "Sun", "E")]),
    # --- combos
    ("hinglish", "Priya kal nahi aayegi aur Saturday shaam 5 se 9 2 log extra chahiye",
     [A("Priya", ["Thu"]), S("Sat", 17, 21, extra=2)]),
    ("en", "Neha is on leave Thursday. Also keep at least 5 people on Friday 7 to 9 pm",
     [A("Neha", ["Thu"]), S("Fri", 19, 21, min_total=5)]),
    # --- impossible without breaking something
    ("en", "Rahul is on leave tomorrow. Sale weekend: Sat and Sun evening 5-9 we need 2 extra people each day",
     [A("Rahul", ["Thu"]), S("Sat", 17, 21, extra=2), S("Sun", 17, 21, extra=2)]),
    ("en", "Make Vikram close on Thursday and open Friday morning", [G("Vikram", "Thu", "E"), G("Vikram", "Fri", "M")]),
    ("hinglish", "Rohan ko Sunday subah bhi bula lo", [G("Rohan", "Sun", "M")]),
    ("hinglish", "Fatima ko Thursday evening pe daal do", [G("Fatima", "Thu", "E")]),
    ("hinglish", "Rahul aur Sneha dono Saturday nahi aayenge, aur Saturday shaam 5-9 2 log extra chahiye",
     [A("Rahul", ["Sat"]), A("Sneha", ["Sat"]), S("Sat", 17, 21, extra=2)]),
    ("hinglish", "Arjun ne job chhod di, aaj se nahi aayega",
     [{"kind": "absence", "employee": "Arjun", "days": ["Wed"], "start_hour": None, "end_hour": None, "permanent": True}]),
    # --- late / early is NOT an absence (regression: "4 baje ke baad" once removed a whole shift)
    ("hinglish", "Vikram kal 4 baje ke baad aayega", [LATE("Vikram", "Thu", frm=16)]),
    ("en", "Vikram will be one hour late tomorrow", [LATE("Vikram", "Thu", hrs=1)]),
    ("en", "Rahul has to leave at 6 PM on Saturday", [EARLY("Rahul", "Sat", until=18)]),
    # --- must ask, not guess
    ("hinglish", "Ramesh kal nahi aayega", [A("Ramesh", ["Thu"])]),
    ("hinglish", "staff kam pad raha hai, kuch karo", []),
]


def build():
    from shiftfix.agent import run
    from shiftfix.domain import Store
    from shiftfix.requests import ParsedMessage

    store = Store.load(Path(__file__).parent.parent / "data" / "store.json")
    out = []
    for i, (lang, msg, reqs) in enumerate(CASES, 1):
        gold = {"requests": reqs, "clarification": None if reqs else "needs clarification"}
        r = run(msg, store, parsed_override=ParsedMessage.model_validate(gold))
        out.append({"id": f"c{i:02d}", "lang": lang, "message": msg, "gold": gold, "expected": r.status})
        print(f"c{i:02d} {r.status:<10} {msg}")
    path = Path(__file__).parent / "cases.jsonl"
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in out), encoding="utf-8")
    print(f"wrote {len(out)} cases to {path}")


if __name__ == "__main__":
    build()
