# ShiftFix

A shop's weekly roster is published. Then someone falls sick. The manager types *"Priya kal nahi aayegi"*, and ShiftFix
finds a legal roster with few changes, explains each change, and asks the affected staff.

**Live demo:** https://shiftfix-cx5ykaaooa8ku2pckapprux.streamlit.app/

![A repaired roster with a reason for every change](screenshot.png)

## How it works

| Step | Who does it | File |
|---|---|---|
| 1. Read the message in English, Hindi or Hinglish | AI (gpt-oss-120b) | `shiftfix/parser.py` |
| 2. Match real people and days, or ask a question | Code | `shiftfix/requests.py` |
| 3. "Did I understand you?" | The manager | `screens/manager.py` |
| 4. Find the best legal roster, or prove there is none | Solver (OR-Tools CP-SAT) | `shiftfix/solver.py` |
| 5. Check every rule again with separate code | Checker | `shiftfix/checker.py` |
| 6. Explain the changes | Code | `shiftfix/explain.py` |

The AI only reads messages. It never edits a roster. A plan that fails the check can't be applied.

## Features

- Absences, late arrivals, early leaves, more or fewer staff, and fixed shifts, for this week and next week
- Remembers the conversation and every accepted request
- Offers overtime, running short, or dropping a request when no legal roster exists
- Excel and CSV upload and download
- Manager and staff logins, staff replies, and a history of changes
- A roster bot that answers questions but can't change anything

## Rules

| Rule | Can it bend? |
|---|---|
| 40 hours a week full-time, 24 part-time | Yes, up to 8 hours of overtime if the manager approves |
| Enough staff every hour | Yes, if the manager approves running short |
| 11 hours of rest between shifts, also from Sunday to Monday | No |
| 1 day off a week | No |
| Nobody works when absent or on a day they never work | No |
| A cashier every open hour, a keyholder to open and close | No |
| Finished days and started shifts never change | No |

These are example shop rules, not legal advice.

## Run it

```
pip install -r requirements.txt
streamlit run app.py
```

To type your own messages, copy `.env.example` to `.env` and add a free Groq key. The demo examples work without a key.

## Files

| File | Job |
|---|---|
| `app.py` | Starts the app, login and sign-up |
| `screens/` | What managers and staff see |
| `shiftfix/domain.py` | Days, shifts, staff and rules |
| `shiftfix/requests.py` | The five request types and name matching |
| `shiftfix/llm.py` | Talks to the AI service |
| `shiftfix/pipeline.py` | Runs the steps in order |
| `shiftfix/bot.py` | The roster bot |
| `shiftfix/shop.py` | This week, next week and accepted requests |
| `shiftfix/team.py`, `roster_file.py` | Team edits, Excel and CSV |
| `shiftfix/database.py` | Saved shops, logins and history |
| `shiftfix/examples.py` | Demo messages |
| `evals/` | Tests of the AI and the solver |
| `tests/` | Automatic tests |

## Evaluation

| Command | What it tests |
|---|---|
| `python -m evals.run_eval --set holdout --no-rivals` | How well the AI reads 60 messages |
| `python -m evals.run_eval --set holdout` | The same, compared with an AI working without a solver |
| `python -m evals.run_eval --offline` | The solver and checker only, no AI |
| `python -m evals.milp` | CP-SAT against a second solver |
| `python -m evals.fairness` | Whether emergency shifts are shared fairly |
| `python -m pytest` | Everything else |

- **Solver and checker, given the correct reading:** 89 of 89 right outcomes. This says nothing about the AI.
- **CP-SAT and MILP:** the same answer in all 69 cases, and MILP was faster for very large teams
  ([results](evals/solver_comparison.md)).
- **Fairness:** more even in 27 of 50 random weeks and less even in 8, a small effect
  ([results](evals/fairness_results.md)).
- **Version 1, one run on 29 messages:** all 29 understood. The AI working alone broke a rule in 9 of the 19 rosters it
  returned ([results](evals/results_v1.md)). Those messages were used while building, so they are not proof.

## Limits

- No real shop has used it. All demo data and test messages are made up, and the 60 test messages were written by an AI.
- Staff first names and messages are sent to the AI provider.
- Data is kept in one SQLite file. Free hosting can wipe it, so a real launch needs a hosted database.
- Shifts start and end on the hour, between 08:00 and 23:00.
- Staff are not notified automatically.

Built with AI coding agents.
