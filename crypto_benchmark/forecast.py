"""Score explicit crypto forecasts at exact horizons, independently of trades."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .replay import Price

DIRECTIONS = ("UP", "DOWN", "FLAT")
HORIZONS = {"24h": timedelta(days=1), "7d": timedelta(days=7)}


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("forecast and price timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _number(value: float, label: str, *, positive: bool = False) -> float:
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or (positive and value == 0)):
        raise ValueError(f"{label} must be a finite {'positive' if positive else 'nonnegative'} number")
    return float(value)


def _outcome(reference: float, endpoint: float, band: Decimal) -> tuple[str, float]:
    first, last = Decimal(str(reference)), Decimal(str(endpoint))
    change = float(last / first - 1)
    if not math.isfinite(change):
        raise ValueError("forecast prices produce a nonfinite return")
    if last > first * (1 + band):
        return "UP", change
    if last < first * (1 - band):
        return "DOWN", change
    return "FLAT", change


def _metrics(records: list[dict]) -> dict:
    total = len(records)
    counts = {status: sum(row["status"] == status for row in records)
              for status in ("correct", "incorrect", "abstained", "missing")}
    scored = [row for row in records if row["status"] in {"correct", "incorrect"}]
    available = [row for row in records if row["observed"] is not None]
    predictions = sum(row["predicted"] != "ABSTAIN" for row in records)
    confusion = {predicted: dict.fromkeys(DIRECTIONS, 0) for predicted in DIRECTIONS}
    for row in scored:
        confusion[row["predicted"]][row["observed"]] += 1
    baselines = {}
    for name, rows in (("scored", scored), ("all_available", available)):
        baselines[name] = {
            direction: {
                "correct": sum(row["observed"] == direction for row in rows),
                "total": len(rows),
                "accuracy": (sum(row["observed"] == direction for row in rows) / len(rows)
                             if rows else None),
            }
            for direction in DIRECTIONS
        }
    return {
        "total": total, **counts, "scored": len(scored), "outcome_available": len(available),
        "predictions": predictions, "abstentions": total - predictions,
        "prediction_coverage": predictions / total if total else None,
        "score_coverage": len(scored) / total if total else None,
        "accuracy": counts["correct"] / len(scored) if scored else None,
        "confusion": confusion, "baselines": baselines,
    }


def score_forecasts(prices: list[Price], decisions: list[dict], flat_band_bps: float = 50) -> dict:
    """Score exact +24h and +7d closes; missing future closes remain unscored.

    ``correct + incorrect + abstained + missing == total`` for each horizon.
    Missing outcomes take precedence over abstention in those status counts.
    ``abstentions`` separately counts every ABSTAIN, including missing outcomes.
    """
    band_bps = _number(flat_band_bps, "flat_band_bps")
    if band_bps >= 10000:
        raise ValueError("flat_band_bps must be below 10000")
    if not prices or not decisions:
        raise ValueError("prices and decisions must be nonempty")
    band = Decimal(str(band_bps)) / 10000
    grid = {}
    for price in prices:
        if not isinstance(price.ticker, str) or not price.ticker.strip():
            raise ValueError("price ticker must be nonempty")
        key = (price.ticker, _utc(price.timestamp))
        if key in grid:
            raise ValueError("duplicate forecast price")
        grid[key] = _number(price.close, "close", positive=True)

    records, seen = [], set()
    for decision in decisions:
        if not isinstance(decision, dict):
            raise ValueError("forecast decisions must be objects")
        ticker = decision.get("ticker")
        raw_time = decision.get("available_at")
        forecast = decision.get("benchmark_decision")
        if (not isinstance(ticker, str) or not ticker.strip()
                or not isinstance(raw_time, str) or not isinstance(forecast, dict)):
            raise ValueError("forecast decision requires ticker, available_at, and benchmark_decision")
        timestamp = _utc(datetime.fromisoformat(raw_time))
        key = (ticker, timestamp)
        if key in seen:
            raise ValueError("duplicate forecast decision")
        seen.add(key)
        if key not in grid:
            raise ValueError(f"missing exact forecast reference close for {ticker} at {timestamp}")
        reference = grid[key]
        for horizon, duration in HORIZONS.items():
            predicted = forecast.get(f"forecast_{horizon}")
            if not isinstance(predicted, str) or predicted not in (*DIRECTIONS, "ABSTAIN"):
                raise ValueError(f"invalid forecast_{horizon} direction")
            try:
                target = timestamp + duration
            except OverflowError as exc:
                raise ValueError("forecast horizon exceeds the supported timestamp range") from exc
            endpoint = grid.get((ticker, target))
            observed, change = (None, None) if endpoint is None else _outcome(reference, endpoint, band)
            if endpoint is None:
                status = "missing"
            elif predicted == "ABSTAIN":
                status = "abstained"
            else:
                status = "correct" if predicted == observed else "incorrect"
            records.append({
                "ticker": ticker, "available_at": timestamp.isoformat(), "horizon": horizon,
                "target_at": target.isoformat(), "reference_close": reference,
                "endpoint_close": endpoint, "return": change, "predicted": predicted,
                "observed": observed, "status": status,
                "missing_reason": "exact_endpoint_close_unavailable" if endpoint is None else None,
            })
    records.sort(key=lambda row: (row["available_at"], row["ticker"], row["horizon"]))
    return {
        "schema_version": 1, "kind": "explicit_forecast_accuracy",
        "settings": {"flat_band_bps": band_bps, "flat_band_inclusive": True,
                     "reference": "exact_close_at_decision_availability",
                     "endpoint": "exact_close_at_24_hours_or_7_days",
                     "accuracy_denominator": "nonabstained_forecasts_with_exact_outcomes",
                     "confusion_axes": "predicted_then_observed",
                     "missing_status_precedes_abstention": True},
        "horizons": {name: _metrics([row for row in records if row["horizon"] == name])
                     for name in HORIZONS},
        "records": records,
        "warnings": [
            "Forecast accuracy is independent of trade execution and transaction costs.",
            "Missing endpoints are not replaced by nearby prices.",
            "Historical forecasts may contain model-knowledge or source-availability leakage.",
            "Accuracy alone does not establish a trading edge.",
        ],
    }


def render_report(result: dict) -> str:
    def percent(value):
        return "unscored" if value is None else f"{value:.2%}"

    lines = ["# Explicit forecast accuracy", "",
             f"The inclusive flat band is +/-{result['settings']['flat_band_bps']:g} basis points.",
             "Accuracy excludes abstentions and missing outcomes. Coverage keeps both visible.", "",
             "| Horizon | Correct | Incorrect | Abstained with outcome | Missing | Accuracy | Scored coverage |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for horizon, stats in result["horizons"].items():
        lines.append(f"| {horizon} | {stats['correct']} | {stats['incorrect']} | {stats['abstained']} | "
                     f"{stats['missing']} | {percent(stats['accuracy'])} | {percent(stats['score_coverage'])} |")
    lines += ["", "Always-direction baselines", "",
              "| Horizon | Baseline | Accuracy on agent's scored subset | Accuracy on all available outcomes |",
              "| --- | --- | ---: | ---: |"]
    for horizon, stats in result["horizons"].items():
        for direction in DIRECTIONS:
            baseline = stats["baselines"]
            lines.append(f"| {horizon} | {direction} | {percent(baseline['scored'][direction]['accuracy'])} | "
                         f"{percent(baseline['all_available'][direction]['accuracy'])} |")
    lines += ["", *result["warnings"], "",
              "Exact references, endpoints, confusion matrices, and coverage counts are in report.json."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prices", required=True, type=Path)
    parser.add_argument("--decisions", required=True, type=Path)
    parser.add_argument("--flat-band-bps", type=float, default=50)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise FileExistsError(f"refusing to reuse output directory: {args.output}")
        raw_prices, raw_decisions = args.prices.read_bytes(), args.decisions.read_bytes()
        prices = [Price(datetime.fromisoformat(row["timestamp"]), row["ticker"], float(row["close"]))
                  for row in csv.DictReader(io.StringIO(raw_prices.decode("utf-8")))]
        decisions = [json.loads(line) for line in raw_decisions.decode("utf-8").splitlines() if line.strip()]
        result = score_forecasts(prices, decisions, args.flat_band_bps)
        result["inputs"] = [
            {"path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest()}
            for path, raw in ((args.prices, raw_prices), (args.decisions, raw_decisions))
        ]
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (args.output / "report.md").write_text(render_report(result), encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"Forecast scoring failed: {exc}\n")
    print(render_report(result))
    print(f"Saved forecast scores to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
