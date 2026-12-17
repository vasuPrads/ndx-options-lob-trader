"""Post-mortem of one paper-trading run, from the trader's SQLite log.

    python scripts/analyze_run.py                 # latest run in data/trader.db
    python scripts/analyze_run.py --run 1797000000 --db data/trader.db

Answers: what was the P&L, how much went to commission and spread, which pairs / exit reasons /
directions / signal strengths made or lost money, and how many entries never filled.
Works for FX runs (price moves are measured in basis points of the pair).
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
QTY_DEFAULT = 100_000


def usd_notional(sym: str, qty: float, px: float, usdjpy: float | None) -> float:
    base, _, quote = sym.partition(".")
    if base == "USD":
        return qty
    if quote == "USD":
        return qty * px
    if quote == "JPY" and usdjpy:
        return qty * px / usdjpy
    return float(qty)


def bp_move(direction: int, entry: float, exit_: float) -> float:
    return direction * (exit_ / entry - 1.0) * 1e4 if entry > 0 else 0.0


def table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def money(x):
    return f"{x:+,.2f}"


def group(trades, key, usdjpy):
    g = defaultdict(list)
    for t in trades:
        g[key(t)].append(t)
    rows = []
    for k in sorted(g, key=lambda k: sum(t["net"] for t in g[k])):
        ts = g[k]
        wins = sum(t["net"] > 0 for t in ts)
        rows.append([k, len(ts), f"{wins}/{len(ts)}", money(sum(t["gross"] for t in ts)),
                     money(-sum(t["commission"] for t in ts)), money(sum(t["net"] for t in ts)),
                     f"{st.mean(t['move_bp'] for t in ts):+.2f}",
                     f"{st.mean(t['hold'] for t in ts):.0f}s"])
    return table(["", "Trades", "Wins", "Gross $", "Commission $", "Net $", "Avg fill-to-fill move (bp)", "Avg hold"], rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/trader.db")
    ap.add_argument("--run", type=int)
    ap.add_argument("--out")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    db = sqlite3.connect(a.db)
    db.row_factory = sqlite3.Row
    run = a.run or db.execute("SELECT MAX(run_id) FROM trades").fetchone()[0]
    if run is None:
        print("No trades in the database.")
        return 1
    trades = [dict(r) for r in db.execute("SELECT * FROM trades WHERE run_id=? ORDER BY entry_ts", (run,))]
    events = [dict(r) for r in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY ts", (run,))]
    equity = [dict(r) for r in db.execute("SELECT * FROM equity WHERE run_id=? ORDER BY ts", (run,))]
    if not trades:
        print(f"Run {run}: no completed trades.")
        return 1

    jpy = [t["entry_px"] for t in trades if t["symbol"] == "USD.JPY"]
    usdjpy = st.median(jpy) if jpy else None
    for t in trades:
        t["hold"] = max(0.0, t["exit_ts"] - t["entry_ts"])
        t["move_bp"] = bp_move(t["direction"], t["entry_px"], t["exit_px"])
        t["notional"] = usd_notional(t["symbol"], t["qty"], t["entry_px"], usdjpy)
        t["comm_bp"] = t["commission"] / t["notional"] * 1e4
        t["side"] = "long" if t["direction"] > 0 else "short"
        s = abs(t["signal"])
        t["strength"] = "0.30-0.40" if s < 0.4 else "0.40-0.55" if s < 0.55 else "0.55+"

    # spreads and unfilled entries from the event log
    spread_by_sym: dict = defaultdict(list)
    unfilled: dict = defaultdict(int)
    placed: dict = defaultdict(int)
    for e in events:
        m = re.search(r"ENTRY\s+(BUY|SELL)\s+(\S+) x[\d,]+ lmt \S+ \(score ([+-][\d.]+), spread ([\d.]+) bp\)", e["msg"])
        if m:
            placed[m.group(2)] += 1
            spread_by_sym[m.group(2)].append(float(m.group(4)))
        m = re.search(r"unfilled entry (\S+)", e["msg"])
        if m:
            unfilled[m.group(1)] += 1
    for t in trades:
        sp = spread_by_sym.get(t["symbol"])
        t["spread_bp"] = st.mean(sp) if sp else 0.0

    n = len(trades)
    gross = sum(t["gross"] for t in trades)
    comm = sum(t["commission"] for t in trades)
    net = sum(t["net"] for t in trades)
    wins = sum(t["net"] > 0 for t in trades)
    gross_wins = sum(t["gross"] > 0 for t in trades)
    t0, t1 = min(t["entry_ts"] for t in trades), max(t["exit_ts"] for t in trades)
    mins = max((t1 - t0) / 60, 1e-9)
    avg_move = st.mean(t["move_bp"] for t in trades)
    avg_spread = st.mean(t["spread_bp"] for t in trades)
    avg_comm_bp = st.mean(t["comm_bp"] for t in trades)

    peak, dd, cum = 0.0, 0.0, 0.0
    for t in sorted(trades, key=lambda t: t["exit_ts"]):
        cum += t["net"]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)

    L: list = []
    P = L.append
    P(f"# Paper run post-mortem (run {run})\n")
    P(f"{datetime.fromtimestamp(t0, ET):%Y-%m-%d %H:%M:%S} → {datetime.fromtimestamp(t1, ET):%H:%M:%S} ET "
      f"({mins:.1f} min of trading), {QTY_DEFAULT:,} base units per trade.\n")

    P("## 1. Result\n")
    P(table(["Round trips", "Trades/min", "Gross P&L", "Commission", "**Net P&L**", "Win rate (net)", "Win rate (before commission)", "Max drawdown"],
            [[n, f"{n / mins:.1f}", money(gross), money(-comm), f"**{money(net)}**", f"{wins}/{n} ({wins / n:.0%})",
              f"{gross_wins}/{n} ({gross_wins / n:.0%})", money(dd)]]))
    P(f"\nEntries placed: {sum(placed.values())}, filled round trips: {n}, "
      f"**unfilled (cancelled after 2.5 s): {sum(unfilled.values())}**.\n")

    P("## 2. Where the money went (average per round trip, in basis points)\n")
    P(table(["Fill-to-fill price move", "Spread crossed (entry quote spread)", "Commission", "Net"],
            [[f"{avg_move:+.2f} bp", f"≈ {avg_spread:.2f} bp", f"{avg_comm_bp:.2f} bp",
              f"{avg_move - avg_comm_bp:+.2f} bp"]]))
    P(f"\nEstimated move at the *mid* price, before paying the spread: about {avg_move + avg_spread:+.2f} bp. "
      f"The strategy has to beat spread + commission ≈ {avg_spread + avg_comm_bp:.2f} bp per round trip just to break even.\n")

    P("## 3. By pair\n")
    P(group(trades, lambda t: t["symbol"], usdjpy))
    P("\n## 4. By exit reason\n")
    P(group(trades, lambda t: t["reason"], usdjpy))
    P("\n## 5. By direction\n")
    P(group(trades, lambda t: t["side"], usdjpy))
    P("\n## 6. By signal strength at entry\n")
    P(group(trades, lambda t: t["strength"], usdjpy))

    sl = [t for t in trades if t["reason"] == "SL"]
    if sl:
        P("\n## 7. Stop-loss slippage\n")
        P(f"The stop is set at −1.5 bp. The {len(sl)} stopped-out trades lost on average "
          f"**{st.mean(t['move_bp'] for t in sl):+.2f} bp** fill-to-fill (worst {min(t['move_bp'] for t in sl):+.2f} bp), "
          "because the exit is checked every 0.1 s, then sent as a limit and re-priced, so price keeps moving while it fills.\n")

    # exits: how fast and how much slippage (needs the exits table; absent in older runs)
    try:
        ex = [dict(r) for r in db.execute("SELECT * FROM exits WHERE run_id=? ORDER BY trig_ts", (run,))]
    except sqlite3.OperationalError:
        ex = []
    if ex:
        P("\n## 7b. Exit speed and slippage\n")
        rows = []
        for r in sorted({e["reason"] for e in ex}):
            es = [e for e in ex if e["reason"] == r]
            rows.append([r, len(es), f"{st.mean(e['sent_ts'] - e['trig_ts'] for e in es):.2f}s",
                         f"{st.mean(e['fill_ts'] - e['sent_ts'] for e in es):.2f}s",
                         f"{max(e['fill_ts'] - e['trig_ts'] for e in es):.1f}s",
                         f"{st.mean(e['slip_bps'] for e in es):+.2f}", f"{st.mean(e['orders'] for e in es):.1f}",
                         f"{sum(e['market'] for e in es)}/{len(es)}"])
        P(table(["Exit reason", "n", "Trigger→order", "Order→fill", "Worst trigger→fill", "Avg slippage (bp, + = worse)", "Orders per exit", "Market"], rows))
        slow = [e for e in ex if e["fill_ts"] - e["trig_ts"] > 10]
        P(f"\nExits that took longer than 10 s from trigger to fill: **{len(slow)} of {len(ex)}**.\n")

    # entry probes: did price move our way after entries that filled vs entries that did not?
    try:
        pr = [dict(r) for r in db.execute("SELECT * FROM entry_probes WHERE run_id=?", (run,))]
    except sqlite3.OperationalError:
        pr = []
    if pr:
        P("\n## 7c. Price after each entry attempt (adverse-selection test)\n")
        P("Mid-price move in the signal's direction (bp) measured from the moment the entry was sent. "
          "If unfilled entries show a clearly better move than filled ones, the limit order is being left "
          "behind exactly when the signal is right.\n")
        rows = []
        for label, f in (("filled", 1), ("unfilled", 0)):
            g = [x for x in pr if x["filled"] == f]
            if not g:
                continue
            cells = [label, len(g)]
            for h in ("move_5", "move_10", "move_25"):
                v = [x[h] for x in g if x[h] is not None]
                cells.append(f"{st.mean(v):+.2f} (SE {st.pstdev(v) / max(len(v), 1) ** 0.5:.2f})" if v else "-")
            rows.append(cells)
        P(table(["Entries", "n", "After 5 s", "After 10 s", "After 25 s"], rows))
        P("")

    P("## 8. Every trade\n")
    rows = [[datetime.fromtimestamp(t["entry_ts"], ET).strftime("%H:%M:%S"), t["symbol"], t["side"],
             f"{t['signal']:+.2f}", f"{t['entry_px']:.5g}", f"{t['exit_px']:.5g}", t["reason"], f"{t['hold']:.0f}s",
             f"{t['move_bp']:+.2f}", money(t["gross"]), money(-t["commission"]), money(t["net"])] for t in trades]
    P(table(["Entry", "Pair", "Side", "Score", "In", "Out", "Exit", "Hold", "Move bp", "Gross $", "Comm $", "Net $"], rows))

    kills = [e["msg"] for e in events if "KILL" in e["msg"] or "daily loss" in e["msg"]]
    if kills:
        P("\nRisk events: " + "; ".join(sorted(set(kills))))
    report = "\n".join(L) + "\n"
    dest = a.out or os.path.join("data", "runs", f"run_{run}_report.md")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(report)
    print(report)
    print(f"(saved to {dest})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
