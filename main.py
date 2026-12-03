"""PM-Quant Master Entry Point & Command Line Interface.

Usage:
  python main.py [start] [port] [--no-browser]
                           - 一键启动量化交易管道 + Web看板 (+ 浏览器)
  python main.py stop      - 一键停止所有交易进程与释放 8900 端口
  python main.py run       - 启动纸面（Paper）量化交易与对冲管道 (Pipeline Driver)
  python main.py web [p] [--no-browser]
                           - 仅启动 Web 投资人监控看板 (默认端口: 8900)
  python main.py test      - 运行所有微观结构与数学不变量单元测试
  python main.py reset     - 重置当前版本账本为干净初始状态 ($100.00)
  python main.py replay [--latency=S]
                           - 回放历史微观订单流录制数据 (可选指定真实延迟覆盖)
  python main.py audit [path]
                           - 账本科学体检 (t统计量 / Brier Score / 校准度 / Maker vs Taker / 延迟拓扑)
  python main.py probe [--direct]
                           - 一键并发测速 Polymarket 与 Binance/Kraken/Coinbase/OKX 现货 WS 延迟
  python main.py stress [N] [seed] - 合成行情压力测试(15种场景×N条路径+敏感性+连续序列)
  python main.py seal      - 归档封存当前实验批次代码与快照
  python main.py cleanup [--dry-run] [--market-days=3] [--replay-days=7]
                           - 清理过期原始行情与回放包 (永久保留 summary.jsonl 收益记录)
  python main.py status    - 查看当前系统版本身份与核心经济学参数
"""
import sys
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config


