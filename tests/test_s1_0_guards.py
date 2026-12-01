"""Regression tests for s1.0 anti-overfit structural fixes, bug guards & live execution safety."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import config
from core.policy import plan_decision
from core.types import OrderBook, Position, SpotState
from runtime.live_executor import LiveExecutor
from runtime.pipeline import PipelineDriver
from runtime.runner import PaperRunner


def _book(bid: float, ask: float, sz: float = 50.0, t: float = 1800000150.0) -> OrderBook:
    return OrderBook(
        bids=[(bid, sz)],
        asks=[(ask, sz)],
        source_t=t,
        received_at=t,
    )


def _spot(price: float = 100000.0, open_price: float = 100000.0, vol: float = 14.0, vel: float = 0.0, t: float = 1800000150.0) -> SpotState:
    return SpotState(
        timestamp=t,
        price=price,
        open_price=open_price,
        realized_vol_bps=vol,
        velocity_bps=vel,
        is_toxic_shock=False,
        is_stale=False,
    )


class TestS10StructuralGuards(unittest.TestCase):
    def test_partial_flip_cannot_pyramid_back_into_abandoned_side(self):
        """Bugfix: after a partial-fill Flip (held Down 10 -> Flip Up fills only 5 -> net Down 5),
        _plan_inventory_management MUST NOT pyramid back into the abandoned Down side,
        even if PYRAMID_ALLOW_AFTER_FLIP is explicitly enabled."""
        pos_up = Position(5.0, 2.75)
        pos_dn = Position(10.0, 4.50)
        p = dict(
            config.PARAMS,
            AVAILABLE_CAPITAL=80.0,
            PYRAMID_ALLOW_AFTER_FLIP=True,  # Even if explicitly turned ON, abandoned side is forbidden
            ALLOW_REENTRY_AFTER_PAIR=True,
            PYRAMID_NO_AVERAGE_DOWN=False,
            FLIPS_USED=1,
            LAST_FLIP_SIDE="Up",
            SECONDS_SINCE_LAST_ENTRY=25.0,
            ENTRY_SIDE_PROB=0.56,
            COMMITTED_WINDOW_COST=7.25,
            HELD_LEG_COST=4.50,
            BASIS_READY=True,
        )
        # p_fair(Up) = 0.25 => p_fair(Down) = 0.75 (Down looks very attractive again)
        dec = plan_decision(
            pos_up, pos_dn, _book(0.47, 0.49), _book(0.50, 0.52),
            _spot(price=99920.0, vel=-0.2), tau_s=150.0, params=p, p_fair=0.25, entries_count=2,
        )
        self.assertNotEqual(
            dec.intent,
            "pyramid_add",
            f"Must never pyramid back into abandoned side Down after Flip->Up, got: {dec}",
        )

    def test_pyramid_after_flip_toggle_works_when_disabled(self):
        """Explicitly disabling PYRAMID_ALLOW_AFTER_FLIP blocks post-flip pyramiding cleanly."""
        # Held Up 5 -> Flipped to Down 10 (net Down 5, LAST_FLIP_SIDE="Down")
        pos_up = Position(5.0, 2.50)
        pos_dn = Position(10.0, 5.00)
        p = dict(
            config.PARAMS,
            PYRAMID_ALLOW_AFTER_FLIP=False,
            AVAILABLE_CAPITAL=80.0,
            FLIPS_USED=1,
            LAST_FLIP_SIDE="Down",
            SECONDS_SINCE_LAST_ENTRY=25.0,
            ENTRY_SIDE_PROB=0.58,
            COMMITTED_WINDOW_COST=7.50,
            HELD_LEG_COST=5.00,
            BASIS_READY=True,
        )
        dec = plan_decision(
            pos_up, pos_dn, _book(0.42, 0.44), _book(0.55, 0.57),
            _spot(price=99900.0, vel=-0.2), tau_s=150.0, params=p, p_fair=0.22, entries_count=2,
        )
        self.assertEqual(dec.action, "wait")

    def test_pyramid_no_average_down_toggle_and_v35_discount_add(self):
        """Default s1.0 (v3.5 core) allows discount pyramid adds <= $0.65 when P* stays healthy;
        explicitly enabling PYRAMID_NO_AVERAGE_DOWN blocks adds below entry basis."""
        pos_up = Position(5.0, 2.60)  # Entry basis = $0.52
        pos_dn = Position()
        base_p = dict(
            config.PARAMS,
            AVAILABLE_CAPITAL=80.0,
            FLIPS_USED=0,
            SECONDS_SINCE_LAST_ENTRY=20.0,
            ENTRY_SIDE_PROB=0.58,
            COMMITTED_WINDOW_COST=2.60,
            HELD_LEG_COST=2.60,
            BASIS_READY=True,
        )
        spot = _spot(price=100090.0, vel=0.2)

        # Case 1: Default s1.0 (v3.5 core) ALLOWS discount add at $0.48 when P* is strong (0.72)
        dec_disc = plan_decision(
            pos_up, pos_dn, _book(0.46, 0.48), _book(0.51, 0.53),
            spot, tau_s=150.0, params=base_p, p_fair=0.72, entries_count=1,
        )
        self.assertEqual(dec_disc.action, "taker_buy")
        self.assertEqual(dec_disc.intent, "pyramid_add")

        # Case 2: Explicitly enabling PYRAMID_NO_AVERAGE_DOWN blocks $0.48 < basis $0.52
        dec_down = plan_decision(
            pos_up, pos_dn, _book(0.46, 0.48), _book(0.51, 0.53),
            spot, tau_s=150.0, params=dict(base_p, PYRAMID_NO_AVERAGE_DOWN=True), p_fair=0.72, entries_count=1,
        )
        self.assertEqual(dec_down.action, "wait")

        # Case 3: Ask $0.67 > PYRAMID_MAX_PRICE ($0.65) -> MUST be blocked
        dec_high = plan_decision(
            pos_up, pos_dn, _book(0.65, 0.67), _book(0.32, 0.34),
            spot, tau_s=150.0, params=base_p, p_fair=0.80, entries_count=1,
        )
        self.assertEqual(dec_high.action, "wait")


class _StubClobClient:
    def __init__(self, response=None, exc=None, balance=100.0):
        self.response = response or {"filled_shares": 5.0, "avg_price": 0.50, "fee_usd": 0.05, "order_id": "ord-1"}
        self.exc = exc
        self.balance = balance
        self.calls = []

    def get_tick_size(self, tid):
        return "0.01"

    def get_neg_risk(self, tid):
        return False

    def get_usdc_balance(self):
        return self.balance

    def submit_fak_buy(self, token_id, size, limit_price, meta=None):
        self.calls.append((token_id, size, limit_price, meta))
        if self.exc is not None:
            raise self.exc
        return self.response


class TestS10LiveExecutorAndInfra(unittest.TestCase):
    def test_live_executor_guardrails_kill_switch_and_shadow_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ks = tmp_p / "KILL_SWITCH"
            sh = tmp_p / "shadow_live.jsonl"
            client = _StubClobClient()
            ex = LiveExecutor(
                enabled=True,
                client=client,
                kill_switch_path=ks,
                shadow_log_path=sh,
                max_order_notional_usd=15.0,
                max_daily_notional_usd=20.0,
            )
            ex.prewarm_tokens("tok_u", "tok_d")

            # 1. Single-order notional > $15 hard cap must be blocked before calling exchange
            r_big = ex.execute_fak_buy(
                token_id="tok_u", side="Up", size=30.0, limit_price=0.60,
                signal_price=0.58, slug="btc-updown-5m-100", now=1800000100.0,
            )
            self.assertEqual(r_big.status, "blocked")
            self.assertEqual(len(client.calls), 0)

            # 2. Normal 5-share order fills and writes shadow comparison log
            r_ok = ex.execute_fak_buy(
                token_id="tok_u", side="Up", size=5.0, limit_price=0.52,
                signal_price=0.50, slug="btc-updown-5m-100", now=1800000105.0,
            )
            self.assertEqual(r_ok.status, "filled")
            self.assertAlmostEqual(r_ok.filled_shares, 5.0, places=4)
            self.assertAlmostEqual(r_ok.fee_usd, 0.05, places=4)
            self.assertEqual(len(client.calls), 1)
            lines = [json.loads(x) for x in sh.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[-1]["status"], "filled")
            self.assertEqual(lines[-1]["order_id"], "ord-1")

            # 3. KILL_SWITCH file blocks immediately
            ks.write_text("stop\n", encoding="utf-8")
            r_ks = ex.execute_fak_buy(
                token_id="tok_u", side="Up", size=5.0, limit_price=0.52,
                signal_price=0.50, slug="btc-updown-5m-100", now=1800000110.0,
            )
            self.assertEqual(r_ks.status, "blocked")
            self.assertEqual(len(client.calls), 1)

    def test_live_executor_timeout_halts_and_reject_rate_degradation_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # 1. Timeout exception locks uncertain_halt without retrying
            with patch("runtime.live_executor.send_alert") as mock_alert:
                ex_to = LiveExecutor(
                    enabled=True,
                    client=_StubClobClient(exc=TimeoutError("CLOB HTTP timeout")),
                    kill_switch_path=tmp_p / "KS1",
                    shadow_log_path=tmp_p / "sh1.jsonl",
                    state_path=tmp_p / "st1.json",
                )
                r = ex_to.execute_fak_buy(
                    token_id="tok_u", side="Up", size=5.0, limit_price=0.50,
                    signal_price=0.49, slug="btc-updown-5m-200", now=1800000200.0,
                )
                self.assertTrue(r.uncertain)
                self.assertTrue(ex_to.uncertain_halt)
                self.assertTrue(ex_to.check_halt()[0])
                mock_alert.assert_called()

            # 2. 20 consecutive rejections (>70%) trigger degraded_halt
            with patch("runtime.live_executor.send_alert") as mock_alert2:
                ex_deg = LiveExecutor(
                    enabled=True,
                    client=_StubClobClient(response={"filled_shares": 0.0, "status": "unfilled"}),
                    kill_switch_path=tmp_p / "KS2",
                    shadow_log_path=tmp_p / "sh2.jsonl",
                    state_path=tmp_p / "st2.json",
                )
                for i in range(20):
                    ex_deg.execute_fak_buy(
                        token_id="tok_u", side="Up", size=5.0, limit_price=0.50,
                        signal_price=0.49, slug="btc-updown-5m-200", now=1800000200.0 + i,
                    )
                self.assertTrue(ex_deg.degraded_halt)
                self.assertTrue(ex_deg.check_halt()[0])
                mock_alert2.assert_called()

    def test_runner_routes_live_vs_paper_cooling_and_respects_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ks = tmp_p / "KILL_SWITCH"
            client = _StubClobClient(response={"filled_shares": 5.0, "avg_price": 0.51, "fee_usd": 0.04, "order_id": "live-99"})
            ex = LiveExecutor(enabled=True, client=client, kill_switch_path=ks, shadow_log_path=tmp_p / "sh.jsonl")
            runner = PaperRunner(ledger_dir=tmp_p / "ledger", live_executor=ex)
            runner.active_tokens = {"token_up": "tok_u", "token_down": "tok_d"}
            t0 = 1800000000.0
            runner.start_window("btc-updown-5m-1800000000", t0, t0 + 300.0, 100000.0)

            # Live mode (0 losses): must route to LiveExecutor with real fee $0.04
            spot = _spot(price=100120.0, open_price=100000.0, vol=14.0, vel=0.5, t=t0 + 100.0)
            runner.step(t0 + 100.0, spot, _book(0.49, 0.50, t=t0 + 100.0), _book(0.49, 0.50, t=t0 + 100.0), replay_mode=False)
            self.assertEqual(len(client.calls), 1)
            self.assertAlmostEqual(runner.pos_up.shares, 5.0, places=4)
            self.assertAlmostEqual(runner.pos_up.cash, 5.0 * 0.51 + 0.04, places=4)

            # Trigger 3 consecutive losses -> circuit_breaker enters "paper" cooling mode -> must NOT hit LiveExecutor
            for i in range(3):
                runner.circuit_breaker.record_round_result(-2.0, True, t0 + 300.0 + i * 300.0)
            self.assertEqual(runner.circuit_breaker.trading_mode(t0 + 1200.0), "paper")
            runner.start_window("btc-updown-5m-1800001200", t0 + 1200.0, t0 + 1500.0, 100000.0)
            spot2 = _spot(price=100120.0, open_price=100000.0, vol=14.0, vel=0.5, t=t0 + 1300.0)
            runner.step(t0 + 1300.0, spot2, _book(0.49, 0.50, t=t0 + 1300.0), _book(0.49, 0.50, t=t0 + 1300.0), replay_mode=False)
            self.assertEqual(len(client.calls), 1, "Paper cooling mode must route orders to paper, not LiveExecutor")

            # Activate KILL_SWITCH -> must block opening new entries altogether
            ks.write_text("1", encoding="utf-8")
            runner.circuit_breaker.record_round_result(3.0, True, t0 + 1500.0)
            self.assertEqual(runner.circuit_breaker.trading_mode(t0 + 1800.0), "live")
            runner.start_window("btc-updown-5m-1800001800", t0 + 1800.0, t0 + 2100.0, 100000.0)
            spot3 = _spot(price=100120.0, open_price=100000.0, vol=14.0, vel=0.5, t=t0 + 1900.0)
            runner.step(t0 + 1900.0, spot3, _book(0.49, 0.50, t=t0 + 1900.0), _book(0.49, 0.50, t=t0 + 1900.0), replay_mode=False)
            self.assertEqual(len(client.calls), 1, "KILL_SWITCH must prevent live order submission")
            self.assertAlmostEqual(runner.pos_up.shares, 0.0, places=4)

    def test_pipeline_book_ws_sustained_disconnect_alert_and_recovery(self):
        drv = PipelineDriver.__new__(PipelineDriver)
        drv.book_ws = MagicMock(connected=False, last_error="HTTP 403")
        drv._book_ws_down_since_mono = 0.0
        drv._book_ws_alerted = False

        with patch("runtime.pipeline.send_alert") as mock_alert:
            drv._check_book_ws_health(100.0, down_threshold_s=60.0)
            mock_alert.assert_not_called()
            drv._check_book_ws_health(140.0, down_threshold_s=60.0)
            mock_alert.assert_not_called()
            # >= 60s disconnected triggers error alert
            drv._check_book_ws_health(165.0, down_threshold_s=60.0)
            self.assertTrue(drv._book_ws_alerted)
            self.assertEqual(mock_alert.call_args[0][0], "book_ws_sustained_down")

            # Reconnect triggers recovery alert and resets state
            drv.book_ws.connected = True
            drv._check_book_ws_health(180.0, down_threshold_s=60.0)
            self.assertFalse(drv._book_ws_alerted)
            self.assertEqual(mock_alert.call_args[0][0], "book_ws_recovered")

    def test_live_executor_balance_reconcile_and_shadow_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            client = _StubClobClient(balance=6.5)
            ex = LiveExecutor(
                enabled=True,
                client=client,
                kill_switch_path=tmp_p / "KS",
                shadow_log_path=tmp_p / "sh.jsonl",
            )
            with patch("runtime.live_executor.send_alert") as mock_alert:
                # Low balance (< $10) halts new live entries and alerts
                bal = ex.reconcile_balance(min_usdc_usd=10.0)
                self.assertAlmostEqual(bal, 6.5, places=2)
                self.assertTrue(ex.balance_halt)
                self.assertTrue(ex.check_halt()[0])
                self.assertEqual(mock_alert.call_args[0][0], "live_low_balance")

                # Replenished balance (>= $10) recovers automatically
                client.balance = 52.0
                bal2 = ex.reconcile_balance(min_usdc_usd=10.0)
                self.assertAlmostEqual(bal2, 52.0, places=2)
                self.assertFalse(ex.balance_halt)
                self.assertFalse(ex.check_halt()[0])
                self.assertEqual(mock_alert.call_args[0][0], "live_balance_recovered")

            # Execute 1 live order and verify shadow summary
            ex.execute_fak_buy(
                token_id="tok_u", side="Up", size=5.0, limit_price=0.52,
                signal_price=0.49, slug="btc-updown-5m-300", now=1800000300.0,
            )
            summary = ex.get_shadow_summary()
            self.assertEqual(summary["orders"], 1)
            self.assertAlmostEqual(summary["fill_rate_pct"], 100.0, places=1)
            self.assertAlmostEqual(summary["avg_slippage"], 0.01, places=4)

    def test_paper_cooling_hides_live_cost_pnl_skips_ledger_and_does_not_trip_daily_dd(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            runner = PaperRunner(ledger_dir=tmp_p / "ledger")
            t0 = 1800000000.0
            # 3 real consecutive losses (-$2 each = -$6 total) -> enter paper cooling
            for i in range(3):
                runner.circuit_breaker.record_round_result(-2.0, True, t0 + i * 300.0)
            self.assertEqual(runner.circuit_breaker.trading_mode(t0 + 900.0), "paper")
            self.assertAlmostEqual(runner.circuit_breaker.daily_pnl, -6.0, places=4)

            # Cooling Round 1: simulated fill must be hidden in live.json and huge simulated loss must NOT trip $50 DD or write ledger
            runner.start_window("btc-updown-5m-1800000900", t0 + 900.0, t0 + 1200.0, 100000.0)
            self.assertTrue(runner._window_in_paper_cooling)
            spot = _spot(price=100120.0, open_price=100000.0, vol=14.0, vel=0.5, t=t0 + 1000.0)
            runner.step(t0 + 1000.0, spot, _book(0.49, 0.50, t=t0 + 1000.0), _book(0.49, 0.50, t=t0 + 1000.0), replay_mode=False)
            self.assertGreater(runner.pos_up.shares, 0.0, "Internal paper simulation should still run")

            live = json.loads((tmp_p / "ledger" / "live.json").read_text(encoding="utf-8"))
            self.assertTrue(live["paper_cooling_hidden"])
            self.assertAlmostEqual(live["committed_cost"], 0.0, places=4)
            self.assertAlmostEqual(live["pos_up"]["shares"], 0.0, places=4)
            self.assertAlmostEqual(live["pos_up"]["cash"], 0.0, places=4)
            self.assertEqual(live["fills_count"], 0)
            self.assertEqual(live["actions"], [])

            # Artificially inflate simulated loss past $50 and close window as a loss
            runner.pos_up.cash = 60.0
            runner.close_window(99800.0, official_winner="Down", winner_source="gamma")
            self.assertFalse(runner.summary_file.exists(), "Paper cooling round must NOT write summary.jsonl")
            self.assertEqual(list(runner.windows_dir.glob("*.json.gz")), [], "Paper cooling round must NOT archive window gz")
            self.assertAlmostEqual(runner.total_pnl, 0.0, places=4)
            self.assertAlmostEqual(runner.circuit_breaker.daily_pnl, -6.0, places=4)
            self.assertFalse(runner.circuit_breaker.is_tripped, "Simulated cooling loss must NOT trip real $50 DD breaker")
            self.assertEqual(runner.circuit_breaker.trading_mode(t0 + 1200.0), "paper")

            # Cooling Round 2: simulated win releases paper cooling back to live, still NOT written to ledger
            runner.start_window("btc-updown-5m-1800001200", t0 + 1200.0, t0 + 1500.0, 100000.0)
            spot2 = _spot(price=100120.0, open_price=100000.0, vol=14.0, vel=0.5, t=t0 + 1300.0)
            runner.step(t0 + 1300.0, spot2, _book(0.49, 0.50, t=t0 + 1300.0), _book(0.49, 0.50, t=t0 + 1300.0), replay_mode=False)
            runner.close_window(100200.0, official_winner="Up", winner_source="gamma")
            self.assertFalse(runner.summary_file.exists(), "Simulated win in cooling must NOT write summary.jsonl")
            self.assertAlmostEqual(runner.total_pnl, 0.0, places=4)
            self.assertEqual(runner.circuit_breaker.trading_mode(t0 + 1500.0), "live")

    def test_hard_halt_kill_switch_blocks_even_when_circuit_breaker_disabled(self):
        p = dict(
            config.PARAMS,
            ENABLE_CIRCUIT_BREAKER=False,
            HARD_HALT_ACTIVE=True,
            AVAILABLE_CAPITAL=100.0,
            BASIS_READY=True,
        )
        dec = plan_decision(
            Position(), Position(), _book(0.49, 0.50), _book(0.49, 0.50),
            _spot(price=100120.0, vel=0.5), tau_s=150.0, params=p, p_fair=0.72, entries_count=0,
        )
        self.assertEqual(dec.action, "wait")


if __name__ == "__main__":
    unittest.main()
