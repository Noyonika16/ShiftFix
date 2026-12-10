"""ShiftFix — Streamlit UI.

Run:  python -m streamlit run app.py
"""
from __future__ import annotations

try:  # optional: load GROQ_API_KEY / OPENROUTER_API_KEY etc. from a local .env
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import html
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st

from shiftfix.agent import run, run_update
from shiftfix.domain import DAY_NAMES, DAYS, HOURS, OPEN_HOUR, SHIFTS, Store, shift_label, staff_on, weekly_hours
from shiftfix.presets import expected_parse, make_presets
from shiftfix.team import apply_demand, apply_team, demand_rows, team_rows
from shiftfix.requests import Absence, required_headcount
from shiftfix.solver import diff

ROOT = Path(__file__).parent
st.set_page_config(page_title="ShiftFix: roster repair agent", page_icon="🗓️", layout="wide",
                   initial_sidebar_state="collapsed")

# Streamlit Cloud / HF secrets -> env (the parser reads env)
try:
    for k in ("GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_REASONING_EFFORT",
              "LLM_BASE_URL", "LLM_API_KEY"):
        if k in st.secrets and not os.getenv(k):
            os.environ[k] = str(st.secrets[k])
except Exception:
    pass

ss = st.session_state


def load_store() -> Store:
    return Store.load(ROOT / "data" / "store.json")


# --------------------------------------------------------------------------- clock
# The store is in Mumbai: use IST (a fixed +05:30 offset, so no timezone database is needed on Windows).
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime.now(IST)
REAL_DAY = DAYS[NOW.weekday()]
WEEK_START = (NOW - timedelta(days=NOW.weekday())).date()
DATES = {d: WEEK_START + timedelta(days=i) for i, d in enumerate(DAYS)}

if "store" not in ss:
    ss.store = load_store()
    ss.standing = []          # absences accepted earlier this week
    ss.result = None
    ss.log = []
    ss.opt = 0
    ss.ver = 0                # bumps to reset the table editors after a save
    ss.clock = "Real date"

store: Store = ss.store
esc = html.escape
EFFECTIVE_DAY = REAL_DAY if ss.get("clock", "Real date") == "Real date" else ss.clock
if store.today != EFFECTIVE_DAY:      # the day moved (midnight, or the demo clock): old results are stale
    store.today = EFFECTIVE_DAY
    ss.result = None
PRESETS = make_presets(store)
if "msg" not in ss:
    ss.msg = next((p["message"] for p in PRESETS if not p["disabled"]), "")

# --------------------------------------------------------------------------- style
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:ital,wght@0,400;0,700;1,400&family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,800&display=swap');
:root{
  --ink:#16213E; --ink-2:#2B3A63; --soft:#5A6478; --mute:#98A1B3; --rule:#DDE2EA;
  --page:#F3F5F9; --paper:#FFFFFF;
  --hl:#FFE45C; --hl-edge:#E7C82E; --pen:#D64933; --stamp:#1E8A5A; --llm:#6D4AFF;
  --M:#3B82C4; --D:#2E9E6B; --E:#7B5CC4; --P:#E08A2E;
  --display:'Bricolage Grotesque', 'Atkinson Hyperlegible', system-ui, sans-serif;
  --body:'Atkinson Hyperlegible', system-ui, -apple-system, 'Segoe UI', sans-serif;
}
.stApp{background:var(--page);}
.stApp p, .stApp li, .stApp label, .stApp textarea, .stApp input, .stApp td, .stApp th,
.stApp button p, .stApp h1, .stApp h2, .stApp h3 {font-family:var(--body);}
.block-container{padding-top:1.4rem; padding-bottom:3rem; max-width:1500px;}

/* ---------- header band */
.band{background:var(--ink); color:#fff; border-radius:14px; padding:2rem 1.8rem 1.3rem; margin-top:.6rem;
      display:flex; justify-content:space-between; align-items:flex-end; gap:2rem; flex-wrap:wrap;}
