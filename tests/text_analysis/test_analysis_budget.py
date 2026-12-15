
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.text_analysis.evaluation.bench import BudgetError, Ledger, TransportError


def test_cumulative_budget_keeps_interrupted_reservation():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "cost.jsonl"
        first = Ledger(path, 1)
        identifier = first.reserve(.6)
        second = Ledger(path, 1)
        with TestCase().assertRaises(BudgetError):
            second.reserve(.41)
        second.settle(dict(reservation=identifier, usd_peak=.2))
        with TestCase().assertRaises(BudgetError):
            second.reserve(.7)
        Ledger(path, 1).reserve(.7)
        assert first.totals() == (.2, .7)
        with TestCase().assertRaises(BudgetError):
            first.reserve(.2)



def test_balance_refusal_stops_other_jobs_without_reserving_again():
    with TemporaryDirectory() as tmp:
        ledger = Ledger(Path(tmp) / "cost.jsonl", 1)
        ident = ledger.reserve(.1)
        ledger.settle({"reservation":ident, "error":402, "reserved_usd":.1})
        assert ledger.totals() == (.1, 0)
        with TestCase().assertRaises(TransportError):
            ledger.reserve(.1)
        assert ledger.totals() == (.1, 0)
