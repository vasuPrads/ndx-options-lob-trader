"""Build the cost-gate model the FX trader uses (data/models/cost_gate.json).

    python scripts/build_cost_gate.py                       # all data/recordings/fx_ib_*.csv, 25 s horizon
    python scripts/build_cost_gate.py recA.csv recB.csv --horizon 10

For every pair and |score| bucket it measures the average mid-price move, in the direction of the
signal, over the next `horizon` seconds, and its standard error. The trader enters only when that
(conservative) move beats spread + round-trip commission + a margin (see trader/costgate.py).

Recordings sample the book ~4 times a second, so neighbouring samples are almost the same trade.
To avoid overstating confidence, `n` is the number of NON-overlapping samples (one per horizon
window), not the raw row count, and the standard error uses that n.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import statistics as stats
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analyze_recording import forward_index, in_rollover, load  # noqa: E402

EDGES = [0.20, 0.30, 0.40, 0.50, 0.60, 1.01]


def directional_moves(rows, horizon):
    """[(ts, |score|, direction-adjusted forward mid move in bp)] for one symbol."""
    fi = forward_index(rows, horizon)
    out = []
    for r, j in zip(rows, fi):
        if j is None or r["score"] is None or in_rollover(r["ts"]) or r["score"] == 0:
            continue
        a = abs(r["score"])
        if a < EDGES[0]:
            continue
        d = 1.0 if r["score"] > 0 else -1.0
        out.append((r["ts"], a, d * (rows[j]["mid"] / r["mid"] - 1.0) * 1e4))
    return out


def bucket_stats(moves, horizon):
    """One row per score bucket: raw count, non-overlapping count, mean and standard error (bp)."""
    rows = []
    for lo, hi in zip(EDGES, EDGES[1:]):
        xs = [(t, m) for t, a, m in moves if lo <= a < hi]
        if not xs:
            rows.append({"lo": lo, "hi": hi, "n": 0, "n_raw": 0, "mean_bps": 0.0, "se_bps": 0.0})
            continue
        vals = [m for _, m in xs]
        n_eff, last = 0, -1e18
        for t, _ in xs:                   # greedy thinning: at most one sample per horizon window
            if t - last >= horizon:
                n_eff += 1
                last = t
        sd = stats.pstdev(vals) if len(vals) > 1 else 0.0
        rows.append({"lo": lo, "hi": hi, "n": n_eff, "n_raw": len(vals),
                     "mean_bps": round(sum(vals) / len(vals), 4),
                     "se_bps": round(sd / math.sqrt(max(n_eff, 1)), 4)})
    return rows


def build(data, horizon):
    return {sym: bucket_stats(directional_moves(rows, horizon), horizon) for sym, rows in data.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("recordings", nargs="*")
    ap.add_argument("--horizon", type=float, default=25.0, help="seconds; match the trader's time stop")
    ap.add_argument("--out", default="data/models/cost_gate.json")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    paths = a.recordings or sorted(glob.glob("data/recordings/fx_ib_*.csv"))
    if not paths:
        print("No recordings found. Run scripts/record_book.py first.")
        return 1
    data = load(paths)
    model = {"horizon_s": a.horizon, "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "sources": [os.path.basename(p) for p in paths], "edges": EDGES,
             "buckets": build(data, a.horizon)}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(model, fh, indent=1)
    print(f"Cost-gate model from {len(paths)} recording(s), horizon {a.horizon:g} s -> {a.out}\n")
    print("Expected move in the signal's direction, bp (mean ± standard error, n = non-overlapping samples):")
    for sym, rows in model["buckets"].items():
        print(f"\n  {sym}")
        for r in rows:
            tag = f"{r['mean_bps']:+.3f} ± {r['se_bps']:.3f}" if r["n"] else "no data"
            print(f"    |score| {r['lo']:.2f}-{min(r['hi'], 1.0):.2f}   n={r['n']:>4} (raw {r['n_raw']:>6})   {tag}")
    print("\nA trade needs the conservative move (mean - 1 SE) to beat spread + ~0.4-0.75 bp commission + margin.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
