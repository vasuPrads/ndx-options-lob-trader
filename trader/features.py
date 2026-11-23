"""Limit-order-book features for the underlying stock.

score in [-1, 1]: positive = buy pressure (bullish), negative = sell pressure.
It blends three things:
  * depth-weighted book imbalance (L2 when available, else top-of-book sizes)
  * microprice offset: where the size-weighted fair price sits inside the spread
  * short-horizon mid-price momentum
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .models import Book, Quote


def l1_imbalance(q: Quote) -> float:
    tot = q.bid_size + q.ask_size
    return 0.0 if tot <= 0 else (q.bid_size - q.ask_size) / tot


def book_imbalance(book: Book, levels: int, decay: float = 0.75) -> float:
    """Imbalance over the top `levels`, nearer levels weighted more."""
    bw = aw = 0.0
    for i in range(levels):
        w = decay ** i
        if i < len(book.bids):
            bw += w * book.bids[i][1]
        if i < len(book.asks):
            aw += w * book.asks[i][1]
    tot = bw + aw
    return 0.0 if tot <= 0 else (bw - aw) / tot


def microprice_signal(q: Quote) -> float:
    """(microprice - mid) / half-spread, clipped to [-1, 1]."""
    s = q.ask - q.bid
    tot = q.bid_size + q.ask_size
    if s <= 0 or tot <= 0:
        return 0.0
    micro = (q.bid * q.ask_size + q.ask * q.bid_size) / tot
    return max(-1.0, min(1.0, (micro - q.mid) / s * 2))


@dataclass
class Snapshot:
    imbalance: float = 0.0
    imb_ema: float = 0.0
    micro: float = 0.0
    mom_bps: float = 0.0
    score: float = 0.0
    src: str = "L1"

    def to_dict(self) -> dict:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


class SymbolFeatures:
    def __init__(self, alpha: float = 0.35, mom_window: float = 2.0):
        self.alpha = alpha
        self.mom_window = mom_window
        self._ema: float | None = None
        self._mids: deque = deque()

    def update(self, q: Quote, book: Book | None, now: float, levels: int = 5) -> Snapshot:
        if book is not None and (book.bids or book.asks):
            raw, src = book_imbalance(book, levels), "L2"
        else:
            raw, src = l1_imbalance(q), "L1"
        self._ema = raw if self._ema is None else self.alpha * raw + (1 - self.alpha) * self._ema

        mid = q.mid
        self._mids.append((now, mid))
        while len(self._mids) > 1 and self._mids[1][0] <= now - self.mom_window:
            self._mids.popleft()
        ref = self._mids[0][1]
        mom_bps = (mid - ref) / ref * 1e4 if ref > 0 else 0.0

        micro = microprice_signal(q)
        score = 0.5 * self._ema + 0.3 * micro + 0.2 * math.tanh(mom_bps / 2.0)
        return Snapshot(raw, self._ema, micro, mom_bps, max(-1.0, min(1.0, score)), src)

    def reset(self) -> None:
        self._ema = None
        self._mids.clear()
