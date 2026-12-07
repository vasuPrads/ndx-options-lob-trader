"""Synthetic market for developing / demoing the engine when markets are closed.

The sim is deliberately *rigged*: book pressure leads price, so the strategy has an
edge to find. That exercises every code path (signals, entries, exits, fills, UI) but
its P&L says NOTHING about real performance.
"""
from __future__ import annotations

import itertools
import math
import queue
import random
import threading
import time
from datetime import date, datetime, timedelta

from .models import Book, FxSpec, Gateway, OptionSpec, OrderEvent, OrderReq, Quote, price_decimals

START_PX = {"NVDA": 180.0, "TSLA": 400.0, "AAPL": 270.0, "AMZN": 230.0, "META": 600.0,
            "MSFT": 490.0, "GOOGL": 300.0, "AVGO": 340.0, "AMD": 220.0, "NFLX": 1100.0,
            "USD.JPY": 160.35, "EUR.JPY": 174.33, "NZD.USD": 0.5400, "USD.MXN": 19.83,
            "EUR.USD": 1.0870, "GBP.USD": 1.2700, "AUD.USD": 0.6500, "USD.CAD": 1.3800, "USD.CHF": 0.8900}


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S: float, K: float, T: float, r: float, sig: float, right: str) -> float:
    T = max(T, 1e-6)
    d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    if right == "C":
        return S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1)


def strike_step(px: float) -> float:
    return 0.5 if px < 25 else 1.0 if px < 50 else 2.5 if px < 200 else 5.0 if px < 500 else 10.0


class _Sym:
    def __init__(self, px: float, rng: random.Random, fx: bool = False, dp: int = 2):
        self.fx, self.dp = fx, dp
        self.px = px
        self.close = px
        self.pressure = 0.0
        self.target = 0.0
        self.until = 0.0
        self.rng = rng