def _disable_windows_quick_edit() -> bool:
    """Disable Windows Console QuickEdit mode so stray mouse clicks cannot freeze the live loop."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if not handle or handle == -1:
            return False
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        if new_mode != mode.value:
            return bool(kernel32.SetConsoleMode(handle, new_mode))
        return True
    except Exception:
        return False


def cmd_start(port: int = 8900, open_browser: bool = True):
    """Start all-in-one system: web dashboard server + trading pipeline + browser."""
    import time
    import signal
    import threading
    import webbrowser
    from web.server import start_server_in_background
    from runtime.pipeline import PipelineDriver

    _disable_windows_quick_edit()

    print("==================================================================")
    print(f"        PM-Quant 全自动纸面量化交易与对冲系统 ({config.VERSION})        ")
    print("==================================================================")
    print(f"[*] 启动看板 Web 服务: http://127.0.0.1:{port}/#market")

    httpd = start_server_in_background(port)

    if open_browser:
        def _launch():
            time.sleep(1.0)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}/#market")
            except Exception:
                pass
        threading.Thread(target=_launch, daemon=True).start()

    print("[*] 启动 Paper 交易与对冲管道 (Pipeline Driver, no live order adapter)...")
    print("[*] 提示: 按 Ctrl+C 可一键平稳退出所有交易与看板服务。\n")
    driver = None
    try:
        driver = PipelineDriver()

        def _graceful_stop(sig, frame):
            if driver is not None:
                driver.stop()

        signal.signal(signal.SIGINT, _graceful_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _graceful_stop)

        driver.run()
    except KeyboardInterrupt:
        print("\n\n[PM-Quant] 收到终止信号，正在关闭系统...")
        if driver is not None:
            driver.stop()
    finally:
        if httpd:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        print("[PM-Quant] 所有交易管道与看板服务已安全退出。")


def cmd_stop():
    """Stop all running PM-Quant background processes and release port 8900."""
    import os
    import time
    import signal
    import subprocess
    from runtime.pipeline import is_pid_running, PID_FILE

    stopped_count = 0
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if is_pid_running(pid):
                print(f"[*] 正在停止 Pipeline 交易进程 (PID: {pid})...")
                if sys.platform == "win32":
                    os.system(f"taskkill /F /PID {pid} >nul 2>&1")
                else:
                    os.kill(pid, signal.SIGTERM)
                    deadline = time.time() + 5.0
                    while time.time() < deadline and is_pid_running(pid):
                        time.sleep(0.1)
                    if is_pid_running(pid):
                        print(f"[!] PID {pid} 未在 5s 内退出，发送 SIGKILL 强制结束...")
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                stopped_count += 1
            if not is_pid_running(pid):
                PID_FILE.unlink(missing_ok=True)
        except Exception as e:
            print(f"[!] 清理 PID 文件失败: {e}")

    # Check port 8900
    if sys.platform == "win32":
        try:
            out = subprocess.check_output('netstat -ano | findstr :8900', shell=True).decode('utf-8', errors='ignore')
            for line in out.strip().splitlines():
                parts = line.strip().split()
                if len(parts) >= 5 and "LISTENING" in parts:
                    port_pid = parts[-1]
                    print(f"[*] 正在关闭占用 8900 端口的看板进程 (PID: {port_pid})...")
                    os.system(f"taskkill /F /PID {port_pid} >nul 2>&1")
                    stopped_count += 1
        except Exception:
            pass
    else:
        try:
            import re
            out = subprocess.check_output(["ss", "-tlnp"], stderr=subprocess.DEVNULL).decode("utf-8", errors="ignore")
            for line in out.splitlines():
                if ":8900 " not in line and ":8900\t" not in line:
                    continue
                for m in re.finditer(r"pid=(\d+)", line):
                    port_pid = int(m.group(1))
                    if port_pid != os.getpid() and is_pid_running(port_pid):
                        print(f"[*] 正在关闭占用 8900 端口的 PM-Quant 看板进程 (PID: {port_pid})...")
                        try:
                            os.kill(port_pid, signal.SIGTERM)
                            stopped_count += 1
                        except OSError:
                            pass
        except Exception:
            pass

    if stopped_count > 0:
        print(f"[PM-Quant] 成功停止了 {stopped_count} 个服务进程。")
    else:
        print("[PM-Quant] 当前没有检测到正在运行的交易或看板进程。")


def cmd_run():
    import signal
    from runtime.pipeline import PipelineDriver
    _disable_windows_quick_edit()
    driver = PipelineDriver()

    def _graceful_stop(sig, frame):
        driver.stop()

    signal.signal(signal.SIGINT, _graceful_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _graceful_stop)
    driver.run()


def cmd_web(port: int = 8900, open_browser: bool = True):
    import threading
    import time
    import webbrowser
    from web.server import run

    if open_browser:
        def _launch():
            time.sleep(0.8)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}/#market")
            except Exception:
                pass
        threading.Thread(target=_launch, daemon=True).start()
    run(port)


def cmd_test():
    import unittest
    # v3.7: legacy regression suites assert the v3.6 core behaviour. The
    # pm-live strategy tests enable USE_LIVE_STRATEGY explicitly in setUp.
    config.PARAMS["USE_LIVE_STRATEGY"] = False
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)


def cmd_reset(auto_stop: bool = True):
    """Reset current version experiment ledger to clean starting state with automatic backup."""
    import time
    from runtime.pipeline import is_pid_running, PID_FILE

    # 1. Stop running pipeline if active
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if is_pid_running(pid):
                if auto_stop:
                    print(f"[*] 检测到交易管道正在运行 (PID: {pid})，正在平稳停止以执行数据重置...")
                    cmd_stop()
                    time.sleep(1.0)
                else:
                    print(f"[Reset] Cannot reset while pipeline (PID {pid}) is running! Stop it first.")
                    return
        except Exception:
            pass

    ledger = config.CURRENT_LEDGER_DIR
    if not ledger.exists():
        ledger.mkdir(parents=True, exist_ok=True)

    # 2. Automatically backup existing ledger to archive directory
    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = config.LEDGERS_DIR / f"{config.VERSION}_archive_{ts}"
    count_cleared = 0
    try:
        if ledger.exists() and any(ledger.iterdir()):
            shutil.copytree(ledger, backup_dir, dirs_exist_ok=True)
            print(f"[*] 历史数据已自动完整归档至: {backup_dir.name}")
    except Exception as e:
        print(f"[!] 备份历史数据提醒: {e}")

    # 3. Clean files in current ledger
    if ledger.exists():
        for item in list(ledger.iterdir()):
            if item.name in ("manifest.json", "code_snapshot.zip"):
                continue  # preserve sealed archive if present
            if item.is_file():
                item.unlink()
                count_cleared += 1
            elif item.is_dir() and item.name == "windows":
                for sub in list(item.glob("*.gz")):
                    sub.unlink()
                    count_cleared += 1

    (ledger / "windows").mkdir(parents=True, exist_ok=True)

    # 4. Remove stale live state instead of hand-writing a second copy of the
    # live schema. runtime/runner._write_live is the only producer of
    # live.json; duplicating its 45 fields here let the two drift apart.
    live_file = ledger / "live.json"
    if live_file.exists():
        live_file.unlink()

    print(f"=== PM-Quant 数据与账本重置完成 ({config.VERSION}) ===")
    print(f"[*] 清理并重置了当前账本 {count_cleared} 个记录项。")
    print(f"[*] 账本初始状态已就绪: 可用本金 ${config.PARAMS.get('INITIAL_CAPITAL_USD', 100.0):.2f}，风控状态 NORMAL，连亏归零。")


def cmd_replay(args=None):
    import math
    from sim.replay import run_replay

    latencies = []
    limit = None
    write = True
    for arg in (args or []):
        low = arg.lower()
        if low.startswith("--latency="):
            latencies = [float(low.split("=", 1)[1])]
        elif low.startswith("--latencies="):
            latencies = [float(x.strip()) for x in low.split("=", 1)[1].split(",") if x.strip()]
        elif low.startswith("--limit="):
            limit = int(low.split("=", 1)[1])
        elif low == "--no-write":
            write = False
        else:
            print(f"[ERROR] Unknown replay option: {arg}")
            sys.exit(2)

    if len(latencies) <= 1:
        overrides = None
        if len(latencies) == 1:
            lat = max(0.0, latencies[0])
            overrides = {"REPLAY_LATENCY_S": lat, "LATENCY_S": lat, "CANCEL_LATENCY_S": lat}
            print(f"[*] 启用回放延迟覆盖: {lat:.3f}s")
        run_replay(limit=limit, overrides=overrides, write=write)
        return

    print("==================================================================")
    print(f"   PM-Quant 多延迟档位对比回放 ({config.VERSION})")
    print("==================================================================")
    print(f"{'延迟档位':<10s} {'交易场':>6s} {'胜率':>8s} {'累计盈亏':>12s} {'最大回撤':>10s} {'t-stat':>8s}")
    print("-" * 62)
    for lat in latencies:
        lat_v = max(0.0, lat)
        res = run_replay(
            limit=limit,
            overrides={"REPLAY_LATENCY_S": lat_v, "LATENCY_S": lat_v, "CANCEL_LATENCY_S": lat_v},
            quiet=True,
            write=False,
        )
        played = [r for r in res if r.get("replayed")]
        traded = [r for r in played if r.get("replay_traded")]
        tpnls = [float(r["replay_pnl"]) for r in traded]
        wins = sum(1 for p in tpnls if p > 1e-4)
        losses = sum(1 for p in tpnls if p < -1e-4)
        dec = wins + losses
        wr = (wins / dec * 100.0) if dec > 0 else 0.0
        tot = sum(tpnls)
        run_p = pk = dd = 0.0
        for p in tpnls:
            run_p += p
            pk = max(pk, run_p)
            dd = max(dd, pk - run_p)
        n = len(tpnls)
        if n > 1:
            m = tot / n
            sd = math.sqrt(sum((x - m) ** 2 for x in tpnls) / (n - 1))
            t_s = m / (sd / math.sqrt(n)) if sd > 1e-12 else 0.0
        else:
            t_s = 0.0
        print(f"{lat_v*1000:6.0f} ms  {n:>6d} {wr:>7.1f}% ${tot:>+11.3f} -${dd:>8.3f} {t_s:>+8.2f}")
    print("-" * 62)


def cmd_stress():
    from sim.stress import run_stress
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 150
    seed = int(sys.argv[3]) if len(sys.argv) > 3 else 7
    run_stress(n, seed)


def cmd_seal():
    from runtime.supervisor import seal_batch
    seal_batch()


def cmd_cleanup(args):
    from runtime.retention import cleanup_old_data, get_storage_breakdown

    dry_run = False
    market_days = None
    replay_days = None
    for arg in args:
        low = arg.lower()
        if low in ("--dry-run", "-n"):
            dry_run = True
        elif low.startswith("--market-days="):
            market_days = int(low.split("=", 1)[1])
        elif low.startswith("--replay-days="):
            replay_days = int(low.split("=", 1)[1])
        else:
            print(f"[ERROR] Unknown cleanup option: {arg}")
            sys.exit(2)

    before = get_storage_breakdown()
    res = cleanup_old_data(market_days=market_days, replay_days=replay_days, dry_run=dry_run)
    after = get_storage_breakdown()
    tag = "预演(dry-run)" if dry_run else "已完成"
    print(f"=== PM-Quant 数据清理 ({tag}) ===")
    print(f"保留策略 : 原始行情 {res['market_retention_days']} 天 | 详情回放 {res['replay_retention_days']} 天 | 日志 {res['log_retention_days']} 天 (summary.jsonl 永久保留)")
    print(f"清理统计 : {res['removed_dirs']} 个目录, {res['removed_files']} 个文件, 释放 {res['freed_mb']:.2f} MB")
    print(f"磁盘占用 : {before['total_mb']:.2f} MB -> {after['total_mb']:.2f} MB (1_market={after['market_mb']:.2f} MB, 2_ledgers={after['ledgers_mb']:.2f} MB)")
    if res["errors"]:
        print(f"警告 ({len(res['errors'])}): {res['errors'][:3]}")


def cmd_audit(args=None):
    """运行账本科学体检（支持本地目录、summary.jsonl 或服务器导出的 .tar.gz）。"""
    from sim.audit import audit_ledger, format_audit_report

    target = Path(args[0]) if (args and len(args) > 0) else config.CURRENT_LEDGER_DIR
    if not target.exists():
        print(f"[ERROR] 找不到目标账本路径: {target}")
        sys.exit(2)
    report = audit_ledger(target)
    print(format_audit_report(report))


def cmd_probe(args=None):
    """并发测速 Polymarket 交易所与多个 BTC 现货 WebSocket 源，辅助选出最低延迟信号源。"""
    import os
    from runtime.market_feed import MarketFeed
    from runtime.ws_feeds import probe_network_latency

    direct = any(a.lower() == "--direct" for a in (args or []))
    proxy = None
    if not direct:
        env_p = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or os.environ.get("HTTP_PROXY")
        if env_p:
            proxy = env_p
        else:
            try:
                mf = MarketFeed(record_raw=False)
                proxy = (mf.session.proxies or {}).get("https") or (mf.session.proxies or {}).get("http")
                mf.close()
            except Exception:
                proxy = None

    route_label = f"代理 {proxy}" if proxy else "直连 (Direct)"
    print(f"=== PM-Quant 多源低延迟网络测速 ({route_label}) ===")
    res = probe_network_latency(proxy=proxy, timeout_s=3.5)
    venue_rtt = res.get("venue_rtt_ms")
    print(f"{'节点名称':<34s} {'状态':<6s} {'Ping RTT':>10s} {'握手耗时':>10s} {'信号-交易所差':>14s}")
    print("-" * 80)
    for key in ("poly_clob", "poly_rtds", "spot_kraken", "spot_coinbase", "spot_okx", "spot_binance"):
        info = res["endpoints"].get(key)
        if not info:
            continue
        ok_str = "OK" if info.get("ok") else "FAIL"
        rtt = info.get("rtt_ms")
        hs = info.get("handshake_ms")
        rtt_s = f"{rtt:.1f} ms" if rtt is not None else "-"
        hs_s = f"{hs:.1f} ms" if hs is not None else "-"
        if key.startswith("spot_") and rtt is not None and venue_rtt is not None:
            diff = rtt - venue_rtt
            diff_s = f"{diff:+.1f} ms"
        else:
            diff_s = "-"
        print(f"{info['label']:<34s} {ok_str:<6s} {rtt_s:>10s} {hs_s:>10s} {diff_s:>14s}")
        if not info.get("ok") and info.get("error"):
            print(f"   └─ 错误: {info['error']}")
    print("-" * 80)
    best = res.get("best_spot_provider", "binance")
    best_rtt = res.get("best_spot_rtt_ms")
    diff_best = res.get("best_signal_minus_venue_ms")
    if best_rtt is not None:
        print(f"推荐现货信号源 : {best} (RTT={best_rtt:.1f}ms, 相对 Polymarket={diff_best:+.1f}ms)" if diff_best is not None else f"推荐现货信号源 : {best} (RTT={best_rtt:.1f}ms)")
        print(f"启用方式       : 设置环境变量 PM_SPOT_WS_PROVIDER={best} (或 PM_SPOT_WS_PROVIDER=auto 自动择优)")
    else:
        print("警告: 所有候选现货 WebSocket 均未能连通，请检查网络或代理配置。")


def cmd_status():
    print("=== PM-Quant Status ===")
    print(f"Version:      {config.VERSION}")
    print(f"Ledger Path:  {config.CURRENT_LEDGER_DIR}")
    print(f"\nCore Mathematical & Economic Parameters ({config.VERSION}):")
    for k, v in config.PARAMS.items():
        print(f"  {k:22s}: {v}")


def _get_desktop_paths():
    """Retrieve actual Windows desktop directory paths from registry and system defaults."""
    import os
    from pathlib import Path
    found = []

    # 1. Windows Registry (User Shell Folders) - Most authoritative
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        val, _ = winreg.QueryValueEx(key, "Desktop")
        expanded = os.path.expandvars(val)
        p = Path(expanded)
        if p.exists() and p not in found:
            found.append(p)
    except Exception:
        pass

    # 2. Common redirection locations (e.g. D:\桌面, D:\Desktop)
    for candidate in [Path("D:/桌面"), Path("D:/Desktop")]:
        if candidate.exists() and candidate not in found:
            found.append(candidate)

    # 3. User profile default
    up = os.environ.get("USERPROFILE", "")
    if up:
        for candidate in [Path(up) / "Desktop", Path(up) / "桌面"]:
            if candidate.exists() and candidate not in found:
                found.append(candidate)

    return found


def cmd_shortcut():
    """Create Windows Desktop shortcuts for One-Click PM-Quant Launch and Stop."""
    import os
    from pathlib import Path

    desktops = _get_desktop_paths()
    if not desktops:
        print("[!] 未检测到有效的 Windows 桌面路径。")
        return

    start_bat = ROOT / "启动系统.bat"
    stop_bat = ROOT / "停止系统.bat"

    success_paths = []
    for desktop in desktops:
        s1_path = desktop / "PM-Quant 一键启动.lnk"
        s2_path = desktop / "PM-Quant 一键停止.lnk"
        vbs_content = f"""
