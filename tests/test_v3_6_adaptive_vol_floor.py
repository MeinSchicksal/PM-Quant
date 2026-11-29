"""Unit tests for v3.6 Slow Adaptive Volatility Floor (Fast-Attack, Slow-Decay Envelope)."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from core.estimator import compute_adaptive_vol_floor
from core.policy import _compute_p_fair
from core.types import OrderBook, SpotState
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
        self.assertEqual(config.VERSION, "v3.6")
        self.assertTrue(config.PARAMS["ENABLE_ADAPTIVE_VOL_FLOOR"])
        self.assertAlmostEqual(config.PARAMS["MIN_MODEL_VOL_BPS"], 14.0, places=4)
        self.assertAlmostEqual(config.PARAMS["ADAPTIVE_VOL_FLOOR_MIN_BPS"], 11.0, places=4)
        self.assertTrue(config.validate_params())

        # Invalid min floor > base floor must fail validation
        bad = dict(config.PARAMS, ADAPTIVE_VOL_FLOOR_MIN_BPS=16.0)
        with self.assertRaises(ValueError):
            config.validate_params(bad)

        # Invalid mult < 1.0 must fail validation
        bad_mult = dict(config.PARAMS, ADAPTIVE_VOL_FLOOR_MULT=0.8)
        with self.assertRaises(ValueError):
            config.validate_params(bad_mult)

    def test_pure_adaptive_vol_floor_math(self):
        # 1. Cold start (< min_windows=6): must strictly stay at base_floor 14.0 bps
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([6.0, 7.0, 8.0, 7.0, 6.0], base_floor_bps=14.0, min_floor_bps=11.0, mult=1.15, min_windows=6),
            14.0,
            places=2,
        )

        # 2. Calm weekend regime (RMS ~8.5 bps -> 8.5 * 1.15 = 9.78 -> clamped to 11.0 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([8.5] * 12, base_floor_bps=14.0, min_floor_bps=11.0, mult=1.15, min_windows=6),
            11.0,
            places=2,
        )

        # 3. Intermediate regime (RMS = 10.8 bps -> 10.8 * 1.15 = 12.42 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([10.8] * 10, base_floor_bps=14.0, min_floor_bps=11.0, mult=1.15, min_windows=6),
            12.42,
            places=2,
        )

        # 4. Active weekday regime (RMS >= 12.5 bps -> 12.5 * 1.15 = 14.375 -> clamped to 14.0 bps)
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([15.0] * 12, base_floor_bps=14.0, min_floor_bps=11.0, mult=1.15, min_windows=6),
            14.0,
            places=2,
        )

        # 5. Disabled toggle strictly returns base_floor
        self.assertAlmostEqual(
            compute_adaptive_vol_floor([5.0] * 12, base_floor_bps=14.0, min_floor_bps=11.0, enabled=False),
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

            # Restart loads summary.jsonl and immediately warms adaptive floor to 11.0 bps
            runner = PaperRunner(ledger_dir=tmp)
            self.assertAlmostEqual(runner._compute_effective_vol_floor(t_now), 11.0, places=2)

            # After an 8-hour outage, stale windows must expire and revert safely to 14.0 bps
            self.assertAlmostEqual(runner._compute_effective_vol_floor(t_now + 8 * 3600.0), 14.0, places=2)

            # Fast-attack check: if live realized_vol_bps spikes to 26.0, P* immediately uses 26.0, never 11.0
            spot_calm = SpotState(timestamp=t_now + 100.0, price=65065.0, open_price=65000.0, realized_vol_bps=8.0)
            spot_spike = SpotState(timestamp=t_now + 100.0, price=65065.0, open_price=65000.0, realized_vol_bps=26.0)
            p_calm_11 = _compute_p_fair(spot_calm, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=11.0))
            p_calm_14 = _compute_p_fair(spot_calm, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=14.0))
            p_spike = _compute_p_fair(spot_spike, 150.0, dict(config.PARAMS, EFFECTIVE_VOL_FLOOR_BPS=11.0))
            self.assertGreater(p_calm_11, p_calm_14, "Lower adaptive floor in calm regime should produce sharper P*")
            self.assertLess(p_spike, p_calm_14, "Live vol spike must instantly override low adaptive floor (fast-attack)")

            # Step writes effective_vol_floor_bps into live.json
            runner.start_window(f"btc-updown-5m-{int(t_now)}", t_now, t_now + 300.0, 65000.0)
            with patch("runtime.runner.plan_decision") as mock_pd:
                mock_pd.return_value = config.PARAMS and __import__("core.types", fromlist=["Decision"]).Decision(action="wait", reason="w")
                runner.step(t_now + 50.0, spot_calm, _book(0.49, 0.51, t=t_now + 50.0), _book(0.49, 0.51, t=t_now + 50.0), replay_mode=False)
                passed_params = mock_pd.call_args[0][6]
                self.assertAlmostEqual(passed_params["EFFECTIVE_VOL_FLOOR_BPS"], 11.0, places=2)
            live = json.loads((tmp / "live.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(live["effective_vol_floor_bps"], 11.0, places=2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
