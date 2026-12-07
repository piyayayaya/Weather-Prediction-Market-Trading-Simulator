from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
import unittest
from unittest.mock import Mock

import main as strategy
from kalshi_market_data import DataError, KalshiClient, normalize_order_book
from paper_trading import PaperLedger, evaluate_market, paper_account, taker_fee
from weather_contracts import is_tradeable, parse_weather_contract, settlement_payout
from weather_forecasts import forecast_times, window_total


SERIES = {"settlement_sources": [{"name": "The Weather Company"}]}
MARKET = {
    "ticker": "KXRAIN-26DEC07-CMH", "event_ticker": "KXRAIN-26DEC07",
    "market_type": "binary", "notional_value_dollars": "1.0000",
    "rules_primary": "If the total precipitation at CLICMH in Columbus in Dec 7, 2026 "
                     "is strictly greater than 0 inches, then the market resolves to Yes.",
    "rules_secondary": "The Weather Company. Trace amounts are counted as 0 inches.",
    "strike_type": "greater", "floor_strike": 0,
    "status": "active", "open_time": "2026-12-06T10:10:00Z",
    "close_time": "2026-12-08T05:00:00Z",
}
GRID = [{"start": "0", "end": "1", "step": ".001"}]


def sample_book(yes=(".940", "10.00"), no=(".040", "24.00")):
    obj = {"orderbook_fp": {"yes_dollars": [yes] if yes else [],
                            "no_dollars": [no] if no else []}}
    return normalize_order_book(obj, GRID, datetime.now(timezone.utc))


class ContractTests(unittest.TestCase):
    def test_zero_and_trace_model_boundaries(self):
        contract = parse_weather_contract(MARKET, SERIES)
        self.assertEqual(date(2026, 12, 7), contract.day)
        self.assertFalse(contract.is_yes(0))
        self.assertFalse(contract.modeled_yes(.004))
        self.assertTrue(contract.modeled_yes(.005))
        self.assertEqual(.5, strategy.empirical_event_probability(.004, [0, .001], contract.modeled_yes))
        self.assertEqual(1, strategy.empirical_rainfall_probability(0, [0], 0))

    def test_conflicting_metadata(self):
        for update in ({"floor_strike": .5}, {"event_ticker": "KXRAIN-26DEC08"},
                       {"rules_secondary": "Different settlement terms"}):
            with self.subTest(update=update), self.assertRaises(DataError):
                parse_weather_contract(MARKET | update, SERIES)

    def test_window_sums_hours_ending_in_the_contract_interval(self):
        contract = parse_weather_contract(MARKET, SERIES)
        times = [(contract.start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M")
                 for i in range(26)]
        values = [99] + [.01] * 24 + [99]
        payload = {"utc_offset_seconds": 0, "hourly_units": {"precipitation": "inch"},
                   "hourly": {"time": times, "precipitation": values}}
        self.assertEqual(.24, window_total(contract, payload))
        values[24] = None
        with self.assertRaises(DataError):
            window_total(contract, payload)

    def test_market_lifecycle_and_exceptional_settlement(self):
        contract = parse_weather_contract(MARKET, SERIES)
        self.assertTrue(is_tradeable(MARKET, forecast_times(contract)[1]))
        self.assertFalse(is_tradeable(MARKET, contract.end))
        self.assertIsNone(settlement_payout(MARKET | {"status": "determined", "result": "yes"}))
        self.assertEqual(Decimal(".42"), settlement_payout({
            "status": "finalized", "result": "scalar", "settlement_value_dollars": ".42",
        }))

    def test_training_excludes_unavailable_outcomes(self):
        origin = datetime(2026, 12, 1, tzinfo=timezone.utc)
        decided = [origin + timedelta(days=i) for i in range(4)]
        settled = [value + timedelta(days=2) for value in decided]
        self.assertEqual([0, 1], strategy.training_indices(3, decided, settled))


class ExecutionTests(unittest.TestCase):
    def test_sub_cent_and_fractional_book(self):
        book = sample_book((".935", "10.50"))
        self.assertEqual(Decimal(".065"), book.ask("no").price)
        self.assertEqual(Decimal("10.50"), book.ask("no").quantity)
        self.assertIsNone(sample_book(yes=None).ask("no"))
        with self.assertRaises(DataError):
            sample_book((".960", "10"))
        with self.assertRaises(DataError):
            sample_book((".9404", "10"))

    def test_fee_and_depth_aware_fill(self):
        fills, edges, _ = evaluate_market(sample_book(), .8235, Decimal(100), {}, Decimal(1))
        self.assertEqual([("buy", "no", 10)], [(f.action, f.side, f.quantity) for f in fills])
        self.assertEqual(Decimal(".0395"), fills[0].fee)
        self.assertEqual(Decimal(".1125"), edges["no"])
        self.assertEqual(Decimal(".0040"), taker_fee(Decimal(".06"), 1, Decimal(1), "sell"))

    def test_partial_exit_does_not_reuse_displayed_depth(self):
        fills, _, _ = evaluate_market(
            sample_book((".450", "7"), (".500", "25")), .10, Decimal(100),
            {"yes": 10}, Decimal(1),
        )
        self.assertEqual([("sell", "yes", 7)], [(f.action, f.side, f.quantity) for f in fills])

    def test_repeat_payout_cannot_credit_account_twice(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        ledger = PaperLedger(connection, "CLICMH")
        ticker = MARKET["ticker"]
        with connection:
            ledger.record("snapshot", {"ticker": ticker, "paper_fills": [
                {"side": "no", "action": "buy", "quantity": 10, "price": ".06", "fee": ".0395"},
            ]})
        client = Mock()
        client.get_market.return_value = {"status": "finalized", "result": "no"}
        ledger.reconcile(client)
        ledger.reconcile(client)
        self.assertEqual((Decimal("109.3605"), {"no": 0, "yes": 0}), paper_account(connection, ticker))

    def test_pagination(self):
        client = KalshiClient(Mock())
        client._get = Mock(side_effect=[
            {"markets": [{"ticker": "one"}], "cursor": "next"},
            {"markets": [{"ticker": "two"}], "cursor": ""},
        ])
        self.assertEqual(["one", "two"], [m["ticker"] for m in client.list_weather_markets()])
        self.assertEqual("next", client._get.call_args.args[1]["cursor"])


if __name__ == "__main__":
    unittest.main()