Set ws = CreateObject("WScript.Shell")
Set s1 = ws.CreateShortcut("{s1_path}")
s1.TargetPath = "{start_bat}"
s1.WorkingDirectory = "{ROOT}"
s1.WindowStyle = 1
s1.Description = "PM-Quant 全自动纸面量化交易与对冲系统"
s1.Save()

Set s2 = ws.CreateShortcut("{s2_path}")
s2.TargetPath = "{stop_bat}"
s2.WorkingDirectory = "{ROOT}"
s2.WindowStyle = 1
s2.Description = "停止 PM-Quant 交易管道与看板"
s2.Save()
"""
        vbs_path = ROOT / "_temp_create_shortcut.vbs"
        try:
            vbs_path.write_text(vbs_content, encoding="gbk")
            os.system(f'cscript //nologo "{vbs_path}"')
            success_paths.append((s1_path, s2_path))
        except Exception as e:
            print(f"[!] 在 {desktop} 创建快捷方式失败: {e}")
        finally:
            vbs_path.unlink(missing_ok=True)

    if success_paths:
        print("[*] 成功在以下桌面位置创建快捷方式:")
        for s1, s2 in success_paths:
            print(f"    - {s1}")
            print(f"    - {s2}")


def _parse_port_flags(args, default_port: int = 8900):
    """Parse `[port] [--no-browser]` without exploding on unknown flags.

    The old parser did `int(sys.argv[2])`, so `start --no-browser` (or any
    mistyped argument) died with a bare ValueError traceback instead of telling
    the user what was wrong.
    """
    port = default_port
    open_browser = True
    for arg in args:
        low = arg.lower()
        if low in ("--no-browser", "-n"):
            open_browser = False
        elif low.startswith("--port="):
            port = _parse_port(low.split("=", 1)[1])
        elif arg.isdigit():
            port = _parse_port(arg)
        elif low in ("--browser", "-b"):
            open_browser = True
        else:
            print(f"[ERROR] Unknown option: {arg}\n")
            print(__doc__)
            sys.exit(2)
    return port, open_browser


def _parse_port(raw: str) -> int:
    try:
        port = int(raw)
    except ValueError:
        port = -1
    if not (1 <= port <= 65535):
        print(f"[ERROR] Invalid port: {raw!r} (expected 1-65535)\n")
        print(__doc__)
        sys.exit(2)
    return port


def main():
    # Configuration sanity gate: refuse to start with risk parameters that
    # contradict each other (e.g. a window budget that cannot fund one lot).
    try:
        config.validate_params()
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(2)

    if len(sys.argv) < 2:
        cmd_start()
        return

    cmd = sys.argv[1].lower()
    rest = sys.argv[2:]
    if cmd in ("start", "all"):
        port, open_browser = _parse_port_flags(rest)
        cmd_start(port, open_browser=open_browser)
    elif cmd == "stop":
        cmd_stop()
    elif cmd == "shortcut":
        cmd_shortcut()
    elif cmd == "run":
        cmd_run()
    elif cmd == "web":
        port, open_browser = _parse_port_flags(rest)
        cmd_web(port, open_browser=open_browser)
    elif cmd == "test":
        cmd_test()
    elif cmd == "reset":
        cmd_reset()
    elif cmd == "replay":
        cmd_replay(rest)
    elif cmd == "stress":
        cmd_stress()
    elif cmd == "seal":
        cmd_seal()
    elif cmd == "cleanup":
        cmd_cleanup(rest)
    elif cmd == "audit":
        cmd_audit(rest)
    elif cmd == "probe":
        cmd_probe(rest)
    elif cmd == "status":
        cmd_status()
    else:
        print(f"Unknown command: '{cmd}'")
        print(__doc__)


if __name__ == "__main__":
    main()
