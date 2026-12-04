import csv
import json
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest

from crypto_benchmark.actions import ActionLedger, build_action_plan, execute_actions
from crypto_benchmark.replay import Price
from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
from tradingagents.agents.schemas import BenchmarkPortfolioDecision
from tradingagents.graph.propagation import Propagator


def decision(action="HOLD", fraction=0, **overrides):
    return BenchmarkPortfolioDecision.model_validate({
        "rating": "Underweight", "executive_summary": "Retain existing holdings; do not add.",
        "investment_thesis": "Observed downward trend.", "action": action, "fraction": fraction,
        "forecast_24h": "DOWN", "forecast_7d": "DOWN", **overrides,
    })


def stamp(day):
    return datetime(2025, 1, day, tzinfo=UTC)


def prices_csv(tmp_path, values=None):
    path = tmp_path / "prices.csv"
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["timestamp", "ticker", "close"])
        writer.writeheader()
        for day in range(1, 13):
            writer.writerow({"timestamp": stamp(day).isoformat(), "ticker": "BTC-USD",
                             "close": (values or {}).get(day, 100)})
    return path


def plan(tmp_path, **overrides):
    options = {"tickers": "BTC-USD", "dates": "2025-01-03,2025-01-04,2025-01-05",
               "prices": overrides.get("prices") or prices_csv(tmp_path), "quick_model": "q", "deep_model": "d",
               "output": tmp_path / "run", "initial_cash": 1000, "fee_bps": 0,
               "slippage_bps": 0, "trend_window": 2}
    return build_action_plan(**(options | overrides))


class Stats:
    def get_stats(self):
        return {"llm_calls": 2, "tool_calls": 0, "tokens_in": 10, "tokens_out": 5}


def runtime_graph(decisions, seen):
    class Graph:
        def __init__(self, analysts, config, callbacks):
            self.config = config

        def propagate(self, ticker, day, asset_type, portfolio):
            seen.append({"ticker": ticker, "day": day, "portfolio": portfolio.model_dump(),
                         "reference": self.config["benchmark_context"],
                         "provider": self.config["llm_provider"]})
            result = decisions[len(seen) - 1]
            return {"benchmark_decision": result.model_dump(mode="json") if result else None}, "Underweight"
    return Graph, Stats, {}, lambda: None


def test_hold_from_cash_never_buys_and_scores_forecasts(tmp_path):
    seen = []
    p = plan(tmp_path)
    with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph([decision()] * 3, seen)):
        result = execute_actions(p)
    agent = result["strategies"]["explicit_actions"]
    assert agent["final_equity"] == 1000
    assert agent["ending_positions"] == {"BTC-USD": {"cash": 1000, "units": 0}}
    assert agent["trades"] == 0
    assert result["forecasts"]["horizons"]["24h"]["incorrect"] == 3
    assert result["forecasts"]["horizons"]["7d"]["missing"] == 1
    assert result["forecasts"]["horizons"]["7d"]["scored"] == 2
    assert all(s["portfolio"]["cash"] == 1000 for s in seen)
    assert (tmp_path / "run/report.md").read_text().startswith("# Explicit-action")
    assert json.loads((tmp_path / "run/run.json").read_text())["status"] == "completed"


def test_runner_applies_previous_fill_before_next_snapshot_and_hold_preserves_units(tmp_path):
    seen = []
    p = plan(tmp_path, prices=prices_csv(tmp_path, {5: 200, 6: 300, 7: 400}))
    actions = [decision("BUY", 0.5), decision(), decision("SELL", 0.5)]
    with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph(actions, seen)):
        result = execute_actions(p)
    agent = result["strategies"]["explicit_actions"]
    assert seen[0]["portfolio"]["cash"] == 1000
    assert seen[0]["portfolio"]["positions"][0]["quantity"] == 0
    assert seen[0]["reference"]["close"] == 100
    assert seen[1]["portfolio"]["cash"] == 500
    assert seen[1]["portfolio"]["positions"][0]["quantity"] == 2.5
    assert seen[2]["portfolio"]["positions"][0]["quantity"] == 2.5
    assert [f["timestamp"] for f in agent["fills"]] == [stamp(5).isoformat(), stamp(7).isoformat()]
    assert agent["ending_positions"] == {"BTC-USD": {"cash": 1000, "units": 1.25}}
    assert agent["final_equity"] == 1125
    assert result["forecasts"]["records"][0]["reference_close"] == 100
    assert result["forecasts"]["records"][0]["endpoint_close"] == 200
    rows = [json.loads(line) for line in (tmp_path / "run/decisions.jsonl").read_text().splitlines()]
    assert rows[1]["portfolio_snapshot"]["cash"] == 500
    assert rows[0]["usage"]["tool_calls"] is None
    assert rows[0]["settings"]["llm_provider"] == "chatgpt"


