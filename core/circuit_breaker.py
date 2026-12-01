"""PM-Quant Circuit Breaker & Watchdog Engine.

Guards the account against catastrophic regime failure:
1. Hard daily drawdown circuit breaker (MAX_DAILY_DRAWDOWN_USD).
2. Consecutive loss streak cooling lock (LOSS_STREAK_COOLING).
3. "Reduce-only / Hedge-only" mode when active: strictly disables new Leg-1 entries,
   while permitting inventory-reducing hedges or unwinds.
"""
import json
import math
import os
from pathlib import Path
import time
import datetime
from typing import Tuple, Dict, Any, List, Optional


def _cb_tz() -> datetime.timezone:
    """与 Web 看板保持一致的跨日时区（读取 PM_TZ_OFFSET_HOURS，默认 UTC+8）。"""
    try:
        hrs = float(os.environ.get("PM_TZ_OFFSET_HOURS", "8"))
        hrs = max(-12.0, min(14.0, hrs))
    except (TypeError, ValueError):
        hrs = 8.0
    return datetime.timezone(datetime.timedelta(hours=hrs))


class CircuitBreaker:
    def __init__(
        self,
        max_daily_drawdown_usd: float = 8.00,
        loss_streak_cooling: int = 3,
        cooling_rounds: int = 3,
        enabled: bool = True,
        cooling_mode: str = "reduce_only",
        cooling_release_profits: int = 1,
        state_path: Optional[Path] = None,
    ):
        self.enabled = enabled
        self.max_daily_drawdown_usd = max_daily_drawdown_usd
        self.loss_streak_cooling = loss_streak_cooling
        self.cooling_rounds = cooling_rounds
        # "reduce_only"（默认，旧语义）：连亏后按轮数倒计时禁止开新仓。
        # "paper"：连亏 loss_streak_cooling 次后切实盘为模拟，模拟盈利 cooling_release_profits 次后恢复实盘。
        self.cooling_mode = cooling_mode if cooling_mode in ("reduce_only", "paper") else "reduce_only"
        self.cooling_release_profits = max(1, int(cooling_release_profits))
        self.state_path: Optional[Path] = Path(state_path) if state_path is not None else None

        self.daily_pnl = 0.0
        self.daily_peak = 0.0
        self.consecutive_losses = 0
        self.cooling_rounds_left = 0
        self.paper_cooling = False
        self.cooling_profits_left = 0
        self.is_tripped = False
        self.trip_reason = ""
        self.current_day = ""
        self._replaying_summary = False

    def _save_cooling_release(self, released_at: Optional[float]):
        """Persist chronological paper_cooling release timestamps so restarts / reconcile rebuilds replay cleanly."""
        if self.state_path is None or self._replaying_summary:
            return
        try:
            existing = self._load_cooling_releases()
            if released_at is not None and math.isfinite(float(released_at)):
                existing.append(float(released_at))
                existing = sorted(set(existing))[-64:]
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"releases": existing}), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _load_cooling_releases(self) -> List[float]:
        if self.state_path is None or not self.state_path.exists():
            return []
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return []
            out: List[float] = []
            if isinstance(raw.get("releases"), list):
                for v in raw["releases"]:
                    if v is not None and math.isfinite(float(v)):
                        out.append(float(v))
            elif raw.get("released_at") is not None and math.isfinite(float(raw["released_at"])):
                out.append(float(raw["released_at"]))
            return sorted(set(out))
        except Exception:
            return []

    @staticmethod
    def _get_day_str(ts: float = None) -> str:
        t = ts or time.time()
        return datetime.datetime.fromtimestamp(t, _cb_tz()).strftime("%Y-%m-%d")

    def _check_day_rollover(self, ts: float = None):
        today = self._get_day_str(ts)
        # Bind on first observed timestamp; afterwards only roll strictly forward so stale timestamps
        # can NEVER clear today's tripped hard drawdown breaker.
        if not self.current_day:
            self.current_day = today
        elif today > self.current_day:
            self.current_day = today
            self.daily_pnl = 0.0
            self.daily_peak = 0.0
            self.is_tripped = False
            self.trip_reason = ""

    def current_drawdown(self) -> float:
        """Return current intraday drawdown from today's high-water mark (>= 0)."""
        if not (math.isfinite(self.daily_peak) and math.isfinite(self.daily_pnl)):
            return self.max_daily_drawdown_usd  # Fail-closed on corrupted NaN state
        return max(0.0, self.daily_peak - self.daily_pnl)

    def record_round_result(self, net_pnl: float, traded: bool, ts: float = None):
        """Update circuit breaker metrics upon completion of a trading window."""
        self._check_day_rollover(ts)
        if not math.isfinite(float(net_pnl)):
            return
        
        if not traded:
            # If round had no fills, tick down cooldown if cooling
            if self.cooling_rounds_left > 0:
                self.cooling_rounds_left -= 1
                if self.cooling_rounds_left == 0:
                    self.consecutive_losses = 0
            return

        # 模拟冷却期内的虚拟盈亏绝不污染真钱当日盈亏与 $50 日亏硬熔断；
        # 仅用于在模拟严格盈利达标后解除冷却恢复实盘。
        if self.cooling_mode == "paper" and self.paper_cooling:
            if net_pnl > 1e-4:
                self.cooling_profits_left -= 1
                if self.cooling_profits_left <= 0:
                    self.paper_cooling = False
                    self.cooling_profits_left = 0
                    self.consecutive_losses = 0
                    self.trip_reason = ""
                    self._save_cooling_release(float(ts if ts is not None else time.time()))
            return

        self.daily_pnl += net_pnl
        if self.daily_pnl > self.daily_peak:
            self.daily_peak = self.daily_pnl

        # Track consecutive loss streak
        if net_pnl < -1e-4:
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.loss_streak_cooling:
                if self.cooling_mode == "paper":
                    if not self.paper_cooling:
                        self.paper_cooling = True
                        self.cooling_profits_left = self.cooling_release_profits
                        self.trip_reason = (
                            f"Loss streak: {self.consecutive_losses} consecutive losses -> paper cooling "
                            f"(need {self.cooling_release_profits} paper profit to resume live)"
                        )
                else:
                    self.cooling_rounds_left = self.cooling_rounds
                    self.trip_reason = f"Loss streak: {self.consecutive_losses} consecutive losing rounds"
        else:
            self.consecutive_losses = 0
            if self.cooling_rounds_left > 0:
                self.cooling_rounds_left -= 1

        # Check account-level intraday high-water-mark drawdown limit
        peak_dd = self.current_drawdown()
        if peak_dd >= self.max_daily_drawdown_usd - 1e-9:
            self.is_tripped = True
            self.trip_reason = (
                f"Daily drawdown ${peak_dd:.2f} "
                f"(peak ${self.daily_peak:+.2f} -> ${self.daily_pnl:+.2f}) "
                f"exceeded limit ${self.max_daily_drawdown_usd:.2f}"
            )

    def is_active(self, ts: float = None) -> Tuple[bool, str]:
        """Check whether circuit breaker watchdog is currently active.
        
        Returns:
            (active, reason): active=True indicates 'reduce-only' (no new entries).
        """
        if not self.enabled:
            return False, "Disabled (熔断器已禁用)"
        self._check_day_rollover(ts)
        peak_dd = self.current_drawdown()
        if self.is_tripped or peak_dd >= self.max_daily_drawdown_usd - 1e-9:
            reason = self.trip_reason or f"Daily drawdown limit reached (-${peak_dd:.2f})"
            return True, reason
        if self.cooling_rounds_left > 0:
            return True, f"Loss streak cooling ({self.cooling_rounds_left} rounds remaining)"
        return False, "Normal"

    def trading_mode(self, ts: float = None) -> str:
        """风控决定的下单路由模式，供 live_executor 消费：

        - "halted"：日亏硬熔断或旧式 reduce-only 冷却中，禁止开新仓（只减/对冲）。
        - "paper"：连亏触发模拟冷却，信号照常但成交走模拟，盈利达标后自动恢复。
        - "live"：正常态，是否真钱下单仍由 PM_LIVE_TRADING 总开关决定。
        """
        if not self.enabled:
            return "live"
        self._check_day_rollover(ts)
        if self.is_tripped or self.current_drawdown() >= self.max_daily_drawdown_usd - 1e-9:
            return "halted"
        if self.cooling_mode == "paper" and self.paper_cooling:
            return "paper"
        if self.cooling_rounds_left > 0:
            return "halted"
        return "live"

    def get_status(self, ts: float = None) -> Dict[str, Any]:
        """Return serialized status for live journal and dashboard."""
        self._check_day_rollover(ts)
        peak_dd = self.current_drawdown()
        if not self.enabled:
            return {
                "active": False,
                "reason": "Disabled (已取消熔断)",
                "status": "DISABLED",
                "daily_pnl": round(self.daily_pnl, 4),
                "daily_peak": round(self.daily_peak, 4),
                "daily_drawdown": round(peak_dd, 4),
                "is_tripped": False,
                "cooling_rounds_left": 0,
                "consecutive_losses": self.consecutive_losses,
                "max_daily_drawdown_usd": self.max_daily_drawdown_usd,
                "loss_streak_cooling": self.loss_streak_cooling
            }
        active, reason = self.is_active(ts)
        peak_dd = self.current_drawdown()
        if self.is_tripped:
            status_tag = "TRIPPED"
        elif self.paper_cooling:
            status_tag = "PAPER"
        elif self.cooling_rounds_left > 0:
            status_tag = "COOLING"
        else:
            status_tag = "NORMAL"
        return {
            "status": status_tag,
            "active": active,
            "reason": reason,
            "daily_pnl": round(self.daily_pnl, 4),
            "daily_peak": round(self.daily_peak, 4),
            "daily_drawdown": round(peak_dd, 4),
            "consecutive_losses": self.consecutive_losses,
            "cooling_rounds_left": self.cooling_rounds_left,
            "max_daily_drawdown_usd": self.max_daily_drawdown_usd,
            "loss_streak_cooling": self.loss_streak_cooling,
            "cooling_mode": self.cooling_mode,
            "paper_cooling": self.paper_cooling,
            "cooling_profits_left": self.cooling_profits_left,
            "trading_mode": self.trading_mode(ts)
        }

    def load_from_summary(self, summary_records: List[Dict[str, Any]]):
        """Restore circuit breaker state chronologically from historical summary lines."""
        self.daily_pnl = 0.0
        self.daily_peak = 0.0
        self.consecutive_losses = 0
        self.cooling_rounds_left = 0
        self.paper_cooling = False
        self.cooling_profits_left = 0
        self.is_tripped = False
        self.trip_reason = ""
        self.current_day = ""

        # Sort chronologically by start (fallback end) matching close_window() day attribution
        sorted_recs = sorted(summary_records, key=lambda r: float(r.get("start") or r.get("end") or 0.0))
        releases = self._load_cooling_releases()
        rel_idx = 0
        self._replaying_summary = True
        try:
            for rec in sorted_recs:
                t_start = float(rec.get("start") or rec.get("end") or time.time())
                t_end = float(rec.get("end") or t_start)
                # Apply any persisted paper_cooling release that happened BEFORE this real summary round
                while rel_idx < len(releases) and releases[rel_idx] <= t_start + 1e-6:
                    if self.cooling_mode == "paper" and self.paper_cooling:
                        self.paper_cooling = False
                        self.cooling_profits_left = 0
                        self.consecutive_losses = 0
                        self.trip_reason = ""
                    rel_idx += 1
                pnl = float(rec.get("net_pnl", 0.0))
                traded = bool(rec.get("traded"))
                self.record_round_result(pnl, traded=traded, ts=t_start)
                # Also advance releases that happened right after this round ended
                while rel_idx < len(releases) and releases[rel_idx] <= t_end + 1e-6:
                    rel_idx += 1
            # Finally apply any release that occurred after the very last summary record
            if self.cooling_mode == "paper" and self.paper_cooling and rel_idx < len(releases):
                self.paper_cooling = False
                self.cooling_profits_left = 0
                self.consecutive_losses = 0
                self.trip_reason = ""
        finally:
            self._replaying_summary = False
