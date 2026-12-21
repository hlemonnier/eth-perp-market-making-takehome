from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from market_maker import cli
from market_maker.accounting import AccountingState
from market_maker.book_state import BookState
from market_maker.config import AuditConfig, BacktestConfig, DataConfig, ExecutionConfig, RiskConfig, StrategyConfig
from market_maker.data_audit import AuditResult, run_audit, write_audit_outputs
from market_maker.data_loader import MarketData
from market_maker.features import RollingFeatures
from market_maker.metrics import MetricsBundle, daily_summary, realized_spread_stats, summarize_metrics, summarize_orders
from market_maker.orders import LiveOrder, Side
from market_maker.reporting import build_markdown_report
from market_maker.risk import RiskState
from market_maker.simulator import BacktestResult, Simulator
from market_maker.strategy import MarketMakingStrategy, ceil_to_tick, floor_to_tick


def _config(
    *,
    fill_model: str = "simple",
    report_frequency: str = "1min",
    refresh_interval_seconds: int = 60,
    max_quote_age_seconds: int = 600,
    max_drawdown_usd: float = 1_000.0,
    eod_reduce_window_minutes: int = 0,
) -> BacktestConfig:
    return BacktestConfig(
        data=DataConfig(data_dir="data", days=("2026-03-19",)),
        execution=ExecutionConfig(
            maker_fee_bps=0.0,
            latency_ms=0,
            fill_model=fill_model,
            funding_period_hours=8.0,
            report_frequency=report_frequency,
        ),
        strategy=StrategyConfig(
            alpha_micro=0.0,
            alpha_flow=0.0,
            funding_scale=0.0001,
            funding_target_frac=0.0,
            theta_inv=0.0,
            base_order_size_eth=1.0,
            q_max=1.0,
            max_quote_size_eth=1.0,
            min_half_spread_ticks=1,
            spread_mult=0.0,
            vol_window_seconds=60,
            quote_horizon_seconds=5,
            k_vol=0.0,
            k_adv=0.0,
            pressure_stop=1.0,
            w_book=0.0,
            w_trade=0.0,
            refresh_interval_seconds=refresh_interval_seconds,
            max_quote_age_seconds=max_quote_age_seconds,
            requote_bbo_ticks=100,
            requote_delta_ticks=1,
            funding_retarget_threshold=1.0,
        ),
        risk=RiskConfig(
            max_drawdown_usd=max_drawdown_usd,
            vol_widen_multiplier=2.0,
            jump_ticks_stop=100,
            cooldown_seconds=10,
            eod_reduce_window_minutes=eod_reduce_window_minutes,
            min_economic_spread_ticks=1,
        ),
        audit=AuditConfig(
            max_funding_staleness_seconds=120,
            trade_alignment_tolerance_ticks=2,
            tick_sample_size=100,
        ),
    )


def _book_row(timestamp: str, bid: float = 99.0, ask: float = 101.0, *, row_id: int = 0) -> dict[str, object]:
    row: dict[str, object] = {
        "datetime": pd.Timestamp(timestamp),
        "_source_day": "2026-03-19",
        "_row_id": row_id,
    }
    for level in range(1, 21):
        row[f"bid_price_{level}"] = bid - (level - 1)
        row[f"ask_price_{level}"] = ask + (level - 1)
        row[f"bid_qty_{level}"] = 10.0
        row[f"ask_qty_{level}"] = 10.0
    return row


def _book_state(bid: float = 99.0, ask: float = 101.0) -> BookState:
    book = BookState()
    assert book.update_from_row(pd.Series(_book_row("2026-03-19T00:00:00Z", bid, ask)))
    return book


def _market_data(
    *,
    orderbook: list[dict[str, object]] | None = None,
    trades: list[dict[str, object]] | None = None,
    fundings: list[dict[str, object]] | None = None,
) -> MarketData:
    trade_rows = (
        trades
        if trades is not None
        else [
            {
                "datetime": pd.Timestamp("2026-03-19T00:00:01Z"),
                "price": 99.0,
                "size": 1.0,
                "is_maker_ask": 0,
                "_source_day": "2026-03-19",
                "_row_id": 0,
            }
        ]
    )
    trades_df = pd.DataFrame(trade_rows)
    if trades_df.empty:
        trades_df = pd.DataFrame(columns=["datetime", "price", "size", "is_maker_ask", "_source_day", "_row_id"])
    return MarketData(
        orderbook=pd.DataFrame(orderbook if orderbook is not None else [_book_row("2026-03-19T00:00:00Z")]),
        trades=trades_df,
        fundings=pd.DataFrame(
            fundings
            if fundings is not None
            else [
                {
                    "datetime": pd.Timestamp("2026-03-19T00:00:00Z"),
                    "funding_rate": 0.0,
                    "_source_day": "2026-03-19",
                    "_row_id": 0,
                }
            ]
        ),
    )


