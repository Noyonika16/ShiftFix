# Fairness experiment

The same emergencies are repaired twice: once with the fewest changes, once spreading the load.
Made-up shop, no AI. Unevenness is the standard deviation of emergency shifts per person.

## One week, different fairness weights

| Weight | Changes | Most emergencies on one person | Unevenness |
|---|---|---|---|
| 0 (ties only) | 41 | 6 | 1.70 |
| 0.3 | 30 | 6 | 1.40 |
| 0.6 (used in the app) | 30 | 6 | 1.40 |
| 1.2 | 33 | 5 | 1.19 |

## 50 random weeks, 12 emergencies each

| Spreading the load | Result |
|---|---|
| More even | 27/50 |
| No difference | 15/50 |
| Less even | 8/50 |
| Extra roster changes per week | +1.0 |
| Most emergencies on one person | -0.3 |
| Plans that broke a rule | 0 |
