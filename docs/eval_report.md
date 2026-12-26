# Eval report: `edge+samples` set (agent mode)

- Conversations run: **2737** (391 cases across 7 weekday(s))
- Passed: **2737** (100.00%)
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
| reattempt | 938/938 | 100.0% |
| redirect | 154/154 | 100.0% |
| rto | 224/224 | 100.0% |

## By language
| Language | Passed | Rate |
|---|---|---|
| en | 1092/1092 | 100.0% |
| hi | 546/546 | 100.0% |
| hinglish | 714/714 | 100.0% |
| ta | 385/385 | 100.0% |

## By reason code
| Reason | Passed | Rate |
|---|---|---|
| ADDRESS_ISSUE | 581/581 | 100.0% |
| COD_NOT_READY | 336/336 | 100.0% |
| CUSTOMER_NOT_REACHABLE | 1120/1120 | 100.0% |
| CUSTOMER_REFUSED | 364/364 | 100.0% |
| FUTURE_DELIVERY_REQUESTED | 336/336 | 100.0% |

## By weekday (Sunday-shift and window rules)
| Day | Passed | Rate |
|---|---|---|
| Fri | 384/384 | 100.0% |
| Mon | 377/377 | 100.0% |
| Sat | 384/384 | 100.0% |
| Sun | 391/391 | 100.0% |
| Thu | 377/377 | 100.0% |
| Tue | 377/377 | 100.0% |
| Wed | 447/447 | 100.0% |

## Failures

None.