def _audit_value(result: AuditResult, check: str) -> object:
    row = result.summary.loc[result.summary["check"] == check].iloc[0]
    return row["value"]


def test_tick_rounding_handles_decimal_ticks():
    assert floor_to_tick(100.3, 0.1) == pytest.approx(100.3)
    assert ceil_to_tick(100.1, 0.1) == pytest.approx(100.1)
    assert floor_to_tick(100.39, 0.1) == pytest.approx(100.3)
    assert ceil_to_tick(100.31, 0.1) == pytest.approx(100.4)


def test_spread_tick_comparison_uses_rounded_tick_count():
    cfg = _config().strategy
    risk_cfg = _config().risk
    strategy = MarketMakingStrategy(cfg, risk_cfg, tick_size=0.1)
    book = _book_state(100.0, 100.09999999999991)

    decision = strategy.quote(
        timestamp=pd.Timestamp("2026-03-19T00:00:00Z"),
        book=book,
        account=AccountingState(),
        features=Simulator(_market_data(), _config(), 0.1).features,
        latest_funding_rate=0.0,
        risk=Simulator(_market_data(), _config(), 0.1).risk,
        day_end=pd.Timestamp("2026-03-20T00:00:00Z"),
    )

    assert decision.reason == "ok"


def test_expected_edge_gate_includes_maker_fees():
    cfg = _config()
    timestamp = pd.Timestamp("2026-03-19T00:00:00Z")
    book = _book_state()
    no_fee_strategy = MarketMakingStrategy(cfg.strategy, cfg.risk, tick_size=1.0, maker_fee_bps=0.0)
    fee_strategy = MarketMakingStrategy(cfg.strategy, cfg.risk, tick_size=1.0, maker_fee_bps=200.0)

    no_fee_decision = no_fee_strategy.quote(
        timestamp,
        book,
        AccountingState(),
        RollingFeatures(mid_window_seconds=60),
        0.0,
        RiskState(cfg.risk),
        pd.Timestamp("2026-03-20T00:00:00Z"),
    )
    fee_decision = fee_strategy.quote(
        timestamp,
        book,
        AccountingState(),
        RollingFeatures(mid_window_seconds=60),
        0.0,
        RiskState(cfg.risk),
        pd.Timestamp("2026-03-20T00:00:00Z"),
    )

    assert no_fee_decision.bid_price is not None
    assert no_fee_decision.ask_price is not None
    assert fee_decision.bid_price is None
    assert fee_decision.ask_price is None


def test_simulator_cancels_existing_side_when_expected_edge_turns_negative():
    timestamp = pd.Timestamp("2026-03-19T00:00:00Z")
    cfg = _config()
    cfg = replace(cfg, execution=replace(cfg.execution, maker_fee_bps=200.0))
    simulator = Simulator(_market_data(orderbook=[_book_row(str(timestamp))], trades=[]), cfg, tick_size=1.0)
    simulator.book.update_from_row(pd.Series(_book_row(str(timestamp))))
    simulator.active_orders[Side.BID] = LiveOrder(
        order_id=1,
        side=Side.BID,
        price=99.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=timestamp,
        active_time=timestamp,
    )

    simulator._enforce_expected_edge(timestamp)

    assert simulator.active_orders[Side.BID] is None
    assert simulator.order_rows[-1]["reason"] == "expected_edge_bid"


def test_simulator_cancels_existing_bid_when_live_price_fails_expected_edge():
    timestamp = pd.Timestamp("2026-03-19T00:00:00Z")
    cfg = _config()
    cfg = replace(cfg, strategy=replace(cfg.strategy, min_half_spread_ticks=2, min_edge_ticks=1.5))
    simulator = Simulator(_market_data(orderbook=[_book_row(str(timestamp), bid=95.0, ask=105.0)], trades=[]), cfg, tick_size=1.0)
    simulator.book.update_from_row(pd.Series(_book_row(str(timestamp), bid=95.0, ask=105.0)))
    simulator.active_orders[Side.BID] = LiveOrder(
        order_id=1,
        side=Side.BID,
        price=99.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=timestamp,
        active_time=timestamp,
    )

    simulator._enforce_expected_edge(timestamp)

    assert simulator.active_orders[Side.BID] is None
    assert simulator.order_rows[-1]["reason"] == "expected_edge_bid_price_stale"


