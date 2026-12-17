"""Offline experiments on recorded order books: can anything beat the trading costs? (no orders)

    python scripts/experiment_signal.py                       # all data/recordings/fx_ib_*.csv
    python scripts/experiment_signal.py a.csv b.csv --hold 25

Three ideas are tested, each fitted on the FIRST 60 % of the recorded time and judged on the LAST 40 %,
so nothing is graded on data it was tuned on:

  A. Cost gate   enter only when the expected move (learned on the training part) beats spread +
                 commission + margin.
  B. Refit score least-squares (ridge) weights for imbalance, microprice, momentum, L1 imbalance and a
                 new order-flow-imbalance feature (changes in best-bid/ask size), against the future
                 mid move; then trade the strongest predictions.
  C. Volatility  only trade when the last 60 s price range is high (moves scale with volatility, costs
                 do not).

Every simulated trade crosses the spread in and out at the recorded bid/ask and pays IB's FX
commission. A variant only counts as a candidate if it has >= 30 trades on the test part, a positive
average net result AND a t-statistic of at least 2. Pure Python, no packages needed.
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import statistics as st
import sys
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from analyze_recording import forward_index, in_rollover, load, pearson, usd_notional  # noqa: E402
from build_cost_gate import bucket_stats, directional_moves  # noqa: E402
from trader.costgate import CostGate, round_trip_commission_bps  # noqa: E402

ET = ZoneInfo("America/New_York")
MARGIN_BPS = 0.10
MIN_TRADES = 30
FEATS = ["imb_ema", "micro", "mom_t", "l1_imb", "ofi"]


# ---------------------------------------------------------------- features
def prepare(data):
    """Add order-flow imbalance, tanh momentum and 60-s range (bp) to every row."""
    for rows in data.values():
        prev, ema = None, 0.0
        win: deque = deque()
        for r in rows:
            if prev is not None:
                eb = (r["bs"] if r["bid"] >= prev["bid"] else 0.0) - (prev["bs"] if r["bid"] <= prev["bid"] else 0.0)
                ea = (r["as"] if r["ask"] <= prev["ask"] else 0.0) - (prev["as"] if r["ask"] >= prev["ask"] else 0.0)
                e = (eb - ea) / max(r["bs"] + r["as"], 1.0)
                e = max(-1.0, min(1.0, e))
            else:
                e = 0.0
            ema = 0.15 * e + 0.85 * ema
            r["ofi"] = ema
            r["mom_t"] = math.tanh((r["mom_bps"] or 0.0) / 2.0)
            r["imb_ema"] = r["imb_ema"] if r["imb_ema"] is not None else 0.0
            r["micro"] = r["micro"] if r["micro"] is not None else 0.0
            r["l1_imb"] = r["l1_imb"] if r["l1_imb"] is not None else 0.0
            win.append((r["ts"], r["mid"]))
            while win and win[0][0] < r["ts"] - 60:
                win.popleft()
            lo = min(m for _, m in win)
            hi = max(m for _, m in win)
            r["range60"] = (hi - lo) / r["mid"] * 1e4 if len(win) > 20 else None
            prev = r


# ---------------------------------------------------------------- trade simulator
def simulate(data, notional, pick, hold, t_lo, t_hi):
    """Non-overlapping taker trades per symbol. pick(sym, row) -> +1 / -1 / 0. Returns net results."""
    out = []
    for sym, rows in data.items():
        fi = forward_index(rows, hold)
        i, n = 0, len(rows)
        while i < n:
            r = rows[i]
            j = fi[i]
            if not (t_lo <= r["ts"] < t_hi) or j is None or in_rollover(r["ts"]):
                i += 1
                continue
            d = pick(sym, r)
            if not d:
                i += 1
                continue
            x = rows[j]
            entry = r["ask"] if d > 0 else r["bid"]
            exit_ = x["bid"] if d > 0 else x["ask"]
            gross = d * (exit_ / entry - 1.0) * 1e4
            comm = round_trip_commission_bps(notional[sym])
            out.append({"sym": sym, "gross": gross, "comm": comm, "net": gross - comm,
                        "usd": (gross - comm) / 1e4 * notional[sym], "ts": r["ts"]})
            i = j + 1                                  # one position at a time per pair
    return out


def summary(trades):
    n = len(trades)
    if n == 0:
        return {"n": 0, "net": 0.0, "gross": 0.0, "usd": 0.0, "win": 0.0, "t": 0.0}
    nets = [t["net"] for t in trades]
    mean = sum(nets) / n
    sd = st.pstdev(nets) if n > 1 else 0.0
    return {"n": n, "net": mean, "gross": sum(t["gross"] for t in trades) / n, "usd": sum(t["usd"] for t in trades),
            "win": sum(x > 0 for x in nets) / n, "t": mean / (sd / math.sqrt(n)) if sd > 0 else 0.0}


def fmt(s):
    if s["n"] == 0:
        return "no trades"
    return (f"{s['n']} trades, gross {s['gross']:+.2f} bp, net {s['net']:+.2f} bp/trade "
            f"(t={s['t']:+.1f}), win {s['win']:.0%}, ${s['usd']:+,.0f}")


def candidate(s):
    return s["n"] >= MIN_TRADES and s["net"] > 0 and s["t"] >= 2.0


# ---------------------------------------------------------------- ridge regression (pure Python)
def ridge(X, y, lam):
    k = len(X[0])
    A = [[sum(r[i] * r[j] for r in X) + (lam if i == j else 0.0) for j in range(k)] for i in range(k)]
    b = [sum(r[i] * yy for r, yy in zip(X, y)) for i in range(k)]
    for c in range(k):                                     # Gauss-Jordan
        piv = max(range(c, k), key=lambda r: abs(A[r][c]))
        A[c], A[piv], b[c], b[piv] = A[piv], A[c], b[piv], b[c]
        d = A[c][c] or 1e-12
        A[c] = [v / d for v in A[c]]
        b[c] /= d
        for r in range(k):
            if r != c and A[r][c]:
                f = A[r][c]
                A[r] = [a - f * v for a, v in zip(A[r], A[c])]
                b[r] -= f * b[c]
    return b


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("recordings", nargs="*")
    ap.add_argument("--hold", type=float, default=25.0, help="seconds each simulated trade is held")
    ap.add_argument("--threshold", type=float, default=0.30)
    ap.add_argument("--out", default="data/recordings/experiment_report.md")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    paths = a.recordings or sorted(glob.glob("data/recordings/fx_ib_*.csv"))
    if not paths:
        print("No recordings. Start one with: python scripts/record_book.py --asset fx --hours 20")
        return 1
    data = load(paths)
    prepare(data)
    notional = {s: usd_notional(s, data) for s in data}
    ts_all = [r["ts"] for rows in data.values() for r in rows if not in_rollover(r["ts"])]
    t0, t1 = min(ts_all), max(ts_all)
    split = t0 + 0.6 * (t1 - t0)
    H = a.hold
    L: list = []
    P = L.append

    def tr(ts):
        return datetime.fromtimestamp(ts, ET).strftime("%a %m-%d %H:%M")

    P("# Offline signal experiments\n")
    P(f"Recordings: {', '.join(os.path.basename(p) for p in paths)}")
    P(f"Usable time (rollover excluded): {tr(t0)} -> {tr(t1)} ET, **{(t1 - t0) / 60:.0f} minutes**; "
      f"train = first 60 % (to {tr(split)}), test = last 40 %. Hold {H:g} s. Rows: "
      + ", ".join(f"{s} {len(r):,}" for s, r in data.items()) + ".")
    if (t1 - t0) < 4 * 3600:
        P("\n> **Warning: less than 4 hours of data, probably one quiet window.** Treat every number below as a "
          "smoke test of the method, not evidence. Record the 8 am - 12 pm ET overlap on several days first.")
    P("")
    cands = []

    # ------------------------------------------------ A. cost gate
    P("## A. Cost gate\n")
    train = {s: [r for r in rows if r["ts"] < split] for s, rows in data.items()}
    model = {"horizon_s": H, "buckets": {s: bucket_stats(directional_moves(rows, H), H) for s, rows in train.items()}}
    gate = CostGate(model)
    P("Model learned on the training part only (expected move in the signal's direction, bp, mean ± SE, n = non-overlapping):\n")
    P("| Pair | |score| bucket | n | expected move | cost (spread + commission + margin) |")
    P("|---|---|---|---|---|")
    for s, rows in model["buckets"].items():
        sp = st.median(r["spread_bps"] for r in data[s])
        cost = sp + round_trip_commission_bps(notional[s]) + MARGIN_BPS
        for r in rows:
            if r["n"]:
                P(f"| {s} | {r['lo']:.2f}-{min(r['hi'], 1.0):.2f} | {r['n']} | {r['mean_bps']:+.3f} ± {r['se_bps']:.3f} | {cost:.2f} bp |")

    def base_pick(sym, r):
        return (1 if r["score"] > 0 else -1) if r["score"] is not None and abs(r["score"]) >= a.threshold else 0

    def gate_pick(sym, r):
        d = base_pick(sym, r)
        if not d:
            return 0
        ok = gate.check(sym, r["score"], r["spread_bps"], round_trip_commission_bps(notional[sym]), MARGIN_BPS, 10).ok
        return d if ok else 0

    b = summary(simulate(data, notional, base_pick, H, split, 1e18))
    g = summary(simulate(data, notional, gate_pick, H, split, 1e18))
    P(f"\n- Test part, threshold {a.threshold:g}, no gate: {fmt(b)}")
    P(f"- Test part, same signals through the gate: {fmt(g)}")
    if candidate(g):
        cands.append(("A cost gate", g))
    elif g["n"] == 0:
        P("- The gate refused every signal, which is what it should do when no bucket beats the cost.")
    P("")

    # ------------------------------------------------ B. refit with order-flow imbalance
    P("## B. Refit the score (ridge regression, with order-flow imbalance)\n")
    for h in (10.0, 25.0):
        X_tr, y_tr, X_te, y_te, sc_te = [], [], [], [], []
        for s, rows in data.items():
            fi = forward_index(rows, h)
            for r, j in zip(rows, fi):
                if j is None or in_rollover(r["ts"]) or r["score"] is None:
                    continue
                y = (rows[j]["mid"] / r["mid"] - 1.0) * 1e4
                x = [r[f] for f in FEATS]
                if r["ts"] < split:
                    X_tr.append(x)
                    y_tr.append(y)
                else:
                    X_te.append(x)
                    y_te.append(y)
                    sc_te.append(r["score"])
        if len(X_tr) < 200 or len(X_te) < 100:
            P(f"- {h:g} s: not enough data to fit ({len(X_tr)} train / {len(X_te)} test rows).")
            continue
        mu = [sum(c) / len(c) for c in zip(*X_tr)]
        sd = [st.pstdev(c) or 1.0 for c in zip(*X_tr)]
        Z = lambda X: [[(v - m) / s_ for v, m, s_ in zip(x, mu, sd)] for x in X]  # noqa: E731
        ym = sum(y_tr) / len(y_tr)
        w = ridge(Z(X_tr), [v - ym for v in y_tr], lam=len(X_tr) * 0.05)
        pred_te = [sum(wi * zi for wi, zi in zip(w, z)) for z in Z(X_te)]
        pred_tr = [sum(wi * zi for wi, zi in zip(w, z)) for z in Z(X_tr)]
        c_fit, c_old = pearson(pred_te, y_te), pearson(sc_te, y_te)
        P(f"**Horizon {h:g} s** ({len(X_tr):,} train rows, {len(X_te):,} test rows)")
        P("- Fitted weights (bp of future move per 1 SD of feature): "
          + ", ".join(f"{f} {wi:+.3f}" for f, wi in zip(FEATS, w)))
        P(f"- Out-of-sample correlation with the future move: **refit {c_fit:+.3f}** vs current score {c_old:+.3f}"
          if c_fit is not None and c_old is not None else "- correlation not computable")
        if h == H or abs(h - H) < 1e-9:
            wmap = dict(zip(FEATS, w))

            def make_pick(thr):
                def pick(sym, r):
                    z = sum(wmap[f] * (r[f] - mu[i]) / sd[i] for i, f in enumerate(FEATS))
                    return (1 if z > 0 else -1) if abs(z) >= thr else 0
                return pick
            absp = sorted(abs(p) for p in pred_tr)
            for q in (0.90, 0.95, 0.99):
                thr = absp[int(q * (len(absp) - 1))]
                s_ = summary(simulate(data, notional, make_pick(thr), H, split, 1e18))
                P(f"- Trade the top {int(round((1 - q) * 100))} % strongest predictions (|pred| >= {thr:.3f} bp): {fmt(s_)}")
                if candidate(s_):
                    cands.append((f"B refit, top {int(round((1 - q) * 100))} %", s_))
        P("")
    if not any(h == H for h in (10.0, 25.0)):
        P(f"(Trading test skipped: --hold {H:g} is not one of the fitted horizons 10 / 25.)\n")

    # ------------------------------------------------ C. volatility filter
    P("## C. Volatility filter (trade only when the last 60 s range is large)\n")
    cut = {}
    for s, rows in train.items():
        v = sorted(r["range60"] for r in rows if r["range60"] is not None and not in_rollover(r["ts"]))
        if len(v) > 50:
            cut[s] = (v[len(v) // 3], v[2 * len(v) // 3])
    P("Cut-offs (60-s range, bp): " + ", ".join(f"{s} {lo:.2f}/{hi:.2f}" for s, (lo, hi) in cut.items()) + "\n")
    for name, pred in (("low third", lambda s, v: v < cut[s][0]),
                       ("middle third", lambda s, v: cut[s][0] <= v < cut[s][1]),
                       ("high third", lambda s, v: v >= cut[s][1])):
        def vp(sym, r, pred=pred):
            if sym not in cut or r["range60"] is None:
                return 0
            return base_pick(sym, r) if pred(sym, r["range60"]) else 0
        s_ = summary(simulate(data, notional, vp, H, split, 1e18))
        P(f"- {name}: {fmt(s_)}")
        if candidate(s_):
            cands.append((f"C volatility {name}", s_))
    P("")

    # ------------------------------------------------ verdict
    P("## Verdict\n")
    if cands:
        P("Candidates that passed (>= 30 test trades, positive net, t >= 2) - confirm on fresh data before trusting them:\n")
        for name, s_ in cands:
            P(f"- **{name}**: {fmt(s_)}")
    else:
        P("**No variant has a statistically convincing positive net edge on the test part.** "
          "Nothing here justifies more live trading yet.")
    P("\nCaveat: with a short recording the test part is small, so a rejection is weak evidence and a "
      "pass would be too. The decision rule matters more than today's numbers: re-run this on several full "
      "sessions and only go live with something that passes on data it has never seen.")
    report = "\n".join(L) + "\n"
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        fh.write(report)
    print(report)
    print(f"(saved to {a.out})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
