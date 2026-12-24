# ShiftFix

**Live Demo:** https://shiftfix-cx5ykaaooa8ku2pckapprux.streamlit.app/

An AI-powered, fairness-aware workforce roster repair agent.

**When the roster breaks, fix the problem, not the rules.** ShiftFix is an emergency roster-repair agent for retail stores: the LLM translates the manager's message, a constraint solver repairs the roster with the fewest changes, spreads emergency work fairly, and an independent checker verifies every result. When no legal fix exists, it says exactly why and what you can do instead.

> 7:00 AM, WhatsApp from the store manager:
> *"Priya kal chutti pe hai. Weekend pe sale hai, Saturday aur Sunday dono din shaam 5 se 9 do log extra chahiye."*
>
> ShiftFix: **This can't be done legally.** The requests add 16 person-hours, but the team has only 12 contract hours left this week. Two legal ways out:
> **(a)** approve 4h overtime for Sneha, who hasn't covered an emergency recently, or **(b)** run one person short for a single hour on Thursday evening. Both are proven minimal by the solver and both pass an independent rule checker. *You choose.*

![ShiftFix refusing an impossible request and offering two legal options](docs/screenshot.png)

**Live demo:** _add your Streamlit Cloud / HF Spaces URL here_ · All data is simulated.

---
## Data flow with one real message
<img width="473" height="361" alt="image" src="https://github.com/user-attachments/assets/9ccd0208-be6b-42a4-83ce-d935cfbd7669" />

## Why this exists

Building schedules is a solved, crowded market: workforce platforms already forecast demand, generate rosters and enforce configurable labour rules, and Google's OR-Tools ships employee-scheduling examples on the same CP-SAT solver used here. ShiftFix doesn't claim to be a better scheduler.

It focuses on one narrow, painful moment: **7 AM, the roster is already published, and something breaks.** Someone is sick, a sale is announced, a manager wants the same person to close and open. The question ShiftFix explores is:

> How can an AI system recover from a workforce disruption while changing as little as possible, spreading the extra burden fairly, never breaking a hard rule, and explaining itself, including when no safe fix exists?

Handing this to an LLM alone fails quietly: it produces a roster that breaks a rest rule or a contract cap, and nobody notices until payroll, an audit, or a burnt-out employee does. The eval below measures exactly that.

ShiftFix splits the job by what each tool is good at:

| Step | Who does it | Why |
|---|---|---|
| Understand a messy Hinglish message | **LLM** (gpt-oss-120b via Groq or OpenRouter) | Language is the LLM's strength |
| Resolve names, validate hours | Deterministic code | Never guess who "Priyaa" or "Ramesh" is |
| Change the roster | **OR-Tools CP-SAT** | Hard rules are constraints, not suggestions |
| Prove it's legal | **Independent checker** | Doesn't import the solver, so it can audit anyone |
| Spread emergency work | Fairness term in the objective | Soft preference only: never outranks a hard rule |
| Explain each change | Counterfactual analysis | "If this cell were reverted, X would break" |

## What it does

1. **Parses** the message into typed requests (Pydantic): `absence`, `late_arrival`, `early_leave`, `staffing` (+N or at least N for a window), `assign`. The JSON schema in the prompt is generated from the same Pydantic models that validate the output. Invalid output gets one repair attempt with the validation error fed back.
2. **Grounds** the requests: fuzzy-matches names ("Priyaa" → Priya, and says so), and refuses to guess unknown people ("I don't know anyone called Ramesh"). For someone who has left for good (resigned, passed away), the LLM only flags `permanent`; the code then marks every remaining day, so it never depends on the model counting days.
3. **Late is not absent.** *"Vikram kal 4 baje ke baad aayega"* with Vikram on 15–23 becomes an adjusted 16–23 shift (one cell changed, 7 hours that day, nothing moved to another day), and the solver checks 15:00–16:00 is still covered. The LLM gives a clock time or a duration ("1 ghanta late"); the code resolves durations against the person's real shift, and asks rather than guesses when a morning hour is ambiguous (*"Did you mean 09:00 or 21:00? Vikram's shift is 15:00–23:00"*). An earlier version modelled "after 4" as unavailable 08–16 and removed his whole shift; that case is now a regression test and an eval case. Lost hours are only re-covered when demand needs it, and the explanation says which: *"15:00–18:00 still has enough staff without them, so nobody else was needed"* or *"…would be short without cover, so Rohan fills it"*.
4. **Repairs, not regenerates.** CP-SAT minimises the number of changed roster cells, tie-broken by how much each change hurts the employee (calling someone in on a day off > cancelling a shift > moving a shift). A one-day absence typically costs 2 changes.
5. **When it's impossible, it says why and what you can do:**
   - Every rule group carries an assumption literal. On infeasibility, CP-SAT's `SufficientAssumptionsForInfeasibility()` plus chunked deletion shrinks the conflict to a **minimal set of colliding rules**, e.g. *"Vikram needs ≥11h rest; you asked him to close Fri 23:00 and open Sat 08:00."*
   - **Elastic re-solves** compute the legal ways out, each with exact numbers: approve overtime (capped at 8h/person), accept a named shortfall, or drop one of your explicit requests. Labour rules (rest, days off, availability, absences) are **never** offered as relaxable.
   - For team-wide hours squeezes, the proof is too large to show as a short list, so it shows the arithmetic instead.
