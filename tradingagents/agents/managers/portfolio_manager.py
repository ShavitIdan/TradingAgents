"""Portfolio Manager: synthesises the risk-analyst debate into the final decision.

Uses LangChain's ``with_structured_output`` so the LLM produces a typed
``PortfolioDecision`` directly, in a single call. Its rating is the run's
``final_rating``, and the decision is rendered to markdown as
``final_trade_decision`` for the memory log, CLI display and saved reports.
When a provider does not expose structured output, the agent falls back to
free-text generation and the rating is read from that text.
Explicit benchmark mode instead requires a valid structured action and fails
without a free-text retry.
"""

from __future__ import annotations

import json

from tradingagents.agents.context import (
    get_instrument_context_from_state,
    get_language_instruction,
    get_portfolio_context_from_state,
)
from tradingagents.agents.rating import parse_rating
from tradingagents.agents.schemas import (
    BenchmarkPortfolioDecision,
    PortfolioDecision,
    render_pm_decision,
)
from tradingagents.agents.structured import NO_EXTERNAL_TOOLS, bind_structured, invoke_structured


def create_portfolio_manager(llm, *, benchmark_actions: bool = False):
    structured_llm = (llm.with_structured_output(BenchmarkPortfolioDecision) if benchmark_actions
                      else bind_structured(llm, PortfolioDecision, "Portfolio Manager"))

    def portfolio_manager_node(state) -> dict:
        instrument_context = get_instrument_context_from_state(state)
        portfolio_context = get_portfolio_context_from_state(state)

        history = state["risk_debate_state"]["history"]
        risk_debate_state = state["risk_debate_state"]
        research_plan = state["investment_plan"]
        trader_plan = state["trader_investment_plan"]

        past_context = state.get("past_context", "")
        lessons_line = (
            f"- Lessons from prior decisions and outcomes:\n{past_context}\n"
            if past_context
            else ""
        )

        prompt = f"""As the Portfolio Manager, synthesize the risk analysts' debate and deliver the final trading decision.

{instrument_context}

{portfolio_context}

---

**Rating Scale** (use exactly one):
- **Buy**: Strong conviction to enter or add to position
- **Overweight**: Favorable outlook, gradually increase exposure
- **Hold**: Maintain current position, no action needed
- **Underweight**: Reduce exposure, take partial profits
- **Sell**: Exit position or avoid entry

**Context:**
- Research Manager's investment plan: **{research_plan}**
- Trader's transaction proposal: **{trader_plan}**
{lessons_line}
**Risk Analysts Debate History:**
{history}

---

Ground every conclusion in specific evidence from the analysts. The risk debate always contains conflicting stances; deciding which is stronger is the job, so conflict alone is not a reason to Hold. Commit to the stronger case, sized by how decisively it wins. Choose Hold only when the evidence is still balanced after that weighing, or too thin to support a call; do not force a direction to appear decisive. Weigh the analysts on their merits, independent of speaking order.

## Output

Write these sections, in this order, starting with the rating on its own line:

- **Rating**: exactly one of Buy / Overweight / Hold / Underweight / Sell
- **Executive Summary**: the call and how to act on it
- **Investment Thesis**: the evidence that decided it, and what would change it

{NO_EXTERNAL_TOOLS}{get_language_instruction()}"""

        if benchmark_actions:
            if not state.get("portfolio_snapshot") or not state.get("benchmark_context"):
                raise ValueError("explicit actions require a portfolio snapshot and forecast reference")
            prompt += f"""

## Executable benchmark contract

The exact simulated portfolio is {json.dumps(state['portfolio_snapshot'])}.
The forecast reference is {json.dumps(state['benchmark_context'])}.
Only this ticker's cash and holdings are available. Choose one immediate action.
BUY spends fraction of available cash inclusive of fees. SELL sells fraction of held units.
BUY and SELL require 0 < fraction <= 1. HOLD requires fraction=0 and preserves all cash and units.
If cash is zero, do not BUY. If units are zero, do not SELL. Use HOLD to avoid entry.
No leverage, shorts, conditional orders, or target-allocation inference is permitted.
The order fills at the first daily close strictly after the cutoff, at an unknown future price.
Make the executive summary consistent with action and fraction. The rating is descriptive only.
Separately predict price direction at exactly 24 hours and 7 days after the reference cutoff.
UP means return > +50 basis points; DOWN means return < -50 basis points.
FLAT includes both endpoints of the +/-50 basis point band. ABSTAIN means no forecast.
Forecasts are independent of the action: a HOLD from cash can forecast DOWN.
"""
            decision = BenchmarkPortfolioDecision.model_validate(structured_llm.invoke(prompt))
        else:
            decision = invoke_structured(structured_llm, prompt, "Portfolio Manager")
        if decision is not None:
            final_trade_decision = render_pm_decision(decision)
            final_rating = decision.rating.value
            if benchmark_actions:
                final_trade_decision += (
                    f"\n\n**Action**: {decision.action}\n\n**Fraction**: {decision.fraction}"
                    f"\n\n**24-hour forecast**: {decision.forecast_24h}"
                    f"\n\n**7-day forecast**: {decision.forecast_7d}"
                )
        else:
            final_trade_decision = llm.invoke(prompt).content
            final_rating = parse_rating(final_trade_decision)

        new_risk_debate_state = {
            "history": risk_debate_state["history"],
            "aggressive_history": risk_debate_state["aggressive_history"],
            "conservative_history": risk_debate_state["conservative_history"],
            "neutral_history": risk_debate_state["neutral_history"],
            "latest_speaker": "Judge",
            "current_aggressive_response": risk_debate_state["current_aggressive_response"],
            "current_conservative_response": risk_debate_state["current_conservative_response"],
            "current_neutral_response": risk_debate_state["current_neutral_response"],
            "count": risk_debate_state["count"],
        }

        result = {
            "risk_debate_state": new_risk_debate_state,
            "final_trade_decision": final_trade_decision,
            "final_rating": final_rating,
        }
        if benchmark_actions:
            result["benchmark_decision"] = decision.model_dump(mode="json")
        return result

    return portfolio_manager_node
