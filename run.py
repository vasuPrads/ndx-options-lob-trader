"""Launcher.

  python run.py                 # synthetic market (safe anywhere, any time)
  python run.py --mode ib       # IBKR PAPER session (Gateway 4002 or TWS 7497)
  python run.py --mode ib --port 4002 --allow-delayed
"""
import argparse
import logging
import sys

import uvicorn

from trader.config import LIVE_PORTS, UNIVERSE, Config
from trader.server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description="NDX options LOB paper trader")
    ap.add_argument("--mode", choices=["sim", "ib"], default="sim")
    ap.add_argument("--port", type=int, help="IB socket port (default: try 4002 then 7497)")
    ap.add_argument("--http-port", type=int, default=8000)
    ap.add_argument("--symbols", default=",".join(UNIVERSE), help="comma-separated tickers")
    ap.add_argument("--client-id", type=int, default=17)
    ap.add_argument("--allow-delayed", action="store_true", help="trade on delayed (15 min) data - not recommended")
    ap.add_argument("--ignore-hours", action="store_true", help="skip the US regular-hours session check")
    ap.add_argument("--max-entries-per-min", type=int, default=20)
    ap.add_argument("--max-open", type=int, default=5)
    ap.add_argument("--max-daily-loss", type=float, default=500.0)
    ap.add_argument("--quantity", type=int, default=1)
    ap.add_argument("--seed", type=int, help="sim random seed")
    a = ap.parse_args()

    if a.port in LIVE_PORTS:
        sys.exit(f"Port {a.port} is a LIVE port. This trader is paper-only.")

    cfg = Config(
        mode=a.mode, client_id=a.client_id, http_port=a.http_port,
        symbols=[s.strip().upper() for s in a.symbols.split(",") if s.strip()],
        allow_delayed=a.allow_delayed,
        enforce_session=(a.mode == "ib") and not a.ignore_hours,
        max_entries_per_min=a.max_entries_per_min, max_open_positions=a.max_open,
        max_daily_loss=a.max_daily_loss, quantity=a.quantity, sim_seed=a.seed,
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("ibapi").setLevel(logging.WARNING)  # the client logs every message at INFO
    print(f"\n  Dashboard: http://{cfg.http_host}:{cfg.http_port}   (mode: {cfg.mode})\n")
    uvicorn.run(create_app(cfg, a.port), host=cfg.http_host, port=cfg.http_port, log_level="warning")


if __name__ == "__main__":
    main()