def test_eod_reduce_only_does_not_open_or_flip_inventory():
    cfg = _config(eod_reduce_window_minutes=15)
    strategy = MarketMakingStrategy(cfg.strategy, cfg.risk, tick_size=1.0)
    timestamp = pd.Timestamp("2026-03-19T23:50:00Z")
    day_end = pd.Timestamp("2026-03-20T00:00:00Z")
    book = _book_state()
    features = Simulator(_market_data(), cfg, 1.0).features
    risk = Simulator(_market_data(), cfg, 1.0).risk

    flat = strategy.quote(timestamp, book, AccountingState(inventory=0.0), features, 0.0, risk, day_end)
    assert flat.bid_size == pytest.approx(0.0)
    assert flat.ask_size == pytest.approx(0.0)

    long = strategy.quote(timestamp, book, AccountingState(inventory=0.03), features, 0.0, risk, day_end)
    assert long.bid_size == pytest.approx(0.0)
    assert long.ask_size <= 0.03

    short = strategy.quote(timestamp, book, AccountingState(inventory=-0.02), features, 0.0, risk, day_end)
    assert short.ask_size == pytest.approx(0.0)
    assert short.bid_size <= 0.02


def test_simulator_eod_reduce_only_cancels_stale_flat_orders_before_trades():
    data = _market_data(
        orderbook=[_book_row("2026-03-19T23:44:50Z", 99.0, 101.0, row_id=0)],
        trades=[
            {
                "datetime": pd.Timestamp("2026-03-19T23:45:01Z"),
                "price": 99.0,
                "size": 1.0,
                "is_maker_ask": 0,
                "_source_day": "2026-03-19",
                "_row_id": 0,
            }
        ],
    )
    config = _config(refresh_interval_seconds=3600, eod_reduce_window_minutes=15)

    result = Simulator(data, config, tick_size=1.0).run()

    assert result.fills.empty
    cancels = result.orders[result.orders["event"] == "cancelled"]
    assert not cancels.empty
    assert set(cancels["reason"]) == {"eod_reduce_only_flat"}
    assert set(cancels["timestamp"]) == {pd.Timestamp("2026-03-19T23:45:01Z")}


def test_simulator_eod_reduce_only_caps_existing_reduce_side_order():
    simulator = Simulator(_market_data(), _config(eod_reduce_window_minutes=15), tick_size=1.0)
    timestamp = pd.Timestamp("2026-03-19T23:50:00Z")
    simulator.account.inventory = 0.03
    simulator.active_orders[Side.BID] = LiveOrder(
        order_id=1,
        side=Side.BID,
        price=99.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=timestamp - pd.Timedelta(seconds=10),
        active_time=timestamp - pd.Timedelta(seconds=10),
    )
    simulator.active_orders[Side.ASK] = LiveOrder(
        order_id=2,
        side=Side.ASK,
        price=101.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=timestamp - pd.Timedelta(seconds=10),
        active_time=timestamp - pd.Timedelta(seconds=10),
    )

    simulator._enforce_reduce_only_orders(timestamp)

    assert simulator.active_orders[Side.BID] is None
    assert simulator.active_orders[Side.ASK].remaining_quantity == pytest.approx(0.03)
    assert simulator.order_rows[-1]["event"] == "resized"
    assert simulator.order_rows[-1]["reason"] == "eod_reduce_only_cap"


def test_daily_summary_reports_incremental_pnl_components():
    equity = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-03-19T23:59:00Z", "2026-03-20T23:59:00Z"], utc=True),
            "equity": [10.0, 15.0],
            "realized_trading_pnl": [7.0, 9.0],
            "unrealized_trading_pnl": [2.0, 3.0],
            "funding_pnl": [1.5, 4.0],
            "fees": [0.5, 0.8],
            "inventory": [0.1, 0.2],
        }
    )

    daily = daily_summary(equity, pd.DataFrame())

    assert daily["daily_pnl"].tolist() == pytest.approx([10.0, 5.0])
    assert daily["daily_realized_trading_pnl"].tolist() == pytest.approx([7.0, 2.0])
    assert daily["daily_unrealized_trading_pnl_change"].tolist() == pytest.approx([2.0, 1.0])
    assert daily["daily_funding_pnl"].tolist() == pytest.approx([1.5, 2.5])
    assert daily["daily_fees"].tolist() == pytest.approx([0.5, 0.3])


