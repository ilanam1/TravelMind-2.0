"""The live-validation spend ledger counts every permitted paid request, including failed ones (no paid calls here)."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation" / "stage_6_18"))
import live_validation as L  # noqa: E402


class FakeAgent:
    """Stands in for AttractionIntelligence: runs scripted requests against the ledger, then optionally raises."""

    def __init__(self, ledger, script, error=None):
        self.ledger, self.script, self.error = ledger, script, error

    async def refresh(self, targets, city, zone):
        trace: dict = {}
        for cost in self.script:  # one entry per paid request; None = no usage estimate was produced
            self.ledger.attach(trace)
            assert self.ledger.can_start(16, .60)
            self.ledger.started()
            if cost is not None:
                trace["estimated_usd" if len(trace) % 2 == 0 else "extract_estimated_usd"] = cost
        if self.error:
            raise self.error
        return "available"


def run(ledger, script, error=None):
    return asyncio.run(L.run_refresh(FakeAgent(ledger, script, error), ledger, None, "Paris", "Europe/Paris"))


def test_known_costs_are_banked_on_success():
    ledger = L.Ledger(reserve=.05)
    assert run(ledger, [.012, .02])[1] is None
    assert ledger.requests == 2 and round(ledger.total(), 4) == .032 and ledger.unknown == 0


def test_exception_after_a_request_still_charges_its_cost_or_the_reserve():
    ledger = L.Ledger(reserve=.05)
    _, error = run(ledger, [.01, None], RuntimeError("boom"))
    assert isinstance(error, RuntimeError)
    assert ledger.requests == 2 and ledger.unknown == 1 and round(ledger.total(), 4) == .06  # .01 + reserve


def test_unknown_usage_is_charged_at_the_reserve_and_counts_toward_the_limit():
    ledger = L.Ledger(reserve=.05)
    for _ in range(11):
        run(ledger, [None])
    assert ledger.requests == 11 and round(ledger.total(), 2) == .55
    # Only .05 of the .60 limit remains: another request needs a full reserve beyond the banked total.
    run(ledger, [None])
    assert not ledger.can_start(16, .60)  # .60 banked: no further request is allowed


def test_request_count_limit_applies_even_when_costs_are_tiny():
    ledger = L.Ledger(reserve=.05)
    for _ in range(16):
        run(ledger, [.001])
    assert not ledger.can_start(16, .60)


def test_open_request_is_counted_before_it_finishes():
    ledger = L.Ledger(reserve=.05)
    ledger.attach({})
    ledger.started()
    assert ledger.total() == .05  # in flight, estimate unknown yet
