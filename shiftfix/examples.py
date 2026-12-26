from .domain import DAY_NAMES, DAYS, shift_span
from .requests import ParsedMessage


def make_examples(store):
    days_left = DAYS[DAYS.index(store.today) + 1:]
    if not days_left:
        return []
    tomorrow = days_left[0]
    working = [e for e in store.employees if store.roster[e.id].get(tomorrow)]
    examples = []

    def add(label, message, requests):
        examples.append({"label": label, "message": message, "answer": {"requests": requests}})

    def rush(day, reason):
        return {"kind": "staffing", "day": day, "start_hour": 17, "end_hour": 21, "extra": 2, "reason": reason}

    def assign(name, day, shift, reason):
        return {"kind": "assign", "employee": name, "day": day, "shift": shift, "reason": reason}

    if working:
        sick = min(working, key=lambda e: (not e.pos, e.contract != "FT", e.id)).name.split()[0]
        absence = {"kind": "absence", "employee": sick, "days": [tomorrow], "reason": "sick"}
        add("Sick tomorrow", f"{sick} ki tabiyat kharab hai, kal nahi aa payegi", [absence])

        weekend = [day for day in ("Sat", "Sun") if day in days_left]
        if weekend:
            add("Sick + rush", f"{sick} kal nahi aayegi, tabiyat kharab hai. Aur {DAY_NAMES[weekend[0]]} shaam 5 se 9 "
                "rush hoga, 2 log extra chahiye", [absence, rush(weekend[0], "rush")])
            days = " aur ".join(DAY_NAMES[day] for day in weekend) + (" dono din" if len(weekend) == 2 else "")
            add("Weekend sale", f"{sick} kal chutti pe hai. Weekend pe sale hai, {days} shaam 5 se 9 do log extra "
                "chahiye", [{**absence, "reason": "leave"}] + [rush(day, "sale") for day in weekend])

    late_people = []
    for employee in working:
        start, end = shift_span(store.roster[employee.id][tomorrow])
        if start >= 11 and end - start >= 5:
            late_people.append((not employee.name.startswith("Vikram"), employee.id, employee.name.split()[0], start + 1))
    if late_people:
        _, _, name, hour = min(late_people)
        add("Late tomorrow", f"{name} kal {hour - 12 if hour > 12 else hour} baje ke baad aayega",
            [{"kind": "late_arrival", "employee": name, "day": tomorrow, "available_from": hour}])

    keyholders = [e.name.split()[0] for e in store.employees if e.keyholder]
    if keyholders and len(days_left) >= 2:
        name = "Vikram" if "Vikram" in keyholders else keyholders[0]
        first = "Fri" if "Fri" in days_left else days_left[0]
        second = DAYS[DAYS.index(first) + 1]
        add(f"Close {first}, open {second}", f"{name} ko {DAY_NAMES[first]} raat close karwa do, aur "
            f"{DAY_NAMES[second]} subah store bhi wahi kholega",
            [assign(name, first, "E", "close"), assign(name, second, "M", "open")])
    return examples


def ready_answer(message, store):
    for example in make_examples(store):
        if example["message"] == message.strip():
            return ParsedMessage.model_validate(example["answer"])
    return None