def test_report_uses_actual_fill_model_label():
    cfg = _config(fill_model="simple")
    metrics = MetricsBundle(
        overall=pd.DataFrame(),
        daily=pd.DataFrame(),
        fill_stats=pd.DataFrame(),
        order_stats=pd.DataFrame(),
        inventory_stats=pd.DataFrame(),
        realized_spread=pd.DataFrame(),
    )
    result = BacktestResult(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), metrics, 0.0)
    audit = AuditResult(
        tick_size=1.0,
        summary=pd.DataFrame([{"check": "tick_inference", "severity": "ok", "value": 1.0, "detail": "test"}]),
        spread_stats={"one_tick_or_less_pct": 0.0},
        depth_stats={"bid_depth_1_p50": 1.0},
    )

    report = build_markdown_report(result, audit, cfg)

    assert "- Fill model: `simple`." in report
    assert "Official result uses the conservative queue-ahead fill model" not in report


def test_comparison_diagnostics_flag_sparse_inventory_directional_negative_markouts():
    metrics = MetricsBundle(
        overall=pd.DataFrame(
            [
                {
                    "total_pnl": 100.0,
                    "realized_trading_pnl": 1.0,
                    "unrealized_trading_pnl": 99.0,
                    "total_fills": 5,
                }
            ]
        ),
        daily=pd.DataFrame(),
        fill_stats=pd.DataFrame(),
        order_stats=pd.DataFrame(),
        inventory_stats=pd.DataFrame([{"pct_long": 0.0, "pct_short": 95.0}]),
        realized_spread=pd.DataFrame(
            [
                {"horizon_seconds": 1, "average_realized_spread": -0.2},
                {"horizon_seconds": 5, "average_realized_spread": -0.3},
            ]
        ),
    )
    result = BacktestResult(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), metrics, 0.0)

    diagnostics = cli._comparison_diagnostics(result)

    assert diagnostics["sparse_fill_warning"] is True
    assert diagnostics["inventory_directional_warning"] is True
    assert diagnostics["negative_realized_spread_warning"] is True
    assert diagnostics["comparison_warnings"] == "sparse_fills;inventory_directional_pnl;negative_realized_spread"
    assert diagnostics["avg_realized_spread_5s"] == pytest.approx(-0.3)


def test_volatility_history_updates_only_on_book_mid_updates():
    features = RollingFeatures(mid_window_seconds=60)
    features.update_mid(pd.Timestamp("2026-03-19T00:00:00Z"), 100.0)
    features.update_mid(pd.Timestamp("2026-03-19T00:00:01Z"), 101.0)
    features.update_mid(pd.Timestamp("2026-03-19T00:00:02Z"), 103.0)
    history_len = len(features.volatility_history)

    for _ in range(5):
        features.volatility_buffer(quote_horizon_seconds=5.0, k_vol=1.0)
        features.high_volatility()
        features.update_trade(pd.Timestamp("2026-03-19T00:00:03Z"), is_maker_ask=1, size=1.0)

    assert len(features.volatility_history) == history_len
    features.update_mid(pd.Timestamp("2026-03-19T00:00:03Z"), 104.0)
    assert len(features.volatility_history) == history_len + 1


def test_cancel_all_uses_current_event_timestamp_not_stale_book_timestamp():
    simulator = Simulator(_market_data(), _config(), tick_size=1.0)
    stale_book_time = pd.Timestamp("2026-03-19T00:00:00Z")
    cancel_time = pd.Timestamp("2026-03-19T00:00:03Z")
    simulator.book.update_from_row(pd.Series(_book_row(str(stale_book_time))))
    simulator.active_orders[Side.ASK] = LiveOrder(
        order_id=1,
        side=Side.ASK,
        price=101.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=stale_book_time,
        active_time=stale_book_time,
    )

    simulator._cancel_all("refresh", cancel_time)

    assert simulator.order_rows[-1]["timestamp"] == cancel_time


