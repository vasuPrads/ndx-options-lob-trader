"""Entry gating and exit rules."""
from __future__ import annotations


class EntryGate:
    """Fires +1 / -1 only after `confirm` consecutive ticks beyond the threshold
    on the same side. Kills one-tick flicker in the book."""

    def __init__(self, threshold: float, confirm: int):
        self.threshold = threshold
        self.confirm = confirm
        self.dir = 0
        self.count = 0

    def update(self, score: float) -> int:
        d = 1 if score >= self.threshold else -1 if score <= -self.threshold else 0
        if d == 0 or d != self.dir:
            self.dir = d
            self.count = 1 if d else 0
        else:
            self.count += 1
        return d if d and self.count >= self.confirm else 0

    def reset(self) -> None:
        self.dir = 0
        self.count = 0


def exit_reason(direction: int, entry_px: float, bid: float, held_s: float, score: float, cfg) -> str | None:
    """Why (if at all) a long option position should be closed now.

    P&L is marked at the bid, i.e. what we could actually sell for."""
    if entry_px > 0 and bid > 0:
        pnl_pct = bid / entry_px - 1.0
        if pnl_pct >= cfg.take_profit_pct:
            return "TP"
        if pnl_pct <= -cfg.stop_loss_pct:
            return "SL"
    if held_s >= cfg.max_hold_s:
        return "TIME"
    if score * direction <= -cfg.flip_threshold:
        return "FLIP"
    return None


def fx_exit_reason(direction: int, entry_px: float, mark: float, held_s: float, score: float, cfg) -> str | None:
    """Exit rule for an FX position (long or short).

    `mark` is the price we could close at now: the bid for a long, the ask for a short.
    Thresholds are in basis points of the entry price."""
    if entry_px > 0 and mark > 0:
        pnl_bps = direction * (mark / entry_px - 1.0) * 1e4
        if pnl_bps >= cfg.fx_take_profit_bps:
            return "TP"
        if pnl_bps <= -cfg.fx_stop_loss_bps:
            return "SL"
    if held_s >= cfg.max_hold_s:
        return "TIME"
    if score * direction <= -cfg.flip_threshold:
        return "FLIP"
    return None
