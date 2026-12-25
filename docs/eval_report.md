# Eval report: `edge+samples` set (agent mode)

- Conversations run: **2716** (388 cases across 7 weekday(s))
- Passed: **2716** (100.00%)
- Grading reads the TMS state the conversation left behind, not our database.

## By expected action
| Action | Passed | Rate |
|---|---|---|
| address_and_reattempt | 7/7 | 100.0% |
| address_update | 455/455 | 100.0% |
| ask | 28/28 | 100.0% |
| close_politely | 168/168 | 100.0% |
| handoff | 28/28 | 100.0% |
| no_promise | 168/168 | 100.0% |
| no_reply | 147/147 | 100.0% |
| opt_out | 175/175 | 100.0% |
| prepaid | 245/245 | 100.0% |
| reattempt | 924/924 | 100.0% |
| redirect | 154/154 | 100.0% |
| rto | 217/217 | 100.0% |

## By language
| Language | Passed | Rate |
|---|---|---|
| en | 1071/1071 | 100.0% |
| hi | 546/546 | 100.0% |
| hinglish | 714/714 | 100.0% |
| ta | 385/385 | 100.0% |

## By reason code
| Reason | Passed | Rate |
|---|---|---|
| ADDRESS_ISSUE | 581/581 | 100.0% |
| COD_NOT_READY | 336/336 | 100.0% |
| CUSTOMER_NOT_REACHABLE | 1099/1099 | 100.0% |
| CUSTOMER_REFUSED | 364/364 | 100.0% |
| FUTURE_DELIVERY_REQUESTED | 336/336 | 100.0% |

## By weekday (Sunday-shift and window rules)
| Day | Passed | Rate |
|---|---|---|
| Fri | 381/381 | 100.0% |
| Mon | 374/374 | 100.0% |
| Sat | 381/381 | 100.0% |
| Sun | 388/388 | 100.0% |
| Thu | 374/374 | 100.0% |
| Tue | 374/374 | 100.0% |
| Wed | 444/444 | 100.0% |

## Failures

None.