6. **Verifies** every output roster with a checker that re-derives all rules from scratch. It doesn't import the solver *or* its helpers: rest hours, on-duty counts, required staffing and absence overlap are recomputed inside the checker, and a differential test cross-checks them against the solver-side versions. Rest is checked across the week boundary too (last Sunday's close → this Monday's open).
7. **Never rewrites the past.** Today is Wednesday, so Monday and Tuesday are locked in the solver, the checker flags any edit to them (for the baseline too), and a request about a past day gets a question back instead of a change.
8. **Explains** each change with a counterfactual: revert just that cell and see what the checker flags (*"fills your extra-staff request Sat 19:00–21:00"*, *"keeps Vikram's 11h rest"*).
9. **Runs on the real date.** "Today" is the actual day in India (IST), the roster shows this week's real dates, and the example messages are generated from it, so "kal" always means the real tomorrow. A demo clock in the sidebar lets you try any other day. The eval and tests pin the clock to Wednesday so their results are reproducible.
10. **Your own store, not a fixed demo.** Under *Your store*, add people, edit contracts, POS certification, keyholders and days someone never works, and edit how many staff are needed each hour. If an edit breaks a rule from today on, ShiftFix proposes the minimum fix the same way it does for messages. Removing someone goes through the chat ("Rahul has left") so their shifts get covered instead of silently disappearing. *Rebuild the week* re-plans from today with past days locked.
11. **Spreads the load fairly.** Each person carries an emergency-cover count (simulated 4-week history plus covers accepted this week). In *Spread the load* mode, every recent cover makes calling that person in again cost 0.6 of a roster change, so the solver will accept an extra change to protect someone who's been covering everything. When it still picks a heavily loaded person, it says why, with numbers from an actual re-solve: *"Rohan has covered 4 emergencies recently (team average 0.9), but the best fix without Rohan needs 4 changes instead of 2."* Hard rules are never traded for fairness.
12. **Remembers** within the week: accepted absences, approved overtime and cover counts carry over to the next message, so a later fix can't put sick Priya back on Thursday. *Save or load* downloads the whole store (team, demand, roster, approvals, history) as a file you can load later.

## Architecture

```mermaid
flowchart LR
    M[Manager message<br/>English / Hinglish] --> P[LLM parser<br/>Pydantic schema + repair retry]
    P --> G[Grounding<br/>names, days, hour windows]
    G -- unknown / vague --> Q[Ask one question]
    G --> S[CP-SAT repair<br/>min-change + fairness objective]
    S -- feasible --> V[Independent checker<br/>own rest / coverage math]
    S -- infeasible --> C[Minimal conflict core<br/>assumption literals]
    C --> O[Elastic options<br/>overtime / shortfall / drop request]
    O --> V
    V --> X[Counterfactual explanations]
    X --> UI[Streamlit UI<br/>marked-up roster + trace]
```

```
shiftfix/
  domain.py     days, shift templates, employees, rules, store (plain data)
  requests.py   the ONLY things the LLM may produce + grounding
  parser.py     LLM -> ParsedMessage (schema from Pydantic, 1 repair retry)
  solver.py     CP-SAT repair, conflict core, elastic options
  checker.py    independent rule checker (own rest/coverage math, never imports solver.py)
  team.py       validated team and hourly-demand edits
  presets.py    example messages generated from today and the roster
  explain.py    counterfactual change reasons, conflict sentences
  agent.py      parse -> ground -> solve -> verify -> explain, with a trace
  baseline.py   the "LLM edits the roster directly" baseline for the eval
app.py          Streamlit UI
evals/          29 labelled cases + harness, fairness experiment
tests/          pytest (52 tests)
data/           simulated store + generator
```

