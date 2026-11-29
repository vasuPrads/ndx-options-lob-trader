"""All tunables in one place. Override from the CLI (see run.py)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

# Ten most option-liquid NASDAQ-100 names.
UNIVERSE = ["NVDA", "TSLA", "AAPL", "AMZN", "META", "MSFT", "GOOGL", "AVGO", "AMD", "NFLX"]

# Never connect to these: they are IB's LIVE-trading ports.
LIVE_PORTS = {4001, 7496}


@dataclass
class Config:
    # ---- runtime ---------------------------------------------------------
    mode: str = "sim"                    # "sim" (synthetic feed) | "ib" (IBKR paper)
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
