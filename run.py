"""Launcher.

  python run.py                 # synthetic market (safe anywhere, any time)
  python run.py --mode ib       # IBKR PAPER session (Gateway 4002 or TWS 7497)
  python run.py --asset fx --mode ib   # spot FX pairs on IDEALPRO (free real-time data + L2)
  python run.py --mode ib --port 4002 --allow-delayed
"""
import argparse
import logging
import sys

import uvicorn

from trader.config import FX_UNIVERSE, LIVE_PORTS, UNIVERSE, Config
from trader.server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description="LOB paper trader: NDX options or spot FX")
    ap.add_argument("--mode", choices=["sim", "ib"], default="sim")
    ap.add_argument("--asset", choices=["options", "fx"], default="options",
                    help="options = NASDAQ-100 stock options; fx = IDEALPRO currency pairs")
    ap.add_argument("--port", type=int, help="IB socket port (default: try 4002 then 7497)")
    ap.add_argument("--http-port", type=int, default=8000)
    ap.add_argument("--symbols", help="comma-separated tickers or pairs (default: per asset)")
    ap.add_argument("--client-id", type=int, help="IB API client id (default 17 options, 19 fx)")
    ap.add_argument("--allow-delayed", action="store_true", help="trade on delayed (15 min) data - not recommended")
    ap.add_argument("--ignore-hours", action="store_true", help="skip the US regular-hours session check")
    ap.add_argument("--max-entries-per-min", type=int, default=20)
    ap.add_argument("--max-open", type=int, default=5)
    ap.add_argument("--max-daily-loss", type=float, default=500.0)
    ap.add_argument("--quantity", type=int, default=1, help="option contracts per trade")
    ap.add_argument("--fx-quantity", type=int, default=100_000, help="FX base-currency units per trade")
    ap.add_argument("--entry-threshold", type=float, default=0.55,
                    help="|signal score| needed (for 3 ticks) to enter; lower = more, noisier trades")
    ap.add_argument("--cost-gate", choices=["auto", "on", "off"], default="auto",
                    help="FX only: enter only when the recorded expected move beats spread + commission "
                         "(auto = on for --mode ib, off for the rigged simulation)")
    ap.add_argument("--gate-model", default="data/models/cost_gate.json",
                    help="model built by scripts/build_cost_gate.py")
    ap.add_argument("--gate-margin-bps", type=float, default=0.10, help="extra edge required over cost, in bp")
    ap.add_argument("--seed", type=int, help="sim random seed")
    a = ap.parse_args()

    if not 0.0 < a.entry_threshold < 1.0:
        sys.exit("--entry-threshold must be between 0 and 1")
    if a.port in LIVE_PORTS:
        sys.exit(f"Port {a.port} is a LIVE port. This trader is paper-only.")

    symbols = a.symbols or ",".join(FX_UNIVERSE if a.asset == "fx" else UNIVERSE)
    cfg = Config(
        mode=a.mode, asset=a.asset, http_port=a.http_port,
        client_id=a.client_id or (19 if a.asset == "fx" else 17),
        symbols=[s.strip().upper() for s in symbols.split(",") if s.strip()],
        allow_delayed=a.allow_delayed,
        enforce_session=(a.mode == "ib") and not a.ignore_hours,
        max_entries_per_min=a.max_entries_per_min, max_open_positions=a.max_open,
        max_daily_loss=a.max_daily_loss, entry_threshold=a.entry_threshold, quantity=a.quantity, fx_quantity=a.fx_quantity, sim_seed=a.seed,
        fx_cost_gate=(a.cost_gate == "on") or (a.cost_gate == "auto" and a.mode == "ib"),
        fx_gate_model=a.gate_model, fx_gate_margin_bps=a.gate_margin_bps,
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("ibapi").setLevel(logging.WARNING)  # the client logs every message at INFO
    print(f"\n  Dashboard: http://{cfg.http_host}:{cfg.http_port}   (mode: {cfg.mode}, asset: {cfg.asset})\n")
    uvicorn.run(create_app(cfg, a.port), host=cfg.http_host, port=cfg.http_port, log_level="warning")


if __name__ == "__main__":
    main()
