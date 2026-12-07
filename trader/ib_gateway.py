"""Interactive Brokers gateway (TWS API via `ibapi`) - PAPER ONLY.

Safety: refuses LIVE ports (4001/7496) and refuses to run unless every account on the
session is a paper account (DU...).

Threading: ibapi calls the `_Wrapper` callbacks on its own reader thread. Callbacks only
update plain dicts / the events queue; the engine reads them from its own loop.
"""
from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from datetime import date, datetime

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.wrapper import EWrapper

from .config import LIVE_PORTS
from .models import Book, FxSpec, Gateway, OptionSpec, OrderEvent, OrderReq, Quote

log = logging.getLogger("ib")

# Informational messages IB sends on a healthy connection.
BENIGN = {2104, 2106, 2107, 2108, 2119, 2158, 2176, 10167}  # 2176: old ibapi lacks fractional sizes
DEPTH_ERRORS = {309, 310, 316, 317, 10092, 10090, 10089, 354}
PRICE_TICKS = {1: "bid", 66: "bid", 2: "ask", 67: "ask", 4: "last", 68: "last", 9: "close", 75: "close"}
SIZE_TICKS = {0: "bid_size", 69: "bid_size", 3: "ask_size", 70: "ask_size"}
DELAYED_TICKS = {66, 67, 68, 69, 70, 75}


class _Req:
    def __init__(self):
        self.ev = threading.Event()
        self.data: list = []
        self.err: tuple | None = None


class _Wrapper(EWrapper, EClient):
    """Thin callback shim; all logic lives in IBGateway."""

    def __init__(self, gw: "IBGateway"):
        EClient.__init__(self, self)
        self.gw = gw

    def nextValidId(self, orderId):
        self.gw._on_next_id(orderId)

    def managedAccounts(self, accountsList):
        self.gw._on_accounts(accountsList)

    def connectionClosed(self):
        self.gw._on_closed()

    def error(self, reqId, *args):
        # old: (reqId, code, msg[, json]); new: (reqId, errorTime, code, msg[, json])
        if len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
            code, msg = args[1], args[2]
        else:
            code, msg = args[0], (args[1] if len(args) > 1 else "")
        self.gw._on_error(reqId, code, str(msg))

    def tickPrice(self, reqId, tickType, price, attrib):
        self.gw._on_tick(reqId, tickType, float(price), price=True)

    def tickSize(self, reqId, tickType, size):
        self.gw._on_tick(reqId, tickType, float(size), price=False)

    def updateMktDepth(self, reqId, position, operation, side, price, size):
        self.gw._on_depth(reqId, position, operation, side, float(price), float(size))

    def updateMktDepthL2(self, reqId, position, marketMaker, operation, side, price, size, *rest):
        self.gw._on_depth(reqId, position, operation, side, float(price), float(size))

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, *rest):
        self.gw._on_order_status(orderId, status, float(filled), float(remaining), float(avgFillPrice))

    def execDetails(self, reqId, contract, execution):
        self.gw._on_exec(execution)

    def commissionReport(self, commissionReport):
        self.gw._on_commission(commissionReport)

    def accountSummary(self, reqId, account, tag, value, currency):
        try:
            self.gw._acct[tag] = float(value)
        except ValueError:
            pass

    def contractDetails(self, reqId, contractDetails):
        r = self.gw._reqs.get(reqId)
        if r:
            r.data.append(contractDetails)

    def contractDetailsEnd(self, reqId):
        r = self.gw._reqs.get(reqId)
        if r:
            r.ev.set()

    def securityDefinitionOptionParameter(self, reqId, exchange, underlyingConId, tradingClass,
                                          multiplier, expirations, strikes):
        r = self.gw._reqs.get(reqId)
        if r:
            r.data.append((exchange, tradingClass, set(expirations), set(strikes)))

    def securityDefinitionOptionParameterEnd(self, reqId):
        r = self.gw._reqs.get(reqId)
        if r:
            r.ev.set()


