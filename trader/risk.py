"""Pre-trade risk checks, kill switch, session clock."""
from __future__ import annotations

from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def session_state(now: float, cfg) -> tuple:
    """Returns (state, message). state: open | pre | post | closed.
    Entries are only allowed in 'open'; 'post' means flatten before the close."""
    if not cfg.enforce_session:
        return "open", "session check off"
    dt = datetime.fromtimestamp(now, ET)
    if dt.weekday() >= 5:
        return "closed", "weekend"
    t = dt.hour * 60 + dt.minute + dt.second / 60
    o, c = 9 * 60 + 30, 16 * 60
    if t < o or t >= c:
        return "closed", "outside regular hours (09:30-16:00 ET)"
    if t < o + cfg.no_entry_after_open_min:
        return "pre", "opening buffer"
    if t >= c - cfg.no_entry_before_close_min:
        return "post", "closing buffer - flattening"
    return "open", ""


class RiskManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.killed = False
        self.kill_reason = ""
        self._entries: deque = deque()
        self._last_entry: dict = {}

    def kill(self, reason: str) -> None:
        self.killed = True
        self.kill_reason = reason

    def resume(self) -> None:
        self.killed = False
        self.kill_reason = ""

    def entries_last_minute(self, now: float) -> int:
        while self._entries and self._entries[0] <= now - 60:
            self._entries.popleft()
        return len(self._entries)

    def record_entry(self, sym: str, now: float) -> None:
        self._entries.append(now)
        self._last_entry[sym] = now

    def check_entry(self, sym: str, now: float, n_open: int, day_pnl: float, session: str) -> str | None:
        """Returns a reason to block the entry, or None if it is allowed."""
        c = self.cfg
        if self.killed:
            return f"kill switch: {self.kill_reason}"
        if day_pnl <= -c.max_daily_loss:
            return "daily loss limit"
        if session != "open":
            return {"pre": "opening buffer", "post": "closing buffer", "closed": "market closed"}.get(session, session)
        if n_open >= c.max_open_positions:
            return "max open positions"
        if self.entries_last_minute(now) >= c.max_entries_per_min:
            return "entry rate cap"
        if now - self._last_entry.get(sym, 0.0) < c.symbol_cooldown_s:
            return "symbol cooldown"
        return None
