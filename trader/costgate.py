"""Cost gate: only enter when the expected move beats what the round trip costs.

The expected move is not guessed. It comes from recorded order-book data
(scripts/build_cost_gate.py): for every pair and |score| bucket, the average mid-price move in the
direction of the signal over the next `horizon_s` seconds, with its standard error. At entry time the
engine looks up the bucket for the current score and requires

    expected move (mean - 1 standard error)  >=  spread + round-trip commission + margin

all in basis points. With the signal measured so far this almost never passes, which is the
honest result: it stops the bot from paying ~1 bp to chase ~0.05 bp.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass


def round_trip_commission_bps(notional_usd: float, bps: float = 0.2, minimum: float = 2.0) -> float:
    """IBKR FX commission for one entry plus one exit (each order pays max(minimum, bps of value))."""
    if notional_usd <= 0:
        return 0.0
    per_order = max(minimum, notional_usd * bps / 1e4)
    return 2.0 * per_order / notional_usd * 1e4


@dataclass
class GateDecision:
    ok: bool
    expected_bps: float      # conservative expected move (mean - 1 SE); 0.0 when unknown
    cost_bps: float          # spread + commission + margin
    n: int
    why: str = ""


class CostGate:
    def __init__(self, model: dict | None = None):
        self.model = model or {}
        self.horizon_s = float(self.model.get("horizon_s", 0.0))
        self.min_n = 30

    @classmethod
    def load(cls, path: str) -> "CostGate":
        if not os.path.exists(path):
            return cls(None)
        with open(path, encoding="utf-8") as fh:
            return cls(json.load(fh))

    @property
    def ready(self) -> bool:
        return bool(self.model.get("buckets"))

    def lookup(self, sym: str, score: float) -> dict | None:
        """The bucket row (n, mean_bps, se_bps) for this pair and |score|, or None."""
        rows = self.model.get("buckets", {}).get(sym)
        if not rows:
            return None
        a = abs(score)
        for r in rows:
            if r["lo"] <= a < r["hi"]:
                return r
        return None

    def check(self, sym: str, score: float, spread_bps: float, commission_bps: float,
              margin_bps: float, min_n: int | None = None) -> GateDecision:
        cost = spread_bps + commission_bps + margin_bps
        if not self.ready:
            return GateDecision(False, 0.0, cost, 0, "no cost-gate model (run scripts/build_cost_gate.py)")
        row = self.lookup(sym, score)
        need = self.min_n if min_n is None else min_n
        if row is None or row["n"] < need:
            n = row["n"] if row else 0
            return GateDecision(False, 0.0, cost, n, f"cost gate: only {n} recorded samples for this score")
        expected = row["mean_bps"] - row["se_bps"]
        if expected < cost:
            return GateDecision(False, expected, cost, row["n"],
                                f"cost gate: expected {expected:+.2f} bp < cost {cost:.2f} bp")
        return GateDecision(True, expected, cost, row["n"])
