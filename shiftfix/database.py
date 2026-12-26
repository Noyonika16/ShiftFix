import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import statistics
import threading
from datetime import datetime, timedelta, timezone

from .shop import Shop

TABLES = """
CREATE TABLE IF NOT EXISTS shops (id INTEGER PRIMARY KEY, data TEXT, version INTEGER);
CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, shop_id INTEGER, role TEXT, emp_id TEXT,
                                  salt TEXT, password TEXT);
CREATE TABLE IF NOT EXISTS offers (id INTEGER PRIMARY KEY, shop_id INTEGER, week_start TEXT, emp_id TEXT, day TEXT,
                                   shift TEXT, old_shift TEXT, kind TEXT, status TEXT, created TEXT, replied_by TEXT);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, shop_id INTEGER, at TEXT, who TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, shop_id INTEGER, at TEXT, who TEXT, kind TEXT,
                                   value REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS corrections (id INTEGER PRIMARY KEY, shop_id INTEGER, at TEXT, message TEXT,
                                        first_answer TEXT, final_answer TEXT);
"""


class ChangedByOther(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


class Database:
    def __init__(self, path="shiftfix.db"):
        self.lock = threading.RLock()
        self.link = sqlite3.connect(path, check_same_thread=False)
        self.link.row_factory = sqlite3.Row
        self.link.executescript(TABLES)

    def write(self, sql, values=()):
        with self.lock, self.link:
            return self.link.execute(sql, values)

    def read(self, sql, values=()):
        with self.lock:
            return [dict(row) for row in self.link.execute(sql, values).fetchall()]

    def create_shop(self, shop, username, password):
        with self.lock:
            self.check_new_user(username, password)
            shop_id = self.write("INSERT INTO shops (data, version) VALUES (?, 1)",
                                  (shop.model_dump_json(),)).lastrowid
            self.add_user(shop_id, username, password, "manager")
        self.audit(shop_id, username, "created shop", shop.this_week.name)
        return shop_id

    def load_shop(self, shop_id):
        row = self.read("SELECT data, version FROM shops WHERE id = ?", (shop_id,))[0]
        return Shop.model_validate_json(row["data"]), row["version"]

    def save_shop(self, shop_id, shop, version):
        done = self.write("UPDATE shops SET data = ?, version = version + 1 WHERE id = ? AND version = ?",
                           (shop.model_dump_json(), shop_id, version))
        if done.rowcount == 0:
            raise ChangedByOther("Someone else changed this shop while you were working. "
                                 "I've loaded their version; please try again.")
        return version + 1

    def add_cover(self, shop_id, emp_id, week_start):
        for _ in range(5):
            shop, version = self.load_shop(shop_id)
            store = shop.this_week if week_start == shop.week_start else shop.next_week
            store.covers_this_week[emp_id] = store.covers_this_week.get(emp_id, 0) + 1
            try:
                return self.save_shop(shop_id, shop, version)
            except ChangedByOther:
                continue

    def check_new_user(self, username, password):
        if not username.strip():
            raise ValueError("Please choose a username.")
        if len(password) < 8:
            raise ValueError("Please use a password of at least 8 characters.")
        if self.read("SELECT 1 FROM users WHERE username = ?", (username.strip().lower(),)):
            raise ValueError("That username is taken.")

    def add_user(self, shop_id, username, password, role, emp_id=None):
        self.check_new_user(username, password)
        salt = secrets.token_hex(16)
        self.write("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)",
                    (username.strip().lower(), shop_id, role, emp_id, salt, hash_password(password, salt)))

    def login(self, username, password):
        username = username.strip().lower()
        if self.count_recent("login_failed", username, minutes=10) >= 5:
            raise ValueError("Too many wrong passwords. Try again in 10 minutes.")
        rows = self.read("SELECT * FROM users WHERE username = ?", (username,))
        salt = rows[0]["salt"] if rows else "00" * 16
        given = hash_password(password, salt)
        if rows and hmac.compare_digest(given, rows[0]["password"]):
            return {key: rows[0][key] for key in ("username", "shop_id", "role", "emp_id")}
        self.event(None, username, "login_failed")
        return None

    def users(self, shop_id):
        return self.read("SELECT username, role, emp_id FROM users WHERE shop_id = ? ORDER BY role, username", (shop_id,))

    def remove_staff_logins(self, shop_id):
        self.write("DELETE FROM users WHERE shop_id = ? AND role = 'staff'", (shop_id,))
        self.write("UPDATE offers SET status = 'replaced' WHERE shop_id = ? AND status IN ('waiting', 'declined')", (shop_id,))

    def add_offers(self, shop_id, week_start, changes):
        for change in changes:
            self.write("UPDATE offers SET status = 'replaced' WHERE shop_id = ? AND week_start = ? AND emp_id = ? "
                        "AND day = ? AND status IN ('waiting', 'accepted', 'declined')",
                        (shop_id, week_start, change.emp, change.day))
            if change.kind in ("call_in", "move"):
                self.write("INSERT INTO offers (shop_id, week_start, emp_id, day, shift, old_shift, kind, status, "
                            "created) VALUES (?, ?, ?, ?, ?, ?, ?, 'waiting', ?)",
                            (shop_id, week_start, change.emp, change.day, change.new, change.old, change.kind, now()))

    def offers(self, shop_id, status=None, emp_id=None):
        sql, values = "SELECT * FROM offers WHERE shop_id = ?", [shop_id]
        if status:
            sql, values = sql + " AND status = ?", values + [status]
        if emp_id:
            sql, values = sql + " AND emp_id = ?", values + [emp_id]
        return self.read(sql + " ORDER BY id", values)

    def reply_offer(self, shop_id, offer_id, status, who, emp_id=None):
        sql = "UPDATE offers SET status = ?, replied_by = ? WHERE id = ? AND shop_id = ? AND status = 'waiting'"
        values = [status, who, offer_id, shop_id]
        if emp_id:
            sql, values = sql + " AND emp_id = ?", values + [emp_id]
        return self.write(sql, values).rowcount == 1

    def audit(self, shop_id, who, action, detail=""):
        self.write("INSERT INTO audit (shop_id, at, who, action, detail) VALUES (?, ?, ?, ?, ?)",
                    (shop_id, now(), who, action, detail))

    def audit_rows(self, shop_id, limit=200):
        return self.read("SELECT at, who, action, detail FROM audit WHERE shop_id = ? ORDER BY id DESC LIMIT ?",
                          (shop_id, limit))

    def event(self, shop_id, who, kind, value=1, detail=""):
        self.write("INSERT INTO events (shop_id, at, who, kind, value, detail) VALUES (?, ?, ?, ?, ?, ?)",
                    (shop_id, now(), who, kind, value, detail))

    def count_recent(self, kind, who, minutes):
        since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        return self.read("SELECT COUNT(*) AS n FROM events WHERE kind = ? AND who = ? AND at >= ?",
                          (kind, who, since))[0]["n"]

    def event_rows(self, shop_id):
        return self.read("SELECT at, kind, value, detail FROM events WHERE shop_id = ? ORDER BY id", (shop_id,))

    def add_correction(self, shop_id, message, first_answer, final_answer):
        self.write("INSERT INTO corrections (shop_id, at, message, first_answer, final_answer) VALUES (?, ?, ?, ?, ?)",
                    (shop_id, now(), message, json.dumps(first_answer), json.dumps(final_answer)))

    def corrections(self, shop_id):
        return self.read("SELECT at, message, first_answer, final_answer FROM corrections WHERE shop_id = ?", (shop_id,))


def health_numbers(events, offers):
    count = {}
    values = {}
    for event in events:
        count[event["kind"]] = count.get(event["kind"], 0) + 1
        values.setdefault(event["kind"], []).append(event["value"])

    def number(kind):
        return count.get(kind, 0)

    def share(part, whole):
        return f"{part}/{whole}" if whole else "–"

    def middle(kind):
        return f"{statistics.median(values[kind]):.0f} ms" if kind in values else "–"

    messages = number("message")
    confirmed, rejected = number("confirmed"), number("misunderstood")
    fixes, impossible = number("fixed"), number("impossible")
    replies = [offer["status"] for offer in offers if offer["replied_by"]]
    return {
        "Messages read": messages,
        "AI needed a second try": share(number("retry"), messages),
        "App asked a question": share(number("question"), messages),
        "App misunderstood (manager said so)": share(rejected, confirmed + rejected),
        "Couldn't do it at all": share(number("unsupported"), messages),
        "No legal fix": share(impossible, fixes + impossible),
        "Plans the manager applied": share(number("applied"), fixes + impossible),
        "Staff who said no": share(replies.count("declined"), len(replies)),
        "Reading time (middle)": middle("read_ms"),
        "Solving time (middle)": middle("solve_ms"),
        "Safety check failures (must be 0)": number("checker_failed"),
    }


def hide_names(text, names):
    for number, name in enumerate(names, start=1):
        for word in sorted(set(name.split()) | {name}, key=len, reverse=True):
            if len(word) > 1:
                text = re.sub(rf"\b{re.escape(word)}\b", f"PERSON_{number}", text, flags=re.I)
    return text