## Evaluation

29 hand-written manager messages: English, Hinglish and messy (typos, chit-chat), each with a hand-written gold parse. The expected outcome (fixed / impossible / must ask) is labelled by solving the gold constraints with CP-SAT. CP-SAT's INFEASIBLE is a proof, not a guess. The set has 21 feasible requests (including late arrivals and early leaves, which must adjust a shift, not remove it), 6 impossible ones (hours squeeze ×2, rest rule, availability ×2, headcount), and 2 that must ask instead of guessing.

Every output, ShiftFix's and the baseline's, is audited by the same independent checker **against what the manager actually asked** (the gold constraints), not against what the parser thought they asked.

**Baseline:** the same LLM gets the same rules, staff, demand, roster and message, is told never to break a rule, and is allowed to answer "impossible". It edits the roster directly.

### Results

Online run, 10 Dec 2026: `openai/gpt-oss-120b` via Groq's free tier, reasoning effort *low* for both systems, 29 cases. Full per-case table: [`evals/results.md`](evals/results.md).

**ShiftFix**

| Metric | Result |
|---|---|
| Messages parsed correctly (semantic match to gold) | 29/29 |
| Correct outcome (fixed / refused with options / asked) | 29/29 |
| Returned rosters with 0 labour or policy violations | 27/27 |
| Feasible requests fully met | 21/21 |
| Impossible requests refused, with legal options | 6/6 |
| Median roster changes per fix | 2 |

**LLM-only baseline** (the same model edits the roster directly, with the same rules and data, and may answer "impossible"). Coverage and quality are reported separately, because the baseline didn't return a roster for every case:

| Metric | Result |
|---|---|
| Returned a roster | 19/27 |
| Of those, broke at least one labour or policy rule | 9/19 |
| Of those, fully met the manager's request | 6/19 |
| Feasible requests wrongly refused | 5/21 |
| Impossible requests correctly refused | 3/6 (the other 3 got rule-breaking rosters) |

**How to read this.** On these 29 cases, the same LLM that parsed every message correctly couldn't be trusted to edit the roster: it broke a rule in about half the rosters it produced and refused a quarter of the doable requests. ShiftFix, using that same model only for parsing, produced no rule violations. That's the architecture argument in one table. It is a 29-case synthetic benchmark on one simulated store, one model and one run, not a general accuracy guarantee; 100% here means "no misses on this set".

**Latency.** The eval's median of 20.6 s per case is dominated by Groq free-tier rate-limit waits (the harness retries on HTTP 429). In the app, one message took roughly 1–3.5 s to parse and 0.1–0.3 s to solve, check and explain in our runs.

**Solver-only sanity check** (`python -m evals.run_eval --offline`, gold parses, no LLM): 29/29 correct outcomes, 27/27 outputs with 0 labour or policy violations, 6/6 impossible requests refused with legal options, median 2 changes per fix. This checks the solver and checker; it says nothing about parse accuracy.

### Fairness experiment

`python -m evals.fairness_experiment` replays the same 12 emergencies (absences and rushes across Thu–Sun) twice, applying each repair before the next, once with fairness only breaking ties and once with *Spread the load*. No LLM; single-worker CP-SAT, so it gives the same numbers every run. Full tables and event logs: [`evals/fairness_results.md`](evals/fairness_results.md).

| Metric | Fewest changes | Spread the load |
|---|---|---|
| Total roster changes | 32 | 28 |
| People carrying 3+ emergency covers | 3 | 2 |
| Spread of burden (std dev, lower = fairer) | 1.80 | 1.53 |
| Highest individual burden | 6 | 6 |
| Outputs breaking a hard rule | 0 | 0 |

On this hand-written sequence, spreading the load made the burden more even without extra changes (it used fewer, because early choices changed which repairs were available later). But the most-loaded person (Rohan, a part-timer with the most spare contract hours) ended at 6 covers either way.

To check this isn't one lucky story, the experiment also replays **10 randomly generated sequences** (fixed seeds, 12 emergencies each):

