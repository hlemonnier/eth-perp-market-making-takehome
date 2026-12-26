# ETH Perpetual Market-Making Bot Backtest

[![Checks](https://github.com/hlemonnier/eth-perp-market-making-takehome/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/hlemonnier/eth-perp-market-making-takehome/actions/workflows/tests.yml)

How much of a market maker’s simulated profit depends on getting filled? Replay three days of ETH perpetual order books, trades and funding, then compare queue position, fees and cancellation latency.

**The conservative baseline filled only five orders.** Its positive closing result is too sparse to establish profitability. The simple fill model leaves a large directional inventory exposure.

[Read the results](reports/full/final_report.md) · [Inspect the fills](reports/full/baseline/final_report.md) · [Compare assumptions](reports/full/robustness_core/grid_results.csv)

## Data

Install Python 3.12 and [Git LFS](https://git-lfs.com/). The three order books use Git LFS. A checkout containing only small text pointers cannot run the replay.

### First replay

```bash
git clone https://github.com/hlemonnier/eth-perp-market-making-takehome.git
cd eth-perp-market-making-takehome
git lfs install --local
git lfs pull
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
mm-backtest reproduce --suite-size smoke --output-dir outputs/smoke
```

Open `outputs/smoke/final_report.md`. This check uses the first 1,000 order-book rows to exercise the reporting pipeline. The [full results](reports/full/) cover 19–21 March 2026. All replays run locally without exchange credentials.

## Reproduce

The full backtest loads all three days into memory. Run the audit first and use a separate output directory to keep the published evidence intact.

```bash
mm-backtest audit --output-dir outputs/audit
mm-backtest backtest --output-dir outputs/baseline
```

Read forced-flat profit alongside the number of fills, inventory exposure and post-fill price moves. The [fill model comparison](reports/full/fill_model_comparison.csv) and [event ordering check](reports/full/event_ordering_sensitivity.csv) show how the assumptions affect the result.

## Simulator Design

The simulator processes book, trade, and funding events in timestamp order. Orders follow a stricter lifecycle: pending new, live, pending cancel, cancelled, or filled. Placement latency and cancel latency are both modeled, so stale quotes can still be filled before a cancel becomes effective. A stale-book guard cancels quotes and blocks new quoting when the latest book mark is too old.

### Strategy Model

The strategy combines microprice, trade-flow imbalance, inventory skew, funding target inventory, volatility widening, and adverse-pressure controls. Pressure is treated as an adverse markout estimate: it suppresses toxic bid or ask sides rather than pretending imbalance is a large directional alpha signal.

### Fill Models

The project supports `simple`, `conservative_queue`, `partial_queue`, and `calibrated_queue`. The partial/calibrated queue model uses trade volume plus a configurable fraction of visible queue reduction at the order level.

### Accounting And Risk

Reports include mid-marked PnL, liquidation-adjusted PnL, forced-flat PnL, realized trading PnL, inventory MTM, funding PnL, fees, drawdown, fill diagnostics, order lifetimes, and cancellation reasons. The default fee assumption is non-zero.

## Known Limitations

Three days and a small set of fills cannot establish a live trading edge. Public book updates do not reveal exact queue position. Treat simple fills as an adverse-selection stress test.

## Contributing

Run `python -m pytest -ra -W error` for the offline tests. These use small fixtures and do not require the LFS download. For changes to execution, include a short event sequence showing order times, cancellations, fills and expected inventory.
