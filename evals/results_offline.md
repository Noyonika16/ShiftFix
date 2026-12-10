# ShiftFix eval results

- Cases: 29 (21 feasible, 6 impossible, 2 need clarification)
- Mode: OFFLINE (gold parses, LLM skipped)
- Date: 2026-12-10 10:40

## ShiftFix

| Metric | Result |
|---|---|
| Outcome correct (fixed / flagged impossible / asked) | 29/29 (100%) |
| Outputs with 0 labour/policy violations (independent checker) | 27/27 (100%) |
| Fixed rosters that fully meet the manager's request | 21/21 (100%) |
| Median changes per fix | 2 |
| Impossible requests correctly refused, with legal options | 6/6 (100%) |
| Median latency | 0.1s |

## Per case

| id | lang | expected | ShiftFix | parse | baseline |
|---|---|---|---|---|---|
| c01 | en | ok | ok | ok |  |
| c02 | hinglish | ok | ok | ok |  |
| c03 | messy | ok | ok | ok |  |
| c04 | hinglish | ok | ok | ok |  |
| c05 | en | ok | ok | ok |  |
| c06 | hinglish | ok | ok | ok |  |
| c07 | en | ok | ok | ok |  |
| c08 | messy | ok | ok | ok |  |
| c09 | hinglish | ok | ok | ok |  |
| c10 | hinglish | ok | ok | ok |  |
| c11 | hinglish | ok | ok | ok |  |
| c12 | en | ok | ok | ok |  |
| c13 | hinglish | ok | ok | ok |  |
| c14 | en | ok | ok | ok |  |
| c15 | en | ok | ok | ok |  |
| c16 | hinglish | ok | ok | ok |  |
| c17 | hinglish | ok | ok | ok |  |
| c18 | en | ok | ok | ok |  |
| c19 | en | infeasible | infeasible | ok |  |
| c20 | en | infeasible | infeasible | ok |  |
| c21 | hinglish | infeasible | infeasible | ok |  |
| c22 | hinglish | infeasible | infeasible | ok |  |
| c23 | hinglish | infeasible | infeasible | ok |  |
| c24 | hinglish | infeasible | infeasible | ok |  |
| c25 | hinglish | ok | ok | ok |  |
| c26 | en | ok | ok | ok |  |
| c27 | en | ok | ok | ok |  |
| c28 | hinglish | clarify | clarify | ok |  |
| c29 | hinglish | clarify | clarify | ok |  |