def test_changing_future_prices_does_not_change_first_snapshot(tmp_path):
    snapshots = []
    for index, future in enumerate((100, 900)):
        case = tmp_path / str(index)
        case.mkdir()
        p = plan(case, prices=prices_csv(case, {5: future}))
        seen = []
        with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph([decision()] * 3, seen)):
            execute_actions(p)
        snapshots.append(seen[0])
    assert snapshots[0] == snapshots[1]
    assert snapshots[0]["reference"]["close"] == 100
    assert snapshots[0]["portfolio"]["cash"] == 1000


def test_buy_and_partial_sell_charge_costs_and_conserve_units():
    prices = [Price(stamp(day), "BTC-USD", 100 if day < 4 else 200) for day in range(1, 6)]
    book = ActionLedger(prices, 1000, 100, 0, stamp(3))
    book.portfolio("BTC-USD", stamp(2))
    book.submit("BTC-USD", stamp(2), decision("BUY", 0.5))
    bought = book.portfolio("BTC-USD", stamp(3))
    assert bought.cash == 500
    assert bought.positions[0].quantity == pytest.approx(4.9504950495049505)
    book.submit("BTC-USD", stamp(3), decision("SELL", 0.5))
    book.advance(stamp(5))
    result = book.report()
    assert result["ending_positions"]["BTC-USD"]["cash"] == pytest.approx(990.09900990099)
    assert result["ending_positions"]["BTC-USD"]["units"] == pytest.approx(2.4752475247524752)
    assert result["fees"] == pytest.approx(9.900990099009901)
    assert result["final_equity"] == pytest.approx(1485.148514851485)
    assert result["fills"][0]["timestamp"] == stamp(3).isoformat()


def test_slippage_and_full_cash_purchase():
    prices = [Price(stamp(day), "BTC-USD", 100) for day in range(1, 4)]
    book = ActionLedger(prices, 1010, 0, 100, stamp(2))
    book.portfolio("BTC-USD", stamp(1))
    book.submit("BTC-USD", stamp(1), decision("BUY", 1))
    held = book.portfolio("BTC-USD", stamp(2))
    assert held.cash == 0
    assert held.positions[0].quantity == 10
    with pytest.raises(ValueError, match="cash"):
        book.submit("BTC-USD", stamp(2), decision("BUY", 0.1))
    book.submit("BTC-USD", stamp(2), decision("SELL", 1))
    book.advance(stamp(3))
    result = book.report()
    assert result["final_equity"] == 990
    assert result["slippage_cost"] == 20
    assert result["ending_positions"] == {"BTC-USD": {"cash": 990, "units": 0}}


@pytest.mark.parametrize("override", [
    {"fraction": True}, {"fraction": "0"}, {"fraction": float("nan")},
    {"fraction": float("inf")}, {"action": "BUY", "fraction": 0},
    {"action": "HOLD", "fraction": 0.1}, {"action": "SELL", "fraction": 1.1},
    {"forecast_24h": "Buy"}, {"unknown": 3},
])
def test_contract_rejects_ambiguous_or_invalid_values(override):
    with pytest.raises(ValueError):
        decision(**override)


def test_failure_persists_missing_contract_without_rating_fallback(tmp_path):
    seen = []
    p = plan(tmp_path)
    with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph([None], seen)), \
            pytest.raises(RuntimeError, match="stopped"):
        execute_actions(p)
    status = json.loads((tmp_path / "run/run.json").read_text())
    assert (status["status"], status["completed"], status["failures"]) == ("failed", 0, 1)
    row = json.loads((tmp_path / "run/decisions.jsonl").read_text())
    assert row["status"] == "failed"
    assert row["benchmark_decision"] is None
    assert row["portfolio_snapshot"]["cash"] == 1000
    assert not (tmp_path / "run/report.json").exists()


