# CP-SAT compared with MILP (SCIP)

All test messages that need solving. The MILP model is separate code with different maths.

| Check | Result |
|---|---|
| Same answer (possible / impossible) | 69/69 |
| Same best cost, when possible | 57/57 |
| CP-SAT agrees with the expected label | 69/69 |
| Middle solve time, CP-SAT | 34 ms |
| Middle solve time, MILP | 39 ms |

Differences: none.

## Bigger shops

Copies of the demo shop, 1 absence per 5 copies, one run each, 60 second limit, 2 CPU cores.

| Staff | CP-SAT | MILP |
|---|---|---|
| 12 | 0.0 s | 0.0 s |
| 60 | 0.2 s | 0.2 s |
| 120 | 3.3 s | 0.5 s |
| 300 | 23.0 s | 2.6 s |
