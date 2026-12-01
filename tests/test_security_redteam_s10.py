"""Red-team funds-safety & security regression tests for s1.0 P0/P1 fixes."""
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import config
from core.circuit_breaker import CircuitBreaker
from core.estimator import estimate_fair_prob, student_t5_cdf
from core.execution import quantize_lots, taker_fee_per_share
from core.policy import _compute_ioc_buy_limit, _walk_ask_vwap, plan_decision
from core.types import OrderBook, Position, SpotState
from runtime.alerts import _redact_secret
from runtime.live_executor import LiveExecutor
from runtime.runner import PaperRunner
from runtime.ws_feeds import BinanceSpotWSClient, PolymarketBookWSClient


class _RawRespClient:
    def __init__(self, resp=None, bal_resp=None):
        self.resp = resp
        self.bal_resp = bal_resp
        self.calls = 0

    def submit_fak_buy(self, token_id, size, limit_price, meta=None):
        self.calls += 1
        return self.resp

    def get_balance_allowance(self, params):
        return self.bal_resp


class TestS10SecurityRedteamFixes(unittest.TestCase):
    def test_p0_1_delayed_status_and_parse_errors_trip_uncertain_halt_and_drop_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ks = tmp_p / "KILL_SWITCH"
            # Case A: status="delayed" with empty takingAmount MUST trigger uncertain_halt + KILL_SWITCH
            c_delayed = _RawRespClient(resp={"success": True, "orderID": "0xabc", "status": "delayed", "takingAmount": ""})
            ex = LiveExecutor(enabled=True, client=c_delayed, kill_switch_path=ks, shadow_log_path=tmp_p / "sh.jsonl")
            with patch("runtime.live_executor.send_alert"):
                r = ex.execute_fak_buy(
                    token_id="tok_u", side="Up", size=5.0, limit_price=0.50,
                    signal_price=0.49, slug="btc-updown-5m-100", now=1800000100.0,
                )
            self.assertTrue(r.uncertain)
            self.assertTrue(ex.uncertain_halt)
            self.assertTrue(ks.exists(), "uncertain_halt must drop KILL_SWITCH file")

            # Case B: Restarting LiveExecutor MUST restore persisted uncertain_halt & daily_notional
            ex_restarted = LiveExecutor(enabled=True, client=c_delayed, kill_switch_path=tmp_p / "KS2", shadow_log_path=tmp_p / "sh.jsonl")
            self.assertTrue(ex_restarted.uncertain_halt)
            self.assertTrue(ex_restarted.check_halt()[0])

            # Case C: NaN limit_price MUST be blocked before hitting exchange
            c_clean = _RawRespClient(resp={"filled_shares": 5.0, "avg_price": 0.50})
            ex_nan = LiveExecutor(enabled=True, client=c_clean, kill_switch_path=tmp_p / "KS3", shadow_log_path=tmp_p / "sh3.jsonl")
            r_nan = ex_nan.execute_fak_buy(
                token_id="tok_u", side="Up", size=100.0, limit_price=float("nan"),
                signal_price=0.50, slug="btc-updown-5m-100", now=1800000100.0,
            )
            self.assertEqual(r_nan.status, "blocked")
            self.assertEqual(c_clean.calls, 0)

    def test_p0_3_reconcile_balance_strict_6_decimals_no_5000_bug(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # 5000 micro-USDC = $0.005 (NOT $5,000!)
            c_low = _RawRespClient(bal_resp={"balance": "5000", "allowance": "100000000"})
            ex = LiveExecutor(enabled=True, client=c_low, kill_switch_path=tmp_p / "KS", shadow_log_path=tmp_p / "sh.jsonl")
            # Inject fake py_clob_client.clob_types only if needed via get_usdc_balance fallback check
            with patch("runtime.live_executor.send_alert"):
                # Simulate official 6-decimal path directly
                class _FakeAssetType:
                    COLLATERAL = "COLLATERAL"

                class _FakeParams:
                    def __init__(self, asset_type):
                        self.asset_type = asset_type

                import sys
                import types
                fake_mod = types.ModuleType("py_clob_client.clob_types")
                fake_mod.AssetType = _FakeAssetType
                fake_mod.BalanceAllowanceParams = _FakeParams
                with patch.dict(sys.modules, {"py_clob_client": types.ModuleType("py_clob_client"), "py_clob_client.clob_types": fake_mod}):
                    bal = ex.reconcile_balance(min_usdc_usd=10.0)
            self.assertAlmostEqual(bal, 0.005, places=4)
            self.assertTrue(ex.balance_halt, "$0.005 must trigger balance_halt, never be misread as $5000")

    def test_p0_7_spot_ws_rejects_spike_and_preserves_real_timestamps(self):
        spot_ws = BinanceSpotWSClient(provider="coinbase")
        spot_ws.connected = True
        self.assertTrue(spot_ws.apply_message({"type": "ticker", "price": "90000.0"}, now=1000.0))
        # Out-of-range $1.0 and >20% spike $180000 must be rejected
        self.assertFalse(spot_ws.apply_message({"type": "ticker", "price": "1.0"}, now=1001.0))
        self.assertFalse(spot_ws.apply_message({"type": "ticker", "price": "180000.0"}, now=1001.0))
        # Heartbeat beyond max_age_s must return None (triggering REST refresh instead of stale snapshot)
        spot_ws._last_heartbeat_t = 1008.0
        self.assertIsNone(spot_ws.get_latest(max_age_s=2.0, now=1008.5))
        got_fresh = spot_ws.get_latest(max_age_s=2.0, now=1001.5)
        self.assertIsNotNone(got_fresh)
        self.assertAlmostEqual(got_fresh[1], 1000.0, places=2)

        # PolyBookWSClient must reject px >= 1.0, return None when > max_age_s, and return real src_t when fresh
        book_ws = PolymarketBookWSClient()
        book_ws.connected = True
        book_ws._last_pong_t = 1008.0
        book_ws.apply_message({
            "event_type": "book",
            "asset_id": "tok1",
            "bids": [{"price": "0.48", "size": "20"}],
            "asks": [{"price": "0.52", "size": "20"}, {"price": "1.50", "size": "10"}],
        }, now=1000.0)
        self.assertIsNone(book_ws.get_order_book("tok1", max_age_s=3.0, now=1008.0))
        ob = book_ws.get_order_book("tok1", max_age_s=3.0, now=1002.0)
        self.assertIsNotNone(ob)
        self.assertEqual(len(ob.asks), 1)
        self.assertAlmostEqual(ob.source_t, 1000.0, places=2)

    def test_p0_8_multilevel_ioc_limit_never_waives_max_cost_per_share(self):
        # Thin L1 @ 0.45 + L2 @ 0.64 -> sig_px=0.545, min_sweep_px=0.64, max_cost_per_share=0.565
        # Must return None instead of waiving max_cost_per_share and emitting 0.64!
        lim = _compute_ioc_buy_limit(
            sig_px=0.545, p_side=0.80, base_edge=0.035, tau_s=120.0, fee_rate=0.07,
            params=config.PARAMS, max_cap_px=0.64, use_dynamic_edge=False,
            min_sweep_px=0.64, max_cost_per_share=0.565,
        )
        self.assertIsNone(lim)
        # NaN / non-positive inputs must return None safely
        self.assertIsNone(_compute_ioc_buy_limit(float("nan"), 0.70, 0.035, 120.0, 0.07, config.PARAMS, 0.65))
        self.assertIsNone(_compute_ioc_buy_limit(0.0, 0.70, 0.035, 120.0, 0.07, config.PARAMS, 0.65))

    def test_p1_math_nan_guards_and_circuit_breaker_monotonic_rollover(self):
        self.assertAlmostEqual(estimate_fair_prob(float("nan"), 90000.0, 100.0, 15.0), 0.50, places=4)
        self.assertAlmostEqual(estimate_fair_prob(90010.0, 90000.0, float("nan"), 15.0), 0.50, places=4)
        self.assertAlmostEqual(student_t5_cdf(float("nan")), 0.50, places=4)
        self.assertAlmostEqual(student_t5_cdf(float("-inf")), 0.0, places=4)
        self.assertEqual(quantize_lots(float("nan")), 0.0)
        self.assertGreaterEqual(taker_fee_per_share(1.5, 0.07), 0.0)

        ob_nan = OrderBook(bids=[(0.48, 10.0)], asks=[(0.50, float("nan"))], source_t=1000.0, received_at=1000.0)
        self.assertEqual(_walk_ask_vwap(ob_nan, 5.0), (0.0, 0.0, 0.0))

        # Monotonic day rollover: stale previous-day timestamp must NOT clear today's tripped $50 breaker
        cb = CircuitBreaker(max_daily_drawdown_usd=50.0, loss_streak_cooling=99, enabled=True)
        day2_ts = 1800086400.0
        day1_ts = day2_ts - 86400.0
        cb.record_round_result(-55.0, True, day2_ts)
        self.assertTrue(cb.is_tripped)
        cb.record_round_result(float("nan"), True, day2_ts)
        self.assertTrue(cb.is_tripped)
        self.assertTrue(cb.is_active(day1_ts)[0], "Stale Day1 ts must NEVER reset Day2 tripped breaker")

    def test_p1_update_open_price_equal_value_clears_provisional_and_alert_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = PaperRunner(ledger_dir=tmp)
            runner.start_window("btc-updown-5m-1800000000", 1800000000.0, 1800000300.0, 90000.0, poly_open_provisional=True)
            self.assertTrue(runner.poly_open_is_provisional)
            runner.update_open_price(90000.0)
            self.assertFalse(runner.poly_open_is_provisional, "Official open equal to provisional must still clear flag")

        redacted = _redact_secret("HTTPSConnectionPool: https://user:supersecret@proxy:8080/bot123456:ABCDEF_xyz/sendMessage?access_token=tok999")
        self.assertNotIn("supersecret", redacted)
        self.assertNotIn("ABCDEF_xyz", redacted)
        self.assertNotIn("tok999", redacted)

    def test_stage2_paper_cooling_release_persists_across_restart_and_clock_offset_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            st_path = Path(tmp) / "cb_cooling_state.json"
            t0 = 1800000000.0
            summary_rows = [
                {"start": t0, "end": t0 + 300, "net_pnl": -2.0, "traded": True},
                {"start": t0 + 300, "end": t0 + 600, "net_pnl": -2.0, "traded": True},
                {"start": t0 + 600, "end": t0 + 900, "net_pnl": -2.0, "traded": True},
            ]
            cb1 = CircuitBreaker(
                max_daily_drawdown_usd=50.0, loss_streak_cooling=3,
                cooling_mode="paper", cooling_release_profits=1, state_path=st_path,
            )
            cb1.load_from_summary(summary_rows)
            self.assertEqual(cb1.trading_mode(t0 + 950), "paper")
            # Simulated win releases cooling and persists release timestamp
            cb1.record_round_result(+2.5, traded=True, ts=t0 + 1200)
            self.assertEqual(cb1.trading_mode(t0 + 1250), "live")

            # Restarting / rebuilding from summary.jsonl (which does NOT contain simulated rounds) MUST stay unlocked!
            # AND subsequent real losses AFTER release MUST be counted into daily_pnl and trip $50 hard breaker!
            summary_rows_after = summary_rows + [
                {"start": t0 + 1500, "end": t0 + 1800, "net_pnl": -22.0, "traded": True},
                {"start": t0 + 1800, "end": t0 + 2100, "net_pnl": -24.0, "traded": True},
            ]
            cb2 = CircuitBreaker(
                max_daily_drawdown_usd=50.0, loss_streak_cooling=3,
                cooling_mode="paper", cooling_release_profits=1, state_path=st_path,
            )
            cb2.load_from_summary(summary_rows_after)
            # Total real loss = -6 + -22 + -24 = -$52 >= $50 -> MUST trip daily drawdown breaker!
            self.assertAlmostEqual(cb2.daily_pnl, -52.0, places=4)
            self.assertTrue(cb2.is_tripped)
            self.assertEqual(cb2.trading_mode(t0 + 2150), "halted")

            # Clock offset > 1.5s must hard-halt new entries in runner.step()
            runner = PaperRunner(ledger_dir=Path(tmp) / "ledger")
            runner.start_window("btc-updown-5m-1800002000", t0 + 2000, t0 + 2300, 100000.0)
            sp = SpotState(timestamp=t0 + 2100, price=100120.0, open_price=100000.0, realized_vol_bps=14.0, velocity_bps=0.5)
            bk = OrderBook(bids=[(0.49, 50.0)], asks=[(0.50, 50.0)], source_t=t0 + 2100, received_at=t0 + 2100)
            runner.step(t0 + 2100, sp, bk, bk, net_stats={"clock_offset_s": 2.4}, replay_mode=False)
            self.assertAlmostEqual(runner.pos_up.shares, 0.0, places=4)


if __name__ == "__main__":
    unittest.main()