def test_audit_duplicate_rows_ignore_loader_metadata():
    row0 = _book_row("2026-03-19T00:00:00Z", row_id=0)
    row1 = dict(row0)
    row1["_row_id"] = 1

    result = run_audit(_market_data(orderbook=[row0, row1]), _config().audit)

    assert _audit_value(result, "orderbook_duplicate_rows") == 1


def test_audit_reports_same_timestamp_trade_book_sensitivity():
    result = run_audit(
        _market_data(
            orderbook=[
                _book_row("2026-03-19T00:00:00Z", row_id=0),
                _book_row("2026-03-19T00:00:01Z", row_id=1),
            ],
            trades=[
                {
                    "datetime": pd.Timestamp("2026-03-19T00:00:00Z"),
                    "price": 99.0,
                    "size": 1.0,
                    "is_maker_ask": 0,
                    "_source_day": "2026-03-19",
                    "_row_id": 0,
                },
                {
                    "datetime": pd.Timestamp("2026-03-19T00:00:02Z"),
                    "price": 99.0,
                    "size": 1.0,
                    "is_maker_ask": 0,
                    "_source_day": "2026-03-19",
                    "_row_id": 1,
                },
            ],
        ),
        _config().audit,
    )

    assert _audit_value(result, "trade_book_same_timestamp_share") == pytest.approx(50.0)
    assert result.event_ordering_stats["trades_with_same_timestamp_book"] == 1
    assert result.event_ordering_stats["default_equal_timestamp_policy"] == "trade_before_book"


def test_audit_outputs_label_event_ordering_counts_as_exposure(tmp_path):
    result = run_audit(_market_data(), _config().audit)

    write_audit_outputs(result, tmp_path)

    assert (tmp_path / "event_ordering_exposure.csv").exists()
    assert not (tmp_path / "event_ordering_sensitivity.csv").exists()


def test_metrics_rename_spread_capture_and_surface_pending_cancel_quality():
    equity = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-03-19T00:00:00Z"], utc=True),
            "equity": [10.0],
            "realized_trading_pnl": [2.0],
            "unrealized_trading_pnl": [8.0],
            "funding_pnl": [0.0],
            "fees": [0.0],
            "inventory": [0.0],
            "mid": [100.0],
        }
    )
    fills = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:00Z"),
                "side": "bid",
                "price": 99.0,
                "quantity": 1.0,
                "mid_at_fill": 100.0,
                "realized_spread_5s": 0.5,
                "is_pending_cancel_fill": False,
                "is_pending_cancel_pressure_fill": False,
                "is_pressure_stop_violation": False,
                "quote_age_ms": 100.0,
                "book_age_ms": 0.0,
            },
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:01Z"),
                "side": "ask",
                "price": 101.0,
                "quantity": 1.0,
                "mid_at_fill": 100.0,
                "realized_spread_5s": -0.25,
                "is_pending_cancel_fill": True,
                "is_pending_cancel_pressure_fill": True,
                "is_pressure_stop_violation": False,
                "quote_age_ms": 200.0,
                "book_age_ms": 0.0,
            },
        ]
    )

    metrics = summarize_metrics(equity, fills, pd.DataFrame(), final_liquidation_adjusted_equity=10.0)
    overall = metrics.overall.iloc[0]
    fill_stats = metrics.fill_stats.iloc[0]

    assert "realized_roundtrip_pnl" in metrics.overall.columns
    assert "spread_capture_pnl" not in metrics.overall.columns
    assert overall["realized_roundtrip_pnl"] == pytest.approx(2.0)
    assert fill_stats["pending_cancel_fills"] == 1
    assert fill_stats["pending_cancel_pressure_fills"] == 1
    assert fill_stats["live_fills"] == 1
    assert fill_stats["live_avg_realized_spread_5s"] == pytest.approx(0.5)
    assert fill_stats["pending_cancel_avg_realized_spread_5s"] == pytest.approx(-0.25)


def test_audit_rejects_bad_trade_side_and_size():
    result = run_audit(
        _market_data(
            trades=[
                {
                    "datetime": pd.Timestamp("2026-03-19T00:00:01Z"),
                    "price": 99.0,
                    "size": 0.0,
                    "is_maker_ask": 2,
                    "_source_day": "2026-03-19",
                    "_row_id": 0,
                }
            ]
        ),
        _config().audit,
    )

    assert _audit_value(result, "trade_side_values") == 1
    assert _audit_value(result, "trade_positive_size") == 1
    bad_rows = result.summary[result.summary["check"].isin(["trade_side_values", "trade_positive_size"])]
    assert set(bad_rows["severity"]) == {"error"}


