"""Compare saved daily decisions with fixed-exposure and trend baselines."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

from .replay import RATINGS, Decision, Price, simulate


def _daily_utc(value: datetime) -> datetime:
    if (not isinstance(value, datetime) or value.utcoffset() != timedelta(0)
            or value.time() != datetime.min.time()):
        raise ValueError("timestamps must be UTC daily closes at midnight")
    return value.astimezone(UTC)


def compare(prices: list[Price], decisions: list[Decision], start: datetime, end: datetime,
            trend_window: int = 20, initial_cash: float = 10000,
            fee_bps: float = 10, slippage_bps: float = 5) -> dict:
    """Use warm-up prices for signals and only the declared window for returns."""
    start, end = _daily_utc(start), _daily_utc(end)
    if end < start or not prices or not decisions:
        raise ValueError("require start <= end, prices, and decisions")
    if type(trend_window) is not int or trend_window < 2:
        raise ValueError("trend_window must be an integer of at least 2")
    grid: dict[str, dict[datetime, Price]] = {}
    for price in prices:
        timestamp = _daily_utc(price.timestamp)
        if not isinstance(price.ticker, str) or not price.ticker.strip():
            raise ValueError("price ticker must be nonempty")
        if (type(price.close) not in (int, float) or not math.isfinite(price.close)
                or price.close <= 0):
            raise ValueError("all prices, including warm-up, must be finite and positive")
        series = grid.setdefault(price.ticker, {})
        if timestamp in series:
            raise ValueError("duplicate daily price")
        series[timestamp] = price
    times = sorted(next(iter(grid.values())))
    if any(sorted(series) != times for series in grid.values()):
        raise ValueError("every ticker must have the same daily price grid")
    if any(b - a != timedelta(days=1) for a, b in pairwise(times)):
        raise ValueError("daily price grid has gaps")
    if start not in times or end not in times:
        raise ValueError("evaluation start and end must be supplied daily closes")

    seen = set()
    for decision in decisions:
        timestamp = _daily_utc(decision.timestamp)
        key = (decision.ticker, timestamp)
        if key in seen:
            raise ValueError("duplicate decision")
        seen.add(key)
        if decision.ticker not in grid or decision.rating not in RATINGS:
            raise ValueError("decision ticker or rating is invalid")
        if timestamp not in times or timestamp + timedelta(days=1) > end:
            raise ValueError("every decision needs a known close and a later evaluation fill")
    schedule = sorted({timestamp for _, timestamp in seen})
    if seen != {(ticker, timestamp) for ticker in grid for timestamp in schedule}:
        raise ValueError("decisions must cover every ticker at every decision timestamp")
    if start != schedule[0] + timedelta(days=1):
        raise ValueError("evaluation must start at the first close strictly after the first decision")

    trend, signal_audit = [], []
    for timestamp in schedule:
        position = times.index(timestamp)
        if position + 1 < trend_window:
            raise ValueError(f"insufficient contiguous warm-up for {timestamp.isoformat()}")
        window = times[position + 1 - trend_window:position + 1]
        for ticker, series in sorted(grid.items()):
            mean = math.fsum(series[t].close for t in window) / trend_window
            close = series[timestamp].close
            rating = "Buy" if close > mean else "Sell"
            trend.append(Decision(timestamp, ticker, rating))
            signal_audit.append({"timestamp": timestamp.isoformat(), "ticker": ticker,
                                 "close": close, "sma": mean, "rating": rating,
                                 "history_start": window[0].isoformat(),
                                 "history_end": window[-1].isoformat()})
    evaluation = [price for price in prices if start <= price.timestamp <= end]
    kwargs = {"initial_cash": initial_cash, "fee_bps": fee_bps, "slippage_bps": slippage_bps}
    agent = simulate(evaluation, decisions, **kwargs)
    fixed = [Decision(schedule[0], ticker, "Underweight") for ticker in sorted(grid)]
    fixed_result = simulate(evaluation, fixed, **kwargs)
    trend_result = simulate(evaluation, trend, **kwargs)
    strategies = {"agent": agent["agent"], "cash": agent["cash"],
                  "buy_hold": agent["buy_hold"], "fixed25": fixed_result["agent"],
                  "trend": trend_result["agent"]}
    for stats in strategies.values():
        stats["mean_observed_exposure"] = math.fsum(row["exposure"] for row in stats["equity"]) / len(stats["equity"])
    return {
        "schema_version": 1, "kind": "exploratory_daily_comparison",
        "settings": {**agent["settings"], "evaluation_start": start.isoformat(),
                     "evaluation_end": end.isoformat(), "trend_window": trend_window,
                     "trend_rule": "Buy when close > trailing SMA, otherwise Sell",
                     "fixed25_rule": "25 percent initial investment, no rebalancing"},
        "tickers": sorted(grid), "decision_schedule": [t.isoformat() for t in schedule],
        "input_price_rows": len(prices), "evaluation_price_rows": len(evaluation),
        "decision_counts": agent["decision_counts"], "agent_decisions": agent["decisions"],
        "trend_signals": signal_audit, "trend_decisions": trend_result["decisions"],
        "fixed25_decisions": fixed_result["decisions"], "strategies": strategies,
        "warnings": [
            "This exploratory comparison does not establish a trading edge.",
            "Agent results execute the evaluator's rating policy, not the full prose recommendation.",
            "Model pretraining and unarchived historical feeds can contaminate retrospective decisions.",
            "Warm-up prices affect trend signals but never portfolio metrics.",
            "The trend baseline trades only on the same schedule as the agent.",
            "REVIEW decisions remain visible and keep existing holdings unchanged.",
        ],
    }


def render_report(result: dict) -> str:
    settings = result["settings"]
    lines = ["# Exploratory daily comparison", "",
             f"Evaluation closes run from {settings['evaluation_start']} through {settings['evaluation_end']}.",
             f"Assets: {', '.join(result['tickers'])}. Decision dates: {len(result['decision_schedule'])}.",
             f"Initial cash: ${settings['initial_cash']:,.2f}. Fees: {settings['fee_bps']} bps. Slippage: {settings['slippage_bps']} bps.",
             "No terminal liquidation. Warm-up bars are excluded from all portfolio metrics.", "",
             "| Strategy | Final equity | Return | Drawdown | Fills | Mean exposure |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for name, stats in result["strategies"].items():
        lines.append(f"| {name} | ${stats['final_equity']:,.2f} | {stats['total_return']:.2%} | "
                     f"{stats['max_drawdown']:.2%} | {stats['trades']} | {stats['mean_observed_exposure']:.2%} |")
    lines += ["", "Decision coverage", "", json.dumps(result["decision_counts"], sort_keys=True), "",
              "Baseline rules", "", settings["fixed25_rule"] + ".",
              f"Trend uses {settings['trend_window']} closes available at each agent decision timestamp. "
              "A close above its trailing mean means Buy; otherwise Sell. All fills are strictly later.",
              "", *result["warnings"], "", "Full fills, equity curves, signals, settings, and input hashes are in report.json."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, nargs="+", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--trend-window", type=int, default=20)
    parser.add_argument("--initial-cash", type=float, default=10000)
    parser.add_argument("--fee-bps", type=float, default=10)
    parser.add_argument("--slippage-bps", type=float, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise FileExistsError(f"refusing to reuse output directory: {args.output}")
        inputs = []

        def rows(path):
            raw = path.read_bytes()
            inputs.append({"path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest()})
            return csv.DictReader(io.StringIO(raw.decode("utf-8")))

        prices = [Price(datetime.fromisoformat(row["timestamp"]), row["ticker"], float(row["close"]))
                  for row in rows(args.prices)]
        decisions = [Decision(datetime.fromisoformat(row["timestamp"]), row["ticker"], row["rating"])
                     for path in args.decisions for row in rows(path)]
        result = compare(prices, decisions, datetime.fromisoformat(args.start),
                         datetime.fromisoformat(args.end), args.trend_window, args.initial_cash,
                         args.fee_bps, args.slippage_bps)
        result["inputs"] = inputs
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (args.output / "report.md").write_text(render_report(result), encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"Comparison failed: {exc}\n")
    print(render_report(result))
    print(f"Saved comparison to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
