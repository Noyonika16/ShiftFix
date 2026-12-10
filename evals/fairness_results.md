# Fairness experiment

12 emergencies replayed in order on the simulated store (clock pinned to Wednesday), each repair applied before the next. Burden = emergency covers in the last 4 weeks (simulated history) + covers this week. No LLM: constraints are given directly.

| Metric | Fewest changes | Spread the load |
|---|---|---|
| Total roster changes | 32 | 28 |
| Call-ins on a day off | 12 | 13 |
| Overtime hours approved | 0 | 0 |
| Person-hours run short | 4 | 4 |
| Highest individual burden | 6 | 6 |
| People with burden 3+ | 3 | 2 |
| Outputs breaking a hard rule | 0 | 0 |
| Spread of burden (std dev, lower = fairer) | 1.80 | 1.53 |

## Burden per person after the week (history + this week)

| Person | Fewest changes | Spread the load |
|---|---|---|
| Priya | 1 (1 this week) | 1 (1 this week) |
| Rahul | 0 (0 this week) | 0 (0 this week) |
| Amit | 0 (0 this week) | 1 (1 this week) |
| Sneha | 2 (2 this week) | 2 (2 this week) |
| Vikram | 1 (1 this week) | 1 (1 this week) |
| Neha | 4 (2 this week) | 4 (2 this week) |
| Arjun | 2 (1 this week) | 2 (1 this week) |
| Karan | 2 (1 this week) | 2 (1 this week) |
| Pooja | 1 (0 this week) | 1 (0 this week) |
| Ananya | 0 (0 this week) | 2 (2 this week) |
| Rohan | 6 (2 this week) | 6 (2 this week) |
| Fatima | 4 (2 this week) | 2 (0 this week) |

## Event log: fewest_changes

| Emergency | Outcome | Changes | Called in |
|---|---|---|---|
| Priya sick Thu | fixed | 2 | Rohan |
| Karan sick Thu | fixed | 4 | Karan, Sneha |
| Neha sick Fri | fixed | 4 | Neha, Rohan |
| Rush Fri 17-21 +1 | fixed | 2 | Fatima |
| Amit sick Fri | fixed | 1 | - |
| Sneha sick Sat | fixed | 5 | Priya, Sneha |
| Rush Sat 17-21 +1 | fixed | 2 | Fatima |
| Vikram sick Sat | fixed | 0 | - |
| Rahul sick Sun | fixed | 6 | Neha |
| Arjun sick Sun | fixed | 4 | Arjun, Vikram |
| Rush Sun 17-21 +1 | shortfall | 1 | - |
| Pooja sick Sun | shortfall | 1 | - |

## Event log: spread_load

| Emergency | Outcome | Changes | Called in |
|---|---|---|---|
| Priya sick Thu | fixed | 2 | Rohan |
| Karan sick Thu | fixed | 4 | Karan, Sneha |
| Neha sick Fri | fixed | 4 | Ananya, Neha |
| Rush Fri 17-21 +1 | fixed | 1 | Rohan |
| Amit sick Fri | fixed | 1 | - |
| Sneha sick Sat | fixed | 5 | Priya, Sneha |
| Rush Sat 17-21 +1 | fixed | 1 | Neha |
| Vikram sick Sat | fixed | 0 | - |
| Rahul sick Sun | fixed | 5 | Amit, Vikram |
| Arjun sick Sun | fixed | 4 | Ananya, Arjun |
| Rush Sun 17-21 +1 | shortfall | 0 | - |
| Pooja sick Sun | shortfall | 1 | - |

## Weight sweep (spread the load)

Weight = cost of one recent emergency cover, in roster changes (one change is about 10,000 in the objective). The default is marked. One sequence of emergencies, so treat this as an indication, not a tuned optimum.

| Weight | Changes | Highest burden | Burden 3+ | Std dev | Short (person-h) | Hard-rule breaks |
|---|---|---|---|---|---|---|
| 0 (fewest changes) | 32 | 6 | 3 | 1.80 | 4 | 0 |
| 0.3 | 28 | 6 | 2 | 1.53 | 4 | 0 |
| 0.6 (default) | 28 | 6 | 2 | 1.53 | 4 | 0 |
| 1.2 | 30 | 5 | 2 | 1.32 | 4 | 0 |

## 10 generated sequences (fixed seeds 1–10, 12 emergencies each)

Each sequence: random days Thu–Sun, 75% absences of someone rostered that day, 25% evening rushes (+1 staff). Same sequence for both modes. Differences are *spread the load* minus *fewest changes* (negative = lower).

| Metric | Result |
|---|---|
| Sequences where the burden became more even (std dev lower) | 7/10 (2 unchanged, 1 less even) |
| Mean change in burden std dev | -0.12 |
| Mean change in total roster changes | +0.5 (range -4 to +4) |
| Mean change in highest individual burden | -0.3 |
| Mean change in people carrying 3+ covers | +0.0 |
| Outputs breaking a hard rule (both modes, all sequences) | 0 |
| Mean solve time per emergency | 48 ms fewest changes, 52 ms spread the load (single-worker CP-SAT; the app uses 8 workers) |
| Slowest single solve | 221 ms |

| Seed | Changes (fewest / spread) | Std dev (fewest / spread) | Max burden | Burden 3+ |
|---|---|---|---|---|
| 1 | 31 / 33 | 1.49 / 1.32 | 6 / 5 | 2 / 2 |
| 2 | 35 / 31 | 1.61 / 1.63 | 6 / 6 | 3 / 4 |
| 3 | 32 / 32 | 1.75 / 1.40 | 6 / 5 | 3 / 3 |
| 4 | 37 / 38 | 1.80 / 1.55 | 7 / 6 | 2 / 2 |
| 5 | 34 / 34 | 1.47 / 1.19 | 5 / 5 | 3 / 3 |
| 6 | 30 / 30 | 1.26 / 1.26 | 5 / 5 | 2 / 2 |
| 7 | 26 / 30 | 1.43 / 1.32 | 5 / 5 | 2 / 2 |
| 8 | 32 / 32 | 1.68 / 1.66 | 6 / 6 | 4 / 3 |
| 9 | 30 / 33 | 1.61 / 1.55 | 6 / 6 | 4 / 4 |
| 10 | 40 / 39 | 1.53 / 1.53 | 5 / 5 | 4 / 4 |
