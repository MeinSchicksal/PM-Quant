"""v3.7: pm-live pure strategy running inside the pm-quant paper simulator."""
import unittest
from pathlib import Path

import config
from core.types import OrderBook, Position, SpotState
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
        self.assertTrue(cfg.invert_signals)
        self.assertTrue(cfg.auto_exit_enabled)
        self.assertAlmostEqual(cfg.taker_fee_rate, 0.05)
        self.assertTrue(cfg.buy_fee_in_shares)
        self.assertAlmostEqual(cfg.taker_ioc_slippage_ticks, 0.02)

    def test_tiered_fak_buffer_and_hard_cap(self):
        cfg = StrategyConfig()
        base = resolve_fak_slippage_ticks(0.30, 0.36, 0.035, 200.0, 14.0, cfg)
        rich = resolve_fak_slippage_ticks(0.30, 0.90, 0.035, 200.0, 14.0, cfg)
        self.assertAlmostEqual(base, 0.02)
        self.assertAlmostEqual(rich, 0.04)
        # Inverted mode must never auto-widen the buffer.
        cfg_inv = StrategyConfig(invert_signals=True)
        self.assertAlmostEqual(resolve_fak_slippage_ticks(0.30, 0.90, 0.035, 200.0, 14.0, cfg_inv), 0.02)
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
        decision = adapter.decide(
            Position(), Position(), up, dn, _spot(), tau_s=200.0,
            now=1800000100.0, params=params, cb_active=False, cb_reason="",
            p_fair=0.61, entries_count=0,
        )
        self.assertIn(decision.action, ("wait", "taker_buy"))
        if decision.action == "taker_buy":
            self.assertIn(decision.side, ("Up", "Down"))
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


if __name__ == "__main__":
    unittest.main()
