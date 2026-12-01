"""Unit tests for v3.6 Slow Adaptive Volatility Floor (Fast-Attack, Slow-Decay Envelope)."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from core.estimator import compute_adaptive_vol_floor
from core.policy import _compute_p_fair, plan_decision, required_entry_edge
from core.types import Decision, OrderBook, Position, SpotState
from runtime.runner import PaperRunner


def _book(bid: float, ask: float, sz: float = 50.0, t: float = 1800000100.0) -> OrderBook:
    return OrderBook(
        bids=[(bid, sz)],
        asks=[(ask, sz)],
        source_t=t,
        received_at=t,
    )


class TestV36AdaptiveVolFloor(unittest.TestCase):
    def test_v36_version_and_param_validation(self):
        self.assertEqual(config.VERSION, "s1.0")
        self.assertFalse(config.PARAMS["ENABLE_ADAPTIVE_VOL_FLOOR"])
        self.assertAlmostEqual(config.PARAMS["MIN_MODEL_VOL_BPS"], 14.0, places=4)
        self.assertAlmostEqual(config.PARAMS["ADAPTIVE_VOL_FLOOR_MIN_BPS"], 11.0, places=4)
        self.assertFalse(config.PARAMS["ENABLE_LIVE_CHOP_GUARD"])
        self.assertAlmostEqual(config.PARAMS["CHOP_DEADBAND_BPS"], 1.5, places=4)
        self.assertEqual(config.PARAMS["CHOP_BLOCK_PYRAMID_CROSSINGS"], 2)
        self.assertEqual(config.PARAMS["CHOP_ENTRY_EDGE_CROSSINGS"], 3)
        self.assertAlmostEqual(config.PARAMS["CHOP_ENTRY_EDGE_PREMIUM"], 0.025, places=4)
        self.assertAlmostEqual(config.PARAMS["ENTRY_MAX_PRICE"], 0.74, places=4)
        self.assertTrue(config.PARAMS["PYRAMID_ALLOW_AFTER_FLIP"])
        self.assertFalse(config.PARAMS["PYRAMID_NO_AVERAGE_DOWN"])
        self.assertAlmostEqual(config.PARAMS["PYRAMID_MAX_PRICE"], 0.65, places=4)
        self.assertAlmostEqual(config.PARAMS["PYRAMID_MIN_PROB_GAIN"], 0.0, places=4)
        self.assertAlmostEqual(config.PARAMS["PYRAMID_MAX_PROB_DROP"], 0.06, places=4)
        self.assertAlmostEqual(config.PARAMS["TAKER_IOC_SLIPPAGE_TICKS"], 0.02, places=4)
        self.assertAlmostEqual(config.PARAMS["TAKER_REJECT_COOLDOWN_S"], 0.30, places=4)
        self.assertTrue(config.validate_params())

        # Invalid min floor > base floor must fail validation
        bad = dict(config.PARAMS, ADAPTIVE_VOL_FLOOR_MIN_BPS=16.0)
        with self.assertRaises(ValueError):
            config.validate_params(bad)

        # Invalid mult < 1.0 must fail validation
        bad_mult = dict(config.PARAMS, ADAPTIVE_VOL_FLOOR_MULT=0.8)
        with self.assertRaises(ValueError):
            config.validate_params(bad_mult)

        # Invalid chop params must fail validation
        with self.assertRaises(ValueError):
            config.validate_params(dict(config.PARAMS, CHOP_BLOCK_PYRAMID_CROSSINGS=0))
        with self.assertRaises(ValueError):
            config.validate_params(dict(config.PARAMS, TAKER_REJECT_COOLDOWN_S=-0.1))

    def test_pure_adaptive_vol_floor_math(self):
        # 1. Cold start (< min_windows=6): must strictly stay at base_floor 14.0 bps
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([6.0, 7.0, 8.0, 7.0, 6.0], base_floor_bps=14.0, min_floor_bps=7.5, mult=1.15, min_windows=6),
            14.0,
            places=2,
        )

        # 2. Ultra-calm weekend regime (RMS ~5.5 bps -> 5.5 * 1.15 = 6.325 -> clamped to 7.5 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([5.5] * 12, base_floor_bps=14.0, min_floor_bps=7.5, mult=1.15, min_windows=6),
            7.5,
            places=2,
        )

        # 3. Calm regime matching 11/29 median (RMS = 8.0 bps -> 8.0 * 1.15 = 9.20 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([8.0] * 10, base_floor_bps=14.0, min_floor_bps=7.5, mult=1.15, min_windows=6),
            9.20,
            places=2,
        )

        # 4. Active weekday regime (RMS >= 12.5 bps -> 12.5 * 1.15 = 14.375 -> clamped to 14.0 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([15.0] * 12, base_floor_bps=14.0, min_floor_bps=7.5, mult=1.15, min_windows=6),
            14.0,
            places=2,
        )

        # 5. Disabled toggle strictly returns base_floor
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([5.0] * 12, base_floor_bps=14.0, min_floor_bps=7.5, enabled=False),
            14.0,
            places=2,
        )

    def test_runner_warm_start_stale_expiry_and_fast_attack_envelope(self):
        tmp = Path(tempfile.mkdtemp(prefix="pm_v36_vol_"))
        try:
            t_now = 1800010000.0
            summary = tmp / "summary.jsonl"
            # Write 8 recent calm windows (each moved ~8 bps = $52 on $65,000) within last 40 minutes
            rows = []
            for i in range(8):
                w_end = t_now - (8 - i) * 300.0
                rows.append({
                    "slug": f"btc-updown-5m-{int(w_end - 300)}",
                    "start": w_end - 300.0,
                    "end": w_end,
                    "open_px": 65000.0,
                    "close_px": 65052.0,  # 8.0 bps
                    "winner": "Up",
                    "net_pnl": 0.0,
                    "traded": False,
                    "batch_id": "v3.6",
                })
            summary.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            # Restart loads summary.jsonl: when ENABLE_ADAPTIVE_VOL_FLOOR=True, 8.0 * 1.15 = 9.20 bps -> clamped to 11.00 bps
            with patch.dict(config.PARAMS, {"ENABLE_ADAPTIVE_VOL_FLOOR": True}):
                runner = PaperRunner(ledger_dir=tmp)
                self.assertAlmostEqual(runner._compute_effective_vol_floor(t_now), 11.00, places=2)

                # After an 8-hour outage, stale windows must expire and revert safely to 14.0 bps
                self.assertAlmostEqual(runner._compute_effective_vol_floor(t_now + 8 * 3600.0), 14.0, places=2)

                # Fast-attack check: if live realized_vol_bps spikes to 26.0, P* immediately uses 26.0, never 7.5
                spot_calm = SpotState(timestamp=t_now + 100.0, price=65065.0, open_price=65000.0, realized_vol_bps=7.0)
                spot_spike = SpotState(timestamp=t_now + 100.0, price=65065.0, open_price=65000.0, realized_vol_bps=26.0)
                p_calm_75 = _compute_p_fair(spot_calm, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=7.5))
                p_calm_14 = _compute_p_fair(spot_calm, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=14.0))
                p_spike = _compute_p_fair(spot_spike, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=7.5))
                self.assertGreater(p_calm_75, p_calm_14, "Lower adaptive floor in calm regime should produce sharper P*")
                self.assertLess(p_spike, p_calm_14, "Live vol spike must instantly override low adaptive floor (fast-attack)")

                # Step writes effective_vol_floor_bps and chop_crossings into live.json
                runner.start_window(f"btc-updown-5m-{int(t_now)}", t_now, t_now + 300.0, 65000.0)
                with patch("runtime.runner.plan_decision") as mock_pd:
                    mock_pd.return_value = Decision(action="wait", reason="w")
                    runner.step(t_now + 50.0, spot_calm, _book(0.49, 0.51, t=t_now + 50.0), _book(0.49, 0.51, t=t_now + 50.0), replay_mode=False)
                    passed_params = mock_pd.call_args[0][6]
                    self.assertAlmostEqual(passed_params["EFFECTIVE_VOL_FLOOR_BPS"], 11.00, places=2)
                    self.assertEqual(passed_params["REALIZED_CHOP_CROSSINGS"], 0)
                live = json.loads((tmp / "live.json").read_text(encoding="utf-8"))
                self.assertAlmostEqual(live["effective_vol_floor_bps"], 11.00, places=2)
                self.assertEqual(live["chop_crossings"], 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_v36_live_chop_guard_blocks_pyramid_lifts_entry_edge_and_preserves_flip(self):
        # 1. Live chop crossing counter deadband & resume behavior
        tmp = Path(tempfile.mkdtemp(prefix="pm_v36_chop_"))
        try:
            runner = PaperRunner(ledger_dir=tmp)
            runner.start_window("btc-updown-5m-1800020000", 1800020000.0, 1800020300.0, 65000.0)
            # Micro jitter within +-1.5 bps deadband must NOT count as crossings
            for rb in (0.5, -0.8, 1.2, -1.4, 0.0):
                runner._update_live_chop_crossings(rb)
            self.assertEqual(runner._chop_crossings, 0)
            # Clean excursions beyond +-1.5 bps trigger crossings accurately
            for rb in (2.5, 0.4, 3.0, -2.5, -0.5, 2.2, -3.0):
                runner._update_live_chop_crossings(rb)
            self.assertEqual(runner._chop_crossings, 3)

            # 2. required_entry_edge adds +0.025 when ENABLE_LIVE_CHOP_GUARD=True and REALIZED_CHOP_CROSSINGS >= 3
            e_clean = required_entry_edge(0.50, 150.0, 0.035, dict(config.PARAMS, ENABLE_LIVE_CHOP_GUARD=True, REALIZED_CHOP_CROSSINGS=2), vol_bps=14.0)
            e_chop = required_entry_edge(0.50, 150.0, 0.035, dict(config.PARAMS, ENABLE_LIVE_CHOP_GUARD=True, REALIZED_CHOP_CROSSINGS=3), vol_bps=14.0)
            self.assertAlmostEqual(e_chop - e_clean, 0.025, places=6)

            # 3. Pyramid add requires true trend strengthening (when PYRAMID_MIN_PROB_GAIN=0.02 & ENABLE_LIVE_CHOP_GUARD=True)
            pos_up = Position(shares=5.0, cash=2.60)  # avg 0.52
            pos_dn = Position(0.0, 0.0)
            b_up = _book(0.54, 0.56, t=1800020150.0)
            b_dn = _book(0.43, 0.45, t=1800020150.0)
            spot_ok = SpotState(timestamp=1800020150.0, price=65040.0, open_price=65000.0, realized_vol_bps=14.0)
            base_pyr_p = dict(
                config.PARAMS,
                ENABLE_LIVE_CHOP_GUARD=True,
                PYRAMID_MIN_PROB_GAIN=0.02,
                PYRAMID_MAX_PROB_DROP=0.0,
                ENTRY_SIDE_PROB=0.63,
                SECONDS_SINCE_LAST_ENTRY=15.0,
                REALIZED_CHOP_CROSSINGS=1,
            )
            # p_fair=0.64 (+1% < +2% required) -> blocked against flat/weak averaging
            d_weak = plan_decision(pos_up, pos_dn, b_up, b_dn, spot_ok, tau_s=150.0, params=base_pyr_p, p_fair=0.64, entries_count=1)
            self.assertEqual(d_weak.action, "wait")
            # p_fair=0.66 (+3% >= +2% required) and chop=1 -> allowed!
            d_strong = plan_decision(pos_up, pos_dn, b_up, b_dn, spot_ok, tau_s=150.0, params=base_pyr_p, p_fair=0.66, entries_count=1)
            self.assertEqual(d_strong.action, "taker_buy")
            self.assertEqual(d_strong.intent, "pyramid_add")
            # Same strong p_fair=0.66, but chop=2 -> Live Chop Guard blocks pyramid add!
            d_chop_pyr = plan_decision(
                pos_up, pos_dn, b_up, b_dn, spot_ok, tau_s=150.0,
                params=dict(base_pyr_p, REALIZED_CHOP_CROSSINGS=2), p_fair=0.66, entries_count=1,
            )
            self.assertEqual(d_chop_pyr.action, "wait")

            # 4. Reversal flip escape hatch MUST remain open even when chop_crossings >= 3
            b_up_lose = _book(0.39, 0.41, t=1800020200.0)
            b_dn_win = _book(0.58, 0.60, t=1800020200.0)
            d_flip = plan_decision(
                pos_up, pos_dn, b_up_lose, b_dn_win, spot_ok, tau_s=100.0,
                params=dict(base_pyr_p, REALIZED_CHOP_CROSSINGS=4), p_fair=0.32, entries_count=1,
            )
            self.assertEqual(d_flip.action, "taker_buy")
            self.assertEqual(d_flip.side, "Down")
            self.assertEqual(d_flip.intent, "reversal_flip")

            # 5. Entry price cap ($0.74): $0.76 ask must be rejected even with high P*
            b_up_hi = _book(0.74, 0.76, t=1800020150.0)
            b_dn_lo = _book(0.23, 0.25, t=1800020150.0)
            d_hi = plan_decision(
                Position(0.0, 0.0), Position(0.0, 0.0), b_up_hi, b_dn_lo, spot_ok,
                tau_s=150.0, params=dict(config.PARAMS, REALIZED_CHOP_CROSSINGS=0), p_fair=0.86, entries_count=0,
            )
            self.assertEqual(d_hi.action, "wait")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_v36_flip_ioc_limit_respects_breakeven_under_4c_slippage(self):
        from core.execution import taker_fee_per_share

        # Held 5 sh Up @ $0.50 (cash=$2.50). Opposite Down ask=$0.56 with huge P*(Down)=0.82.
        # _compute_flip_shares picks q=6 sh (6 >= 2.50 + 6*(0.56+fee) = 5.963).
        # Even though TAKER_IOC_SLIPPAGE_TICKS=+0.04 and edge is massive, IOC limit_price MUST NOT
        # rise to $0.60 where 2.50 + 6*(0.60+fee) = $6.20 > $6.00 breaks settlement breakeven!
        pos_up = Position(shares=5.0, cash=2.50)
        pos_dn = Position(0.0, 0.0)
        b_up = _book(0.43, 0.45, t=1800020200.0)
        b_dn = _book(0.54, 0.56, t=1800020200.0)
        spot_ok = SpotState(timestamp=1800020200.0, price=64920.0, open_price=65000.0, realized_vol_bps=14.0)
        p = dict(
            config.PARAMS,
            COMMITTED_WINDOW_COST=2.50,
            HELD_LEG_COST=2.50,
            SECONDS_SINCE_LAST_ENTRY=20.0,
        )
        dec = plan_decision(pos_up, pos_dn, b_up, b_dn, spot_ok, tau_s=100.0, params=p, p_fair=0.18, entries_count=1)
        self.assertEqual(dec.action, "taker_buy")
        self.assertEqual(dec.intent, "reversal_flip")
        self.assertIsNotNone(dec.limit_price)
        worst_fee = taker_fee_per_share(dec.limit_price, config.PARAMS["TAKER_FEE_RATE"])
        worst_total_cost = 2.50 + dec.size * (dec.limit_price + worst_fee)
        self.assertLessEqual(
            worst_total_cost,
            dec.size + 1e-4,
            f"Flip IOC limit {dec.limit_price} breaks breakeven: total cost {worst_total_cost:.4f} > payout {dec.size:.1f}",
        )

    def test_v36_chop_recomputes_cleanly_on_official_strike_update(self):
        tmp = Path(tempfile.mkdtemp(prefix="pm_v36_strike_chop_"))
        try:
            runner = PaperRunner(ledger_dir=tmp)
            # Start with provisional strike = 65000, spot drifts monotonically UP (+20, +25, +30)
            runner.start_window("btc-updown-5m-1800030000", 1800030000.0, 1800030300.0, 65000.0, binance_open_px=65000.0, poly_open_provisional=True)
            runner._basis_ema = 0.0
            runner._basis_updated_t = 1800030000.0
            runner._basis_sample_count = 15
            runner.price_history = [
                {"t": 1800030000.0, "price": 65000.0, "return_bps": 0.0},
                {"t": 1800030005.0, "price": 65020.0, "return_bps": 3.08},
                {"t": 1800030010.0, "price": 65025.0, "return_bps": 3.85},
            ]
            runner._recompute_live_chop_crossings(use_strike_frame=False)
            self.assertEqual(runner._chop_crossings, 0)
            self.assertEqual(runner._chop_last_sign, 1)

            # Official Chainlink strike arrives higher at 65060: in the true strike frame,
            # ALL historical spot ticks (65000, 65020, 65025) were strictly below 65060 -> 0 crossings!
            # Without clean recompute, next tick at 65030 would falsely flip +1 -> -1 and record a phantom crossing.
            runner.update_open_price(65060.0)
            self.assertEqual(runner._chop_crossings, 0)
            self.assertEqual(runner._chop_last_sign, -1)
            runner._update_live_chop_crossings(((65030.0 - 65060.0) / 65060.0) * 10000.0)
            self.assertEqual(runner._chop_crossings, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