def test_liquidation_adjusted_equity_marks_long_to_bid_and_short_to_ask():
    long_account = AccountingState(cash=-100.0, inventory=1.0)
    short_account = AccountingState(cash=100.0, inventory=-1.0)

    assert long_account.liquidation_adjusted_equity(99.0, 101.0) == pytest.approx(-1.0)
    assert short_account.liquidation_adjusted_equity(99.0, 101.0) == pytest.approx(-1.0)


def test_event_level_drawdown_captures_intraminute_loss():
    data = _market_data(
        orderbook=[
            _book_row("2026-03-19T00:00:00Z", 99.0, 101.0, row_id=0),
            _book_row("2026-03-19T00:00:02Z", 60.0, 62.0, row_id=1),
            _book_row("2026-03-19T00:00:03Z", 100.0, 102.0, row_id=2),
        ],
        trades=[
            {
                "datetime": pd.Timestamp("2026-03-19T00:00:01Z"),
                "price": 99.0,
                "size": 1.0,
                "is_maker_ask": 0,
                "_source_day": "2026-03-19",
                "_row_id": 0,
            }
        ],
    )

    result = Simulator(data, _config(report_frequency="1min"), tick_size=1.0).run()
    summary = result.metrics.overall.iloc[0]

    assert summary["max_drawdown"] >= 38.0
    assert summary["max_drawdown"] > summary["sampled_1m_max_drawdown"]


def test_daily_drawdown_uses_event_level_equity_not_sampled_curve():
    data = _market_data(
        orderbook=[
            _book_row("2026-03-19T00:00:00Z", 99.0, 101.0, row_id=0),
            _book_row("2026-03-19T00:00:02Z", 60.0, 62.0, row_id=1),
            _book_row("2026-03-19T00:00:03Z", 100.0, 102.0, row_id=2),
        ],
        trades=[
            {
                "datetime": pd.Timestamp("2026-03-19T00:00:01Z"),
                "price": 99.0,
                "size": 1.0,
                "is_maker_ask": 0,
                "_source_day": "2026-03-19",
                "_row_id": 0,
            }
        ],
    )

    result = Simulator(data, _config(report_frequency="1min"), tick_size=1.0).run()
    daily = result.metrics.daily.iloc[0]

    assert daily["max_drawdown"] >= 38.0
    assert daily["max_drawdown"] > daily["sampled_1m_max_drawdown"]


def test_queue_ahead_includes_better_and_equal_price_depth():
    book = BookState()
    assert book.update(
        timestamp=pd.Timestamp("2026-03-19T00:00:00Z"),
        bids=[(100.0, 3.0), (99.0, 4.0), (98.0, 5.0)],
        asks=[(101.0, 2.0), (102.0, 6.0), (103.0, 7.0)],
    )

    assert book.queue_ahead(Side.BID, 99.0) == pytest.approx(7.0)
    assert book.queue_ahead(Side.ASK, 102.0) == pytest.approx(8.0)


def test_quote_preservation_does_not_bypass_max_quote_age():
    data = _market_data(
        orderbook=[
            _book_row("2026-03-19T00:00:00Z", 99.0, 101.0, row_id=0),
            _book_row("2026-03-19T00:00:10Z", 99.0, 101.0, row_id=1),
            _book_row("2026-03-19T00:00:20Z", 99.0, 101.0, row_id=2),
        ],
        trades=[],
    )
    config = _config(refresh_interval_seconds=3600, max_quote_age_seconds=10)

    result = Simulator(data, config, tick_size=1.0).run()

    cancels = result.orders[result.orders["event"] == "cancelled"]
    placed = result.orders[result.orders["event"] == "placed"]
    assert "quote_age_expired" in set(cancels["reason"])
    assert result.metrics.order_stats.iloc[0]["max_quote_lifetime_seconds"] <= 10.0
    assert len(placed) > len(cancels)


