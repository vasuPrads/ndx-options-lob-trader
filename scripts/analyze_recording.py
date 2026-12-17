"""Does the order-book score predict the next few seconds of price - by more than trading costs?

    python scripts/analyze_recording.py data/recordings/fx_ib_20261207_163000.csv [more.csv ...]

Reads one or more recordings from scripts/record_book.py and reports:
  1. data overview (rows, hours, spreads, how often the score is large)
  2. predictive power: correlation of each feature with the forward mid-price move
     (the "information coefficient") at 1 s ... 60 s horizons
  3. the forward move by score bucket (is it monotonic?)
  4. a taker back-test that mirrors the trader: enter when |score| >= threshold by crossing
     the spread, exit after a fixed hold by crossing it again, pay IB commission; one
     position per symbol at a time
Writes the same report as Markdown next to the first CSV. Pure Python, no extra packages.
"""
from __future__ import annotations

import csv
import math
import os
import statistics as stats
import sys
from bisect import bisect_left
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HORIZONS = [1, 2, 5, 10, 25, 60]
THRESHOLDS = [0.15, 0.2, 0.3, 0.4, 0.55]
HOLDS = [5, 10, 25]
FEATURES = ["score", "imb_ema", "micro", "mom_bps", "l1_imb", "l2_imb"]
BUCKETS = [(-1.01, -0.5), (-0.5, -0.3), (-0.3, -0.15), (-0.15, 0.15), (0.15, 0.3), (0.3, 0.5), (0.5, 1.01)]
MAX_GAP = 3.0          # a forward price must exist within h + 3 s, else the sample is skipped
QTY = 100_000          # base units per trade, as in the FX trader
COMM_BPS_RATE, COMM_MIN = 0.2, 2.0   # IBKR Pro FX: 0.2 bp of value, $2 minimum per order


