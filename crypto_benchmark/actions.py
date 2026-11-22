"""Run explicit crypto actions chronologically and score independent forecasts."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from tradingagents.agents.schemas import BenchmarkPortfolioDecision
from tradingagents.portfolio import PortfolioContext, Position

from .compare import compare
from .replay import Decision, Price
from .run import _RECORDED_SETTINGS, _cell_config, _provenance, _runtime, build_run_plan

FLAT_BAND_BPS = 50


@dataclass
class Sleeve:
    cash: float
    units: float = 0.0


class ActionLedger:
    """One chronological owner for cash sleeves, pending orders, and fills."""

    def __init__(self, prices: list[Price], initial_cash: float, fee_bps: float,
                 slippage_bps: float, evaluation_start: datetime):
        self.grid = {ticker: {} for ticker in sorted({p.ticker for p in prices})}
        for price in prices:
            self.grid[price.ticker][price.timestamp] = price.close
        self.times = sorted(next(iter(self.grid.values())))
        self.book = {ticker: Sleeve(initial_cash / len(self.grid)) for ticker in self.grid}
        self.initial_cash = initial_cash
        self.fee = fee_bps / 10000
        self.slippage = slippage_bps / 10000
        self.evaluation_start = evaluation_start
        self.cursor = -1
        self.orders: list[dict] = []
        self.pending: dict[datetime, list[dict]] = {}
        self.fills: list[dict] = []
        self.equity: list[dict] = []
        self.seen: set[tuple[str, datetime]] = set()

    def advance(self, cutoff: datetime) -> None:
        if self.cursor >= 0 and cutoff < self.times[self.cursor]:
            raise ValueError("the ledger cannot move backwards")
        while self.cursor + 1 < len(self.times) and self.times[self.cursor + 1] <= cutoff:
            self.cursor += 1
            timestamp = self.times[self.cursor]
            for order in self.pending.pop(timestamp, []):
                self._fill(order, timestamp)
            if timestamp >= self.evaluation_start:
                cash = math.fsum(p.cash for p in self.book.values())
                invested = math.fsum(p.units * self.grid[ticker][timestamp]
                                     for ticker, p in self.book.items())
                equity = cash + invested
                if not math.isfinite(equity) or equity <= 0:
                    raise ValueError("nonfinite or nonpositive portfolio equity")
                self.equity.append({"timestamp": timestamp.isoformat(), "equity": equity,
                                    "cash": cash, "exposure": invested / equity})

    def portfolio(self, ticker: str, cutoff: datetime) -> PortfolioContext:
        self.advance(cutoff)
        position = self.book[ticker]
        return PortfolioContext(cash=position.cash, currency="USD", positions=[
            Position(ticker=ticker, quantity=position.units),
        ])

    def submit(self, ticker: str, cutoff: datetime, decision: BenchmarkPortfolioDecision) -> dict:
        decision = BenchmarkPortfolioDecision.model_validate(decision)
        if self.cursor < 0 or self.times[self.cursor] != cutoff:
            raise ValueError("advance to the exact decision cutoff before submitting")
        if (ticker, cutoff) in self.seen:
            raise ValueError("duplicate action for ticker and cutoff")
        position = self.book[ticker]
        if decision.action == "BUY" and position.cash <= 0:
            raise ValueError("BUY requires available cash")
        if decision.action == "SELL" and position.units <= 0:
            raise ValueError("SELL requires held units")
        next_index = bisect_right(self.times, cutoff)
        if next_index == len(self.times):
            raise ValueError("every decision requires a strictly later price")
        self.seen.add((ticker, cutoff))
        order = {"ticker": ticker, "available_at": cutoff.isoformat(),
                 "action": decision.action, "fraction": decision.fraction,
                 "scheduled_at": self.times[next_index].isoformat(),
                 "status": "hold" if decision.action == "HOLD" else "pending"}
        self.orders.append(order)
        if decision.action != "HOLD":
            self.pending.setdefault(self.times[next_index], []).append(order)
        return dict(order)

    def _fill(self, order: dict, timestamp: datetime) -> None:
        ticker, fraction = order["ticker"], order["fraction"]
        position = self.book[ticker]
        mark = self.grid[ticker][timestamp]
        buy = order["action"] == "BUY"
        execution = mark * (1 + self.slippage if buy else 1 - self.slippage)
        if buy:
            budget = position.cash * fraction
            units = budget / (execution * (1 + self.fee))
            notional = units * execution
            commission = notional * self.fee
            position.cash -= budget
            position.units += units
        else:
            units = position.units * fraction
            notional = units * execution
            commission = notional * self.fee
            position.cash += notional - commission
            position.units -= units
        if not all(math.isfinite(v) and v >= 0 for v in (position.cash, position.units)):
            raise ValueError("fill produced invalid cash or units")
        order["status"] = "filled"
        self.fills.append({**order, "timestamp": timestamp.isoformat(),
                           "side": "buy" if buy else "sell", "units": units,
                           "mark_price": mark, "fill_price": execution,
                           "notional": notional, "fee": commission,
                           "slippage_cost": units * abs(execution - mark),
                           "cash_after": position.cash, "units_after": position.units})

    def report(self) -> dict:
        if not self.equity or self.pending:
            raise ValueError("ledger requires an evaluation curve and no pending orders")
        peak, drawdown = self.initial_cash, 0.0
        for point in self.equity:
            peak = max(peak, point["equity"])
            drawdown = max(drawdown, 1 - point["equity"] / peak)
        return {"initial_cash": self.initial_cash, "final_equity": self.equity[-1]["equity"],
                "total_return": self.equity[-1]["equity"] / self.initial_cash - 1,
                "max_drawdown": drawdown, "trades": len(self.fills),
                "fees": math.fsum(f["fee"] for f in self.fills),
                "slippage_cost": math.fsum(f["slippage_cost"] for f in self.fills),
                "turnover_over_initial_cash": math.fsum(f["notional"] for f in self.fills) / self.initial_cash,
                "mean_observed_exposure": math.fsum(p["exposure"] for p in self.equity) / len(self.equity),
                "equity": self.equity, "fills": self.fills, "orders": self.orders,
                "ending_positions": {ticker: {"cash": p.cash, "units": p.units}
                                     for ticker, p in self.book.items()}}


def _read_prices(path: Path) -> tuple[list[Price], str]:
    raw = path.read_bytes()
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8")))
    return ([Price(datetime.fromisoformat(r["timestamp"]), r["ticker"], float(r["close"]))
             for r in rows], hashlib.sha256(raw).hexdigest())


def _baselines(plan: dict, prices: list[Price]) -> dict:
    cutoffs = [datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(days=1)
               for day in plan["dates"]]
    placeholders = [Decision(cutoff, ticker, "Hold")
                    for cutoff in cutoffs for ticker in plan["tickers"]]
    return compare(prices, placeholders, cutoffs[0] + timedelta(days=1),
                   datetime.fromisoformat(plan["evaluation_end"]), plan["trend_window"],
                   plan["initial_cash"], plan["fee_bps"], plan["slippage_bps"])


def build_action_plan(tickers: str, dates: str, prices: Path, quick_model: str,
                      deep_model: str, output: Path, max_decisions: int = 6,
                      initial_cash: float = 10000, fee_bps: float = 10,
                      slippage_bps: float = 5, trend_window: int = 20,
                      evaluation_end: str | None = None) -> dict:
    days = dates.split(",")
    parsed = [date.fromisoformat(day) for day in days]
    if (any(day.isoformat() != raw for day, raw in zip(parsed, days, strict=True))
            or parsed != sorted(set(parsed))):
        raise ValueError("dates must be unique, ascending YYYY-MM-DD dates")
    plan = build_run_plan(tickers, days[0], days[0], max_decisions,
                          quick_model, deep_model, output)
    if parsed[-1] >= datetime.now(UTC).date():
        raise ValueError("require completed historical dates before today")
    count = len(days) * len(plan["tickers"])
    if count > max_decisions:
        raise ValueError(f"{count} decisions exceed max-decisions={max_decisions}")
    rows, digest = _read_prices(prices)
    if not rows or {p.ticker for p in rows} != set(plan["tickers"]):
        raise ValueError("price CSV must cover exactly the requested ticker universe")
    end = evaluation_end or max(p.timestamp for p in rows).isoformat()
    plan.update(kind="historical_explicit_actions", dates=days, decision_count=count,
                prices=str(prices.resolve()), prices_sha256=digest, evaluation_end=end,
                initial_cash=initial_cash, fee_bps=fee_bps, slippage_bps=slippage_bps,
                trend_window=trend_window, flat_band_bps=FLAT_BAND_BPS,
                forecast_horizons_hours=[24, 168], benchmark_actions=True,
                warnings=[
                    "Retrospective model knowledge and unarchived inputs can contaminate results.",
                    "Historical availability is assumed next UTC midnight, not actual completion time.",
                    "Orders fill at the first daily close strictly after availability, with estimated costs.",
                    "Forecasts use exact cutoff and horizon closes independently of order fills.",
                    "Each ticker has an equal cash sleeve. Graph memory is isolated per cell.",
                    "Decision counts and reported tokens do not cap or measure ChatGPT plan quota.",
                    "Today's selected universe does not establish historical membership.",
                ])
    baseline = _baselines(plan, rows)
    plan["evaluation_start"] = baseline["settings"]["evaluation_start"]
    return plan


def render_action_report(report: dict) -> str:
    from .forecast import render_report as render_forecast_report

    lines = ["# Explicit-action crypto study", "",
             f"Completed {report['completed']} decisions for {', '.join(report['tickers'])}.",
             "Actions execute the structured instruction, without converting ratings to weights.", "",
             "| Strategy | Return | Drawdown | Fills | Fees |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for name, value in report["strategies"].items():
        lines.append(f"| {name} | {value['total_return']:.2%} | {value['max_drawdown']:.2%} | "
                     f"{value['trades']} | ${value['fees']:.2f} |")
    lines += ["", render_forecast_report(report["forecasts"]).replace("# ", "## ", 1),
              "", *report["warnings"], ""]
    return "\n".join(lines)


def execute_actions(plan: dict) -> dict:
    from .forecast import score_forecasts

    output = Path(plan["output"])
    if output.exists():
        raise FileExistsError(f"refusing to reuse output directory: {output}")
    prices, digest = _read_prices(Path(plan["prices"]))
    if digest != plan["prices_sha256"]:
        raise ValueError("price input changed after the plan was built")
    baselines = _baselines(plan, prices)
    os.environ["TYPESAFE_API_KEY"] = ""
    graph_type, stats_type, defaults, authenticate = _runtime()
    authenticate()
    output.mkdir(parents=True, exist_ok=False)
    status = {**plan, "status": "running", "completed": 0, "failures": 0,
              "provenance": _provenance(), "auxiliary_model_screening": "disabled"}
    manifest = output / "run.json"

    def persist():
        manifest.write_text(json.dumps(status, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        checkpoint = {
            "advanced_through": ledger.times[ledger.cursor].isoformat() if ledger.cursor >= 0 else None,
            "positions": {ticker: {"cash": p.cash, "units": p.units}
                          for ticker, p in ledger.book.items()},
            "orders": ledger.orders, "fills": ledger.fills, "equity": ledger.equity,
        }
        (output / "ledger.json").write_text(json.dumps(checkpoint, indent=2, allow_nan=False) + "\n",
                                             encoding="utf-8")

    ledger = ActionLedger(prices, plan["initial_cash"], plan["fee_bps"], plan["slippage_bps"],
                          datetime.fromisoformat(plan["evaluation_start"]))
    rows = []
    persist()
    try:
        with (output / "decisions.jsonl").open("x", encoding="utf-8") as log:
            for day in plan["dates"]:
                cutoff = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(days=1)
                for ticker in plan["tickers"]:
                    portfolio = ledger.portfolio(ticker, cutoff)
                    reference = {"available_at": cutoff.isoformat(), "close": ledger.grid[ticker][cutoff],
                                 "flat_band_bps": FLAT_BAND_BPS, "forecast_horizons_hours": [24, 168]}
                    config = _cell_config(defaults, plan, output / "cells" / day / ticker)
                    config.update(benchmark_actions=True, benchmark_context=reference)
                    stats = stats_type()
                    began = time.monotonic()
                    row = {"ticker": ticker, "analysis_date": day, "available_at": cutoff.isoformat(),
                           "availability_basis": "assumed_historical_next_utc_midnight", "status": "failed",
                           "portfolio_snapshot": portfolio.model_dump(mode="json"),
                           "benchmark_context": reference,
                           "settings": {key: config[key] for key in _RECORDED_SETTINGS if key in config},
                           "benchmark_decision": None}
                    error = None
                    try:
                        graph = graph_type(["market"], config=config, callbacks=[stats])
                        state, _ = graph.propagate(ticker, day, asset_type="crypto", portfolio=portfolio)
                        decision = BenchmarkPortfolioDecision.model_validate(state.get("benchmark_decision"))
                        row["benchmark_decision"] = decision.model_dump(mode="json")
                        row["order"] = ledger.submit(ticker, cutoff, decision)
                        row["status"] = "completed"
                        status["completed"] += 1
                        rows.append(row)
                    except Exception as exc:
                        error = exc
                        row["error"] = f"{type(exc).__name__}: {exc}"
                        status.update(status="failed", failures=status["failures"] + 1)
                    row["finished_at"] = datetime.now(UTC).isoformat()
                    row["elapsed_seconds"] = time.monotonic() - began
                    row["usage"] = stats.get_stats()
                    row["usage"]["tool_calls"] = None
                    row["tool_usage_basis"] = "unmeasured_model_callbacks_only"
                    row["token_usage_basis"] = "reported_metadata_only_may_be_incomplete"
                    if not row["usage"].get("tokens_in") and not row["usage"].get("tokens_out"):
                        row["usage"]["tokens_in"] = row["usage"]["tokens_out"] = None
                    log.write(json.dumps(row, allow_nan=False) + "\n")
                    log.flush()
                    persist()
                    action = row["benchmark_decision"]["action"] if row["benchmark_decision"] else ""
                    print(f"{day} {ticker}: {row['status']} {action}", file=sys.stderr, flush=True)
                    if error is not None:
                        raise RuntimeError(f"action study stopped after {ticker} failed; see {manifest}") from error
        ledger.advance(datetime.fromisoformat(plan["evaluation_end"]))
        strategies = {"explicit_actions": ledger.report(),
                      **{key: value for key, value in baselines["strategies"].items() if key != "agent"}}
        report = {"schema_version": 1, "kind": plan["kind"], "settings": plan,
                  "tickers": plan["tickers"], "completed": len(rows), "decisions": rows,
                  "strategies": strategies, "trend_signals": baselines["trend_signals"],
                  "forecasts": score_forecasts(prices, rows, FLAT_BAND_BPS),
                  "warnings": plan["warnings"]}
        (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (output / "report.md").write_text(render_action_report(report), encoding="utf-8")
    except Exception as exc:
        if status["status"] != "failed":
            status.update(status="failed", failures=status["failures"] + 1,
                          error=f"{type(exc).__name__}: {exc}")
        persist()
        raise
    status["status"] = "completed"
    persist()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tickers", required=True)
    parser.add_argument("--dates", required=True, help="Comma-separated ascending analysis dates")
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--quick-model", required=True)
    parser.add_argument("--deep-model", required=True)
    parser.add_argument("--max-decisions", type=int, default=6)
    parser.add_argument("--initial-cash", type=float, default=10000)
    parser.add_argument("--fee-bps", type=float, default=10)
    parser.add_argument("--slippage-bps", type=float, default=5)
    parser.add_argument("--trend-window", type=int, default=20)
    parser.add_argument("--evaluation-end")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        plan = build_action_plan(args.tickers, args.dates, args.prices, args.quick_model,
                                 args.deep_model, args.output, args.max_decisions, args.initial_cash,
                                 args.fee_bps, args.slippage_bps, args.trend_window, args.evaluation_end)
        if args.execute:
            print(render_action_report(execute_actions(plan)))
        else:
            print(json.dumps({**plan, "status": "dry_run"}, indent=2))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, ImportError) as exc:
        parser.exit(2, f"Action study failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
