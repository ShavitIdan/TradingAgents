# Multi-date crypto comparison

The first two-cell pilot proved that the integration runs, but a fixed 25% allocation exactly matched its rating policy. This next unit compares a sequence of market-only decisions against simple rules and checks whether the proposed news/social inputs are available before using model quota.

## Frozen initial study

- Assets are BTC-USD and ETH-USD.
- Analysis dates are November 1, 8, and 15, 2026. These are a weekly grid continuing the initial November 1 pilot, not dates selected by subsequent returns.
- Evaluation closes run from November 3 through November 21 00:00 UTC, corresponding to daily bars dated November 2–20.
- Warm-up daily prices begin October 1. Warm-up rows never enter portfolio metrics.
- Models remain gpt-6-luna and gpt-6.2-sol through the ChatGPT plan. One sampling per cell. At most six new market-only decisions in this unit. No paid model calls, live orders, or wallet integration.
- Use the existing rating-to-allocation policy, $10,000 initial cash, 10 basis points fees and 5 basis points slippage. No terminal liquidation.
- Baselines are cash, buy-and-hold, a single initial 25% crypto allocation without rebalancing, and a 20-day simple-moving-average trend rule. Trend decisions occur on exactly the agent's dates and fill strictly after the same availability cutoff. A close strictly above its 20-bar mean means Buy, otherwise Sell.
- Report ratings, returns, drawdowns, costs, exposure, missing decisions, timing, and reported tokens. Six cells with no repetitions cannot establish an edge or distinguish model variation from persistent skill.

## Designs considered

| Design | Consequence | Choice |
| --- | --- | --- |
| Embed source downloads and baselines in the agent runner | Couples model quota to data checks and complicates accounting ownership | Rejected |
| Collect source evidence first, run bounded existing cells, compare saved decisions offline | Data gaps are visible before model calls and every baseline uses the existing ledger | Selected |

## Ownership and contracts

`coverage.py` owns immutable recent-news/social source captures and eligible counts for a supplied historical date grid. Publication dates do not prove historical availability. Current captures are never treated as archived historical inputs. Missing feeds remain missing. The first version checks data readiness; it does not inject archives into the graph.

`compare.py` owns the evaluation window, sparse decision schedule, and baseline construction. It uses `Price`, `Decision`, and `simulate` from the existing replay. It rejects incomplete grids, missing warm-up, and unmatched decisions instead of silently selecting a favorable subset. It archives hashes and settings with a report.

`run.py` owns model execution. The benchmark must explicitly disable the optional TypeSafe screening model, including when a key exists in the environment or dotenv. This restriction does not change normal upstream runs.

## Throughput checkpoint

- Blocking first steps. Check saved work, verify ChatGPT access, trace historical source coverage, and freeze the comparison rules before running cells.
- Independent workstreams. Source capture and baseline comparison have disjoint modules and tests. The runner's subscription guard is a separate small change.
- Shared mutable state. Each model cell owns its output and memory. Source collection and analysis artifacts are immutable. Model cells run serially.
- Smallest safe decomposition. One owner implements each module with its tests. The main agent assembles artifacts, runs the experiment, reviews changes, and reports limitations.

## News/social gate

The current upstream Yahoo, Reddit, and StockTwits adapters sample recent feeds. The date arguments filter those samples rather than retrieve historical archives. The retrospective news/social arm stays blocked until appropriate archived inputs exist. Current snapshots are useful for developing a future forward comparison, but the graph still needs an adapter that consumes those archives and records actual decision completion times.

## Pre-run data correction

The first price capture requested daily bars through November 21, but Yahoo returned BTC only through November 20. Before any model cells ran, the main agent shortened the evaluation to the complete available window. The failed capture remains archived. No candle is forward-filled, and this change follows source availability rather than strategy returns.