.band .mark{font-family:var(--display); font-weight:800; font-size:3rem; line-height:1.12; letter-spacing:-.025em;
      display:inline-block; padding:0 .15em; margin-left:-.15em;
      background:linear-gradient(transparent 58%, rgba(255,228,92,.9) 58%, rgba(255,228,92,.9) 88%, transparent 88%);
      color:#fff;}
.band p{color:#C9D1E4; margin:.55rem 0 0; font-size:1.06rem; max-width:52ch; line-height:1.45;}
.band .store{margin-left:auto; text-align:right; font-size:.92rem; color:#C9D1E4; line-height:1.55;}
.band .store b{color:#fff; font-size:1rem;}
.band .sim{display:inline-block; margin-top:.25rem; border:1.5px dashed #8E9AB8; border-radius:5px; padding:0 .45rem; font-size:.78rem; color:#DCE2F0;}
.rules{display:flex; flex-wrap:wrap; gap:.45rem; margin:.8rem 0 1.4rem;}
.rules span{background:var(--paper); border:1px solid var(--rule); border-radius:999px; padding:.28rem .75rem .28rem .6rem;
      font-size:.84rem; color:var(--ink-2); display:inline-flex; align-items:center; gap:.4rem;}
.rules svg{flex:none;}

div.sec{font-family:var(--display); font-weight:800; font-size:1.25rem; color:var(--ink); margin:.1rem 0 .65rem; letter-spacing:-.01em;}
div.sec small{font-family:var(--body); font-weight:400; font-size:.92rem; color:var(--soft); margin-left:.6rem; letter-spacing:0;}

/* ---------- chat thread */
.thread{display:flex; flex-direction:column; gap:.7rem; margin-bottom:.9rem;}
.msg{max-width:92%; border-radius:16px; padding:.75rem 1rem; line-height:1.45; font-size:.98rem; position:relative;}
.msg .who{font-size:.78rem; font-weight:700; margin-bottom:.2rem; display:flex; gap:.5rem; align-items:center;}
.msg p{margin:0;}
.msg.me{align-self:flex-end; background:#DCE8FB; color:var(--ink); border-bottom-right-radius:4px;}
.msg.me .who{color:#3B5B98; justify-content:flex-end;}
.msg.bot{align-self:flex-start; background:var(--paper); color:var(--ink); border:1px solid var(--rule); border-bottom-left-radius:4px;}
.msg.bot .who{color:var(--soft);}
.msg.bot.ok{border-left:5px solid var(--stamp);}
.msg.bot.no{border-left:5px solid var(--pen);}
.msg.bot.ask{border-left:5px solid var(--hl-edge);}
.pill{font-size:.72rem; font-weight:700; border-radius:999px; padding:.05rem .55rem; color:#fff;}
.pill.ok{background:var(--stamp);} .pill.no{background:var(--pen);} .pill.ask{background:#B48A00;}
.msg ul{margin:.45rem 0 0 1.05rem; padding:0;} .msg li{margin:.18rem 0;}
.kpis{display:flex; gap:1rem 1.3rem; margin-top:.7rem; flex-wrap:wrap;}
.kpis div{display:flex; flex-direction:column;}
.kpis b{font-family:var(--display); font-weight:800; font-size:1.55rem; line-height:1; color:var(--ink);}
.kpis span{font-size:.78rem; color:var(--soft); margin-top:.2rem;}
.kpis .good b{color:var(--stamp);}

/* ---------- pipeline */
.pipe{display:flex; align-items:stretch; gap:0; margin:.1rem 0 1rem; flex-wrap:nowrap; overflow-x:auto;}
.node{background:var(--paper); border:1.5px solid var(--rule); border-radius:12px; padding:.55rem .6rem; min-width:92px; max-width:170px; flex:1 1 0;}
.node b{display:block; white-space:nowrap; font-family:var(--display); font-weight:800; font-size:1rem; color:var(--ink);}
.node span{display:block; font-size:.8rem; color:var(--soft); margin-top:.1rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.node em{display:block; font-style:normal; font-size:.74rem; color:var(--mute); margin-top:.25rem; font-variant-numeric:tabular-nums;}
.node.llm{border-color:var(--llm); background:#F3F0FF;} .node.llm b{color:var(--llm);}
.node.done{border-color:#B8C3D6;}
.node.bad{border-color:var(--pen); background:#FDF1EE;} .node.bad b{color:var(--pen);}
.node.idle{opacity:.75;}
.link{align-self:center; width:10px; height:2px; background:#B8C3D6; flex:none;}
.tag{display:inline-block; font-size:.7rem; font-weight:700; border-radius:4px; padding:0 .35rem; margin-left:.3rem; vertical-align:2px;}
.tag.l{background:var(--llm); color:#fff;} .tag.d{background:var(--ink-2); color:#fff;}
.legend-pipe{font-size:.82rem; color:var(--soft); margin:-.4rem 0 1rem;}
ul.reqs{list-style:none; padding:0; margin:.1rem 0 .8rem;}
ul.reqs li{background:var(--paper); border:1px solid var(--rule); border-left:4px solid var(--llm); border-radius:8px;
      padding:.45rem .7rem; margin:.35rem 0; font-size:.94rem; color:var(--ink);}

/* ---------- roster grid */
.sheet{background:var(--paper); border:1px solid var(--rule); border-radius:14px; padding:.6rem .7rem .4rem; overflow-x:auto;
       box-shadow:0 1px 0 rgba(22,33,62,.04);}
table.roster{border-collapse:separate; border-spacing:0; width:100%; min-width:920px; font-size:.9rem; color:var(--ink);}
table.roster th{font-family:var(--display); font-weight:800; font-size:1rem; padding:.55rem .3rem .5rem; text-align:center;
       border-bottom:2px solid var(--ink);}
table.roster th small{display:block; font-family:var(--body); font-weight:400; font-size:.74rem; color:var(--soft);}
table.roster th.past{color:var(--mute);}
table.roster th.today{background:#EEF2F8; border-radius:8px 8px 0 0;}
table.roster td{border-bottom:1px solid #EDF0F5; padding:.3rem .22rem; text-align:center; vertical-align:middle;}
table.roster td.past{opacity:.55;}
table.roster td.today{background:#F6F8FB;}
td.who{text-align:left !important; white-space:nowrap; padding-left:.2rem !important;}
.av{display:inline-flex; width:30px; height:30px; border-radius:50%; align-items:center; justify-content:center;
    font-size:.78rem; font-weight:700; color:#fff; vertical-align:middle; margin-right:.55rem;}
.nm{display:inline-block; vertical-align:middle; line-height:1.15;}
.nm b{font-size:.95rem;} .nm span{display:block; font-size:.73rem; color:var(--soft);}
td.hrs{white-space:nowrap; font-variant-numeric:tabular-nums; font-size:.82rem; color:var(--soft);}
td.hrs b{color:var(--ink); font-size:.92rem;}
.c{display:block; border-radius:6px; padding:.36rem .2rem; font-variant-numeric:tabular-nums; line-height:1.15; white-space:nowrap;
   border-left:3px solid transparent;}
.c.M{background:#EAF2FB; border-left-color:var(--M);} .c.D{background:#E7F5EE; border-left-color:var(--D);}
.c.E{background:#F0EBFA; border-left-color:var(--E);} .c.P{background:#FCF0E3; border-left-color:var(--P);}
.c.X{background:#EEF1F6; border-left:3px dashed var(--ink-2);}
table.roster th:first-child, table.roster td.who{position:sticky; left:0; z-index:2; background:var(--paper);}
table.roster tr.cover td.who{background:var(--paper);}
.c.off{color:#B3BACA;}
.c.abs{color:var(--pen); font-weight:700; font-size:.82rem;}
.c.na{color:#B3BACA; background:repeating-linear-gradient(135deg,#F1F3F7 0 5px,#FFFFFF 5px 10px);}
.c.chg{color:var(--ink); font-weight:700; border-left-color:var(--hl-edge);
   background-color:transparent; background-image:linear-gradient(var(--hl),var(--hl)); background-repeat:no-repeat;
   background-size:100% 100%; box-shadow:inset 0 0 0 1.5px var(--hl-edge);
   animation:swipe .55s cubic-bezier(.2,.7,.2,1) both; animation-delay:calc(var(--i) * 70ms);}
@keyframes swipe{from{background-size:0% 100%;} to{background-size:100% 100%;}}
.c.chg s{display:block; color:var(--pen); font-weight:400; font-size:.74rem; text-decoration-thickness:1.5px;}
tr.cover td{border-bottom:none; padding-top:.6rem; vertical-align:bottom;}
tr.cover td.who{font-size:.8rem; color:var(--soft); vertical-align:middle;}
.spark{display:flex; align-items:flex-end; gap:1px; height:40px; padding:0 .15rem;}
.spark i{flex:1; position:relative; background:#C7D1E2; border-radius:2px 2px 0 0; min-height:2px;}
.spark i.short{background:var(--pen);}
.spark i.more{background:#9FB3D6;}
.spark i b{position:absolute; left:-1px; right:-1px; height:2px; background:var(--ink); border-radius:1px;}
.cv{display:block; font-size:.74rem; margin-top:.25rem; color:var(--soft);}
.cv.bad{color:var(--pen); font-weight:700;}
.legend{display:flex; flex-wrap:wrap; gap:1rem; font-size:.8rem; color:var(--soft); margin:.7rem .2rem .2rem;}
.legend i{display:inline-block; width:14px; height:11px; border-radius:3px; vertical-align:-1px; margin-right:5px;}

/* ---------- changes */
table.changes{border-collapse:separate; border-spacing:0; width:100%; font-size:.92rem; background:var(--paper);
   border:1px solid var(--rule); border-radius:14px; overflow:hidden;}
table.changes th{text-align:left; font-family:var(--display); font-weight:800; padding:.6rem .8rem; border-bottom:2px solid var(--ink); color:var(--ink);}
table.changes td{padding:.5rem .8rem; border-bottom:1px solid #EDF0F5; vertical-align:middle; color:var(--ink);}
table.changes tr:last-child td{border-bottom:none;}
table.changes td.mv{white-space:nowrap;}
table.changes td.mv s{color:var(--pen); margin-right:.4rem; text-decoration-thickness:1.5px;}
table.changes td.mv b{background:var(--hl); padding:.1rem .4rem; border-radius:4px;}
table.changes td.why{color:var(--soft);}
.stButton button{border-radius:10px; font-weight:700;}
.stButton button[kind="primary"]{background:var(--ink); border-color:var(--ink);}
.stButton button[kind="primary"]:hover{background:var(--ink-2); border-color:var(--ink-2);}
.stTextArea textarea{border-radius:12px; font-size:1rem; background:#FFFFFF;}
.status{font-size:.82rem; color:var(--soft); margin:.4rem 0 0;}
.stMarkdown table.roster td, .stMarkdown table.roster th, .stMarkdown table.changes td, .stMarkdown table.changes th{
   border-left:0; border-right:0; border-top:0;}
.stMarkdown table.roster tr, .stMarkdown table.changes tr{background:transparent;}
@media (prefers-reduced-motion: reduce){ .c.chg{animation:none;} }
@media (max-width: 900px){ .band .store{text-align:left;} .band .mark{font-size:2.4rem;} }
</style>
""", unsafe_allow_html=True)

# --------------------------------------------------------------------------- helpers
TODAY_I = DAYS.index(store.today)
TOMORROW = DAYS[(TODAY_I + 1) % 7]
AV_COLORS = ["#3B82C4", "#2E9E6B", "#7B5CC4", "#E08A2E", "#C2477A", "#1F8A9E", "#8A6D2E", "#5D6B8A"]
LOCK = ("<svg width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='#2B3A63' stroke-width='2.4' "
        "stroke-linecap='round' stroke-linejoin='round'><rect x='4' y='11' width='16' height='10' rx='2'/>"
        "<path d='M8 11V7a4 4 0 0 1 8 0v4'/></svg>")


def label(code):
    return shift_label(code) if code else "off"


def kind_cls(code) -> str:
    """CSS class for a cell: template letter, or X for an adjusted (late/early) shift."""
    return code if code in SHIFTS else "X"


def avatar(i: int, name: str) -> str:
    initials = "".join(p[0] for p in name.split()[:2]).upper()
    return f"<span class='av' style='background:{AV_COLORS[i % len(AV_COLORS)]}'>{esc(initials)}</span>"


def grid_html(store: Store, before, after, requests=()) -> str:
    changed = {(c.emp, c.day): c for c in diff(before, after)}
    order = {k: n for n, k in enumerate(sorted(changed, key=lambda k: (DAYS.index(k[1]), k[0])))}
    absent = {(r.employee, d) for r in requests if isinstance(r, Absence) for d in r.days}
    need = required_headcount(store, requests)

    def dcls(d):
        i = DAYS.index(d)
        return "past" if i < TODAY_I else "today" if i == TODAY_I else ""

    head = "".join(
        f"<th class='{dcls(d)}'>{d} <span style='font-weight:400;font-size:.8rem'>{DATES[d].day}</span><small>"
        f"{'today' if d == store.today else 'tomorrow' if d == TOMORROW and TODAY_I < 6 else 'done' if DAYS.index(d) < TODAY_I else '&nbsp;'}"
        f"</small></th>" for d in DAYS)
    rows = []
    for i, e in enumerate(store.employees):
        tags = [e.contract] + (["POS"] if e.pos else []) + (["Key"] if e.keyholder else [])
        b = store.burden(e.id)
        if b:
            tags.append(f"{b} recent cover{'s' if b != 1 else ''}")
        cells = []
        for d in DAYS:
            new = after[e.id][d]
            if (e.id, d) in changed:
                old = changed[(e.id, d)].old
                now = "absent" if new is None and (e.id, d) in absent else label(new)
                inner, cls, sty = (f"<s>{label(old)}</s>{now}", f"c chg {kind_cls(new) if new else ''}",
                                   f" style='--i:{order[(e.id, d)]}'")
            elif d in e.unavailable_days:
                inner, cls, sty = "n/a", "c na", ""
            elif new is None:
                inner, cls, sty = ("absent", "c abs", "") if (e.id, d) in absent else ("off", "c off", "")
            else:
                inner, cls, sty = label(new), f"c {kind_cls(new)}", ""
            cells.append(f"<td class='{dcls(d)}'><span class='{cls}'{sty}>{inner}</span></td>")
        h0, h1 = weekly_hours(before, e.id), weekly_hours(after, e.id)
        cap = store.max_hours(e.id)
        hrs = f"<b>{h1}h</b>" if h0 == h1 else f"{h0} → <b>{h1}h</b>"
        rows.append(f"<tr><td class='who'>{avatar(i, e.name)}<span class='nm'><b>{esc(e.name.split()[0])}</b>"
                    f"<span>{', '.join(tags)}</span></span></td>{''.join(cells)}"
                    f"<td class='hrs'>{hrs}<br><span style='font-size:.72rem'>of {cap}</span></td></tr>")
    cover = []
    for d in DAYS:
        bars, short = [], []
        for h in HOURS:
            have, want = staff_on(after, d, h), need[(d, h)]
            cls = "short" if have < want else ("more" if have > want else "")
            if have < want:
                short.append(h)
            bars.append(f"<i class='{cls}' style='height:{max(2, have * 5)}px' title='{h:02d}:00 {have} on, {want} needed'>"
                        f"<b style='bottom:{want * 5 - 1}px'></b></i>")
        note = f"<span class='cv bad'>short {short[0]:02d}:00</span>" if short else "<span class='cv'>covered</span>"
        cover.append(f"<td class='{dcls(d)}'><div class='spark'>{''.join(bars)}</div>{note}</td>")
    rows.append(f"<tr class='cover'><td class='who'>Staff on duty vs<br>needed, 08–23</td>{''.join(cover)}<td></td></tr>")
    legend = ("<div class='legend'>"
              + "".join(f"<span><i style='background:var(--{c})'></i>{s.name} {s.label}</span>" for c, s in SHIFTS.items())
              + "<span><i style='background:#EEF1F6; border-left:3px dashed var(--ink-2)'></i>adjusted hours (late start / early finish)</span>"
              + "<span><i style='background:var(--hl)'></i>changed, old shift struck through</span>"
              + "<span><i style='background:repeating-linear-gradient(135deg,#E3E6EC 0 3px,#fff 3px 6px)'></i>never works this day</span>"
              + "<span><i style='background:var(--ink); height:2px; vertical-align:3px'></i>staff needed that hour</span></div>")
    return (f"<div class='sheet'><table class='roster'><thead><tr><th style='text-align:left'>Staff</th>{head}"
            f"<th>Hours</th></tr></thead><tbody>{''.join(rows)}</tbody></table>{legend}</div>")


def changes_html(store: Store, reasons: list[dict], requests=()) -> str:
    if not reasons:
        return "<p class='status'>No roster changes needed.</p>"
    idx = {e.id: i for i, e in enumerate(store.employees)}
    absent = {(q.employee, d) for q in requests if isinstance(q, Absence) for d in q.days}
    now = lambda r: "absent" if r["new"] is None and (r["emp"], r["day"]) in absent else label(r["new"])
    rows = "".join(
        f"<tr><td>{r['day']}</td><td class='mv' style='white-space:nowrap'>{avatar(idx[r['emp']], store.emp(r['emp']).name)}"
        f"{esc(r['name'])}</td><td class='mv'><s>{label(r['old'])}</s><b>{now(r)}</b></td>"
        f"<td class='why'>{esc(r['why'])}</td></tr>" for r in reasons)
    return (f"<table class='changes'><thead><tr><th>Day</th><th>Who</th><th>Change</th><th>Why</th>"
            f"</tr></thead><tbody>{rows}</tbody></table>")


IDLE_PIPE = [("Parse", "LLM reads the message", True), ("Ground", "checks names and days", False),
             ("Solve", "CP-SAT repairs roster", False), ("Verify", "audits every rule", False),
             ("Explain", "says why, per change", False)]


def pipe_html(trace) -> str:
    nodes = []
    if not trace:
        for name, sub, is_llm in IDLE_PIPE:
            nodes.append(f"<div class='node idle {'llm' if is_llm else ''}'><b>{name}</b><span>{sub}</span><em>&nbsp;</em></div>")
    else:
        for t in trace:
            bad = t["step"] in ("Solve", "Conflict") and ("infeasible" in t.get("short", "") or t["step"] == "Conflict")
            cls = "llm" if t["step"] == "Parse" else ("bad" if bad else "done")
            nodes.append(f"<div class='node {cls}' title='{esc(t['detail'])}'><b>{esc(t['step'])}</b>"
                         f"<span>{esc(t.get('short', ''))}</span><em>{t['ms']} ms</em></div>")
    return "<div class='pipe'>" + "<div class='link'></div>".join(nodes) + "</div>"


def set_msg(m: str):
    ss.msg = m
    ss.result = None


def reset():
    for k in ("store", "standing", "result", "log", "opt", "msg", "fair"):
        ss.pop(k, None)
    ss.ver = ss.get("ver", 0) + 1


def record_covers(changes) -> None:
    """Being called in on a day off counts towards someone's emergency load (fairness)."""
    for c in changes:
        if c.old is None and c.new:
            store.covers_this_week[c.emp] = store.covers_this_week.get(c.emp, 0) + 1


def new_absences(requests) -> list:
    return [r for r in requests if isinstance(r, Absence) and r not in ss.standing]


# --------------------------------------------------------------------------- sidebar (settings only)
from shiftfix.llm import has_llm_key, resolve_provider  # noqa: E402

has_key = has_llm_key()
provider_name = {"groq": "Groq", "openrouter": "OpenRouter"}.get(resolve_provider()[0], "your LLM endpoint")
with st.sidebar:
    st.markdown("### Settings")
    offline = st.toggle("Offline demo mode", value=not has_key,
                        help="Skips the LLM and uses the expected parse for the four example messages. "
                             "The solver, checker and explanations still run for real.")
    model = st.text_input(f"LLM model id ({provider_name})", value=os.getenv("LLM_MODEL", "openai/gpt-oss-120b"),
                          disabled=offline)
    if not offline and not has_key:
        st.warning("No API key found. Set GROQ_API_KEY (free) or OPENROUTER_API_KEY in .env or Streamlit secrets.")
    def _set_fairness():
        ss.store.fairness = ss.fair
        ss.result = None
    st.radio("When someone has to be called in", ["spread_load", "fewest_changes"], key="fair",
             index=0 if store.fairness == "spread_load" else 1, on_change=_set_fairness,
             format_func=lambda v: {"spread_load": "Spread the load (fairness)",
                                    "fewest_changes": "Fewest changes only"}[v],
             help="Spread the load: people who covered many emergencies recently are protected, even if it "
                  "takes an extra change. Hard rules apply either way.")
    st.selectbox("Today is", ["Real date"] + DAYS, key="clock",
                 format_func=lambda v: f"Real date ({DAY_NAMES[REAL_DAY]})" if v == "Real date" else f"{DAY_NAMES[v]} (demo clock)",
                 help="ShiftFix uses today's real date in India. Pick another day to try the demo as if it were "
                      "that day of this week.")
    st.button("Reset roster and team to the original", on_click=reset, width="stretch")
    if ss.log:
        st.markdown("### Applied this session")
        for line in ss.log:
            st.markdown(f"- {line}")
    st.caption("All staff, demand and rosters are simulated. No NymbleUp or customer data is used.")

# --------------------------------------------------------------------------- header
r = store.rules
rule_chips = [
    f"Full-time {r.max_weekly_hours['FT']}h, part-time {r.max_weekly_hours['PT']}h a week",
    f"Overtime only if you approve it, max {r.max_overtime_hours}h",
    f"{r.min_rest_hours}h rest between shifts",
    f"{r.min_days_off} day off a week",
    "A POS cashier every open hour",
    "A keyholder to open and close",
    "Past days never change",
]
st.markdown(f"""
<div class="band">
  <div>
    <div class="mark">ShiftFix</div>
    <p>Tell it what changed on the floor. It repairs this week's roster with the fewest changes,
    and it can't break a labour rule doing it.</p>
  </div>
  <div class="store"><b>{esc(store.name.replace(' (SIMULATED)', '').replace(' — ', ', '))}</b><br>
  {f"{NOW:%A} {NOW.day} {NOW:%b}, {NOW:%H:%M}" if ss.clock == "Real date" else f"{DAY_NAMES[store.today]} (demo clock)"}
  <br><span class="sim">simulated data</span></div>
</div>
<div class="rules">{''.join(f'<span>{LOCK}{esc(c)}</span>' for c in rule_chips)}</div>
""", unsafe_allow_html=True)

left, right = st.columns([0.47, 0.53], gap="large")

# --------------------------------------------------------------------------- left: conversation
with left:
    st.markdown("<div class='sec'>Message from the floor</div>", unsafe_allow_html=True)
    res = ss.result
    thread = ["<div class='thread'>",
              "<div class='msg bot'><div class='who'>ShiftFix</div><p>Morning. Tell me who can't come, or where you "
              "need more people. English or Hinglish is fine. I'll change as little as possible and I won't "
              "break any of the rules above.</p></div>"]
    if res is not None:
        thread.append(f"<div class='msg me'><div class='who'>You</div><p>{esc(res.message)}</p></div>")
        if res.status == "ok":
            rr = res.repair
            people = len({c.emp for c in rr.changes})
            ms = sum(t["ms"] for t in res.trace if t["step"] not in ("Parse",))
            gone = [q for q in res.requests if isinstance(q, Absence) and q.permanent and q not in ss.standing]
            lead = ("Nothing on the roster needed to change, and every rule still holds."
                    if not rr.changes else
                    "Here's a fresh plan for the rest of the week. Every rule holds; check it below, then apply."
                    if res.message.startswith("Rebuild") else
                    "Done. I changed only what had to change, and every rule still holds. "
                    "Check the highlighted cells below, then apply.")
            if gone:
                lead += (f" {', '.join(store.emp(q.employee).name.split()[0] for q in gone)} is covered for the rest of "
                         "this week. Removing them from future rosters is a staff-list change, not a roster repair.")
            thread.append(
                f"<div class='msg bot ok'><div class='who'>ShiftFix <span class='pill ok'>Fixed</span></div>"
                f"<p>{esc(lead)}</p>"
                f"<div class='kpis'><div><b>{len(rr.changes)}</b><span>cells changed</span></div>"
                f"<div><b>{people}</b><span>people affected</span></div>"
                f"<div class='good'><b>{len(res.violations)}</b><span>rule violations</span></div>"
                f"<div><b>{ms}</b><span>ms to solve and check</span></div></div></div>")
        elif res.status == "infeasible":
            thread.append(
                "<div class='msg bot no'><div class='who'>ShiftFix <span class='pill no'>Not possible</span></div>"
                "<p>I can't do all of this without breaking a rule. Here's what collides:</p><ul>"
                + "".join(f"<li>{esc(x)}</li>" for x in res.conflict_lines)
                + "</ul><p style='margin-top:.5rem'>"
                + ("Pick one of the legal ways out below." if res.options else
                   "There's no legal way out: someone needs certifying or borrowing, or the request has to change.")
                + "</p></div>")
        elif res.status == "clarify":
            thread.append(f"<div class='msg bot ask'><div class='who'>ShiftFix <span class='pill ask'>Question</span></div>"
                          f"<p>{esc(res.clarification or '')}</p></div>")
        else:
            thread.append(f"<div class='msg bot no'><div class='who'>ShiftFix <span class='pill no'>Error</span></div>"
                          f"<p>{esc(res.error or 'Something went wrong.')}</p></div>")
    thread.append("</div>")
    st.markdown("".join(thread), unsafe_allow_html=True)

    if res is not None and res.status == "infeasible" and res.options:
        titles = [o["title"] for o in res.options]
        ss.opt = st.radio("Legal ways out", range(len(titles)), format_func=lambda i: titles[i],
                          index=min(ss.opt, len(titles) - 1), horizontal=True)
        od = res.options[ss.opt]
        st.markdown("<ul class='reqs' style='margin-top:0'>" + "".join(f"<li>{esc(x)}</li>" for x in od["details"])
                    + f"<li>Independent checker: {len(od['violations'])} rule violations with this option.</li></ul>",
                    unsafe_allow_html=True)

    st.text_area("Your message", key="msg", height=96, label_visibility="collapsed",
                 placeholder="For example: Rahul kal 2 baje ke baad aayega")
    pc = st.columns(2) + st.columns(2) + st.columns(2)
    for col, p in zip(pc, PRESETS):
        col.button(p["label"], key=f"preset{p['label']}", on_click=set_msg, args=(p["message"],),
                   width="stretch", disabled=bool(p["disabled"]),
                   help=p["disabled"] or p["message"])
    go = st.button("Fix the roster", type="primary", width="stretch")
    st.markdown(f"<p class='status'>{'Offline demo mode: the four examples only, LLM skipped.' if offline else f'Reading messages with {esc(model)} via {provider_name}.'}"
                f" Settings are in the sidebar.</p>", unsafe_allow_html=True)

    if go:
        override, client, err = None, None, None
        if offline:
            override = expected_parse(ss.msg, store)
            if override is None:
                err = ("Offline demo mode only knows the four example messages. "
                       "Add a free Groq key to .env and switch offline mode off to try your own.")
        else:
            try:
                from shiftfix.llm import LLMClient
                client = LLMClient(model=model)
            except Exception as e:
                err = str(e)
        if err:
            st.error(err)
        else:
            with st.spinner("Reading the message, solving, checking every rule…"):
                ss.result = run(ss.msg, store, client, override, standing=ss.standing)
                ss.opt = 0
            st.rerun()

# --------------------------------------------------------------------------- right: under the hood
with right:
    res = ss.result
    st.markdown("<div class='sec'>How it decided</div>", unsafe_allow_html=True)
    st.markdown(pipe_html(res.trace if res is not None else None), unsafe_allow_html=True)
    st.markdown("<p class='legend-pipe'><span class='tag l'>LLM</span> only reads the message. "
                "<span class='tag d'>Code</span> does everything after it: a CP-SAT solver changes the roster and a "
                "separate checker, which never imports the solver, audits the result.</p>", unsafe_allow_html=True)
    if res is not None and res.request_lines:
        st.markdown("<div class='sec'>Understood as</div>", unsafe_allow_html=True)
        st.markdown("<ul class='reqs'>" + "".join(f"<li>{esc(x)}</li>" for x in res.request_lines) + "</ul>",
                    unsafe_allow_html=True)
        if res.notes:
            st.caption("Note: " + "; ".join(res.notes))
    if res is not None and res.trace:
        with st.expander("Full trace"):
            for t in res.trace:
                st.markdown(f"**{t['step']}** ({t['ms']} ms): {t['detail']}")

# --------------------------------------------------------------------------- your store: team + demand
def _start_update(label: str, rebuild: bool = False):
    with st.spinner("Checking the roster against your changes…"):
        ss.result = run_update(store, ss.standing, label=label, rebuild=rebuild)
        ss.opt = 0
    ss.ver += 1
    st.rerun()


st.write("")
with st.expander("Your store: team and staff needed per hour"):
    t_team, t_demand, t_rebuild, t_file = st.tabs(["Team", "Staff needed per hour", "Rebuild the week",
                                                   "Save or load"])
    with t_team:
        st.caption("Add people in the empty row at the bottom, or edit contracts, certifications and the days "
                   "someone never works. To remove someone, tell ShiftFix in the chat that they've left, so "
                   "their shifts get covered. If an edit breaks a rule, ShiftFix proposes the fix.")
        import pandas as pd
        team_df = st.data_editor(
            pd.DataFrame(team_rows(store)), key=f"team_{ss.ver}", num_rows="dynamic", hide_index=True,
            width="stretch",
            column_config={
                "id": None,
                "Name": st.column_config.TextColumn(required=True),
                "Contract": st.column_config.SelectboxColumn(options=["FT", "PT"], required=True, default="PT",
                                                             help="FT 40h, PT 24h a week"),
                "POS certified": st.column_config.CheckboxColumn(default=False),
                "Keyholder": st.column_config.CheckboxColumn(default=False),
                "Never works": st.column_config.TextColumn(help="Days like Mon, Tue. Leave empty if available all week."),
            })
        if st.button("Save team", type="primary"):
            errors, notes = apply_team(store, team_df.to_dict("records"))
            if errors:
                for e in errors:
                    st.error(e)
            else:
                ss.log.extend(notes or ["Team edited"])
                _start_update("Updated the team" + (f": {'; '.join(notes)}" if notes else ""))
    with t_demand:
        st.caption("How many people you need on the floor each hour, 08:00 to 23:00. Days before today "
                   "already happened, so changes there don't affect anything.")
        dem_df = st.data_editor(
            pd.DataFrame(demand_rows(store)), key=f"demand_{ss.ver}", hide_index=True, width="stretch",
            disabled=["Day"],
            column_config={c: st.column_config.NumberColumn(min_value=0, max_value=20, step=1, width="small")
                           for c in demand_rows(store)[0] if c != "Day"})
        if st.button("Save staff needed", type="primary"):
            errors = apply_demand(store, dem_df.to_dict("records"))
            if errors:
                for e in errors:
                    st.error(e)
            else:
                ss.log.append("Staff needed per hour edited")
                _start_update("Updated the staff needed per hour")
    with t_rebuild:
        st.caption("Builds the rest of this week from scratch for your current team and demand, ignoring how "
                   "many cells change. Days before today stay locked. Useful after big team changes.")
        if st.button("Rebuild from today", type="primary"):
            _start_update("Rebuild the rest of the week from scratch", rebuild=True)

    with t_file:
        import json as _json
        from shiftfix.requests import Absence as _Absence
        st.caption("Everything here lives in your browser session. Download it to keep your team, demand, "
                   "roster, approvals and absences, and load the file next time.")
        payload = {"format": "shiftfix-store", "version": 1, "store": _json.loads(store.model_dump_json()),
                   "standing": [r.model_dump() for r in ss.standing], "log": ss.log}
        st.download_button("Download this store", data=_json.dumps(payload, indent=2, ensure_ascii=False),
                           file_name="shiftfix-store.json", mime="application/json")
        up = st.file_uploader("Load a store file", type=["json"], key=f"upload_{ss.ver}")
        if up is not None and st.button("Load it", type="primary"):
            try:
                data = _json.loads(up.getvalue().decode("utf-8"))
                if data.get("format") != "shiftfix-store":
                    raise ValueError("this isn't a ShiftFix store file")
                loaded = Store.model_validate(data["store"])
                standing = [_Absence.model_validate(r) for r in data.get("standing", [])]
                from shiftfix.checker import check as _check
                bad = [v for v in _check(loaded, loaded.roster, standing) if v.category == "format"]
                if bad:
                    raise ValueError(bad[0].message)
            except Exception as e:
                st.error(f"Couldn't load that file: {e}")
            else:
                ss.store, ss.standing, ss.log = loaded, standing, list(data.get("log", []))
                ss.result, ss.ver = None, ss.ver + 1
                ss.pop("msg", None)
                ss.pop("fair", None)
                st.rerun()

# --------------------------------------------------------------------------- full width: roster
res = ss.result
if res is not None and res.status == "ok":
    rr = res.repair
    st.markdown(f"<div class='sec'>Proposed roster<small>{len(rr.changes)} highlighted change"
                f"{'s' if len(rr.changes) != 1 else ''}"
                f"{'' if res.message.startswith('Rebuild') else ', nothing else touched'}</small></div>",
                unsafe_allow_html=True)
    st.markdown(grid_html(store, store.roster, rr.roster, res.requests), unsafe_allow_html=True)
    st.markdown("<div class='sec' style='margin-top:1.4rem'>What changed and why</div>", unsafe_allow_html=True)
    st.markdown(changes_html(store, res.reasons, res.requests), unsafe_allow_html=True)
    st.write("")
    if st.button("Apply these changes" if rr.changes else "Record this (no roster changes)", type="primary"):
        record_covers(rr.changes)
        store.roster = rr.roster
        ss.standing += new_absences(res.requests)
        ss.log.append(f"{len(rr.changes)} change(s): " + "; ".join(res.request_lines))
        ss.result = None
        st.rerun()
elif res is not None and res.status == "infeasible" and res.options:
    rr = res.repair
    od = res.options[ss.opt]
    o = rr.options[ss.opt]
    keep = [q for j, q in enumerate(res.requests) if j not in o.dropped]
    st.markdown(f"<div class='sec'>Preview: {esc(od['title'])}<small>{len(o.changes)} highlighted change"
                f"{'s' if len(o.changes) != 1 else ''}</small></div>", unsafe_allow_html=True)
    st.markdown(grid_html(store, store.roster, o.roster, keep), unsafe_allow_html=True)
    st.markdown("<div class='sec' style='margin-top:1.4rem'>What changed and why</div>", unsafe_allow_html=True)
    st.markdown(changes_html(store, od["reasons"], keep), unsafe_allow_html=True)
    st.write("")
    if st.button(f"Approve: {od['title']}", type="primary"):
        record_covers(o.changes)
        store.roster = o.roster
        for e, h in o.approvals.overtime.items():
            store.overtime_approved[e] = store.overtime_approved.get(e, 0) + h
        for key, k in o.approvals.shortfall.items():
            d, h = key.split("-")
            i = int(h) - OPEN_HOUR
            store.demand[d][i] = min(store.demand[d][i], staff_on(o.roster, d, int(h)))
        ss.standing += new_absences(keep)
        ss.log.append(f"{od['title']} ({len(o.changes)} change(s))")
        ss.result = None
        st.rerun()
else:
    pd_ = [DAY_NAMES[d] for d in DAYS[:TODAY_I]]
    past = (pd_[0] if len(pd_) == 1 else f"{pd_[0]} and {pd_[1]}" if len(pd_) == 2 else f"{pd_[0]} to {pd_[-1]}") if pd_ else ""
    st.markdown(f"<div class='sec'>This week's roster<small>{past + ' already happened and are locked' if past else ''}</small></div>",
                unsafe_allow_html=True)
    st.markdown(grid_html(store, store.roster, store.roster, ss.standing), unsafe_allow_html=True)
