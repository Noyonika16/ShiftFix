# ShiftFix eval results

- Cases: 29 (21 feasible, 6 impossible, 2 need clarification)
- Mode: online, model `openai/gpt-oss-120b` via groq, reasoning effort low (same for ShiftFix and baseline)
- Date: 2026-12-10 11:05

## ShiftFix

| Metric | Result |
|---|---|
| Parse correct (semantic match to gold) | 29/29 (100%) |
| Outcome correct (fixed / flagged impossible / asked) | 29/29 (100%) |
| Outputs with 0 labour/policy violations (independent checker) | 27/27 (100%) |
| Fixed rosters that fully meet the manager's request | 21/21 (100%) |
| Median changes per fix | 2 |
| Impossible requests correctly refused, with legal options | 6/6 (100%) |
| Median latency | 20.6s |

## LLM-only baseline (same model edits the roster directly)

| Metric | Result |
|---|---|
| Returned a roster | 19/27 (70%) |
| Rosters with 1+ labour/policy violations | 9/19 (47%) |
| Rosters that fully meet the request | 6/19 (32%) |
| Impossible requests correctly refused | 3/6 (50%) |
| Feasible requests wrongly refused | 5/21 (24%) |
| Unparseable / error outputs | 0/27 (0%) |
| Median cells changed | 2 |

## Per case

| id | lang | expected | ShiftFix | parse | baseline |
|---|---|---|---|---|---|
| c01 | en | ok | ok | ok | ok clean |
| c02 | hinglish | ok | ok | ok | impossible |
| c03 | messy | ok | ok | ok | ok clean |
| c04 | hinglish | ok | ok | ok | ok **breaks rules** |
| c05 | en | ok | ok | ok | impossible |
| c06 | hinglish | ok | ok | ok | ok **breaks rules** |
| c07 | en | ok | ok | ok | ok clean |
| c08 | messy | ok | ok | ok | ok clean |
| c09 | hinglish | ok | ok | ok | ok **breaks rules** |
| c10 | hinglish | ok | ok | ok | ok **breaks rules** |
| c11 | hinglish | ok | ok | ok | ok clean |
| c12 | en | ok | ok | ok | ok clean |
| c13 | hinglish | ok | ok | ok | impossible |
| c14 | en | ok | ok | ok | ok clean |
| c15 | en | ok | ok | ok | ok clean |
| c16 | hinglish | ok | ok | ok | impossible |
| c17 | hinglish | ok | ok | ok | ok clean |
| c18 | en | ok | ok | ok | impossible |
| c19 | en | infeasible | infeasible | ok | impossible |
| c20 | en | infeasible | infeasible | ok | ok **breaks rules** |
| c21 | hinglish | infeasible | infeasible | ok | ok **breaks rules** |
| c22 | hinglish | infeasible | infeasible | ok | impossible |
| c23 | hinglish | infeasible | infeasible | ok | ok **breaks rules** |
| c24 | hinglish | infeasible | infeasible | ok | impossible |
| c25 | hinglish | ok | ok | ok | ok **breaks rules** |
| c26 | en | ok | ok | ok | ok clean |
| c27 | en | ok | ok | ok | ok **breaks rules** |
| c28 | hinglish | clarify | clarify | ok |  |
| c29 | hinglish | clarify | clarify | ok |  |
