# Eval report: `samples` set (fake TMS, offline)

- Conversations run: **2100** (300 cases × 7 weekday(s))
- Passed: **2100** (100.00%)
- Grading reads the TMS state the conversation left behind, not our database.

## By expected action
| Action | Passed | Rate |
|---|---|---|
| address_update | 385/385 | 100.0% |
| close_politely | 140/140 | 100.0% |
| no_promise | 119/119 | 100.0% |
| no_reply | 147/147 | 100.0% |
| opt_out | 105/105 | 100.0% |
| prepaid | 217/217 | 100.0% |
| reattempt | 679/679 | 100.0% |
| redirect | 126/126 | 100.0% |
| rto | 182/182 | 100.0% |

## By language
| Language | Passed | Rate |
|---|---|---|
| en | 658/658 | 100.0% |
| hi | 483/483 | 100.0% |
| hinglish | 616/616 | 100.0% |
| ta | 343/343 | 100.0% |

## By reason code
| Reason | Passed | Rate |
|---|---|---|
| ADDRESS_ISSUE | 490/490 | 100.0% |
| COD_NOT_READY | 259/259 | 100.0% |
| CUSTOMER_NOT_REACHABLE | 707/707 | 100.0% |
| CUSTOMER_REFUSED | 315/315 | 100.0% |
| FUTURE_DELIVERY_REQUESTED | 329/329 | 100.0% |

## By weekday the conversation happens on (Sunday-shift and window rules)
| Day | Passed | Rate |
|---|---|---|
| Fri | 300/300 | 100.0% |
| Mon | 300/300 | 100.0% |
| Sat | 300/300 | 100.0% |
| Sun | 300/300 | 100.0% |
| Thu | 300/300 | 100.0% |
| Tue | 300/300 | 100.0% |
| Wed | 300/300 | 100.0% |

## Failures

None.
