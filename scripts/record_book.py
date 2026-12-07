"""Record the order book and the engine's signal features to CSV.  Places NO orders.

Each row is one symbol at one moment: quote, L1 + L2 imbalance, microprice, momentum and
the same blended score the trader uses. `scripts/analyze_recording.py` then measures
whether the score actually predicts the next seconds of price movement, net of costs.

    # live IBKR paper feed, FX pairs, until Ctrl+C (or --hours)
    python scripts/record_book.py --asset fx

    # synthetic data on a virtual clock (for testing the analysis)
    python scripts/record_book.py --asset fx --mode sim --sim-seconds 3600

Depth is pinned (not rotated) to the first three symbols so every row from those symbols
has L2. Output goes to data/recordings/ (git-ignored).
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trader.config import FX_UNIVERSE, LIVE_PORTS, UNIVERSE, Config  # noqa: E402
from trader.features import SymbolFeatures, book_imbalance, l1_imbalance  # noqa: E402

FIELDS = ["ts", "sym", "bid", "ask", "bid_size", "ask_size", "mid", "spread_bps", "src",
          "l1_imb", "l2_imb", "levels", "imb_ema", "micro", "mom_bps", "score"]
log = logging.getLogger("recorder")


def row_for(sym, q, book, snap, now, levels):
    l2 = book_imbalance(book, levels) if book is not None and (book.bids or book.asks) else None
    return {
        "ts": f"{now:.3f}", "sym": sym, "bid": q.bid, "ask": q.ask,
        "bid_size": q.bid_size, "ask_size": q.ask_size, "mid": f"{q.mid:.8g}",
        "spread_bps": f"{q.spread / q.mid * 1e4:.4f}" if q.mid > 0 else "",
        "src": snap.src, "l1_imb": f"{l1_imbalance(q):.4f}",
        "l2_imb": "" if l2 is None else f"{l2:.4f}",
        "levels": min(len(book.bids), len(book.asks)) if book is not None else 0,
        "imb_ema": f"{snap.imb_ema:.4f}", "micro": f"{snap.micro:.4f}",
        "mom_bps": f"{snap.mom_bps:.4f}", "score": f"{snap.score:.4f}",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Record order book + signal features (no orders)")
    ap.add_argument("--mode", choices=["ib", "sim"], default="ib")
    ap.add_argument("--asset", choices=["fx", "options"], default="fx",
                    help="fx: IDEALPRO pairs; options: the underlying stocks the options trader watches")
    ap.add_argument("--symbols", help="comma-separated (default: the asset's universe)")
    ap.add_argument("--port", type=int, help="IB socket port (default 4002 then 7497)")
    ap.add_argument("--client-id", type=int, default=21)
    ap.add_argument("--hz", type=float, default=4.0, help="rows per second per symbol")
    ap.add_argument("--hours", type=float, help="stop after this many hours")
    ap.add_argument("--sim-seconds", type=int, help="sim only: generate this many seconds on a virtual clock")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--out", help="CSV path (default data/recordings/<asset>_<timestamp>.csv)")
    a = ap.parse_args()
    if a.port in LIVE_PORTS:
        sys.exit(f"Port {a.port} is a LIVE port. Paper only.")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("ibapi").setLevel(logging.WARNING)
    syms = [s.strip().upper() for s in (a.symbols or ",".join(FX_UNIVERSE if a.asset == "fx" else UNIVERSE)).split(",")
            if s.strip()]
    cfg = Config(mode=a.mode, asset=a.asset, symbols=syms, client_id=a.client_id, sim_seed=a.seed)
    out = a.out or os.path.join("data", "recordings", f"{a.asset}_{a.mode}_{datetime.now():%Y%m%d_%H%M%S}.csv")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    if a.mode == "sim":
        from trader.sim_gateway import SimGateway
        gw = SimGateway(cfg)
    else:
        from trader.ib_gateway import IBGateway
        gw = IBGateway(cfg, a.port)

    feats = {s: SymbolFeatures() for s in syms}
    depth_syms = syms[: cfg.depth_slots]
    virtual = a.mode == "sim" and a.sim_seconds
    now = time.time()
    end = now + (a.sim_seconds if virtual else (a.hours * 3600 if a.hours else float("inf")))
    if not virtual:
        gw.start()
    else:
        gw.step(now)
    gw.set_depth(depth_syms)

    rows = {s: 0 for s in syms}
    last_write = {s: 0.0 for s in syms}
    next_report, next_flush, reconnect_ts = now + 60, now + 1, 0.0
    period = 1.0 / a.hz
    log.info("recording %s (%s, depth on %s) -> %s", ",".join(syms), a.mode, ",".join(depth_syms), out)
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        try:
            while now < end:
                if virtual:
                    now += cfg.tick_s
                    gw.step(now)
                else:
                    time.sleep(cfg.tick_s)
                    now = time.time()
                    st = gw.status()
                    if not st.get("connected"):
                        if now - reconnect_ts > 15:
                            reconnect_ts = now
                            log.warning("not connected (%s) - reconnecting", st.get("message"))
                            gw.start()
                            gw.set_depth(depth_syms)
                        continue
                    if st.get("data_blocked") and now - reconnect_ts > 30:
                        reconnect_ts = now      # live login elsewhere took the data: ask again
                        gw.resubscribe()
                for s in syms:
                    q = gw.underlying.get(s)
                    if not q or not q.fresh(now, cfg.stale_s):
                        feats[s].reset()
                        continue
                    book = gw.books.get(s)
                    if book is not None and now - book.ts > 5:
                        book = None
                    snap = feats[s].update(q, book, now, cfg.depth_levels)
                    if now - last_write[s] >= period - 1e-9:
                        last_write[s] = now
                        w.writerow(row_for(s, q, book, snap, now, cfg.depth_levels))
                        rows[s] += 1
                if not virtual and now >= next_flush:
                    fh.flush()
                    next_flush = now + 1
                if not virtual and now >= next_report:
                    next_report = now + 60
                    blocked = " DATA BLOCKED (live login elsewhere)" if gw.status().get("data_blocked") else ""
                    log.info("rows so far: %s%s", rows, blocked)
        except KeyboardInterrupt:
            log.info("stopped by user")
        finally:
            if not virtual:
                gw.stop()
    log.info("done: %s rows -> %s", sum(rows.values()), out)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
