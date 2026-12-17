"""All tunables in one place. Override from the CLI (see run.py)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

# Ten most option-liquid NASDAQ-100 names.
UNIVERSE = ["NVDA", "TSLA", "AAPL", "AMZN", "META", "MSFT", "GOOGL", "AVGO", "AMD", "NFLX"]

# IDEALPRO FX pairs that stream through the API with ibapi 9.81 (others need a newer ibapi:
# IB error 10285 "fractional size rules"). Real-time FX quotes + L2 depth are free on IBKR.
# USD.MXN is no longer traded by default: its ~1 bp spread cost more than half of the first
# 20-minute paper run's loss. It can still be requested with --symbols.
FX_UNIVERSE = ["USD.JPY", "EUR.JPY", "NZD.USD"]

# Never connect to these: they are IB's LIVE-trading ports.
LIVE_PORTS = {4001, 7496}


@dataclass
class Config:
    # ---- runtime ---------------------------------------------------------
    mode: str = "sim"                    # "sim" (synthetic feed) | "ib" (IBKR paper)
    asset: str = "options"               # "options" (NDX stock options) | "fx" (spot FX pairs)
    host: str = "127.0.0.1"
    ib_ports: tuple = (4002, 7497)       # Gateway paper, TWS paper
    client_id: int = 17
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    db_path: str = "data/trader.db"
    symbols: list = field(default_factory=lambda: list(UNIVERSE))
    tick_s: float = 0.1                  # engine loop period
    stale_s: float = 8.0                 # quote older than this is unusable
    allow_delayed: bool = False          # trade on 15-min delayed data? (almost never wise)
    enforce_session: bool = True         # only trade US regular hours (ET)

    # ---- option selection ------------------------------------------------
    min_dte: int = 2
    max_dte: int = 14
    strikes_each_side: int = 1           # ATM +/- N strikes are kept subscribed
    min_option_price: float = 0.30
    max_spread_pct: float = 0.06         # skip if (ask-bid)/mid is wider

    # ---- signal ----------------------------------------------------------
    depth_levels: int = 5
    depth_slots: int = 3                 # IB allows ~3 concurrent depth streams
    depth_rotate_s: float = 15.0
    entry_threshold: float = 0.55        # |score| needed to trigger
    confirm_ticks: int = 3               # consecutive ticks above threshold
    flip_threshold: float = 0.35         # exit when score flips this far against us

    # ---- execution -------------------------------------------------------
    quantity: int = 1                    # contracts per trade
    entry_aggression: float = 1.0        # 0 = mid, 1 = marketable at the ask
    entry_slippage_ticks: int = 1        # protection above the ask (fills at ask or better)
    entry_timeout_s: float = 2.5         # cancel unfilled entry after this
    exit_replace_s: float = 1.5          # re-price unfilled exit after this
    take_profit_pct: float = 0.04        # on premium, marked at the bid
    stop_loss_pct: float = 0.03
    max_hold_s: float = 25.0

    # ---- FX mode (asset="fx") --------------------------------------------
    # Trades the pair itself, long or short. Thresholds are in basis points of price
    # because a pip means different things on USD.JPY and NZD.USD.
    fx_quantity: int = 100_000           # base-currency units per trade (IDEALPRO min is ~25k)
    fx_take_profit_bps: float = 2.0      # marked at the price we could close at
    fx_stop_loss_bps: float = 1.5
    fx_max_spread_bps: float = 1.0       # skip if (ask-bid)/mid is wider
    fx_commission_bps: float = 0.2       # IBKR Pro FX ~0.2 bp of value, $2 minimum per order
    fx_commission_min: float = 2.0
    # Exits are sent marketable at once (market order), never as a passive limit that can rest.
    fx_exit_market_after: int = 2        # a TP limit that rests is re-priced once, then goes to market
    fx_exit_cancel_resend_s: float = 2.0 # re-send an unacknowledged cancel this often
    fx_exit_watchdog_s: float = 6.0      # warn when an exit has not filled this long after it was sent
    # Cost gate: only enter when the *expected* move (from recordings, by score bucket) beats
    # the round-trip cost (spread + commission) plus a margin. See scripts/build_cost_gate.py.
    fx_cost_gate: bool = False          # run.py turns it on for --mode ib (see --cost-gate)
    fx_gate_model: str = "data/models/cost_gate.json"
    fx_gate_margin_bps: float = 0.10
    fx_gate_min_samples: int = 30
    # After every entry attempt the engine records the mid move over these horizons (seconds),
    # filled or not, to test whether unfilled entries are the ones where the signal was right.
    probe_horizons_s: tuple = (5.0, 10.0, 25.0)

    # ---- risk ------------------------------------------------------------
    max_open_positions: int = 5
    max_daily_loss: float = 500.0        # USD; realized + unrealized + commissions
    max_entries_per_min: int = 20
    symbol_cooldown_s: float = 3.0
    no_entry_after_open_min: int = 5
    no_entry_before_close_min: int = 15

    # ---- sim only --------------------------------------------------------
    commission_per_contract: float = 0.65
    commission_min: float = 1.0
    sim_seed: int | None = None

    def public(self) -> dict:
        return asdict(self)