| Spread the load vs fewest changes | Result |
|---|---|
| Sequences where the burden became more even | 7/10 (2 unchanged, 1 slightly less even) |
| Mean change in burden std dev | −0.12 |
| Mean change in highest individual burden | −0.3 |
| Mean extra roster changes per sequence | +0.5 (range −4 to +4) |
| Hard-rule violations, all runs | 0 |
| Mean solve time per emergency | 52 ms vs 48 ms |

The honest reading: **a modest, consistent improvement at a small cost.** The binding constraint is who has spare contract hours, not the objective; a stronger weight (1.2 changes per cover) lowers the peak further but costs more changes. This is one simulated store, so it's evidence of the behaviour, not proof that the method is generally fairer. The weight is a business setting.

In the app, every extra solve behind a fairness explanation is timed and shown as its own *Fairness* step in the pipeline (typically ~50 ms per check, at most 3 checks per repair).

![A fairness explanation: Rohan is called in anyway, with the cost of leaving him out](docs/fairness.png)

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env            # add a free Groq key (or an OpenRouter key)
python -m streamlit run app.py  # offline demo mode works without a key for the 4 examples
python -m pytest -q              # 52 tests
python -m evals.run_eval        # full eval incl. LLM-only baseline
python -m evals.fairness_experiment   # fewest-changes vs spread-the-load (no LLM, reproducible)
python -m data.generate_store   # regenerate the simulated store (deterministic)
```

**Deploy (Streamlit Community Cloud):** push to GitHub, create an app pointing at `app.py`, and add `GROQ_API_KEY` (free tier) or `OPENROUTER_API_KEY` under *Secrets*.

## The simulated store

12 staff (8 full-time at 40h contracts, 4 part-time at 24h), 4 shift templates (Morning 08–16, Mid 11–19, Evening 15–23, Peak 17–21), and hourly required headcount for a week. The store is deliberately busy (404 of 416 contract hours rostered), because that's when repairs get hard. The baseline roster is itself built by the solver and passes the checker.

Rules: weekly contract hours (+ up to 8h overtime only with approval), ≥11h rest between shifts, ≥1 day off, standing availability, a POS-certified cashier every open hour, and a keyholder to open and close. These are a configurable store policy, not legal advice for any particular state's Shops & Establishments Act.

## Honest limitations

- One store, one week, fixed shift templates. Real rosters have custom shift lengths, breaks and multiple departments.
- No database: edits live in the browser session, with a downloadable store file as light persistence. In production the team, demand and roster would come from the HR / POS system.
- Rules are enforced from today on: days before today are locked and never re-judged, while weekly totals (hours, days off) still count the whole week.
- Cross-week rest is checked going *into* this week (last Sunday → Monday). Going out of it (this Sunday → next Monday) is next week's carry-over, which a multi-week version would pass forward.
- The fairness history is simulated, and it's stored as counters. A deployed version would keep an event log (who was asked, for which shift, whether they accepted, whether the shift happened), so it can tell "asked to cover" apart from "actually covered". "Burden" also only counts emergency call-ins; real fairness would weigh unpopular shifts, preferences and longer history.
- Planning is one week at a time. Rest is checked into this week from last Sunday, but a production planner would use a rolling horizon that also carries this Sunday forward into next week.
- The demand forecast is given, not learned. In production it would come from POS and footfall forecasting.
- The conflict core is time-boxed (6s). For team-wide hours shortages it falls back to an arithmetic explanation.
- Overtime and shortfall are offered as separate options. A real manager might want a mix, which the solver only offers if neither works alone.
- Adjusted shifts only trim an existing shift to the person's window (15–23 → 16–23); the solver doesn't invent arbitrary new start times, and a trimmed shift must be at least 3 hours.
- The parser has been evaluated on 29 cases, not thousands. The eval exists so that number can grow.

## What I'd build next

- **Multi-store borrowing**: when a local repair is impossible, search nearby stores for an eligible person whose own store stays covered ("no legal fix here, but Andheri East has a spare POS-certified person"). Same CP-SAT model, one roster per store plus transfer variables.
- **Policy compiler**: an admin uploads a policy document; the LLM extracts candidate rules into a validated schema; a human approves them; only approved rules compile into solver constraints. The LLM never decides what's legal.
- **Learning from manager overrides**: when a manager rejects a suggestion, store it as a structured preference and feed it back as a soft objective, never as a way around a hard rule.
- **Voice notes**: Hinglish audio → transcript → the same parser.
- **Grow the eval** from real (anonymised) manager messages, plus a larger scenario set comparing a plain LLM, a basic CP-SAT scheduler, and ShiftFix.