class SimGateway(Gateway):
    def __init__(self, cfg):
        self.cfg = cfg
        self.rng = random.Random(cfg.sim_seed)
        self.underlying: dict = {}
        self.options: dict = {}
        self.books: dict = {}
        self.events: queue.Queue = queue.Queue()
        self.depth_available = True
        self.fx = getattr(cfg, "asset", "options") == "fx"
        self._sym = {s: _Sym(START_PX.get(s, 1.0 if self.fx else 100.0), self.rng, self.fx, price_decimals(s))
                     for s in cfg.symbols}
        self._subs: dict = {}      # key -> OptionSpec
        self._depth: set = set()
        self._orders: dict = {}
        self._oid = itertools.count(1)
        self._lock = threading.RLock()
        self._last = 0.0
        self._thread: threading.Thread | None = None
        self._run = False

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self._thread:
            return
        self._run = True
        self.step(time.time())  # populate quotes immediately
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sim-feed")
        self._thread.start()

    def stop(self) -> None:
        self._run = False

    def _loop(self) -> None:
        while self._run:
            self.step(time.time())
            time.sleep(0.1)

    def status(self) -> dict:
        return {"connected": True, "kind": "sim", "accounts": ["SIM"], "port": None,
                "delayed": False, "depth": True, "message": "synthetic feed"}

    def account_info(self) -> dict:
        return {}

    # ---- contracts / subscriptions ----------------------------------------
    def resolve_options(self, symbol: str, spot: float) -> list:
        cfg = self.cfg
        today = date.today()
        expiry = None
        for d in range(cfg.min_dte, 45):
            cand = today + timedelta(days=d)
            if cand.weekday() == 4:  # Friday
                expiry = cand
                break
        if expiry is None:
            return []
        step = strike_step(spot)
        atm = round(spot / step) * step
        out = []
        for i in range(-cfg.strikes_each_side, cfg.strikes_each_side + 1):
            k = round(atm + i * step, 2)
            for right in ("C", "P"):
                exp = expiry.strftime("%Y%m%d")
                out.append(OptionSpec(symbol, right, exp, k, con_id=abs(hash((symbol, exp, k, right))) % 10**9))
        return out

    def resolve_fx(self, symbol: str) -> FxSpec:
        tick = 0.005 if symbol.endswith(".JPY") else 0.00005
        return FxSpec(symbol, con_id=abs(hash(symbol)) % 10**8, min_tick=tick)

    def _usd_per(self, ccy: str) -> float:
        if ccy == "USD":
            return 1.0
        q = self.underlying.get(f"USD.{ccy}")
        if q and q.valid:
            return 1.0 / q.mid
        q = self.underlying.get(f"{ccy}.USD")
        return q.mid if q and q.valid else 1.0

    def subscribe_option(self, spec: OptionSpec) -> None:
        with self._lock:
            self._subs[spec.key] = spec

    def unsubscribe_option(self, spec: OptionSpec) -> None:
        with self._lock:
            self._subs.pop(spec.key, None)
            self.options.pop(spec.key, None)

    def set_depth(self, symbols: list) -> None:
        with self._lock:
            self._depth = set(symbols[: self.cfg.depth_slots])
            for s in list(self.books):
                if s not in self._depth:
                    self.books.pop(s, None)

    # ---- orders ------------------------------------------------------------
    def next_oid(self) -> int:
        return next(self._oid)

    def place(self, req: OrderReq) -> None:
        with self._lock:
            self._orders[req.oid] = {"req": req, "ready": self._last + self.rng.uniform(0.15, 0.35), "acked": False}

    def cancel(self, oid: int) -> None:
        with self._lock:
            if self._orders.pop(oid, None) is not None:
                self.events.put(OrderEvent("status", oid, status="Cancelled"))

    # ---- simulation step ---------------------------------------------------
    def step(self, now: float) -> None:
        with self._lock:
            dt = min(max(now - self._last, 0.0), 1.0) if self._last else 0.1
            self._last = now
            for sym, s in self._sym.items():
                self._advance(sym, s, dt, now)
            self._quote_options(now)
            self._match(now)

    def _advance(self, sym: str, s: _Sym, dt: float, now: float) -> None:
        rng = s.rng
        if now >= s.until:
            s.target = rng.choice([-1, -0.8, -0.4, 0, 0, 0.4, 0.8, 1]) * rng.uniform(0.7, 1.0)
            s.until = now + rng.uniform(4, 14)
        s.pressure += (s.target - s.pressure) * min(1.0, 2.5 * dt) + rng.gauss(0, 0.04)
        s.pressure = max(-1.0, min(1.0, s.pressure))
        if s.fx:   # FX moves in fractions of a basis point per second
            drift, vol, spread_frac, base = 0.00003 * s.pressure, 0.00002, 0.00003, 2_000_000.0
        else:      # pressure leads price
            drift, vol, spread_frac, base = 0.0005 * s.pressure, 0.00025, 0.00005, 300.0
        s.px *= 1.0 + drift * dt + rng.gauss(0, vol * math.sqrt(max(dt, 1e-3)))
        unit = 10.0 ** -s.dp
        spread = max(unit, round(s.px * spread_frac, s.dp))
        bid = round(s.px - spread / 2, s.dp)
        ask = round(bid + spread, s.dp)
        imb = max(-0.95, min(0.95, s.pressure + rng.gauss(0, 0.2)))
        bsz = max(10.0, base * (1 + imb) * rng.uniform(0.8, 1.2))
        asz = max(10.0, base * (1 - imb) * rng.uniform(0.8, 1.2))
        self.underlying[sym] = Quote(bid, ask, round(bsz), round(asz), round((bid + ask) / 2, s.dp + 1), s.close, now)
        if sym in self._depth:
            bids, asks = [], []
            for i in range(self.cfg.depth_levels + 2):
                lvl = max(10.0, base * (1 + imb * 0.9) * rng.uniform(0.6, 1.4) * (1 + 0.1 * i))
                lvl2 = max(10.0, base * (1 - imb * 0.9) * rng.uniform(0.6, 1.4) * (1 + 0.1 * i))
                bids.append((round(bid - i * spread, s.dp), round(lvl)))
                asks.append((round(ask + i * spread, s.dp), round(lvl2)))
            self.books[sym] = Book(bids, asks, now)

    def _quote_options(self, now: float) -> None:
        for key, spec in self._subs.items():
            u = self.underlying.get(spec.symbol)
            if not u or not u.valid:
                continue
            exp = datetime.strptime(spec.expiry, "%Y%m%d") + timedelta(hours=16)
            T = max((exp - datetime.fromtimestamp(now)).total_seconds() / (365 * 86400), 1 / 365)
            mid = max(bs_price(u.mid, spec.strike, T, 0.04, 0.45, spec.right), 0.02)
            half = max(0.01, 0.012 * mid)
            bid = max(0.01, round(mid - half, 2))
            ask = round(max(mid + half, bid + 0.01), 2)
            self.options[key] = Quote(bid, ask, 50, 50, round(mid, 2), 0.0, now)

    def _match(self, now: float) -> None:
        for oid, o in list(self._orders.items()):
            if now < o["ready"]:
                continue
            req: OrderReq = o["req"]
            if not o["acked"]:
                o["acked"] = True
                self.events.put(OrderEvent("status", oid, status="Submitted"))
            fx = isinstance(req.spec, FxSpec)
            q = self.underlying.get(req.spec.symbol) if fx else self.options.get(req.spec.key)
            if not q or not q.valid:
                continue
            if req.action == "BUY":
                px = q.ask if (req.limit is None or req.limit >= q.ask - 1e-9) else None
            else:
                px = q.bid if (req.limit is None or req.limit <= q.bid + 1e-9) else None
            if px is None:
                continue
            del self._orders[oid]
            if fx:
                usd_value = req.qty * self._usd_per(req.spec.base)
                comm = max(self.cfg.fx_commission_min, self.cfg.fx_commission_bps * 1e-4 * usd_value)
            else:
                comm = max(self.cfg.commission_min, self.cfg.commission_per_contract * req.qty)
            self.events.put(OrderEvent("fill", oid, qty=req.qty, price=px))
            self.events.put(OrderEvent("commission", oid, commission=comm))
            self.events.put(OrderEvent("status", oid, status="Filled", qty=req.qty, price=px))
