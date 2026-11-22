# Explicit crypto actions and forecasts

The November 22 study exposed a contract error. An Underweight rating converted to a 25% target bought from cash even when the written recommendation prohibited adding. New studies must use explicit structured actions. Existing rating replays remain diagnostic legacy tools.

## Chosen design

| Candidate | Consequence | Decision |
| --- | --- | --- |
| Ask a second model to translate the final prose into orders | Adds inference cost and can contradict or reinterpret the original instruction | Rejected |
| Require an opt-in structured action from the portfolio manager's own final call | The decision maker supplies the executable instruction and forecasts together | Selected |

The graph's normal decision path remains available. Benchmark mode has no free-text or rating fallback. Missing or invalid structured output fails the cell. The graph state and saved reports preserve the structured decision and input portfolio.

## Frozen contract

- Action is BUY, SELL, or HOLD. Fraction is a finite number. BUY and SELL require a fraction greater than zero and at most one. HOLD requires exactly zero.
- BUY spends that fraction of the ticker sleeve's available cash, inclusive of fees. SELL disposes of that fraction of its held units. HOLD preserves units and cash.
- A BUY without available cash or a SELL without holdings is invalid. No leverage, short positions, conditional orders, or inferred target allocation.
- Forecasts independently predict UP, DOWN, FLAT, or ABSTAIN for 24 hours and 7 days. The frozen flat band is plus or minus 50 basis points, inclusive. Forecast direction does not determine the trade.
- Each ticker owns an equal initial cash sleeve. The initial portfolio is cash only. A single chronological runner owns all state transitions.
- Analysis day D uses prices known by D+1 midnight UTC. Prior pending fills through that cutoff occur before the graph receives its portfolio snapshot. The new instruction fills at the first daily close strictly after that cutoff. Future fill prices cannot affect the snapshot.
- The graph receives actual simulated cash and units using existing `PortfolioContext`. It receives the decision cutoff, forecast horizon, flat band, and action semantics. The portfolio manager must make its prose consistent with its structured action.
- Every cell records the input portfolio, structured decision, actual completion time, assumed historical availability, model settings, and usage. Each output directory is exclusive. A failed cell stops execution and remains in the audit trail.

## Separate measurements

Trading results include fills, fees, slippage, equity, exposure, and drawdown. Cash and buy-and-hold use the same evaluation window and costs. A static 25% allocation and the scheduled 20-day trend rule remain comparison baselines.

Forecasts anchor at the exact known close at the decision cutoff. Outcomes use exact closes 24 hours and 7 days later. Missing endpoints stay unscored. Reports include correct, incorrect, abstained, and missing counts, coverage, confusion matrices, and always-UP, always-DOWN, and always-FLAT baseline accuracy. No nearest-date substitution or retroactive forecast extraction from old ratings.

Historical model knowledge and unarchived upstream inputs can contaminate retrospective results. These are exploratory measurements. Actual completion timestamps remain separate from hypothetical historical availability. A future forward study must score forecasts only after their real horizons elapse.

## Delivery and verification

One implementation owner integrates the schema, graph state, chronological ledger, runner, and scorer. This keeps the contract consistent across layers. An independent reviewer checks the resulting diff. The main agent owns live validation and these study rules.

Tests must prove HOLD from cash never buys, HOLD after a buy preserves units, partial sells conserve cash and units after costs, and the next decision receives only fills already due. Tests must also prove strict future execution, exact forecast endpoints, visible missing outcomes, and no fallback on malformed decisions.

Run a bounded corrected BTC/ETH pilot after deterministic tests pass. Expanding to the captured top 100 also requires an identity-reviewed vendor mapping and price coverage for every asset. Missing mappings must remain visible; uppercased symbols are not sufficient identity evidence. Today's membership cannot establish historical top-100 membership.