class IBGateway(Gateway):
    def __init__(self, cfg, port: int | None = None):
        self.cfg = cfg
        self.ports = (port,) if port else tuple(cfg.ib_ports)
        for p in self.ports:
            if p in LIVE_PORTS:
                raise SystemExit(f"Port {p} is a LIVE port. This trader is paper-only.")
        self.underlying: dict = {}
        self.options: dict = {}
        self.books: dict = {}
        self.events: queue.Queue = queue.Queue()
        self.depth_available = True
        self.read_only = False
        self.competing_ts = 0.0
        self.fx = getattr(cfg, "asset", "options") == "fx"
        self._smart_depth = not self.fx   # IDEALPRO depth is per-venue, not SMART-aggregated

        self.app: _Wrapper | None = None
        self.port: int | None = None
        self.accounts: list = []
        self.connected = False
        self.message = "not started"
        self._ready = threading.Event()
        self._acct_ready = threading.Event()
        self._next_oid = 0
        self._oid_lock = threading.Lock()
        self._rid = itertools.count(1000)
        self._reqs: dict = {}
        self._md: dict = {}            # reqId -> ("u", symbol) | ("o", key)
        self._md_by_key: dict = {}     # key -> reqId
        self._depth_req: dict = {}     # reqId -> symbol
        self._depth_by_sym: dict = {}  # symbol -> reqId
        self._depth_raw: dict = {}     # symbol -> {"bids": [...], "asks": [...]}
        self._depth_errs = 0
        self._orders: dict = {}        # oid -> OrderReq
        self._exec_oid: dict = {}      # execId -> oid
        self._seen_exec: set = set()
        self._acct: dict = {}
        self._stock_cid: dict = {}
        self._optparams: dict = {}     # symbol -> (ts, expirations, strikes)
        self._details: dict = {}       # (sym, expiry, strike, right) -> OptionSpec | None
        self._rt_ts = 0.0
        self._delayed_ts = 0.0
        self._lock = threading.RLock()

    # ---- connection ---------------------------------------------------------
    def start(self) -> None:
        self.stop(quiet=True)
        for port in self.ports:
            app = _Wrapper(self)
            self._ready.clear()
            self._acct_ready.clear()
            try:
                app.connect(self.cfg.host, port, self.cfg.client_id)
            except Exception as e:  # noqa: BLE001
                self.message = f"connect error on {port}: {e}"
                continue
            if not app.isConnected():
                self.message = f"nothing listening on {self.cfg.host}:{port}"
                continue
            threading.Thread(target=app.run, daemon=True, name="ib-reader").start()
            if not (self._ready.wait(8) and self._acct_ready.wait(8)):
                self.message = f"port {port}: no handshake (client id {self.cfg.client_id} in use, or API disabled?)"
                app.disconnect()
                continue
            bad = [a for a in self.accounts if not a.startswith("DU")]
            if bad:
                self.message = f"REFUSING: {bad} are not paper accounts"
                log.error(self.message)
                app.disconnect()
                continue
            self.app, self.port, self.connected = app, port, True
            self.message = f"connected to paper session on port {port}"
            self._after_connect()
            return
        self.connected = False
        log.warning("IB connect failed: %s", self.message)

    def _after_connect(self) -> None:
        app = self.app
        app.reqMarketDataType(3)  # real-time if subscribed, else delayed
        app.reqAccountSummary(9001, "All", "NetLiquidation,TotalCashValue,BuyingPower")
        # resubscribe everything (after a reconnect)
        with self._lock:
            self._md.clear()
            self._md_by_key.clear()
            self._depth_req.clear()
            self._depth_by_sym.clear()
            for sym in self.cfg.symbols:
                rid = next(self._rid)
                self._md[rid] = ("u", sym)
                app.reqMktData(rid, self._underlying(sym), "", False, False, [])

    def resubscribe(self) -> None:
        """Re-request every quote stream (e.g. after a competing live login took the data away)."""
        if not self.connected or self.app is None:
            return
        with self._lock:
            for rid, (kind, key) in list(self._md.items()):
                if kind != "u":
                    continue
                try:
                    self.app.cancelMktData(rid)
                except Exception:  # noqa: BLE001
                    pass
                self._md.pop(rid, None)
                new = next(self._rid)
                self._md[new] = ("u", key)
                self.app.reqMktData(new, self._underlying(key), "", False, False, [])
        log.info("re-requested market data for %d symbols", len(self.cfg.symbols))

    def stop(self, quiet: bool = False) -> None:
        app, self.app, self.connected = self.app, None, False
        if app is not None:
            try:
                app.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def _on_next_id(self, oid: int) -> None:
        with self._oid_lock:
            self._next_oid = max(self._next_oid, oid)
        self._ready.set()

    def _on_accounts(self, s: str) -> None:
        self.accounts = [a.strip() for a in s.split(",") if a.strip()]
        self._acct_ready.set()

    def _on_closed(self) -> None:
        if self.connected:
            self.message = "connection to Gateway lost"
        self.connected = False

    def status(self) -> dict:
        now = time.time()
        delayed = self._delayed_ts > 0 and (now - self._delayed_ts) < 30 and (now - self._rt_ts) > 30
        # data cut by a competing live login: true until real-time ticks flow again
        blocked = self.competing_ts > 0 and self._rt_ts < self.competing_ts
        if self.competing_ts and not blocked and self.message.startswith("No market data"):
            self.message = f"connected to paper session on port {self.port}"
        return {"connected": self.connected, "kind": "ib", "accounts": self.accounts, "port": self.port,
                "delayed": delayed, "depth": self.depth_available, "message": self.message,
                "read_only": self.read_only, "data_blocked": blocked}

    def account_info(self) -> dict:
        return dict(self._acct)

    # ---- errors ---------------------------------------------------------------
    def _on_error(self, reqId: int, code: int, msg: str) -> None:
        if code in BENIGN:
            return
        if code in (1100, 1101, 1102, 504, 509, 1300):
            if code in (1100, 504, 509, 1300):
                self.connected = False
                self.message = f"[{code}] {msg}"
            elif code in (1101, 1102):
                self.message = f"[{code}] {msg}"
            log.warning("IB [%s] %s", code, msg)
            return
        r = self._reqs.get(reqId)
        if r is not None:
            r.err = (code, msg)
            r.ev.set()
            return
        if code == 317 and reqId in self._depth_req:
            # "Market depth data has been RESET": routine (e.g. after a data-farm reconnect).
            # Empty our copy of that book; IB re-sends it from scratch.
            sym = self._depth_req[reqId]
            with self._lock:
                self._depth_raw[sym] = {"bids": [], "asks": []}
                self.books.pop(sym, None)
            log.info("depth reset for %s", sym)
            return
        if code == 10197:
            # Paper accounts share the live account's data; a live login elsewhere takes it away.
            self.competing_ts = time.time()
            self.message = ("No market data: your LIVE IBKR account is logged in elsewhere (TWS, Client Portal "
                            "or mobile app). Log out there; the trader re-requests data every 30 s.")
            log.warning(self.message)
            return
        if reqId in self._depth_req:
            sym = self._depth_req[reqId]
            self._depth_errs += 1
            log.warning("depth error %s [%s] %s", sym, code, msg[:160])
            # Any error on a depth request (e.g. 2152 "need additional market data permissions")
            # means we have no usable L2: stop asking and use top-of-book sizes instead.
            if self._depth_errs >= 2:
                if self.depth_available:
                    log.warning("disabling L2 depth - falling back to top-of-book sizes")
                self.depth_available = False
                self.message = "L2 depth not permitted on this account - using top-of-book sizes"
                for s, rid in list(self._depth_by_sym.items()):
                    self._depth_req.pop(rid, None)
                    self._depth_by_sym.pop(s, None)
                    self.books.pop(s, None)
                    try:
                        self.app.cancelMktDepth(rid, self._smart_depth)
                    except Exception:  # noqa: BLE001
                        pass
            return
        if reqId in self._orders:
            if code == 321 and "read-only" in msg.lower():
                self.read_only = True
                self.message = ("Gateway API is READ-ONLY: orders are rejected. In Gateway/TWS: Configure > "
                                "Settings > API > Settings > untick 'Read-Only API', then restart this app.")
                log.error(self.message)
            self.events.put(OrderEvent("error", reqId, code=code, msg=msg))
            return
        if reqId in self._md:
            log.warning("market data [%s] %s: %s", code, self._md[reqId], msg)
            return
        log.info("IB [%s] reqId=%s %s", code, reqId, msg)

    # ---- helper: blocking request/response ---------------------------------------
    def _call(self, fn, *args, timeout: float = 8.0) -> _Req:
        rid = next(self._rid)
        r = _Req()
        self._reqs[rid] = r
        try:
            fn(rid, *args)
            if not r.ev.wait(timeout):
                r.err = (-1, "timeout")
        finally:
            self._reqs.pop(rid, None)
        return r

    @staticmethod
    def _stock(sym: str) -> Contract:
        c = Contract()
        c.symbol, c.secType, c.exchange, c.currency = sym, "STK", "SMART", "USD"
        return c

    @staticmethod
    def _fx(pair: str) -> Contract:
        base, quote = pair.split(".")
        c = Contract()
        c.symbol, c.secType, c.exchange, c.currency = base, "CASH", "IDEALPRO", quote
        return c

    def _underlying(self, sym: str) -> Contract:
        return self._fx(sym) if self.fx else self._stock(sym)

    def resolve_fx(self, symbol: str) -> FxSpec | None:
        if not self.connected or self.app is None:
            return None
        r = self._call(self.app.reqContractDetails, self._fx(symbol))
        if not r.data:
            raise RuntimeError(f"no IDEALPRO contract for {symbol}: {r.err}")
        d = r.data[0]
        return FxSpec(symbol, d.contract.conId, d.minTick or 0.00005)

    @staticmethod
    def _opt_contract(spec: OptionSpec) -> Contract:
        c = Contract()
        c.conId = spec.con_id
        c.symbol, c.secType, c.exchange, c.currency = spec.symbol, "OPT", "SMART", "USD"
        c.lastTradeDateOrContractMonth = spec.expiry
        c.strike, c.right, c.multiplier = spec.strike, spec.right, "100"
        return c

    # ---- option chain -----------------------------------------------------------------
    def _stock_conid(self, sym: str) -> int:
        if sym not in self._stock_cid:
            r = self._call(self.app.reqContractDetails, self._stock(sym))
            if not r.data:
                raise RuntimeError(f"no contract for {sym}: {r.err}")
            self._stock_cid[sym] = r.data[0].contract.conId
        return self._stock_cid[sym]

    def _params(self, sym: str):
        ts, exps, strikes = self._optparams.get(sym, (0, None, None))
        if exps and time.time() - ts < 3600:
            return exps, strikes
        r = self._call(self.app.reqSecDefOptParams, sym, "", "STK", self._stock_conid(sym))
        exps, strikes = set(), set()
        for exch, tclass, e, k in r.data:
            if exch == "SMART" and tclass == sym:
                exps |= e
                strikes |= k
        if not exps:  # fall back: any SMART class
            for exch, tclass, e, k in r.data:
                if exch == "SMART":
                    exps |= e
                    strikes |= k
        self._optparams[sym] = (time.time(), sorted(exps), sorted(strikes))
        return self._optparams[sym][1], self._optparams[sym][2]

    def _validate(self, sym: str, expiry: str, strike: float, right: str) -> OptionSpec | None:
        key = (sym, expiry, strike, right)
        if key in self._details:
            return self._details[key]
        c = Contract()
        c.symbol, c.secType, c.exchange, c.currency = sym, "OPT", "SMART", "USD"
        c.lastTradeDateOrContractMonth, c.strike, c.right, c.multiplier = expiry, strike, right, "100"
        r = self._call(self.app.reqContractDetails, c)
        spec = None
        if r.data:
            best = next((d for d in r.data if d.contract.tradingClass == sym), r.data[0])
            ct = best.contract
            spec = OptionSpec(sym, right, expiry, strike, ct.conId, best.minTick or 0.01, ct.localSymbol)
        self._details[key] = spec
        return spec

    def resolve_options(self, symbol: str, spot: float) -> list:
        if not self.connected or self.app is None:
            return []
        cfg = self.cfg
        exps, strikes = self._params(symbol)
        today = date.today()
        expiry = None
        for e in exps:
            dte = (datetime.strptime(e, "%Y%m%d").date() - today).days
            if cfg.min_dte <= dte <= cfg.max_dte:
                expiry = e
                break
        if expiry is None:
            return []
        near = sorted(strikes, key=lambda k: abs(k - spot))[: 4 * cfg.strikes_each_side + 4]
        want = 2 * cfg.strikes_each_side + 1
        out, got = [], 0
        for k in sorted(near, key=lambda k: abs(k - spot)):
            c, p = self._validate(symbol, expiry, k, "C"), self._validate(symbol, expiry, k, "P")
            if c and p:
                out += [c, p]
                got += 1
                if got >= want:
                    break
        return out

    # ---- market data -------------------------------------------------------------------
    def subscribe_option(self, spec: OptionSpec) -> None:
        if not self.connected or self.app is None:
            return
        with self._lock:
            if spec.key in self._md_by_key:
                return
            rid = next(self._rid)
            self._md[rid] = ("o", spec.key)
            self._md_by_key[spec.key] = rid
            self.options.setdefault(spec.key, Quote())
        self.app.reqMktData(rid, self._opt_contract(spec), "", False, False, [])

    def unsubscribe_option(self, spec: OptionSpec) -> None:
        with self._lock:
            rid = self._md_by_key.pop(spec.key, None)
            if rid is not None:
                self._md.pop(rid, None)
            self.options.pop(spec.key, None)
        if rid is not None and self.app is not None:
            self.app.cancelMktData(rid)

    def _on_tick(self, rid: int, tick: int, val: float, price: bool) -> None:
        tgt = self._md.get(rid)
        if tgt is None:
            return
        kind, key = tgt
        q = self.underlying.setdefault(key, Quote()) if kind == "u" else self.options.get(key)
        if q is None:
            return
        now = time.time()
        if kind == "u":
            if tick in DELAYED_TICKS:
                self._delayed_ts = now
            elif tick in (1, 2, 4):
                self._rt_ts = now
        if price:
            f = PRICE_TICKS.get(tick)
            if f in ("bid", "ask"):
                setattr(q, f, val if val > 0 else 0.0)
            elif f in ("last", "close") and val > 0:
                setattr(q, f, val)
        else:
            f = SIZE_TICKS.get(tick)
            if f:
                setattr(q, f, val)
        q.ts = now

    # ---- depth -----------------------------------------------------------------------------
    def set_depth(self, symbols: list) -> None:
        if not self.connected or self.app is None or not self.depth_available:
            return
        want = set(symbols[: self.cfg.depth_slots])
        with self._lock:
            for sym in list(self._depth_by_sym):
                if sym not in want:
                    rid = self._depth_by_sym.pop(sym)
                    self._depth_req.pop(rid, None)
                    self._depth_raw.pop(sym, None)
                    self.books.pop(sym, None)
                    self.app.cancelMktDepth(rid, self._smart_depth)
            for sym in want:
                if sym not in self._depth_by_sym:
                    rid = next(self._rid)
                    self._depth_by_sym[sym] = rid
                    self._depth_req[rid] = sym
                    self._depth_raw[sym] = {"bids": [], "asks": []}
                    self.app.reqMktDepth(rid, self._underlying(sym), self.cfg.depth_levels * 2,
                                         self._smart_depth, [])

    def _on_depth(self, rid: int, pos: int, op: int, side: int, price: float, size: float) -> None:
        sym = self._depth_req.get(rid)
        if sym is None:
            return
        raw = self._depth_raw[sym]["bids" if side == 1 else "asks"]
        if op == 0:
            raw.insert(min(pos, len(raw)), (price, size))
        elif op == 1 and pos < len(raw):
            raw[pos] = (price, size)
        elif op == 2 and pos < len(raw):
            raw.pop(pos)

        def agg(rows, reverse):
            d: dict = {}
            for p, s in rows:
                d[p] = d.get(p, 0.0) + s
            return sorted(d.items(), reverse=reverse)

        self.books[sym] = Book(agg(self._depth_raw[sym]["bids"], True),
                               agg(self._depth_raw[sym]["asks"], False), time.time())

    # ---- orders ----------------------------------------------------------------------------------
    def next_oid(self) -> int:
        with self._oid_lock:
            oid = self._next_oid
            self._next_oid += 1
            return oid

    def place(self, req: OrderReq) -> None:
        if not self.connected or self.app is None:
            self.events.put(OrderEvent("error", req.oid, code=504, msg="Rejected: not connected"))
            return
        o = Order()
        o.action = req.action
        o.orderType = "MKT" if req.limit is None else "LMT"
        o.totalQuantity = req.qty
        fx = isinstance(req.spec, FxSpec)
        if req.limit is not None:
            o.lmtPrice = round(req.limit, 8 if fx else 2)
        o.tif = "DAY"
        o.transmit = True
        o.eTradeOnly = False        # avoids error 10268 on newer API servers
        o.firmQuoteOnly = False
        self._orders[req.oid] = req
        self.app.placeOrder(req.oid, self._fx(req.spec.symbol) if fx else self._opt_contract(req.spec), o)

    def cancel(self, oid: int) -> None:
        if not self.connected or self.app is None:
            return
        try:
            self.app.cancelOrder(oid, "")
        except TypeError:
            self.app.cancelOrder(oid)

    def _on_order_status(self, oid: int, status: str, filled: float, remaining: float, avg: float) -> None:
        if oid in self._orders:
            self.events.put(OrderEvent("status", oid, status=status, qty=filled, price=avg))

    def _on_exec(self, ex) -> None:
        base = ex.execId.rsplit(".", 1)[0] if ex.execId.count(".") >= 3 else ex.execId
        if base in self._seen_exec or ex.orderId not in self._orders:
            return
        self._seen_exec.add(base)
        self._exec_oid[ex.execId] = ex.orderId
        self._exec_oid[base] = ex.orderId
        self.events.put(OrderEvent("fill", ex.orderId, qty=float(ex.shares), price=float(ex.price)))

    def _on_commission(self, rep) -> None:
        oid = self._exec_oid.get(rep.execId)
        if oid is not None and rep.commission < 1e9:  # IB sends DBL_MAX when unknown
            self.events.put(OrderEvent("commission", oid, commission=float(rep.commission),
                                       ccy=getattr(rep, "currency", "") or "USD"))
