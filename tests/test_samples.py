"""The 300 gold sample conversations, replayed against FakeTMS on every weekday (CI gate)."""

import asyncio
from datetime import date

import pytest

from evals.run import days_for, load_cases, run_all, run_case, summarize


@pytest.mark.parametrize("day", days_for("all"), ids=lambda d: f"{d:%a}")
def test_all_samples_pass_on_every_weekday(day):
    cases = load_cases("samples")
    assert len(cases) == 300
    results = asyncio.run(run_all(cases, [day]))
    summary = summarize(results)
    failures = [f"{r.case_id} {r.today:%a}: {r.failures}" for r in results if not r.ok]
    assert summary["accuracy"] >= 0.98, "\n".join(failures[:20])
    assert not failures, "\n".join(failures[:20])


@pytest.mark.parametrize("today", [date(2026, 12, 25), date(2026, 12, 26)])
async def test_friday_and_saturday_sunday_shift(today):
    # Friday + 2 and Saturday + 1 both land on Sunday: the agent must book Monday, not fail the write.
    cases = [c for c in load_cases("samples") if c["gold"]["action"] == "reattempt"]
    for case in cases:
        assert (await run_case(case, today)).ok
