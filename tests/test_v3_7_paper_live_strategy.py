"""v3.7: pm-live pure strategy running inside the pm-quant paper simulator."""
import unittest
from pathlib import Path

import config
from core.types import Decision, OrderBook, Position, SpotState
from runtime.live_policy_adapter import LivePolicyAdapter
from strategy.config import StrategyConfig, build_strategy_config
from strategy.policy import compute_fak_limit_price, resolve_fak_slippage_ticks


def _book(best_bid=None, best_ask=None, size=20.0):
    bids = [(best_bid, size)] if best_bid is not None else []
    asks = [(best_ask, size)] if best_ask is not None else []
    return OrderBook(bids=bids, asks=asks, source_t=100.0, received_at=100.0)


def _spot(price=65000.0, open_px=65000.0, vol=14.0):
    return SpotState(
        timestamp=1800000100.0, price=price, open_price=open_px,
        realized_vol_bps=vol, velocity_bps=0.0, basis_ema=0.0,
        binance_open_price=open_px, is_stale=False,
    )


class TestV37PaperLiveStrategy(unittest.TestCase):
    def test_version_and_no_live_dependencies(self):
        self.assertEqual(config.VERSION, "v3.7")
        self.assertEqual(config.CURRENT_LEDGER_DIR, config.LEDGERS_DIR / "v3.7")
        self.assertIn("LIVE_STRATEGY", config.PARAMS)
        root = Path(config.ROOT)
        for forbidden in ("runtime/live_executor.py", "runtime/redeem.py", "requirements-live.txt"):
            self.assertFalse((root / forbidden).exists(), forbidden)

    def test_pm_live_production_defaults_are_loaded(self):
        cfg = build_strategy_config(config.PARAMS["LIVE_STRATEGY"])
        self.assertTrue(cfg.auto_exit_enabled)
        self.assertAlmostEqual(cfg.taker_fee_rate, 0.05)
        self.assertTrue(cfg.buy_fee_in_shares)
        self.assertAlmostEqual(cfg.taker_ioc_slippage_ticks, 0.02)

    def test_cost_basis_and_calibrated_caps_are_single_source_of_truth(self):
        p = config.PARAMS
        self.assertAlmostEqual(p["TAKER_FEE_RATE"], 0.05)
        self.assertTrue(p["TAKER_FEE_IN_SHARES"])
        live = p["LIVE_STRATEGY"]
        self.assertAlmostEqual(live["taker_fee_rate"], p["TAKER_FEE_RATE"])
        self.assertTrue(live["buy_fee_in_shares"])
        self.assertAlmostEqual(live["entry_max_price"], p["ENTRY_MAX_PRICE"])
        self.assertAlmostEqual(live["signal_persist_s"], 0.70)
        config.validate_params()  # shipped defaults must be valid
        bad_fee = dict(p, LIVE_STRATEGY=dict(live, taker_fee_rate=0.07))
        with self.assertRaises(ValueError):
            config.validate_params(bad_fee)
        # The debunked >$0.66 first-entry zone must not be re-openable by override.
        bad_price = dict(p, LIVE_STRATEGY=dict(live, entry_max_price=0.74))
        with self.assertRaises(ValueError):
            config.validate_params(bad_price)

    def test_ledger_deducts_buy_fee_from_shares_not_cash(self):
        import tempfile
        from core.execution import taker_fee_per_share
        from runtime.runner import PaperRunner

        with tempfile.TemporaryDirectory() as tmp:
            runner = PaperRunner(ledger_dir=tmp)
            runner.start_window("v37-fee-basis", 1800000000.0, 1800000300.0, 65000.0)
            action = Decision(action="taker_buy", side="Up", price=0.50, size=5.0, reason="fee basis test")
            runner._apply_taker_outcome(
                fill_ts=1800000100.0, now=1800000100.0, action=action,
                want=5.0, is_buy=True, filled=5.0, vwap=0.50, reject_reason=None,
            )
            fee = 5.0 * taker_fee_per_share(0.50, config.PARAMS["TAKER_FEE_RATE"])
            self.assertAlmostEqual(runner.pos_up.cash, 2.50, places=4)  # gross notional only
            self.assertAlmostEqual(runner.pos_up.shares, 5.0 - fee / 0.50, places=4)
            self.assertLess(runner.pos_up.shares, 5.0)

    def test_inverted_buy_path_does_not_exist(self):
        # v3.7 is forward-buy only: no flag in config, no field in the strategy core.
        self.assertNotIn("invert_signals", config.PARAMS["LIVE_STRATEGY"])
        self.assertFalse(hasattr(StrategyConfig(), "invert_signals"))
        # A stale override key must be ignored, not re-enable a removed branch.
        cfg = build_strategy_config({"invert_signals": True})
        self.assertFalse(hasattr(cfg, "invert_signals"))

    def test_tiered_fak_buffer_and_hard_cap(self):
        cfg = StrategyConfig()
        base = resolve_fak_slippage_ticks(0.30, 0.36, 0.035, 200.0, 14.0, cfg)
        rich = resolve_fak_slippage_ticks(0.30, 0.90, 0.035, 200.0, 14.0, cfg)
        self.assertAlmostEqual(base, 0.02)
        self.assertAlmostEqual(rich, 0.04)
        # Hard cap holds even if misconfigured higher.
        cfg_bad = StrategyConfig(taker_ioc_slippage_ticks=0.20, taker_slippage_ticks_l2=0.30)
        lim = compute_fak_limit_price(0.30, 0.90, 0.035, 200.0, 14.0, 0.99, cfg_bad)
        self.assertIsNotNone(lim)
        self.assertLessEqual(round(lim - 0.30, 2), 0.04 + 1e-9)

    def test_budget_fak_fill_buys_more_shares_on_price_improvement(self):
        from sim.matcher import QueueMatcher

        book = _book(best_bid=0.38, best_ask=0.40, size=20.0)
        # CLOB V2: $2.50 budget (5 x $0.50 limit) sweeping a $0.40 ask => 6.25 shares.
        shares, vwap = QueueMatcher.taker_budget_ioc_fill(book, 5.0, 0.50)
        self.assertAlmostEqual(shares, 6.25, places=4)
        self.assertAlmostEqual(vwap, 0.40, places=4)
        self.assertAlmostEqual(shares * vwap, 2.50, places=4)
        # Legacy share-denominated IOC still fills exactly 5 shares.
        legacy_shares, _ = QueueMatcher(0.18).taker_ioc_fill(book, 5.0, 0.50)
        self.assertAlmostEqual(legacy_shares, 5.0, places=4)

    def test_adapter_converts_pm_live_signal_into_paper_decision(self):
        adapter = LivePolicyAdapter(config.PARAMS["LIVE_STRATEGY"])
        up = _book(best_bid=0.38, best_ask=0.40, size=40.0)
        dn = _book(best_bid=0.58, best_ask=0.60, size=40.0)
        params = dict(config.PARAMS, AVAILABLE_CAPITAL=100.0, COMMITTED_WINDOW_COST=0.0,
                      MAX_WINDOW_LOSS_USD=100.0, FLIPS_USED=0, SECONDS_SINCE_LAST_ENTRY=9999.0,
                      BASIS_READY=True, REQUIRE_STRIKE_AND_BASIS=False)
        call = lambda now: adapter.decide(
            Position(), Position(), up, dn, _spot(), tau_s=200.0,
            now=now, params=params, cb_active=False, cb_reason="",
            p_fair=0.61, entries_count=0,
        )
        decision = call(1800000100.0)
        # v3.7 anti-pulse: 0.70s confirmation must elapse before firing.
        if decision.action == "wait":
            self.assertIn("确认", decision.reason)
            decision = call(1800000101.0)
        # Forward-only: P*(Up)=0.61 vs Up ask=$0.40 must buy Up, never the inverted Down.
        self.assertEqual(decision.action, "taker_buy")
        self.assertEqual(decision.side, "Up")
        self.assertIsNotNone(decision.limit_price)
        self.assertGreaterEqual(decision.size, 5.0)

    def test_adapter_auto_take_profit_emits_unwind(self):
        adapter = LivePolicyAdapter(config.PARAMS["LIVE_STRATEGY"])
        now = 1800000100.0
        up = _book(best_bid=0.55, best_ask=0.57, size=40.0)
        dn = _book(best_bid=0.42, best_ask=0.44, size=40.0)
        held = Position(shares=5.0, cash=2.0)  # avg 0.40, bid 0.55 => +$0.15/share
        spot = _spot()
        spot.velocity_bps = -10.0  # adverse spot velocity triggers the "lock profit" branch
        args = (held, Position(), up, dn, spot, 100.0, now, 0.20, config.PARAMS)
        self.assertIsNone(adapter.auto_exit(*args))  # warm-up frame: hold age 0
        dec = adapter.auto_exit(*(args[:6] + (now + 10.0,) + args[7:]))
        self.assertIsNotNone(dec)
        self.assertEqual(dec.action, "taker_unwind")
        self.assertEqual(dec.side, "Up")
        self.assertIn("auto_take_profit", dec.intent)

    def test_window_lock_blocks_reentry_after_auto_exit_fill(self):
        """pm-live parity: once auto TP/SL fills, no re-entry until next window."""
        adapter = LivePolicyAdapter(config.PARAMS["LIVE_STRATEGY"])
        up = _book(best_bid=0.38, best_ask=0.40, size=40.0)
        dn = _book(best_bid=0.58, best_ask=0.60, size=40.0)
        params = dict(config.PARAMS, AVAILABLE_CAPITAL=100.0, COMMITTED_WINDOW_COST=0.0,
                      MAX_WINDOW_LOSS_USD=100.0, REQUIRE_STRIKE_AND_BASIS=False,
                      WINDOW_UNWOUND=True)
        dec = adapter.decide(
            Position(), Position(), up, dn, _spot(), tau_s=150.0,
            now=1800000200.0, params=params, cb_active=False, cb_reason="",
            p_fair=0.61, entries_count=1,
        )
        self.assertEqual(dec.action, "wait")
        self.assertIn("自动止盈/止损锁定", dec.reason)

    def test_prob_tracker_feeds_pyramid_pullback_guard(self):
        """The 5-point smoothed peak/30s change must actually reach the strategy."""
        adapter = LivePolicyAdapter(config.PARAMS["LIVE_STRATEGY"])
        now = 1800000000.0
        up = _book(best_bid=0.70, best_ask=0.72, size=40.0)
        dn = _book(best_bid=0.28, best_ask=0.30, size=40.0)
        for i in range(6):
            adapter._update_prob_tracker(now + i * 1.0, up, dn)
        self.assertGreater(adapter._peak_prob_up, 0.60)
        # After a 30s drop, prob_chg_30s_up should be negative (not None).
        up_drop = _book(best_bid=0.55, best_ask=0.57, size=40.0)
        chg_up, _ = adapter._update_prob_tracker(now + 35.0, up_drop, dn)
        self.assertIsNotNone(chg_up)
        self.assertLess(chg_up, 0.0)
        # The context must carry these into evaluate_signal (smoke: no exception).
        params = dict(config.PARAMS, AVAILABLE_CAPITAL=100.0, REQUIRE_STRIKE_AND_BASIS=False)
        dec = adapter.decide(
            Position(shares=5.0, cash=3.5), Position(), up_drop, dn, _spot(),
            tau_s=150.0, now=now + 36.0, params=params, cb_active=False, cb_reason="",
            p_fair=0.56, entries_count=1,
        )
        self.assertIn(dec.action, ("wait", "taker_buy"))

    def test_signal_persist_gates_buy_until_stable(self):
        """Anti-pulse: a one-tick signal must not fire when persist is configured."""
        overrides = dict(config.PARAMS["LIVE_STRATEGY"], signal_persist_s=1.0)
        adapter = LivePolicyAdapter(overrides)
        up = _book(best_bid=0.38, best_ask=0.40, size=40.0)
        dn = _book(best_bid=0.58, best_ask=0.60, size=40.0)
        params = dict(config.PARAMS, AVAILABLE_CAPITAL=100.0, REQUIRE_STRIKE_AND_BASIS=False)
        kwargs = dict(
            pos_up=Position(), pos_down=Position(), book_up=up, book_down=dn,
            spot=_spot(), tau_s=200.0, now=1800000100.0, params=params,
            cb_active=False, cb_reason="", p_fair=0.61, entries_count=0,
        )
        # Find a config that yields a buy, then verify persist delays it.
        decs = [adapter.decide(**dict(kwargs, now=1800000100.0 + i)) for i in range(3)]
        buy_idx = next((i for i, d in enumerate(decs) if d.action == "taker_buy"), None)
        if buy_idx is not None:
            self.assertGreaterEqual(buy_idx, 1, "signal must be held >= 1s before firing")

    def test_unwind_bypasses_min_order_size(self):
        """CLOB V2 fee-in-shares can leave <5 shares; auto exit must still clear."""
        from runtime.runner import PaperRunner

        self.assertFalse(PaperRunner._use_budget_fill(PaperRunner, is_buy=False))
        # The runner applies min size only for entries/hedges, never unwind.
        src = __import__("inspect").getsource(PaperRunner)
        self.assertIn('action.action == "taker_unwind"', src)
        self.assertIn("min_shares_for_action", src)


if __name__ == "__main__":
    unittest.main()