def test_expired_quote_cannot_fill_before_refresh():
    data = _market_data(
        orderbook=[_book_row("2026-03-19T00:00:00Z", 99.0, 101.0, row_id=0)],
        trades=[
            {
                "datetime": pd.Timestamp("2026-03-19T00:00:11Z"),
                "price": 99.0,
                "size": 1.0,
                "is_maker_ask": 0,
                "_source_day": "2026-03-19",
                "_row_id": 0,
            }
        ],
    )
    config = _config(refresh_interval_seconds=3600, max_quote_age_seconds=10)

    result = Simulator(data, config, tick_size=1.0).run()

    assert result.fills.empty
    cancels = result.orders[result.orders["event"] == "cancelled"]
    assert set(cancels["timestamp"]) == {pd.Timestamp("2026-03-19T00:00:10Z")}
    assert set(cancels["reason"]) == {"quote_age_expired"}


def test_kill_switch_cancels_live_orders_immediately_without_refresh():
    timestamp = pd.Timestamp("2026-03-19T00:00:01Z")
    simulator = Simulator(_market_data(), _config(refresh_interval_seconds=3600, max_drawdown_usd=1.0), tick_size=1.0)
    simulator.book.update_from_row(pd.Series(_book_row(str(timestamp), 90.0, 92.0)))
    simulator.account.cash = -100.0
    simulator.account.inventory = 1.0
    simulator.account.average_entry_price = 100.0
    simulator.last_refresh_time = timestamp
    simulator.last_bbo = (90.0, 92.0)
    simulator.quote_state_dirty = False
    simulator.active_orders[Side.BID] = LiveOrder(
        order_id=1,
        side=Side.BID,
        price=90.0,
        original_quantity=1.0,
        remaining_quantity=1.0,
        created_time=timestamp - pd.Timedelta(seconds=1),
        active_time=timestamp - pd.Timedelta(seconds=1),
    )

    simulator._update_mark_and_strategy(timestamp)

    assert simulator.risk.kill_switch_active
    assert simulator.active_orders[Side.BID] is None
    assert simulator.order_rows[-1]["event"] == "cancelled"
    assert simulator.order_rows[-1]["reason"] == "kill_switch"


def test_realized_spread_prefers_event_level_book_marks():
    fills = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:00Z"),
                "order_id": 1,
                "side": "bid",
                "price": 99.0,
                "quantity": 1.0,
                "mid_at_fill": 100.0,
            }
        ]
    )
    sampled_equity = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-03-19T00:01:00Z"], utc=True),
            "mid": [200.0],
        }
    )
    mark_curve = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-03-19T00:00:01Z"], utc=True),
            "mid": [98.0],
        }
    )

    stats = realized_spread_stats(fills, sampled_equity, mark_curve)
    one_second = stats[stats["horizon_seconds"] == 1].iloc[0]

    assert one_second["mark_source"] == "event_level_book"
    assert one_second["average_realized_spread"] == pytest.approx(-1.0)


def test_realized_spread_drops_marks_beyond_lookup_tolerance():
    fills = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:00Z"),
                "order_id": 1,
                "side": "bid",
                "price": 99.0,
                "quantity": 1.0,
                "mid_at_fill": 100.0,
            }
        ]
    )
    mark_curve = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-03-19T00:00:03Z"], utc=True),
            "mid": [98.0],
        }
    )

    stats = realized_spread_stats(fills, pd.DataFrame(), mark_curve, max_mark_lag_ms=1_000.0)

    assert stats.empty


def test_order_stats_expose_max_lifetime_and_filled_order_ratio():
    orders = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:00Z"),
                "order_id": 1,
                "event": "placed",
                "active_time": pd.Timestamp("2026-03-19T00:00:00Z"),
            },
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:10Z"),
                "order_id": 1,
                "event": "cancelled",
                "active_time": pd.Timestamp("2026-03-19T00:00:00Z"),
            },
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:00Z"),
                "order_id": 2,
                "event": "placed",
                "active_time": pd.Timestamp("2026-03-19T00:00:00Z"),
            },
        ]
    )
    fills = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-03-19T00:00:10Z"),
                "order_id": 2,
                "quantity": 1.0,
                "price": 100.0,
            }
        ]
    )

    stats = summarize_orders(orders, fills).iloc[0]

    assert stats["filled_orders"] == 1
    assert stats["filled_order_ratio"] == pytest.approx(0.5)
    assert stats["max_quote_lifetime_seconds"] == pytest.approx(10.0)
    assert stats["p95_quote_lifetime_seconds"] == pytest.approx(10.0)


