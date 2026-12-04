import csv
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from crypto_benchmark.forecast import score_forecasts
from crypto_benchmark.replay import Price


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.cutoff = datetime(2025, 1, 2, tzinfo=UTC)

    def decision(self, ticker="BTC-USD", day=0, short="UP", long="DOWN", action="HOLD"):
        return {"ticker": ticker, "available_at": (self.cutoff + timedelta(days=day)).isoformat(),
                "benchmark_decision": {"action": action, "fraction": 0,
                                       "forecast_24h": short, "forecast_7d": long}}

    def price(self, day, close, ticker="BTC-USD"):
        return Price(self.cutoff + timedelta(days=day), ticker, close)

    def test_exact_horizons_score_forecasts_even_when_action_is_hold(self):
        prices = [self.price(0, 100), self.price(1, 110), self.price(2, 60),
                  self.price(7, 90), self.price(8, 200)]
        result = score_forecasts(prices, [self.decision()])
        self.assertEqual(result["horizons"]["24h"]["accuracy"], 1)
        self.assertEqual(result["horizons"]["7d"]["accuracy"], 1)
        self.assertEqual([(row["endpoint_close"], row["observed"], row["status"])
                          for row in result["records"]], [(110, "UP", "correct"), (90, "DOWN", "correct")])
        self.assertEqual(result["horizons"]["24h"]["confusion"]["UP"]["UP"], 1)
        self.assertEqual(result["horizons"]["7d"]["baselines"]["scored"]["UP"]["accuracy"], 0)
        incorrect = score_forecasts(prices, [self.decision(short="DOWN", long="UP")])
        self.assertEqual(incorrect["horizons"]["24h"]["incorrect"], 1)
        self.assertEqual(incorrect["horizons"]["7d"]["accuracy"], 0)
        self.assertEqual(incorrect["horizons"]["24h"]["confusion"]["DOWN"]["UP"], 1)

    def test_flat_band_includes_both_boundaries_and_detects_values_beyond(self):
        cases = [(100.5, "FLAT"), (99.5, "FLAT"), (100.500001, "UP"), (99.499999, "DOWN")]
        for close, observed in cases:
            with self.subTest(close=close):
                result = score_forecasts([self.price(0, 100), self.price(1, close), self.price(7, close)],
                                         [self.decision(short=observed, long=observed)])
                self.assertEqual([row["observed"] for row in result["records"]], [observed, observed])
                self.assertEqual(result["horizons"]["24h"]["correct"], 1)

    def test_missing_exact_endpoint_is_unscored_without_nearest_substitution(self):
        result = score_forecasts([self.price(0, 100), self.price(2, 110), self.price(8, 90)],
                                 [self.decision()])
        for horizon in ("24h", "7d"):
            self.assertEqual(result["horizons"][horizon]["missing"], 1)
            self.assertEqual(result["horizons"][horizon]["score_coverage"], 0)
            self.assertIsNone(result["horizons"][horizon]["accuracy"])
        self.assertEqual(result["records"][0]["missing_reason"], "exact_endpoint_close_unavailable")
        complete = score_forecasts([self.price(0, 100), self.price(1, 110), self.price(7, 90)],
                                   [self.decision()])
        self.assertEqual(complete["horizons"]["24h"]["correct"], 1)

    def test_abstentions_keep_coverage_and_all_outcome_baselines_visible(self):
        prices = [self.price(0, 100), self.price(1, 110), self.price(7, 90),
                  self.price(0, 100, "ETH-USD"), self.price(1, 90, "ETH-USD")]
        result = score_forecasts(prices, [self.decision(), self.decision("ETH-USD", short="ABSTAIN", long="ABSTAIN")])
        short, long = result["horizons"]["24h"], result["horizons"]["7d"]
        self.assertEqual((short["correct"], short["incorrect"], short["abstained"], short["missing"]), (1, 0, 1, 0))
        self.assertEqual((short["accuracy"], short["prediction_coverage"], short["score_coverage"]), (1, 0.5, 0.5))
        self.assertEqual(short["baselines"]["scored"]["UP"]["accuracy"], 1)
        self.assertEqual(short["baselines"]["all_available"]["UP"]["accuracy"], 0.5)
        self.assertEqual((long["abstained"], long["abstentions"], long["missing"]), (0, 1, 1))

    def test_missing_reference_duplicates_and_invalid_values_are_rejected(self):
        valid_prices = [self.price(0, 100), self.price(1, 110)]
        cases = [
            (valid_prices, [self.decision(day=2)], 50),
            (valid_prices + [self.price(0, 99)], [self.decision()], 50),
            (valid_prices, [self.decision(), self.decision()], 50),
            (valid_prices, [self.decision(short="Buy")], 50),
            (valid_prices, [self.decision(long=True)], 50),
            (valid_prices, [self.decision()], True),
            (valid_prices, [self.decision()], float("nan")),
            (valid_prices, [self.decision()], 10000),
            ([self.price(0, True)], [self.decision()], 50),
            ([self.price(0, float("inf"))], [self.decision()], 50),
            ([self.price(0, 0)], [self.decision()], 50),
            ([Price(datetime(2025, 1, 2), "BTC-USD", 100)], [self.decision()], 50),
            (valid_prices, [{**self.decision(), "available_at": "2025-01-02"}], 50),
        ]
        for prices, decisions, band in cases:
            with self.subTest(prices=prices, decisions=decisions, band=band), self.assertRaises(ValueError):
                score_forecasts(prices, decisions, band)

    def test_real_cli_scores_saved_jsonl_and_refuses_output_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prices = root / "prices.csv"
            with prices.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["timestamp", "ticker", "close"])
                writer.writeheader()
                writer.writerows({"timestamp": p.timestamp.isoformat(), "ticker": p.ticker, "close": p.close}
                                 for p in [self.price(0, 100), self.price(1, 110), self.price(7, 90)])
            decisions = root / "decisions.jsonl"
            decisions.write_text(json.dumps(self.decision()) + "\n")
            command = [sys.executable, "-m", "crypto_benchmark.forecast", "--prices", str(prices),
                       "--decisions", str(decisions), "--output", str(root / "report")]
            first = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            report = json.loads((root / "report/report.json").read_text())
            self.assertEqual(report["horizons"]["24h"]["correct"], 1)
            self.assertEqual(report["horizons"]["7d"]["correct"], 1)
            self.assertEqual(len(report["inputs"][0]["sha256"]), 64)
            self.assertIn("100.00%", (root / "report/report.md").read_text())
            second = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(second.returncode, 2)
            self.assertIn("refusing to reuse", second.stderr)


if __name__ == "__main__":
    unittest.main()
