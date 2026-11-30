"""Investor dashboard projection tests."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from web.server import _legacy_actions, _public_round


class TestInvestorDashboard(unittest.TestCase):
    def test_legacy_journal_excludes_wait_and_duplicate_quotes(self):
        detail = {
            "decisions": [
                {"t": 10.0, "action": "quote", "side": "Up", "price": 0.50, "size": 5.0, "reason": "Enter Up maker"},
                {"t": 11.0, "action": "quote", "side": "Up", "price": 0.50, "size": 5.0, "reason": "Enter Up maker"},
                {"t": 12.0, "action": "wait", "side": None, "price": None, "size": None},
            ],
            "fills": [
                {"t": 13.0, "side": "Up", "price": 0.50, "size": 5.0, "kind": "maker"},
                {"t": 14.0, "side": "Down", "price": 0.46, "size": 5.0, "kind": "maker"},
            ],
        }
        actions = _legacy_actions(detail)
        self.assertEqual(len(actions), 3)
        self.assertEqual([a["action"] for a in actions], ["quote", "fill", "fill"])
        self.assertEqual(actions[-1]["purpose"], "hedge")

    def test_actual_average_is_weighted_by_executed_size(self):
        detail = {
            "actions": [
                {"t": 10.0, "action": "fill", "side": "Up", "price": 0.40, "size": 5.0, "purpose": "entry"},
                {"t": 11.0, "action": "fill", "side": "Up", "price": 0.50, "size": 5.0, "purpose": "entry"},
                {"t": 12.0, "action": "quote", "side": "Down", "price": 0.20, "size": 5.0, "purpose": "hedge"},
            ]
        }
        result = _public_round({"slug": "round", "traded": True, "net_pnl": 0.2}, detail)
        self.assertEqual(result["average_prices"]["Up"], 0.45)
        self.assertIsNone(result["average_prices"]["Down"])

    def test_public_round_contains_no_model_or_market_internals(self):
        record = {
            "slug": "round", "start": 1000.0, "end": 1300.0,
            "traded": True, "net_pnl": 0.2, "winner": "Up",
            "open_px": 75000.0, "close_px": 75100.0,
        }
        detail = {"decisions": [{"reason": "U_hedge > U_hold"}], "fills": []}
        result = _public_round(record, detail)
        self.assertEqual(result["result"], "win")
        self.assertEqual(result["open_px"], 75000.0)
        self.assertEqual(result["close_px"], 75100.0)
        self.assertNotIn("decisions", result)
        self.assertNotIn("reason", result)

    def test_active_round_never_changes_settled_result(self):
        result = _public_round(
            {"slug": "live", "traded": False, "net_pnl": 0.0},
            {"actions": []}, active=True,
        )
        self.assertEqual(result["result"], "pending")
        self.assertIsNone(result["net_pnl"])

    def test_reconcile_record_synchronizes_summary_and_window_gz(self):
        import tempfile
        import shutil
        import gzip
        import json
        from runtime.runner import PaperRunner

        temp_dir = Path(tempfile.mkdtemp())
        try:
            summary_f = temp_dir / "summary.jsonl"
            windows_d = temp_dir / "windows"
            windows_d.mkdir(parents=True, exist_ok=True)

            slug = "btc-updown-5m-9999999"
            init_record = {
                "slug": slug, "start": 9999999.0, "end": 10000299.0,
                "winner": "Down", "open_px": 75000.0, "close_px": 74900.0,
                "pos_up": 10.0, "pos_down": 0.0, "total_cost": 5.0,
                "proceeds": 0.0, "net_pnl": -5.0, "traded": True, "result": "loss"
            }
            summary_f.write_text(json.dumps(init_record) + "\n", encoding="utf-8")
            with gzip.open(windows_d / f"{slug}.json.gz", "wt", encoding="utf-8") as gz:
                json.dump(init_record, gz)

            runner = PaperRunner(ledger_dir=temp_dir)
            # Reconcile with official truth: Up won, open 74800 -> close 74950
            runner.reconcile_record(slug, 74800.0, 74950.0, "Up")

            # Verify summary.jsonl updated
            updated_sum = json.loads(summary_f.read_text(encoding="utf-8").strip())
            self.assertEqual(updated_sum["open_px"], 74800.0)
            self.assertEqual(updated_sum["close_px"], 74950.0)
            self.assertEqual(updated_sum["winner"], "Up")
            self.assertEqual(updated_sum["proceeds"], 10.0)
            self.assertEqual(updated_sum["net_pnl"], 5.0)
            self.assertEqual(updated_sum["result"], "win")

            # Verify windows/<slug>.json.gz updated
            with gzip.open(windows_d / f"{slug}.json.gz", "rt", encoding="utf-8") as gz:
                updated_gz = json.load(gz)
            self.assertEqual(updated_gz["open_px"], 74800.0)
            self.assertEqual(updated_gz["close_px"], 74950.0)
            self.assertEqual(updated_gz["winner"], "Up")
            self.assertEqual(updated_gz["net_pnl"], 5.0)
            self.assertEqual(updated_gz["result"], "win")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_update_open_price_dynamically_calibrates(self):
        import tempfile
        import shutil
        from runtime.runner import PaperRunner

        temp_dir = Path(tempfile.mkdtemp())
        try:
            runner = PaperRunner(ledger_dir=temp_dir)
            runner.start_window("test-slug", 1000.0, 1300.0, open_px=75100.0, binance_open_px=75100.0)
            self.assertTrue(runner.poly_open_is_provisional)
            self.assertEqual(runner.open_price, 75100.0)

            # Official TWAP arrives
            runner.update_open_price(74950.0)
            self.assertFalse(runner.poly_open_is_provisional)
            self.assertEqual(runner.open_price, 74950.0)
            self.assertEqual(runner.price_history[0]["poly_price"], 74950.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_retention_cleanup_prunes_expired_market_and_replays_but_keeps_summary(self):
        import os
        import tempfile
        import shutil
        import datetime
        from collections import namedtuple
        from runtime.retention import cleanup_old_data

        Usage = namedtuple("Usage", ["total", "used", "free"])
        healthy_disk = lambda _: Usage(total=100 * (1024 ** 3), used=40 * (1024 ** 3), free=60 * (1024 ** 3))
        tmp = Path(tempfile.mkdtemp(prefix="pm_ret_"))
        try:
            now_dt = datetime.datetime(2026, 11, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)
            now_ts = now_dt.timestamp()

            m_dir = tmp / "1_market"
            l_dir = tmp / "2_ledgers"
            g_dir = tmp / "4_runtime" / "logs"
            (m_dir / "events" / "2026-11-17").mkdir(parents=True)  # 5 days old -> prune
            (m_dir / "events" / "2026-11-20").mkdir(parents=True)  # 2 days old -> keep
            (m_dir / "events" / "2026-11-22").mkdir(parents=True)  # today -> keep
            (m_dir / "settlements" / "2026-11-10").mkdir(parents=True)  # settlements -> keep
            (m_dir / "events" / "2026-11-17" / "ev.jsonl").write_text("x" * 2048, encoding="utf-8")
            (m_dir / "events" / "2026-11-20" / "ev.jsonl").write_text("y" * 1024, encoding="utf-8")
            (m_dir / "events" / "2026-11-22" / "ev.jsonl").write_text("z" * 512, encoding="utf-8")
            (m_dir / "settlements" / "2026-11-10" / "s.jsonl").write_text("keep", encoding="utf-8")

            win_dir = l_dir / "v2.8" / "windows"
            win_dir.mkdir(parents=True)
            summary_f = l_dir / "v2.8" / "summary.jsonl"
            live_f = l_dir / "v2.8" / "live.json"
            summary_f.write_text('{"slug":"old","net_pnl":1.5,"traded":true}\n', encoding="utf-8")
            live_f.write_text('{"slug":"live"}', encoding="utf-8")

            old_epoch = int(now_ts - 10 * 86400)
            new_epoch = int(now_ts - 2 * 86400)
            old_gz = win_dir / f"btc-updown-5m-{old_epoch}.json.gz"
            new_gz = win_dir / f"btc-updown-5m-{new_epoch}.json.gz"
            old_gz.write_bytes(b"old-gz" * 100)
            new_gz.write_bytes(b"new-gz" * 100)

            g_dir.mkdir(parents=True)
            old_log = g_dir / "old.log"
            old_log.write_text("old log", encoding="utf-8")
            os.utime(old_log, (now_ts - 10 * 86400, now_ts - 10 * 86400))

            # Dry run must not delete anything
            dry = cleanup_old_data(
                market_dir=m_dir, ledgers_dir=l_dir, logs_dir=g_dir,
                market_days=3, replay_days=7, log_days=7, now=now_ts, dry_run=True,
                disk_usage_fn=healthy_disk, update_guard_state=False,
            )
            self.assertEqual(dry["removed_dirs"], 1)
            self.assertEqual(dry["removed_files"], 3)
            self.assertTrue((m_dir / "events" / "2026-11-17").exists())
            self.assertTrue(old_gz.exists())

            # Real run deletes expired files only and NEVER touches summary.jsonl / live.json
            res = cleanup_old_data(
                market_dir=m_dir, ledgers_dir=l_dir, logs_dir=g_dir,
                market_days=3, replay_days=7, log_days=7, now=now_ts, dry_run=False,
                disk_usage_fn=healthy_disk, update_guard_state=False,
            )
            self.assertEqual(res["removed_dirs"], 1)
            self.assertEqual(res["removed_files"], 3)
            self.assertGreater(res["freed_bytes"], 2000)
            self.assertFalse((m_dir / "events" / "2026-11-17").exists())
            self.assertTrue((m_dir / "events" / "2026-11-20").exists())
            self.assertTrue((m_dir / "events" / "2026-11-22").exists())
            self.assertTrue((m_dir / "settlements" / "2026-11-10" / "s.jsonl").exists())
            self.assertFalse(old_gz.exists())
            self.assertTrue(new_gz.exists())
            self.assertFalse(old_log.exists())
            self.assertTrue(summary_f.exists(), "summary.jsonl must NEVER be deleted")
            self.assertTrue(live_f.exists(), "live.json must NEVER be deleted")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_unified_dashboard_history_daily_summary_and_basic_auth_guard(self):
        import os
        import json
        import base64
        import tempfile
        import shutil
        import urllib.request
        from unittest.mock import patch
        from http.server import ThreadingHTTPServer
        import threading
        import config
        from web.server import _compute_daily_summary, _check_basic_auth, QuantHandler

        tmp = Path(tempfile.mkdtemp(prefix="pm_web_"))
        try:
            rows = [
                {"slug": "btc-updown-5m-1795200000", "start": 1795200000, "end": 1795200300, "winner": "Up", "winner_source": "gamma", "pos_up": 5.0, "pos_down": 0.0, "total_cost": 2.75, "proceeds": 5.0, "net_pnl": 2.25, "fills_count": 1, "traded": True},
                {"slug": "btc-updown-5m-1795200300", "start": 1795200300, "end": 1795200600, "winner": "Down", "winner_source": "twap", "pos_up": 5.0, "pos_down": 0.0, "total_cost": 2.60, "proceeds": 0.0, "net_pnl": -2.60, "fills_count": 1, "traded": True},
            ]
            _, _, daily = _compute_daily_summary(rows)
            self.assertEqual(len(daily), 1)
            self.assertEqual(daily[0]["traded"], 2)
            self.assertEqual(daily[0]["wins"], 1)
            self.assertEqual(daily[0]["losses"], 1)
            self.assertAlmostEqual(daily[0]["pnl"], -0.35, places=4)

            # Basic Auth checks
            with patch.dict(os.environ, {"PM_WEB_PASS": "", "PM_WEB_USER": "admin"}):
                self.assertTrue(_check_basic_auth(""))
            with patch.dict(os.environ, {"PM_WEB_PASS": "secret123", "PM_WEB_USER": "trader"}):
                self.assertFalse(_check_basic_auth(""))
                bad_tok = base64.b64encode(b"trader:wrong").decode()
                ok_tok = base64.b64encode(b"trader:secret123").decode()
                self.assertFalse(_check_basic_auth(f"Basic {bad_tok}"))
                self.assertTrue(_check_basic_auth(f"Basic {ok_tok}"))

            # Live HTTP check for unified /, /m redirect -> /, /api/system, /api/history
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuantHandler)
            port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("PM-Quant", html)
                    self.assertIn("conn-status-modal", html)
                    self.assertNotIn("side-storage-row", html)
                    self.assertIn("settings-modal", html)
                    self.assertIn("exec-legend-maker", html)
                    self.assertIn("filter-btn-maker", html)
                    self.assertIn("af-btn-key", html)
                    self.assertIn("v3.6", html)
                # /m seamlessly redirects to the single unified responsive dashboard /
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/m", timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("conn-status-modal", html)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system", timeout=3) as resp:
                    sys_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertIn("service_status", sys_data)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history", timeout=3) as resp:
                    hist_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertIn("today_pnl", hist_data)
                    self.assertIn("daily_summary", hist_data)
                    sf = hist_data.get("strategy_features") or {}
                    self.assertFalse(sf.get("maker_enabled"))
                    self.assertTrue(sf.get("flip_enabled"))
                    self.assertTrue(sf.get("pyramid_enabled"))
                    self.assertNotIn("MIN_TAKER_EDGE", hist_data)
                    self.assertNotIn("FLIP_MAX_PRICE", hist_data)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/live", timeout=3) as resp:
                    live_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    sf_live = live_data.get("strategy_features") or {}
                    self.assertFalse(sf_live.get("maker_enabled"))
                    self.assertTrue(sf_live.get("flip_enabled"))
            finally:
                httpd.shutdown()
                httpd.server_close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_disk_capacity_watermark_evicts_oldest_and_pauses_raw_recording_when_critical(self):
        import tempfile
        import shutil
        import datetime
        from collections import namedtuple
        from unittest.mock import patch
        import config
        from runtime import retention
        from runtime.retention import cleanup_old_data, is_raw_recording_allowed

        Usage = namedtuple("Usage", ["total", "used", "free"])
        tmp = Path(tempfile.mkdtemp(prefix="pm_cap_"))
        try:
            rt_dir = tmp / "4_runtime"
            rt_dir.mkdir(parents=True, exist_ok=True)
            with patch.object(config, "RUNTIME_DIR", rt_dir), \
                 patch.object(retention, "_DISK_GUARD_FILE", rt_dir / "disk_guard.json"):
                now_dt = datetime.datetime(2026, 11, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)
                now_ts = now_dt.timestamp()
                m_dir = tmp / "1_market"
                l_dir = tmp / "2_ledgers"
                g_dir = rt_dir / "logs"

                # All within 3-day normal retention (1-2 days old), plus today
                for d_str in ("2026-11-20", "2026-11-21", "2026-11-22"):
                    d_path = m_dir / "events" / d_str
                    d_path.mkdir(parents=True)
                    (d_path / "ev.jsonl").write_bytes(b"a" * 20000)

                win_dir = l_dir / "v2.8" / "windows"
                win_dir.mkdir(parents=True)
                summary_f = l_dir / "v2.8" / "summary.jsonl"
                summary_f.write_text('{"slug":"keep","net_pnl":1.0,"traded":true}\n', encoding="utf-8")
                # 35 recent replay gz files (all within 7 days)
                for i in range(35):
                    ep = int(now_ts - (35 - i) * 300)
                    (win_dir / f"btc-updown-5m-{ep}.json.gz").write_bytes(b"g" * 5000)
                g_dir.mkdir(parents=True)

                # 1. Simulate high (non-critical) disk pressure (88.3% used, 3.5 GB free on 30 GB disk -> >= 85% hard limit, < 93% critical)
                gb = 1024 ** 3
                high_usage = lambda _: Usage(total=30 * gb, used=int(26.5 * gb), free=int(3.5 * gb))
                res = cleanup_old_data(
                    market_dir=m_dir, ledgers_dir=l_dir, logs_dir=g_dir,
                    market_days=3, replay_days=7, log_days=7, now=now_ts,
                    disk_usage_fn=high_usage, update_guard_state=False,
                )
                self.assertTrue(res["pressure_triggered"])
                # Non-today market dirs evicted, today preserved
                self.assertFalse((m_dir / "events" / "2026-11-20").exists())
                self.assertFalse((m_dir / "events" / "2026-11-21").exists())
                self.assertTrue((m_dir / "events" / "2026-11-22").exists(), "Today's UTC folder must never be deleted")
                # At least 30 newest replays preserved under non-critical pressure, summary untouched
                remaining_gz = list(win_dir.glob("*.json.gz"))
                self.assertEqual(len(remaining_gz), 30)
                self.assertTrue(summary_f.exists())
                self.assertFalse(res["disk_guard_paused"])

                # 2. Simulate critical disk full (96% used, 0.3 GB free) -> auto-pauses raw recording
                crit_usage = lambda _: Usage(total=30 * gb, used=int(29.7 * gb), free=int(0.3 * gb))
                res_crit = cleanup_old_data(
                    market_dir=m_dir, ledgers_dir=l_dir, logs_dir=g_dir,
                    market_days=3, replay_days=7, log_days=7, now=now_ts,
                    disk_usage_fn=crit_usage, update_guard_state=True,
                )
                self.assertTrue(res_crit["disk_guard_paused"])
                self.assertFalse(is_raw_recording_allowed())
                self.assertTrue(summary_f.exists(), "summary.jsonl must survive even critical disk-full cleanup")

                # 3. Restore healthy disk -> raw recording resumes automatically
                ok_usage = lambda _: Usage(total=30 * gb, used=10 * gb, free=20 * gb)
                res_ok = cleanup_old_data(
                    market_dir=m_dir, ledgers_dir=l_dir, logs_dir=g_dir,
                    market_days=3, replay_days=7, log_days=7, now=now_ts,
                    disk_usage_fn=ok_usage, update_guard_state=True,
                )
                self.assertFalse(res_ok["disk_guard_paused"])
                self.assertTrue(is_raw_recording_allowed())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_non_loopback_bind_requires_password_and_history_gzip_cache(self):
        import os
        import gzip
        import json
        import threading
        import urllib.request
        from unittest.mock import patch
        from web.server import _HardenedHTTPServer, QuantHandler, _validate_bind_security

        with patch.dict(os.environ, {"PM_WEB_PASS": ""}):
            # Loopback without password is allowed
            _validate_bind_security("127.0.0.1")
            _validate_bind_security("localhost")
            # Public 0.0.0.0 without password must raise
            with self.assertRaises(RuntimeError):
                _validate_bind_security("0.0.0.0")
        with patch.dict(os.environ, {"PM_WEB_PASS": "strongpass"}):
            _validate_bind_security("0.0.0.0")

        httpd = _HardenedHTTPServer(("127.0.0.1", 0), QuantHandler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            with patch.dict(os.environ, {"PM_WEB_PASS": ""}):
                # Plain request (no Accept-Encoding: gzip) receives plain JSON
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history", timeout=3) as resp:
                    self.assertIsNone(resp.headers.get("Content-Encoding"))
                    plain_data = json.loads(resp.read().decode("utf-8"))
                # Request with Accept-Encoding: gzip receives valid JSON (gzip if >1KB)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/history",
                    headers={"Accept-Encoding": "gzip"},
                )
                with urllib.request.urlopen(req, timeout=3) as resp2:
                    raw2 = resp2.read()
                    if resp2.headers.get("Content-Encoding") == "gzip":
                        raw2 = gzip.decompress(raw2)
                    gz_data = json.loads(raw2.decode("utf-8"))
                self.assertEqual(plain_data["total_rounds"], gz_data["total_rounds"])
                self.assertEqual(plain_data["total_pnl"], gz_data["total_pnl"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_daily_usd_cny_fx_caches_once_per_day(self):
        import json
        import shutil
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch
        import web.server as ws

        tmp = Path(tempfile.mkdtemp(prefix="pm_fx_test_"))
        calls = []

        def fake_fetch(timeout=2.5):
            calls.append(1)
            return 6.6750, "open.er-api.com"

        saved_cache = dict(ws._FX_CACHE)
        try:
            fx_file = tmp / "fx_usd_cny.json"
            with patch.object(ws, "_FX_CACHE_FILE", fx_file), \
                 patch.object(ws, "_fetch_usd_cny_from_web", side_effect=fake_fetch):
                # 0. 验证脏缓存（非白名单来源，例如 mock-fx）会被自动丢弃并重抓真实源
                fx_file.write_text(
                    json.dumps({"rate": 7.1852, "date": ws._today_bjt_str(), "source": "mock-fx"}),
                    encoding="utf-8",
                )
                with ws._FX_CACHE_LOCK:
                    ws._FX_CACHE.update({
                        "rate": ws._FX_DEFAULT_RATE,
                        "date": "",
                        "source": "default",
                        "loaded": False,
                        "refreshing": False,
                        "last_attempt_mono": 0.0,
                    })
                ws._FX_SYNC_EVENT.set()
                # 1. 拒绝 mock-fx 脏缓存，当次同步拉取真实汇率再返回
                first = ws._get_usd_cny_fx()
                self.assertAlmostEqual(first["rate"], 6.6750, places=4)
                self.assertTrue(first["synced_today"])
                self.assertEqual(first["source"], "open.er-api.com")
                # 2. 同日多次查询：直接命中缓存，绝不重复抓取外网
                second = ws._get_usd_cny_fx()
                third = ws._get_usd_cny_fx()
                self.assertAlmostEqual(second["rate"], 6.6750, places=4)
                self.assertEqual(third["rate"], second["rate"])
                self.assertEqual(len(calls), 1)
                # 3. 验证磁盘已同步覆盖为合法真实缓存
                saved = json.loads(fx_file.read_text(encoding="utf-8"))
                self.assertAlmostEqual(saved["rate"], 6.6750, places=4)
                self.assertEqual(saved["source"], "open.er-api.com")

                # 4. 跨日热缓存：磁盘已有昨日合法真实汇率 -> 零阻塞返回昨日汇率并后台刷新今日汇率
                fx_file.write_text(
                    json.dumps({"rate": 6.6602, "date": "2020-01-01", "source": "frankfurter.app"}),
                    encoding="utf-8",
                )
                with ws._FX_CACHE_LOCK:
                    ws._FX_CACHE.update({
                        "rate": ws._FX_DEFAULT_RATE,
                        "date": "",
                        "source": "default",
                        "loaded": False,
                        "refreshing": False,
                        "last_attempt_mono": 0.0,
                    })
                ws._FX_SYNC_EVENT.set()
                warm = ws._get_usd_cny_fx()
                self.assertAlmostEqual(warm["rate"], 6.6602, places=4)
                self.assertFalse(warm["synced_today"])
                self.assertTrue(ws._FX_SYNC_EVENT.wait(timeout=2.0))
                after = ws._get_usd_cny_fx()
                self.assertAlmostEqual(after["rate"], 6.6750, places=4)
                self.assertTrue(after["synced_today"])
                self.assertEqual(len(calls), 2)

                # 5. force_refresh=True（用户手动切换币种 /api/fx?refresh=1）立即拉取最新盘口汇率与行情时间
                def fake_realtime_fetch(timeout=2.5):
                    calls.append(1)
                    return 6.6541, "yahoo_fx", "11/28 11:30"

                with patch.object(ws, "_fetch_usd_cny_from_web", side_effect=fake_realtime_fetch):
                    live_fx = ws._get_usd_cny_fx(force_refresh=True)
                    self.assertAlmostEqual(live_fx["rate"], 6.6541, places=4)
                    self.assertEqual(live_fx["source"], "yahoo_fx")
                    self.assertEqual(live_fx["market_time"], "11/28 11:30")
                    self.assertTrue(live_fx["is_realtime_source"])
                    self.assertTrue(live_fx["refreshed"])
                    self.assertEqual(len(calls), 3)

                # 6. 上游临时失败时，force_refresh=True 必须严格保留上次同步汇率，绝不退回默认值
                with patch.object(ws, "_fetch_usd_cny_from_web", return_value=(None, None, "")):
                    fallback_fx = ws._get_usd_cny_fx(force_refresh=True)
                    self.assertAlmostEqual(fallback_fx["rate"], 6.6541, places=4)
                    self.assertEqual(fallback_fx["source"], "yahoo_fx")
                    self.assertFalse(fallback_fx["refreshed"])
        finally:
            ws._FX_SYNC_EVENT.set()
            with ws._FX_CACHE_LOCK:
                ws._FX_CACHE.update(saved_cache)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_one_year_incremental_agg_curve_ranges_and_unlimited_pagination(self):
        import json
        import time
        import shutil
        import tempfile
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch
        import config
        import web.server as ws

        tmp = Path(tempfile.mkdtemp(prefix="pm_1yr_"))
        try:
            ledgers = tmp / "2_ledgers"
            bdir = ledgers / "v9.9"
            bdir.mkdir(parents=True)
            sfile = bdir / "summary.jsonl"

            # Build ~900 rows (~260KB > 128KB checkpoint threshold) spanning 45 days across year boundary
            now_ts = int(time.time() // 300) * 300
            start_base = now_ts - 45 * 86400
            rows = []
            for i in range(900):
                st = start_base + i * 3600  # 1h spacing -> covers 37.5 days, pushes recent rows near now
                en = st + 300
                pnl = 1.5 if (i % 3 != 0) else -1.0
                rows.append({
                    "slug": f"btc-updown-5m-{st}",
                    "start": st,
                    "end": en,
                    "winner": "Up" if pnl > 0 else "Down",
                    "winner_source": "gamma",
                    "pos_up": 5.0,
                    "pos_down": 0.0,
                    "total_cost": 2.5,
                    "proceeds": 4.0 if pnl > 0 else 1.5,
                    "net_pnl": pnl,
                    "fills_count": 1,
                    "traded": True,
                    "entry_mode": "taker",
                    "regime": "normal_oscillation",
                    "regime_source": "entry_time",
                })
            # Put last 5 rows within last 2 hours so 24h range has points
            for k in range(5):
                st = now_ts - (5 - k) * 300
                rows[-5 + k]["slug"] = f"btc-updown-5m-{st}"
                rows[-5 + k]["start"] = st
                rows[-5 + k]["end"] = st + 300

            sfile.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            with ws._LEDGER_AGG_LOCK:
                ws._LEDGER_AGG_STATE.clear()
            with ws._HISTORY_CACHE_LOCK:
                ws._HISTORY_CACHE.clear()

            with patch.object(config, "LEDGERS_DIR", ledgers), patch.object(config, "BATCH_ID", "v9.9"):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), ws.QuantHandler)
                port = httpd.server_address[1]
                th = threading.Thread(target=httpd.serve_forever, daemon=True)
                th.start()
                try:
                    # 1. Cold scan + all/24h/7d/30d curve ranges
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history?batch=v9.9&limit=50&curve_range=all", timeout=5) as resp:
                        h_all = json.loads(resp.read().decode("utf-8"))
                    expected_pnl = sum(r["net_pnl"] for r in rows)
                    self.assertEqual(h_all["total_rounds"], 900)
                    self.assertAlmostEqual(h_all["total_pnl"], expected_pnl, places=4)
                    self.assertLessEqual(len(h_all["equity_curve"]), 600)
                    self.assertEqual(h_all["curve_range"], "all")

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history?batch=v9.9&limit=50&curve_range=24h", timeout=5) as resp:
                        h_24h = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(h_24h["curve_range"], "24h")
                    self.assertEqual(len(h_24h["equity_curve"]), 5)
                    self.assertIn("curve_peak_pnl", h_24h)
                    self.assertIn("curve_max_drawdown", h_24h)

                    # 2. Pure append 1 new row (incremental O(1) append path)
                    st_new = now_ts
                    new_row = dict(rows[-1], slug=f"btc-updown-5m-{st_new}", start=st_new, end=st_new + 300, net_pnl=2.25)
                    with open(sfile, "a", encoding="utf-8") as af:
                        af.write(json.dumps(new_row) + "\n")
                    rows.append(new_row)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history?batch=v9.9&limit=50&curve_range=all", timeout=5) as resp:
                        h_app = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(h_app["total_rounds"], 901)
                    self.assertAlmostEqual(h_app["total_pnl"], expected_pnl + 2.25, places=4)

                    # 3. Tail reconcile rewrite of second-to-last row (128KB checkpoint path)
                    rows[-2]["net_pnl"] = -2.50
                    rows[-2]["winner"] = "Down"
                    sfile.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history?batch=v9.9&limit=50&curve_range=all", timeout=5) as resp:
                        h_rec = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(h_rec["total_rounds"], 901)
                    self.assertAlmostEqual(h_rec["total_pnl"], sum(r["net_pnl"] for r in rows), places=4)

                    # 4. Unlimited reverse pagination via /api/records (deep offset & filter)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/records?batch=v9.9&offset=0&limit=50&filter=all", timeout=5) as resp:
                        p0 = json.loads(resp.read().decode("utf-8"))
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/records?batch=v9.9&offset=880&limit=50&filter=all", timeout=5) as resp:
                        p_end = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(p0["records"]), 50)
                    self.assertTrue(p0["has_more"])
                    self.assertEqual(p0["records"][0]["slug"], rows[-1]["slug"])
                    self.assertEqual(len(p_end["records"]), 21)
                    self.assertFalse(p_end["has_more"])
                    self.assertEqual(p_end["records"][-1]["slug"], rows[0]["slug"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()
        finally:
            with ws._LEDGER_AGG_LOCK:
                ws._LEDGER_AGG_STATE.clear()
            with ws._HISTORY_CACHE_LOCK:
                ws._HISTORY_CACHE.clear()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_market_difficulty_24h_objective_scoring_and_slots(self):
        import datetime
        import gzip
        import json
        import shutil
        import tempfile
        from core.difficulty import score_round_profit_difficulty
        from web.server import _build_market_difficulty_24h

        # 1. Per-round probability-curve profitability difficulty checks:
        #    (a) Smooth monotonic curve (even with tiny BTC move) + ample 0.52..0.74 window => EASY
        base_t = 1795900000.0
        smooth_ph = [
            {"t": base_t + s, "poly_up": min(0.99, 0.52 + (s / 280.0) * 0.46)}
            for s in range(0, 300, 2)
        ]
        smooth_res = score_round_profit_difficulty(smooth_ph, "Up", base_t)
        self.assertIsNotNone(smooth_res)
        self.assertLess(smooth_res["score"], 3.5, f"Smooth trend must be easy, got {smooth_res}")
        self.assertEqual(smooth_res["level"], "tailwind")
        self.assertEqual(smooth_res["pattern"], "单边顺风")

        #    (b) Lethal fakeout + late reversal (loser hits 88% for 150s then crashes) => SEVERE
        trap_ph = []
        for s in range(0, 300, 2):
            # Winner is Up, but Down leads strongly (poly_up drops to 0.12) until s=230 then reverses
            pu = 0.12 if 30 <= s <= 230 else (0.50 if s < 30 else min(0.98, 0.12 + (s - 230) / 65.0 * 0.86))
            trap_ph.append({"t": base_t + s, "poly_up": pu})
        trap_res = score_round_profit_difficulty(trap_ph, "Up", base_t)
        self.assertIsNotNone(trap_res)
        self.assertGreaterEqual(trap_res["score"], 7.5, f"Fakeout trap must be severe, got {trap_res}")
        self.assertEqual(trap_res["level"], "severe")
        self.assertEqual(trap_res["pattern"], "诱杀反转")
        self.assertGreaterEqual(trap_res["max_loser_pct"], 85)

        #    (c) Instant runaway jump (>0.88 from t=10s, zero sweet spot) => harder than smooth easy
        runaway_ph = [
            {"t": base_t + s, "poly_up": 0.50 if s < 5 else min(0.99, 0.88 + s / 3000.0)}
            for s in range(0, 300, 2)
        ]
        run_res = score_round_profit_difficulty(runaway_ph, "Up", base_t)
        self.assertIsNotNone(run_res)
        self.assertEqual(run_res["pattern"], "抢跑偏贵")
        self.assertGreater(run_res["score"], smooth_res["score"])

        # 2. End-to-end 24h per-round scoring, lazy windows/*.json.gz loading, composite mean & auto-phases
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        anchor_dt = datetime.datetime(2026, 11, 29, 18, 30, 0, tzinfo=tz8)
        anchor_ts = anchor_dt.timestamp()

        tmp = Path(tempfile.mkdtemp(prefix="pm_diff_"))
        try:
            win_dir = tmp / "windows"
            win_dir.mkdir(parents=True, exist_ok=True)
            rows = []

            # Phase 1: 12 lethal trap rounds (even if strategy miraculously won some, score stays severe!)
            t_hard_base = datetime.datetime(2026, 11, 29, 14, 0, 0, tzinfo=tz8).timestamp()
            for i in range(12):
                st = t_hard_base + i * 300
                slug = f"btc-updown-5m-{int(st)}"
                ph = [
                    {
                        "t": st + s,
                        "poly_up": 0.14 if 25 <= s <= 225 else (0.50 if s < 25 else 0.90),
                    }
                    for s in range(0, 300, 3)
                ]
                with gzip.open(win_dir / f"{slug}.json.gz", "wt", encoding="utf-8") as gz:
                    json.dump({"slug": slug, "start": st, "winner": "Up", "price_history": ph}, gz)
                rows.append({
                    "slug": slug,
                    "start": st,
                    "end": st + 300,
                    "winner": "Up",
                    "traded": i < 3,
                    "net_pnl": 2.0 if i < 3 else 0.0,
                })

            # Phase 2: 12 clean smooth rounds (embedded round_difficulty persisted by runner)
            t_easy_base = datetime.datetime(2026, 11, 29, 15, 0, 0, tzinfo=tz8).timestamp()
            for i in range(12):
                st = t_easy_base + i * 300
                slug = f"btc-updown-5m-{int(st)}"
                rows.append({
                    "slug": slug,
                    "start": st,
                    "end": st + 300,
                    "winner": "Up",
                    "round_difficulty": dict(smooth_res),
                    "traded": i < 3,
                    "net_pnl": -2.0 if i < 3 else 0.0,
                })

            out = _build_market_difficulty_24h(rows, anchor_ts, tz8, ledger_dir=tmp)
            self.assertEqual(out["mode"], "day_grid_288")
            self.assertEqual(len(out["cells"]), 288)
            self.assertEqual(len(out["duration_bars"]), 4)

            scored_cells = [c for c in out["cells"] if c["score"] is not None]
            self.assertEqual(len(scored_cells), 24)
            # Overall composite score must strictly equal arithmetic mean of per-round scores
            expected_mean = round(sum(c["score"] for c in scored_cells) / len(scored_cells), 1)
            self.assertEqual(out["overall"]["score"], expected_mean)
            self.assertEqual(out["overall"]["windows"], 24)
            self.assertEqual(out["overall"]["counts"]["severe"], 12)
            self.assertEqual(out["overall"]["counts"]["tailwind"], 12)

            # Duration bars must accurately report minutes & percentage per color
            bar_map = {b["level"]: b for b in out["duration_bars"]}
            self.assertEqual(bar_map["severe"]["minutes"], 60)
            self.assertEqual(bar_map["severe"]["duration_text"], "1小时")
            self.assertEqual(bar_map["severe"]["pct"], 50.0)
            self.assertEqual(bar_map["tailwind"]["minutes"], 60)
            self.assertEqual(bar_map["tailwind"]["duration_text"], "1小时")
            self.assertEqual(bar_map["tailwind"]["pct"], 50.0)
            self.assertEqual(bar_map["neutral"]["minutes"], 0)
            self.assertEqual(bar_map["headwind"]["minutes"], 0)

            # Verify exact slot positioning: 14:00 = idx 168 (severe), 15:00 = idx 180 (tailwind)
            self.assertEqual(out["cells"][168]["label"], "14:00~14:05")
            self.assertEqual(out["cells"][168]["level"], "severe")
            self.assertEqual(out["cells"][180]["label"], "15:00~15:05")
            self.assertEqual(out["cells"][180]["level"], "tailwind")
            self.assertEqual(out["cells"][0]["level"], "empty")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_period_overview_and_reports_beijing_midnight_alignment(self):
        import datetime
        import shutil
        import tempfile
        import web.server as ws

        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        tmp = Path(tempfile.mkdtemp(prefix="pm_period_"))
        try:
            st = ws._new_ledger_state()
            # Multi-day / cross-week / cross-month rows aligned to Beijing time:
            # - 2026-10-31 23:55 (prior month): +10.00
            # - 2026-11-28 23:50 (Sat, same ISO week as Sun 11-29): +15.00, plus 1 skipped round
            # - 2026-11-29 00:05 (Sun, today after 00:00 BJT): -3.00
            # - 2026-11-29 10:00 (Sun, today): +8.00
            samples = [
                (datetime.datetime(2026, 10, 31, 23, 55, tzinfo=tz8), True, 10.0, 20.0, "taker"),
                (datetime.datetime(2026, 11, 28, 23, 50, tzinfo=tz8), True, 15.0, 30.0, "taker"),
                (datetime.datetime(2026, 11, 28, 23, 55, tzinfo=tz8), False, 0.0, 0.0, ""),
                (datetime.datetime(2026, 11, 29, 0, 5, tzinfo=tz8), True, -3.0, 10.0, "taker"),
                (datetime.datetime(2026, 11, 29, 10, 0, tzinfo=tz8), True, 8.0, 12.0, "flip"),
            ]
            for dt, traded, pnl, cost, mode in samples:
                ts = dt.timestamp()
                row = {
                    "slug": f"btc-updown-5m-{int(ts)}",
                    "start": ts,
                    "end": ts + 300.0,
                    "traded": traded,
                    "fills_count": 1 if traded else 0,
                    "net_pnl": pnl,
                    "total_cost": cost,
                    "entry_mode": mode,
                }
                ws._ingest_summary_row(st, tmp, row, tz8, "2026-11-29")

            agg = ws._finalize_ledger_agg(st, "2026-11-29")
            dmap = agg["daily_map_all"]
            reports = ws._build_period_reports(dmap, initial_capital=100.0)

            # Conservation law: sum of daily == sum of weekly == sum of monthly == sum of yearly == total_pnl (+30.0)
            self.assertAlmostEqual(sum(x["pnl"] for x in reports["daily"]), 30.0, places=4)
            self.assertAlmostEqual(sum(x["pnl"] for x in reports["weekly"]), 30.0, places=4)
            self.assertAlmostEqual(sum(x["pnl"] for x in reports["monthly"]), 30.0, places=4)
            self.assertAlmostEqual(sum(x["pnl"] for x in reports["yearly"]), 30.0, places=4)
            self.assertEqual(len(reports["daily"]), 3)
            self.assertEqual(len(reports["monthly"]), 2)
            self.assertEqual(len(reports["yearly"]), 1)

            # Beijing 00:00 reset check for "today" (2026-11-29):
            now_ts = datetime.datetime(2026, 11, 29, 12, 0, tzinfo=tz8).timestamp()
            today_pack = ws._build_period_overview(dmap, agg["equity_curve_raw"], "today", now_ts, 100.0, tz8)
            tm = today_pack["metrics"]
            self.assertEqual(today_pack["period"], "today")
            self.assertAlmostEqual(tm["total_pnl"], 5.0, places=4)  # -3.0 + 8.0
            self.assertEqual(tm["traded_rounds"], 2)
            self.assertEqual(tm["wins"], 1)
            self.assertEqual(tm["losses"], 1)
            # Start equity for today = 100 + 10 + 15 = 125.0 -> today ROI = 5 / 125 = +4.0%
            self.assertAlmostEqual(tm["period_start_equity"], 125.0, places=4)
            self.assertAlmostEqual(tm["roi_pct"], 4.0, places=2)
            self.assertEqual(tm["execution_breakdown"]["flip"]["count"], 1)
            self.assertAlmostEqual(tm["execution_breakdown"]["flip"]["pnl"], 8.0, places=4)
            # Curve starts relative to 0 for today: [-3.0, +5.0]
            self.assertEqual([pt["pnl"] for pt in tm["equity_curve"]], [-3.0, 5.0])

            # Weekly check (Mon 11/23 ~ Sun 11/29 includes 11/28 +15 and 11/29 +5 = +20; start equity = 110)
            wk_pack = ws._build_period_overview(dmap, agg["equity_curve_raw"], "week", now_ts, 100.0, tz8)
            wm = wk_pack["metrics"]
            self.assertAlmostEqual(wm["total_pnl"], 20.0, places=4)
            self.assertEqual(wm["total_rounds"], 4)  # includes 1 skipped round on 11/28
            self.assertEqual(wm["traded_rounds"], 3)
            self.assertAlmostEqual(wm["period_start_equity"], 110.0, places=4)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_strategy_aligned_difficulty_separates_no_edge_vs_edge_vs_trap_and_upgrades_v1_cache(self):
        import gzip
        import json
        import shutil
        import tempfile
        import web.server as ws
        from core.difficulty import DIFFICULTY_ALGO_VERSION, score_round_profit_difficulty

        st_ts = 1796000000.0
        # 1. Monotonic smooth round where market maker prices spot tightly (ZERO positive mispricing edge):
        #    spot only nudges +1.5..+3.5 bps while market already prices Up at 0.62..0.88 -> MUST NOT be "easy" (<3.5)!
        ph_no_edge = [
            {
                "t": st_ts + s,
                "poly_up": min(0.95, 0.56 + (s / 280.0) * 0.36),
                "return_bps": 1.0 + (s / 280.0) * 2.0,
            }
            for s in range(0, 295, 3)
        ]
        r_no_edge = score_round_profit_difficulty(ph_no_edge, "Up", st_ts)
        self.assertIsNotNone(r_no_edge)
        self.assertEqual(r_no_edge["algo_v"], DIFFICULTY_ALGO_VERSION)
        self.assertEqual(r_no_edge["win_edge_s"], 0)
        self.assertGreaterEqual(r_no_edge["score"], 3.5)
        self.assertLess(r_no_edge["score"], 5.5)
        self.assertEqual(r_no_edge["pattern"], "无明显错价")

        # 2. Clean monotonic round WITH genuine lagging book mispricing (spot +12..+18 bps while Up asks 0.54..0.64):
        #    actionable positive post-fee net edge -> MUST score "tailwind / 好赚" (<3.5)!
        ph_good_edge = [
            {
                "t": st_ts + s,
                "poly_up": 0.52 + (s / 280.0) * 0.20 if s <= 200 else 0.72 + ((s - 200) / 95.0) * 0.24,
                "return_bps": 2.0 + (s / 280.0) * 18.0,
            }
            for s in range(0, 295, 3)
        ]
        r_good = score_round_profit_difficulty(ph_good_edge, "Up", st_ts)
        self.assertIsNotNone(r_good)
        self.assertLess(r_good["score"], 3.5)
        self.assertEqual(r_good["level"], "tailwind")
        self.assertGreater(r_good["win_edge_s"], 10)
        self.assertGreater(r_good["peak_win_edge_pct"], 4.0)

        # 3. Trap reversal round: loser leads strongly (+15 bps -> poly_up=0.22) then late backstab flips to Up
        ph_trap = []
        for s in range(0, 295, 3):
            if s < 220:
                ph_trap.append({"t": st_ts + s, "poly_up": 0.24, "return_bps": -14.0})
            else:
                ph_trap.append({"t": st_ts + s, "poly_up": 0.85, "return_bps": 10.0})
        r_trap = score_round_profit_difficulty(ph_trap, "Up", st_ts)
        self.assertIsNotNone(r_trap)
        self.assertGreaterEqual(r_trap["score"], 7.5)
        self.assertEqual(r_trap["level"], "severe")
        self.assertEqual(r_trap["pattern"], "诱杀反转")

        # 5. Opening anchor gap between spot open (59528) and official Chainlink strike (59557)
        #    must NOT fabricate phantom mispricing edge when spot sits barely above 59557
        ph_anchor_gap = [
            {
                "t": st_ts + s,
                "price": 59528.0 if s == 0 else 59560.0 + (s / 280.0) * 12.0,
                "poly_price": 59557.0 if s == 0 else 59559.0 + (s / 280.0) * 12.0,
                "poly_stale": False,
                "poly_up": 0.50 if s == 0 else min(0.95, 0.62 + (s / 280.0) * 0.30),
                "return_bps": 0.0 if s == 0 else 5.5 + (s / 280.0) * 2.0,
            }
            for s in range(0, 295, 3)
        ]
        r_gap = score_round_profit_difficulty(ph_anchor_gap, "Up", st_ts)
        self.assertIsNotNone(r_gap)
        self.assertEqual(r_gap["win_edge_s"], 0)
        self.assertGreaterEqual(r_gap["score"], 3.5)

        # 4. Legacy summary row with old v1 round_difficulty (no algo_v) must auto-recompute from windows/*.json.gz
        tmp = Path(tempfile.mkdtemp(prefix="pm_diff_v2_"))
        try:
            wdir = tmp / "windows"
            wdir.mkdir(parents=True, exist_ok=True)
            slug = f"btc-updown-5m-{int(st_ts)}"
            with gzip.open(wdir / f"{slug}.json.gz", "wt", encoding="utf-8") as gz:
                json.dump({"slug": slug, "winner": "Up", "start": st_ts, "price_history": ph_no_edge}, gz)
            legacy_row = {
                "slug": slug,
                "start": st_ts,
                "winner": "Up",
                "round_difficulty": {"score": 1.3, "level": "tailwind", "level_text": "好赚", "pattern": "单边顺风"},
            }
            upgraded = ws._resolve_round_difficulty(legacy_row, ledger_dir=tmp)
            self.assertEqual(upgraded["algo_v"], DIFFICULTY_ALGO_VERSION)
            self.assertGreaterEqual(upgraded["score"], 3.5)
            self.assertEqual(upgraded["pattern"], "无明显错价")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