def test_report_surfaces_audit_warnings_beyond_first_twenty_rows():
    cfg = _config(fill_model="simple")
    metrics = MetricsBundle(
        overall=pd.DataFrame(),
        daily=pd.DataFrame(),
        fill_stats=pd.DataFrame(),
        order_stats=pd.DataFrame(),
        inventory_stats=pd.DataFrame(),
        realized_spread=pd.DataFrame(),
    )
    result = BacktestResult(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), metrics, 0.0)
    rows = [{"check": f"ok_{index}", "severity": "ok", "value": 0, "detail": "ok"} for index in range(25)]
    rows.append({"check": "late_warning", "severity": "warn", "value": 1, "detail": "not hidden"})
    audit = AuditResult(
        tick_size=1.0,
        summary=pd.DataFrame(rows),
        warnings=["late_warning"],
        spread_stats={"one_tick_or_less_pct": 0.0},
        depth_stats={"bid_depth_1_p50": 1.0},
    )

    report = build_markdown_report(result, audit, cfg)

    assert "### Audit Warning/Error Details" in report
    assert "late_warning" in report
    assert "not hidden" in report


def test_cli_refuses_backtest_when_audit_has_errors_without_override(monkeypatch, tmp_path):
    args = SimpleNamespace(
        command="backtest",
        config="config/default.yaml",
        data_dir=None,
        output_dir=str(tmp_path),
        fill_model=None,
        allow_audit_errors=False,
    )
    bad_audit = AuditResult(
        tick_size=1.0,
        summary=pd.DataFrame([{"check": "bad_book", "severity": "error", "value": 1, "detail": "bad"}]),
        spread_stats={},
        depth_stats={},
    )

    monkeypatch.setattr(cli, "load_config", lambda _: _config())
    monkeypatch.setattr(cli, "load_market_data", lambda *_: _market_data())
    monkeypatch.setattr(cli, "run_audit", lambda *_: bad_audit)
    monkeypatch.setattr(cli, "run_audit_by_day", lambda *_: bad_audit)
    monkeypatch.setattr(cli, "write_audit_outputs", lambda *_: None)
    monkeypatch.setattr(cli, "Simulator", lambda *_: pytest.fail("simulator should not run after audit errors"))

    with pytest.raises(SystemExit, match="Audit failed; refusing to run backtest"):
        cli.run_command(args)


def test_cli_allow_audit_errors_runs_backtest_with_explicit_override(monkeypatch, tmp_path):
    args = SimpleNamespace(
        command="backtest",
        config="config/default.yaml",
        data_dir=None,
        output_dir=str(tmp_path),
        fill_model=None,
        allow_audit_errors=True,
    )
    bad_audit = AuditResult(
        tick_size=1.0,
        summary=pd.DataFrame([{"check": "bad_book", "severity": "error", "value": 1, "detail": "bad"}]),
        spread_stats={},
        depth_stats={},
    )
    empty_metrics = MetricsBundle(
        overall=pd.DataFrame(),
        daily=pd.DataFrame(),
        fill_stats=pd.DataFrame(),
        order_stats=pd.DataFrame(),
        inventory_stats=pd.DataFrame(),
        realized_spread=pd.DataFrame(),
    )
    ran = {"simulator": False}

    class DummySimulator:
        def __init__(self, *_):
            ran["simulator"] = True

        def run(self):
            return BacktestResult(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), empty_metrics, 0.0)

    monkeypatch.setattr(cli, "load_config", lambda _: _config())
    monkeypatch.setattr(cli, "load_market_data", lambda *_: _market_data())
    monkeypatch.setattr(cli, "run_audit_by_day", lambda *_: bad_audit)
    monkeypatch.setattr(cli, "write_audit_outputs", lambda *_: None)
    monkeypatch.setattr(cli, "write_outputs", lambda *_: None)
    monkeypatch.setattr(cli, "Simulator", DummySimulator)

    cli.run_command(args)

    assert ran["simulator"]


def test_fast_orderbook_update_validates_deeper_level_monotonicity():
    book = BookState()

    valid = book.fast_update_from_arrays(
        timestamp=pd.Timestamp("2026-03-19T00:00:00Z"),
        bid_prices=np.array([100.0, 101.0]),
        bid_quantities=np.array([1.0, 1.0]),
        ask_prices=np.array([102.0, 103.0]),
        ask_quantities=np.array([1.0, 1.0]),
    )

    assert not valid
    assert book.invalid_reason == "bid prices not monotone"