def test_sell_from_cash_stops_with_explicit_invalid_instruction(tmp_path):
    seen = []
    p = plan(tmp_path)
    with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph([decision("SELL", 1)], seen)), \
            pytest.raises(RuntimeError, match="stopped"):
        execute_actions(p)
    row = json.loads((tmp_path / "run/decisions.jsonl").read_text())
    assert row["error"] == "ValueError: SELL requires held units"
    assert row["benchmark_decision"]["action"] == "SELL"


def test_later_failure_keeps_prior_fills_and_actual_cash(tmp_path):
    seen = []
    p = plan(tmp_path)
    with patch("crypto_benchmark.actions._runtime", return_value=runtime_graph([decision("BUY", 0.5), None], seen)), \
            pytest.raises(RuntimeError, match="stopped"):
        execute_actions(p)
    ledger = json.loads((tmp_path / "run/ledger.json").read_text())
    assert ledger["positions"] == {"BTC-USD": {"cash": 500, "units": 5}}
    assert ledger["fills"][0]["timestamp"] == stamp(5).isoformat()
    assert ledger["orders"][0]["status"] == "filled"
    status = json.loads((tmp_path / "run/run.json").read_text())
    assert (status["completed"], status["failures"], status["status"]) == (1, 1, "failed")


def pm_state():
    state = Propagator().create_initial_state("BTC-USD", "2025-01-01")
    state.update(investment_plan="Reduce exposure", trader_investment_plan="No fresh buys",
                 portfolio_snapshot={"cash": 1000, "currency": "USD", "positions": []},
                 benchmark_context={"available_at": stamp(2).isoformat(), "close": 100})
    return state


def test_strict_pm_returns_executable_fields_and_never_retries_as_prose():
    llm = Mock()
    llm.with_structured_output.return_value.invoke.return_value = decision()
    node = create_portfolio_manager(llm, benchmark_actions=True)
    result = node(pm_state())
    assert result["benchmark_decision"]["action"] == "HOLD"
    assert result["benchmark_decision"]["forecast_24h"] == "DOWN"
    assert result["final_rating"] == "Underweight"
    llm.with_structured_output.return_value.invoke.return_value = {"rating": "Buy"}
    llm.invoke.side_effect = AssertionError("free-text fallback is forbidden")
    with pytest.raises(ValueError):
        node(pm_state())
    llm.with_structured_output.return_value.invoke.side_effect = RuntimeError("provider unavailable")
    with pytest.raises(RuntimeError, match="provider unavailable"):
        node(pm_state())


def test_cli_dry_run_and_preflight_failures_do_not_create_outputs(tmp_path):
    prices = prices_csv(tmp_path)
    args = [sys.executable, "-m", "crypto_benchmark.actions", "--tickers", "BTC-USD", "--dates",
            "2025-01-03,2025-01-04", "--prices", str(prices), "--quick-model", "q", "--deep-model", "d",
            "--trend-window", "2", "--output", str(tmp_path / "run")]
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "dry_run"
    assert json.loads(result.stdout)["decision_count"] == 2
    assert not (tmp_path / "run").exists()
    with pytest.raises(ValueError, match="max-decisions"):
        plan(tmp_path, max_decisions=2)
    with pytest.raises(ValueError, match="unique"):
        plan(tmp_path, dates="2025-01-04,2025-01-03")
    with pytest.raises(ValueError, match="later evaluation fill"):
        plan(tmp_path, evaluation_end=stamp(6).isoformat())


def test_mutated_price_input_and_existing_output_are_rejected_before_auth(tmp_path):
    p = plan(tmp_path)
    with open(p["prices"], "a") as handle:
        handle.write("\n")
    with patch("crypto_benchmark.actions._runtime", side_effect=AssertionError("must not authenticate")):
        with pytest.raises(ValueError, match="changed"):
            execute_actions(p)
        (tmp_path / "run").mkdir()
        with pytest.raises(FileExistsError, match="reuse"):
            execute_actions(p)
