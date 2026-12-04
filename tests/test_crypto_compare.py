import csv
import json
import math
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from crypto_benchmark.compare import compare
from crypto_benchmark.replay import Decision, Price


def day(number):
    return datetime(2026, 1, number, tzinfo=UTC)


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.prices = [Price(day(n), "BTC-USD", value)
                       for n, value in enumerate((10, 20, 30, 60, 30, 15), 1)]
        self.decisions = [Decision(day(3), "BTC-USD", "Sell"),
                          Decision(day(5), "BTC-USD", "Buy")]

    def run_comparison(self, **changes):
        options = {"prices": self.prices, "decisions": self.decisions,
                   "start": day(4), "end": day(6), "trend_window": 3,
                   "initial_cash": 1000, "fee_bps": 0, "slippage_bps": 0}
        return compare(**(options | changes))

    def test_literal_results_and_warmup_exclusion(self):
        result = self.run_comparison()
        for key, expected in {"agent": 1000, "cash": 1000, "buy_hold": 250,
                              "fixed25": 812.5, "trend": 250}.items():
            self.assertAlmostEqual(result["strategies"][key]["final_equity"], expected)
        self.assertEqual(result["strategies"]["trend"]["max_drawdown"], 0.75)
        self.assertEqual(result["evaluation_price_rows"], 3)
        for strategy in result["strategies"].values():
            self.assertEqual([row["timestamp"] for row in strategy["equity"]],
                             [day(n).isoformat() for n in (4, 5, 6)])
        self.assertEqual(result["trend_signals"][0]["sma"], 20)
        self.assertEqual(result["trend_signals"][1]["sma"], 40)
        self.assertEqual([row["execution_timestamp"] for row in result["trend_decisions"]],
                         [day(4).isoformat(), day(6).isoformat()])

    def test_future_prices_do_not_change_earlier_signals(self):
        result = self.run_comparison(prices=[*self.prices[:-1], Price(day(6), "BTC-USD", 600)])
        self.assertEqual([(row["rating"], row["sma"]) for row in result["trend_signals"]],
                         [("Buy", 20), ("Sell", 40)])
        self.assertEqual(result["strategies"]["trend"]["final_equity"], 10000)
        self.assertEqual(result["trend_signals"][1]["history_end"], day(5).isoformat())

    def test_fixed25_buys_only_once_and_costs_are_applied(self):
        decisions = [Decision(day(3), "BTC-USD", "Underweight"),
                     Decision(day(5), "BTC-USD", "Underweight")]
        result = self.run_comparison(decisions=decisions, fee_bps=100)
        fixed = result["strategies"]["fixed25"]
        self.assertAlmostEqual(fixed["final_equity"], 812.5 / 1.0025)
        self.assertAlmostEqual(fixed["fees"], 2.5 / 1.0025)
        self.assertEqual(fixed["trades"], 1)
        self.assertEqual(result["strategies"]["agent"]["trades"], 2)

    def test_price_and_decision_grids_must_be_complete(self):
        extra = [Price(p.timestamp, "ETH-USD", p.close * 2) for p in self.prices]
        full = self.decisions + [Decision(d.timestamp, "ETH-USD", d.rating) for d in self.decisions]
        result = self.run_comparison(prices=self.prices + extra, decisions=full)
        self.assertEqual(result["strategies"]["fixed25"]["final_equity"], 812.5)
        cases = [
            {"prices": self.prices + extra, "decisions": full[:-1]},
            {"prices": self.prices + extra[:-1], "decisions": full},
            {"prices": self.prices[1:], "trend_window": 3},
            {"prices": self.prices[:1] + self.prices[2:]},
            {"prices": self.prices + self.prices[:1]},
            {"decisions": self.decisions + self.decisions[:1]},
            {"decisions": [*self.decisions, Decision(day(6), "BTC-USD", "Hold")]},
            {"decisions": [Decision(day(3), "BTC-USD", "Invalid")]},
            {"start": day(5)}, {"end": day(7)}, {"trend_window": True},
        ]
        for options in cases:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.run_comparison(**options)

    def test_invalid_warmup_and_noncanonical_timestamps_fail(self):
        for value in (math.nan, math.inf, 0, -1, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_comparison(prices=[Price(day(1), "BTC-USD", value), *self.prices[1:]])
        for stamp in (day(4).replace(tzinfo=None), day(4) + timedelta(hours=1),
                      day(4).astimezone(timezone(timedelta(hours=2)))):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                self.run_comparison(start=stamp)

    def test_real_cli_combines_files_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prices = root / "prices.csv"
            with prices.open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(("timestamp", "ticker", "close"))
                writer.writerows((p.timestamp.isoformat(), p.ticker, p.close) for p in self.prices)
            paths = []
            for number, decision in enumerate(self.decisions):
                path = root / f"decisions-{number}.csv"
                path.write_text("timestamp,ticker,rating\n"
                                f"{decision.timestamp.isoformat()},{decision.ticker},{decision.rating}\n")
                paths.append(str(path))
            output = root / "report"
            command = [sys.executable, "-m", "crypto_benchmark.compare", "--prices", str(prices),
                       "--decisions", *paths, "--start", day(4).isoformat(), "--end", day(6).isoformat(),
                       "--trend-window", "3", "--initial-cash", "1000", "--fee-bps", "0",
                       "--slippage-bps", "0", "--output", str(output)]
            run = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            result = json.loads((output / "report.json").read_text())
            self.assertEqual(result["strategies"]["fixed25"]["final_equity"], 812.5)
            self.assertEqual(len(result["inputs"]), 3)
            self.assertIn("| fixed25 | $812.50", (output / "report.md").read_text())
            again = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(again.returncode, 2)
            self.assertIn("refusing to reuse", again.stderr)


if __name__ == "__main__":
    unittest.main()