def load(paths):
    data: dict = {}
    for p in paths:
        with open(p, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    bid, ask = float(r["bid"]), float(r["ask"])
                except (TypeError, ValueError):
                    continue
                if bid <= 0 or ask <= 0 or ask < bid:
                    continue
                row = {"ts": float(r["ts"]), "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
                       "spread_bps": (ask - bid) / ((bid + ask) / 2) * 1e4, "src": r["src"],
                       "bs": float(r.get("bid_size") or 0.0), "as": float(r.get("ask_size") or 0.0)}
                for f in FEATURES:
                    v = r.get(f, "")
                    row[f] = float(v) if v not in ("", None) else None
                data.setdefault(r["sym"], []).append(row)
    for rows in data.values():
        rows.sort(key=lambda x: x["ts"])
    return data


def in_rollover(ts: float) -> bool:
    """FX daily rollover 16:50-17:20 ET: spreads blow out, exclude from signals."""
    dt = datetime.fromtimestamp(ts, ET)
    t = dt.hour * 60 + dt.minute
    return 16 * 60 + 50 <= t < 17 * 60 + 20


def forward_index(rows, h):
    ts = [r["ts"] for r in rows]
    out = []
    for i, r in enumerate(rows):
        j = bisect_left(ts, r["ts"] + h, lo=i + 1)
        out.append(j if j < len(rows) and ts[j] - r["ts"] <= h + MAX_GAP else None)
    return out


def pearson(xs, ys):
    n = len(xs)
    if n < 30:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def usd_notional(sym, data):
    base, quote = sym.split(".") if "." in sym else (sym, "USD")
    med = {s: stats.median(r["mid"] for r in rows) for s, rows in data.items()}
    if base == "USD":
        return QTY
    if quote == "USD":
        return QTY * med[sym]
    if f"USD.{quote}" in med:                      # e.g. EUR.JPY via USD.JPY
        return QTY * med[sym] / med[f"USD.{quote}"]
    return float(QTY)                              # unknown: assume ~1:1


def comm_bps(sym, data):
    n = usd_notional(sym, data)
    return 2 * max(COMM_MIN, COMM_BPS_RATE * 1e-4 * n) / n * 1e4


def fmt(v, d=2, plus=False):
    if v is None:
        return "—"
    return f"{v:+.{d}f}" if plus else f"{v:.{d}f}"


def analyze(paths) -> str:
    data = load(paths)
    if not data:
        return "No usable rows."
    out = []
    P = out.append
    t0 = min(r[0]["ts"] for r in data.values())
    t1 = max(r[-1]["ts"] for r in data.values())
    P(f"# Order-book signal study\n")
    P(f"Files: {', '.join(os.path.basename(p) for p in paths)}  ")
    P(f"Span: {datetime.fromtimestamp(t0, ET):%Y-%m-%d %H:%M} → {datetime.fromtimestamp(t1, ET):%Y-%m-%d %H:%M} ET "
      f"({(t1 - t0) / 3600:.2f} h)\n")

    # 1. overview -------------------------------------------------------------
    P("## 1. Data\n")
    P("| Symbol | Rows | Hours | Median spread (bp) | Rows with L2 | Mean abs(score) | abs(score) ≥ 0.30 | ≥ 0.55 | Round-trip commission (bp) |")
    P("|---|---|---|---|---|---|---|---|---|")
    for s, rows in sorted(data.items()):
        sc = [abs(r["score"]) for r in rows if r["score"] is not None]
        P(f"| {s} | {len(rows):,} | {(rows[-1]['ts'] - rows[0]['ts']) / 3600:.2f} | "
          f"{stats.median(r['spread_bps'] for r in rows):.2f} | {sum(r['src'] == 'L2' for r in rows) / len(rows):.0%} | "
          f"{stats.mean(sc):.3f} | {sum(x >= 0.3 for x in sc) / len(sc):.1%} | {sum(x >= 0.55 for x in sc) / len(sc):.2%} | "
          f"{comm_bps(s, data):.2f} |")

    fwd = {s: {h: forward_index(rows, h) for h in set(HORIZONS) | set(HOLDS)} for s, rows in data.items()}

    # 2. information coefficients ----------------------------------------------
    P("\n## 2. Does each feature predict the forward mid-price move?\n")
    P("Correlation between the feature now and the mid-price change over the next *h* seconds, all symbols pooled. "
      "0 = no information; for high-frequency signals, 0.05 is already meaningful and 0.1+ is strong.\n")
    P("| Feature | " + " | ".join(f"{h} s" for h in HORIZONS) + " |")
    P("|---|" + "---|" * len(HORIZONS))
    for f in FEATURES:
        cells = []
        for h in HORIZONS:
            xs, ys = [], []
            for s, rows in data.items():
                for i, j in enumerate(fwd[s][h]):
                    r = rows[i]
                    if j is None or r[f] is None or in_rollover(r["ts"]):
                        continue
                    xs.append(r[f])
                    ys.append((rows[j]["mid"] / r["mid"] - 1) * 1e4)
            cells.append(fmt(pearson(xs, ys), 3, plus=True))
        P(f"| {f} | " + " | ".join(cells) + " |")

    # 3. buckets --------------------------------------------------------------------
    P("\n## 3. Average forward move by score bucket (bp of mid)\n")
    P("If the score works, the move should rise steadily from the most negative bucket to the most positive.\n")
    P("| Score bucket | Samples | " + " | ".join(f"{h} s" for h in (2, 5, 10, 25)) + " |")
    P("|---|---|" + "---|" * 4)
    for lo, hi in BUCKETS:
        cells, n = [], 0
        for h in (2, 5, 10, 25):
            moves = []
            for s, rows in data.items():
                for i, j in enumerate(fwd[s][h]):
                    r = rows[i]
                    if j is None or r["score"] is None or in_rollover(r["ts"]) or not lo <= r["score"] < hi:
                        continue
                    moves.append((rows[j]["mid"] / r["mid"] - 1) * 1e4)
            n = max(n, len(moves))
            cells.append(fmt(stats.mean(moves), 3, plus=True) if len(moves) >= 20 else "—")
        label = f"{max(lo, -1):+.2f} to {min(hi, 1):+.2f}"
        P(f"| {label} | {n:,} | " + " | ".join(cells) + " |")

    # 4. taker back-test ---------------------------------------------------------------
    P("\n## 4. Back-test: trade it like the bot (cross the spread in and out, pay commission)\n")
    P(f"One position per symbol, {QTY:,} base units, enter when abs(score) ≥ threshold, exit after a fixed hold. "
      "*Mid* = move with no costs; *after spread* = what crossing the spread both ways leaves; "
      "*net* = after spread and IB commission. Averages are per trade in bp; the dollar total weights each "
      "trade by its USD size (100k NZD is only ~$54k), so the two can differ in sign.\n")
    P("| Threshold | Hold | Trades | Avg mid move (bp) | Avg after spread (bp) | Avg net (bp) | Win rate (net) | Total net ($) |")
    P("|---|---|---|---|---|---|---|---|")
    best = None
    for T in THRESHOLDS:
        for H in HOLDS:
            mids, takers, nets, usd = [], [], [], 0.0
            for s, rows in data.items():
                cb, notional = comm_bps(s, data), usd_notional(s, data)
                busy_until = -1.0
                for i, j in enumerate(fwd[s][H]):
                    r = rows[i]
                    if j is None or r["score"] is None or r["ts"] < busy_until or in_rollover(r["ts"]):
                        continue
                    if abs(r["score"]) < T:
                        continue
                    d = 1 if r["score"] > 0 else -1
                    e = rows[j]
                    mid_bp = d * (e["mid"] / r["mid"] - 1) * 1e4
                    taker = ((e["bid"] / r["ask"] - 1) if d > 0 else (r["bid"] / e["ask"] - 1)) * 1e4
                    net = taker - cb
                    mids.append(mid_bp)
                    takers.append(taker)
                    nets.append(net)
                    usd += net * 1e-4 * notional
                    busy_until = e["ts"]
            if not nets:
                P(f"| {T:.2f} | {H} s | 0 | — | — | — | — | — |")
                continue
            avg_net = stats.mean(nets)
            if best is None or avg_net > best[0]:
                best = (avg_net, T, H, len(nets), stats.mean(mids), stats.mean(takers), usd)
            P(f"| {T:.2f} | {H} s | {len(nets):,} | {stats.mean(mids):+.3f} | {stats.mean(takers):+.3f} | "
              f"{avg_net:+.3f} | {sum(x > 0 for x in nets) / len(nets):.0%} | {usd:+,.2f} |")

    # verdict ----------------------------------------------------------------------------
    P("\n## Verdict\n")
    if best is None:
        P("Not enough data for a verdict.")
    else:
        avg_net, T, H, n, m, tk, usd = best
        P(f"- Best setting: threshold **{T:.2f}**, hold **{H} s**: {n:,} trades, mid move {m:+.3f} bp, "
          f"after spread {tk:+.3f} bp, **net {avg_net:+.3f} bp per trade** (${usd:+,.2f} total).")
        if avg_net > 0:
            P("- At least one setting is profitable after costs on this sample. Check it holds on a *different* "
              "day before trusting it - picking the best of 15 settings flatters the result.")
        elif m > 0:
            P("- The score does point the right way (positive mid move), but the edge is smaller than the cost of "
              "crossing the spread and paying commission. As built - taking liquidity - it loses money.")
        else:
            P("- The score shows no useful edge on this sample, even before costs.")
    hours = (t1 - t0) / 3600
    if hours < 4:
        P(f"- Caution: only {hours:.1f} h of data. Record several sessions, including the London/New York "
          "overlap (08:00-12:00 ET), before drawing conclusions.")
    P("- Samples overlap in time, so the correlations look more certain than they are.")
    return "\n".join(out) + "\n"


def main() -> int:
    paths = sys.argv[1:]
    if not paths:
        print(__doc__)
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")   # Windows consoles default to cp1252
    report = analyze(paths)
    dest = os.path.splitext(paths[0])[0] + "_report.md"
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(report)
    print(report)
    print(f"(saved to {dest})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
