"""Trading engine: features -> signal -> risk -> orders -> position ledger.

`step(now)` is the whole brain and is deterministic given a gateway, which is what
lets the tests drive it with a virtual clock. `run()` just calls it ~10x/second.
"""
from __future__ import annotations

import asyncio
import logging
import math
import queue
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .config import Config
from .costgate import CostGate, round_trip_commission_bps
from .features import SymbolFeatures, Snapshot
from .models import MULT, FxSpec, Gateway, OptionSpec, OrderEvent, OrderReq, price_decimals
from .risk import RiskManager, session_state
from .store import Store
from .strategy import EntryGate, exit_reason, fx_exit_reason

log = logging.getLogger("engine")

DEAD = {"Cancelled", "ApiCancelled", "Inactive", "Rejected"}
REJECT_CODES = {110, 200, 201, 203, 321, 354, 10147, 10148}


def option_tick(px: float) -> float:
    """Penny-pilot tick rule (all ten default names qualify): $0.01 under $3, $0.05 above."""
    return 0.01 if px < 3.0 else 0.05


def round_to(px: float, tick: float, mode: str = "nearest") -> float:
    n = px / tick
    n = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9) if mode == "up" else round(n)
    return round(n * tick, 8)


@dataclass
class Position:
    """One round trip. Options: always bought to open (side +1); a put is direction -1.
    FX: bought (side +1) or sold short (side -1) to open; side == direction."""
    pid: int
    sym: str
    spec: "OptionSpec | FxSpec"
    direction: int
    want_qty: int
    signal: float
    state: str = "opening"          # opening | open | closing | closed
    sent_ts: float = 0.0
    fill_ts: float = 0.0
    qty: int = 0
    entry_notional: float = 0.0
    entry_oid: int = 0
    cancel_sent: bool = False
    exit_oid: int = 0
    exit_reason: str = ""
    exit_sent_ts: float = 0.0
    exit_attempts: int = 0
    exit_qty: int = 0
    exit_notional: float = 0.0
    replace_pending: bool = False
    commission: float = 0.0         # USD
    close_ts: float = 0.0
    side: int = 1                   # +1 bought to open, -1 sold to open
    mult: float = MULT              # 100 for options, 1 for FX (qty is in base units)
    usd_rate: float = 1.0           # USD per 1 unit of the price currency (JPY, MXN, ...)
    # --- diagnostics (FX): why and how fast we got out ---
    signal_mid: float = 0.0         # mid when the entry was sent
    trig_ts: float = 0.0            # when the exit rule fired
    trig_mark: float = 0.0          # the price we could close at when it fired
    exit_first_ts: float = 0.0      # first exit order sent
    exit_is_market: bool = False
    exit_cancel_ts: float = 0.0
    exit_status: str = ""
    slow_warned: bool = False

    @property
    def entry_px(self) -> float:
        return self.entry_notional / self.qty if self.qty else 0.0

    @property
    def exit_px(self) -> float:
        return self.exit_notional / self.exit_qty if self.exit_qty else 0.0

    @property
    def gross_realized(self) -> float:
        return self.side * (self.exit_notional - self.entry_px * self.exit_qty) * self.mult * self.usd_rate

    @property
    def open_action(self) -> str:
        return "BUY" if self.side > 0 else "SELL"

    @property
    def close_action(self) -> str:
        return "SELL" if self.side > 0 else "BUY"

    @property
    def net(self) -> float:
        return self.gross_realized - self.commission


@dataclass
class Chain:
    specs: list = field(default_factory=list)
    center: float = 0.0
    step: float = 0.0
    ts: float = 0.0
    attempt_ts: float = 0.0
    pending: bool = False

    def needs_refresh(self, now: float, spot: float) -> bool:
        if not self.specs or now - self.ts > 3600:
            return True
        return self.step > 0 and abs(spot - self.center) > 0.75 * self.step


class Engine:
    def __init__(self, cfg: Config, gw: Gateway, store: Store, loop=None):
        self.cfg, self.gw, self.store, self.loop = cfg, gw, store, loop
        self.fx = cfg.asset == "fx"
        self._usd: dict = {}
        self.run_id = int(time.time())
        self.risk = RiskManager(cfg)
        self.feats = {s: SymbolFeatures() for s in cfg.symbols}
        self.gates = {s: EntryGate(cfg.entry_threshold, cfg.confirm_ticks) for s in cfg.symbols}
        self.snaps: dict = {}
        self.gate_dir: dict = {}
        self.block: dict = {}
        self.chains: dict = {}
        self.active: dict = {}       # sym -> Position (opening/open/closing)
        self.closed: list = []
        self.orders: dict = {}       # oid -> (Position, role)
        self.hist = {s: deque(maxlen=120) for s in cfg.symbols}
        self.equity: deque = deque(maxlen=3000)
        self.logs: deque = deque(maxlen=80)
        self.unfilled = 0
        self.rejected = 0
        self._pid = 0
        self._subscribed: dict = {}
        self._depth_ts = 0.0
        self._hist_ts = 0.0
        self._eq_ts = 0.0
        self._sync_ts = 0.0
        self._reconnect_ts = 0.0
        self._resub_ts = 0.0
        self._starting = False
        self._stop = False
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="engine")
        self.snapshot_data: dict = {}
        self.session = ("open", "")
        self.cost_gate = CostGate.load(cfg.fx_gate_model) if (self.fx and cfg.fx_cost_gate) else None
        self.gate_stats = {"checks": 0, "passed": 0, "closest": None}
        self._gate_note_ts = 0.0
        self.probes: list = []
        self._startup_notes()

    def _startup_notes(self) -> None:
        if self.cost_gate is None:
            if self.fx:
                self.note("cost gate OFF - entering on the score alone (the paper run it was built from lost money this way)", "warn")
            return
        g = self.cost_gate
        if not g.ready:
            self.note(f"cost gate ON but no model at {self.cfg.fx_gate_model} - every entry will be blocked "
                      "until you run scripts/build_cost_gate.py", "warn")
        else:
            self.note(f"cost gate ON: horizon {g.horizon_s:g}s, margin {self.cfg.fx_gate_margin_bps:g} bp, "
                      f"min {self.cfg.fx_gate_min_samples} samples (model built {g.model.get('built', '?')})")
            if abs(g.horizon_s - self.cfg.max_hold_s) > 1e-6:
                self.note(f"cost-gate horizon {g.horizon_s:g}s differs from the time stop {self.cfg.max_hold_s:g}s", "warn")

    # ---- instrument helpers ------------------------------------------------
    def _quote(self, spec):
        """Live quote of the thing we actually trade (the option, or the FX pair itself)."""
        return self.gw.underlying.get(spec.symbol) if self.fx else self.gw.options.get(spec.key)

    def usd_per(self, ccy: str) -> float | None:
        """USD value of one unit of `ccy`, from the pairs we stream (USD.JPY -> JPY, NZD.USD -> NZD)."""
        if ccy == "USD":
            return 1.0
        for sym, inverse in ((f"USD.{ccy}", True), (f"{ccy}.USD", False)):
            q = self.gw.underlying.get(sym)
            if q and q.valid and q.mid > 0:
                self._usd[ccy] = 1.0 / q.mid if inverse else q.mid
                return self._usd[ccy]
        return self._usd.get(ccy)

    def _px(self, sym: str, v: float) -> str:
        return f"{v:.{price_decimals(sym)}f}"

    # ---- logging -----------------------------------------------------------
    def note(self, msg: str, level: str = "info", now: float | None = None) -> None:
        now = now or time.time()
        self.logs.appendleft({"ts": now, "level": level, "msg": msg})
        try:
            self.store.add_event(self.run_id, now, level, msg)
        except Exception:  # persistence must never break trading
            pass
        getattr(log, "warning" if level in ("warn", "error") else "info")(msg)

    # ---- lifecycle ---------------------------------------------------------
    def _safe_start(self) -> None:
        try:
            self.gw.start()
        except Exception as e:  # noqa: BLE001
            self.note(f"gateway start failed: {e}", "error")
        finally:
            self._starting = False

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._starting = True
        await self.loop.run_in_executor(self.pool, self._safe_start)
        self.note(f"engine started ({self.cfg.mode}, {self.cfg.asset}) symbols={','.join(self.cfg.symbols)}")
        next_snap = 0.0
        while not self._stop:
            t = time.time()
            try:
                self.step(t)
                if t >= next_snap:
                    self.snapshot_data = self.snapshot(t)
                    next_snap = t + 0.25
            except Exception:  # noqa: BLE001
                log.exception("engine step failed")
            await asyncio.sleep(max(0.01, self.cfg.tick_s - (time.time() - t)))

    async def shutdown(self) -> None:
        self._stop = True
        try:
            self.kill("shutdown")
            await asyncio.sleep(1.0)
            self.step(time.time())
        finally:
            self.gw.stop()
            self.pool.shutdown(wait=False)

    # ---- the brain ---------------------------------------------------------
    def step(self, now: float) -> None:
        self._drain(now)
        gst = self.gw.status()
        connected = bool(gst.get("connected"))
        self.session = session_state(now, self.cfg)

        for sym in self.cfg.symbols:
            q = self.gw.underlying.get(sym)
            if not q or not q.fresh(now, self.cfg.stale_s):
                self.gates[sym].reset()
                self.gate_dir[sym] = 0
                self.snaps.pop(sym, None)
                continue
            book = self.gw.books.get(sym)
            if book is not None and now - book.ts > 5:
                book = None
            snap = self.feats[sym].update(q, book, now, self.cfg.depth_levels)
            self.snaps[sym] = snap
            self.gate_dir[sym] = self.gates[sym].update(snap.score)
            if now - self._hist_ts >= 0.5:
                self.hist[sym].append((round(q.mid, 6), round(snap.score, 3)))
        if now - self._hist_ts >= 0.5:
            self._hist_ts = now

        if connected:
            self._maintain_chains(now)
            self._manage_positions(now)
            self._entries(now, gst)
            self._rotate_depth(now)
        elif self.cfg.mode == "ib" and not self._starting and now - self._reconnect_ts > 10:
            self._reconnect_ts = now
            self._starting = True
            self.note("gateway disconnected - trying to reconnect", "warn", now)
            if self.loop is not None:
                self.loop.run_in_executor(self.pool, self._safe_start)
            else:
                self._safe_start()

        self._housekeeping(now)

    # ---- events ------------------------------------------------------------
    def _drain(self, now: float) -> None:
        while True:
            try:
                ev = self.gw.events.get_nowait()
            except queue.Empty:
                return
            self._on_event(ev, now)

    def _on_event(self, ev: OrderEvent, now: float) -> None:
        ctx = self.orders.get(ev.oid)
        if not ctx:
            return
        pos, role = ctx
        if ev.kind == "fill":
            if role == "entry":
                if pos.state in ("opening", "open"):
                    pos.qty += int(ev.qty)
                    pos.entry_notional += ev.qty * ev.price
                    if not pos.fill_ts:
                        pos.fill_ts = now
                    if pos.state == "opening" and pos.qty >= pos.want_qty:
                        pos.state = "open"
                        self.note(f"FILLED  {pos.open_action:<4} {pos.spec.label} x{pos.qty:,} @ "
                                  f"{self._px(pos.sym, pos.entry_px)}", now=now)
            elif pos.state != "closed":
                pos.exit_qty += int(ev.qty)
                pos.exit_notional += ev.qty * ev.price
                if pos.exit_qty >= pos.qty:
                    self._close(pos, now)
        elif ev.kind == "commission":
            rate = self.usd_per(ev.ccy or "USD")
            if rate is None:
                self.note(f"commission in {ev.ccy} with no USD rate - booked 1:1", "warn", now)
                rate = 1.0
            pos.commission += ev.commission * rate
            if pos.state == "closed":
                self.store.update_commission(self.run_id, pos.pid, pos.commission, pos.net)
        elif ev.kind == "status" and ev.status in DEAD:
            if self.fx and role == "exit":
                self.note(f"exit order {ev.oid} {pos.spec.label}: {ev.status}", now=now)
            self._order_dead(pos, role, ev.oid, ev.status, now)
        elif ev.kind == "status" and self.fx and role == "exit" and ev.status != pos.exit_status:
            pos.exit_status = ev.status
            self.note(f"exit order {ev.oid} {pos.spec.label}: {ev.status} (filled {ev.qty:,.0f})", now=now)
        elif ev.kind == "error":
            if ev.code in REJECT_CODES or "reject" in ev.msg.lower():
                self.note(f"order {ev.oid} rejected [{ev.code}] {ev.msg}", "warn", now)
                self.rejected += 1
                self._order_dead(pos, role, ev.oid, "Rejected", now)

    def _order_dead(self, pos: Position, role: str, oid: int, status: str, now: float) -> None:
        if pos.state == "closed":
            return
        if role == "entry":
            if oid != pos.entry_oid or pos.state != "opening":
                return
            if pos.qty > 0:
                pos.state = "open"
                self.note(f"FILLED  {pos.open_action:<4} {pos.spec.label} x{pos.qty:,} @ "
                          f"{self._px(pos.sym, pos.entry_px)} (partial)", now=now)
            else:
                self.unfilled += 1
                self.active.pop(pos.sym, None)
                self.note(f"unfilled entry {pos.spec.label} ({status})", now=now)
        else:
            if oid != pos.exit_oid or pos.state != "closing":
                return
            if pos.exit_attempts >= 8:
                self.note(f"EXIT STUCK {pos.spec.label} - close it manually in TWS/Gateway", "error", now)
                return
            self.begin_exit(pos, pos.exit_reason or "RETRY", now)

    def _close(self, pos: Position, now: float) -> None:
        if self.fx:
            pos.usd_rate = self.usd_per(pos.spec.quote) or pos.usd_rate
        pos.state = "closed"
        pos.close_ts = now
        self.active.pop(pos.sym, None)
        self.closed.append(pos)
        self.store.add_trade(self.run_id, self.cfg.mode, self.trade_row(pos))
        extra = ""
        if self.fx and pos.trig_ts and pos.trig_mark > 0 and pos.exit_px > 0:
            # positive slippage = we got a worse price than the one that triggered the exit
            slip = pos.side * (pos.trig_mark - pos.exit_px) / pos.trig_mark * 1e4
            extra = (f" | trigger->order {pos.exit_first_ts - pos.trig_ts:.1f}s, order->fill {now - pos.exit_first_ts:.1f}s, "
                     f"slippage {slip:+.2f} bp, {pos.exit_attempts} order(s)")
            try:
                self.store.add_exit(self.run_id, pos.pid, pos.sym, pos.exit_reason, pos.trig_ts, pos.exit_first_ts,
                                    now, pos.trig_mark, pos.exit_px, slip, pos.exit_attempts, int(pos.exit_is_market))
            except Exception:  # noqa: BLE001
                pass
        self.note(f"CLOSED  {pos.spec.label} {pos.exit_reason} entry {self._px(pos.sym, pos.entry_px)} "
                  f"exit {self._px(pos.sym, pos.exit_px)} net ${pos.net:+.2f}{extra}", now=now)

    # ---- chains / subscriptions -------------------------------------------
    def _maintain_chains(self, now: float) -> None:
        for sym in self.cfg.symbols:
            q = self.gw.underlying.get(sym)
            if not q or not q.fresh(now, self.cfg.stale_s):
                continue
            ch = self.chains.setdefault(sym, Chain())
            if ch.pending or now - ch.attempt_ts < 15:
                continue
            if (not ch.specs) if self.fx else ch.needs_refresh(now, q.mid):
                self._start_resolve(sym, ch, q.mid, now)
        if not self.fx and now - self._sync_ts > 1.0:
            self._sync_ts = now
            self._sync_subs()

    def _start_resolve(self, sym: str, ch: Chain, spot: float, now: float) -> None:
        ch.pending, ch.attempt_ts = True, now
        if self.loop is None:
            self._apply_chain(sym, ch, self._resolve_safe(sym, spot), spot, now)
        else:
            async def go():
                specs = await self.loop.run_in_executor(self.pool, self._resolve_safe, sym, spot)
                self._apply_chain(sym, ch, specs, spot, time.time())
            self.loop.create_task(go())

    def _resolve_safe(self, sym: str, spot: float) -> list:
        try:
            if self.fx:
                spec = self.gw.resolve_fx(sym)
                return [spec] if spec else []
            return self.gw.resolve_options(sym, spot)
        except Exception as e:  # noqa: BLE001
            self.note(f"contract lookup failed for {sym}: {e}", "warn")
            return []

    def _apply_chain(self, sym: str, ch: Chain, specs: list, spot: float, now: float) -> None:
        ch.pending = False
        if not specs:
            return
        ch.specs, ch.ts = specs, now
        if self.fx:
            self.note(f"{sym}: IDEALPRO contract {specs[0].con_id}, order tick {specs[0].min_tick:g}", now=now)
            return
        strikes = sorted({s.strike for s in specs})
        ch.center = min(strikes, key=lambda k: abs(k - spot))
        diffs = [b - a for a, b in zip(strikes, strikes[1:]) if b > a]
        ch.step = min(diffs) if diffs else 0.0
        self.note(f"{sym}: {len(specs)} option contracts exp {specs[0].expiry} around {ch.center:g}", now=now)
        self._sync_subs()

    def _sync_subs(self) -> None:
        need = {}
        for ch in self.chains.values():
            for s in ch.specs:
                need[s.key] = s
        for p in self.active.values():
            need[p.spec.key] = p.spec
        for k, s in need.items():
            if k not in self._subscribed:
                self.gw.subscribe_option(s)
                self._subscribed[k] = s
        for k in list(self._subscribed):
            if k not in need:
                self.gw.unsubscribe_option(self._subscribed.pop(k))

    def _rotate_depth(self, now: float) -> None:
        if now - self._depth_ts < self.cfg.depth_rotate_s:
            return
        self._depth_ts = now
        if not getattr(self.gw, "depth_available", False):
            return

        def rank(s: str) -> float:
            sn = self.snaps.get(s)
            return (1.0 if s in self.active else 0.0) + (abs(sn.imb_ema) if sn else -1.0)

        self.gw.set_depth(sorted(self.cfg.symbols, key=rank, reverse=True)[: self.cfg.depth_slots])

    # ---- positions ---------------------------------------------------------
    def _manage_positions(self, now: float) -> None:
        sess = self.session[0]
        for pos in list(self.active.values()):
            if pos.state == "opening":
                if not pos.cancel_sent and now - pos.sent_ts > self.cfg.entry_timeout_s:
                    pos.cancel_sent = True
                    self.gw.cancel(pos.entry_oid)
            elif pos.state == "open":
                oq = self._quote(pos.spec)
                fresh = bool(oq and oq.fresh(now, self.cfg.stale_s))
                snap = self.snaps.get(pos.sym)
                score = snap.score if snap else 0.0
                if self.fx:
                    mark = (oq.bid if pos.side > 0 else oq.ask) if fresh else 0.0
                    reason = fx_exit_reason(pos.direction, pos.entry_px, mark, now - pos.fill_ts, score, self.cfg)
                else:
                    bid = oq.bid if fresh else 0.0
                    reason = exit_reason(pos.direction, pos.entry_px, bid, now - pos.fill_ts, score, self.cfg)
                if reason is None and sess == "post":
                    reason = "EOD"
                if reason is None and self.risk.killed:
                    reason = "KILL"
                if reason:
                    if self.fx:
                        pos.trig_ts = now
                        pos.trig_mark = ((oq.bid if pos.side > 0 else oq.ask) if (oq and oq.valid) else 0.0)
                    self.begin_exit(pos, reason, now)
            elif pos.state == "closing":
                if self.fx:
                    self._watch_exit(pos, now)
                # A market exit is never cancelled and re-sent: it either fills at once or the
                # watchdog tells us why not. Only a resting limit (TP) gets re-priced.
                if (not pos.exit_is_market and not pos.replace_pending and pos.exit_attempts < 8
                        and now - pos.exit_sent_ts > self.cfg.exit_replace_s):
                    pos.replace_pending = True
                    pos.exit_cancel_ts = now
                    self.gw.cancel(pos.exit_oid)

    def _watch_exit(self, pos: Position, now: float) -> None:
        """Diagnose exits that are not filling: re-send unacknowledged cancels, shout when slow."""
        c = self.cfg
        if pos.replace_pending and now - pos.exit_cancel_ts > c.fx_exit_cancel_resend_s:
            pos.exit_cancel_ts = now
            self.note(f"EXIT {pos.spec.label}: cancel of order {pos.exit_oid} not acknowledged after "
                      f"{c.fx_exit_cancel_resend_s:g}s - re-sending it", "warn", now)
            self.gw.cancel(pos.exit_oid)
        age = now - pos.exit_first_ts if pos.exit_first_ts else 0.0
        if age > c.fx_exit_watchdog_s and not pos.slow_warned:
            pos.slow_warned = True
            oq = self._quote(pos.spec)
            self.note(f"EXIT SLOW {pos.spec.label} {pos.exit_reason}: {age:.1f}s since the first exit order; "
                      f"order {pos.exit_oid} status '{pos.exit_status or 'none yet'}', attempt {pos.exit_attempts}, "
                      f"{'market' if pos.exit_is_market else 'limit'}, quote "
                      f"{oq.bid if oq else None} x {oq.ask if oq else None}", "warn", now)

    def begin_exit(self, pos: Position, reason: str, now: float, force_market: bool = False) -> None:
        remaining = pos.qty - pos.exit_qty
        if remaining <= 0:
            return
        q = self._quote(pos.spec)
        pos.state = "closing"
        pos.exit_reason = pos.exit_reason or reason
        pos.exit_attempts += 1
        market = force_market or not (q and q.valid)
        if self.fx:
            # Marketable at once for every reason except TP (which may rest one cycle at the touch).
            market = market or pos.exit_reason != "TP" or pos.exit_attempts >= self.cfg.fx_exit_market_after
        else:
            market = market or pos.exit_attempts >= 4
        limit = None
        if not market:
            if self.fx:   # at the touch, on IB's order-price grid
                tick = pos.spec.min_tick
                limit = round_to(q.bid, tick, "down") if pos.side > 0 else round_to(q.ask, tick, "up")
            else:
                limit = q.bid
        oid = self.gw.next_oid()
        pos.exit_oid, pos.exit_sent_ts, pos.replace_pending = oid, now, False
        pos.exit_is_market = market
        pos.exit_status = ""
        if not pos.exit_first_ts:
            pos.exit_first_ts = now
        self.orders[oid] = (pos, "exit")
        self.gw.place(OrderReq(oid, pos.spec, pos.close_action, remaining, limit, f"exit:{reason}"))
        if self.fx:
            held = now - pos.fill_ts if pos.fill_ts else 0.0
            self.note(f"EXIT    {pos.close_action:<4} {pos.spec.label} x{remaining:,} "
                      f"{'MKT' if market else 'lmt ' + self._px(pos.sym, limit)} ({pos.exit_reason}, held {held:.1f}s, "
                      f"order {pos.exit_attempts}, trigger mark {self._px(pos.sym, pos.trig_mark) if pos.trig_mark else 'n/a'})", now=now)

    def _entries(self, now: float, gst: dict) -> None:
        sess = self.session[0]
        ranked = sorted(
            (s for s in self.cfg.symbols if self.gate_dir.get(s)),
            key=lambda s: abs(self.snaps[s].score), reverse=True)
        day_pnl = self.day_pnl(now)
        for sym in self.cfg.symbols:
            self.block.pop(sym, None)
        if gst.get("read_only"):
            for sym in self.cfg.symbols:
                self.block[sym] = "API read-only"
            return
        if gst.get("data_blocked"):
            for sym in self.cfg.symbols:
                self.block[sym] = "no market data (live login elsewhere)"
            if now - self._resub_ts > 30:
                self._resub_ts = now
                self.note("market data blocked by a live login elsewhere - re-requesting", "warn", now)
                self.gw.resubscribe()
            return
        if gst.get("delayed") and not self.cfg.allow_delayed:
            for sym in self.cfg.symbols:
                self.block[sym] = "delayed data"
            return
        for sym in ranked:
            if sym in self.active:
                self.block[sym] = "in position"
                continue
            why = self.risk.check_entry(sym, now, len(self.active), day_pnl, sess)
            if why:
                self.block[sym] = why
                if why in ("entry rate cap", "max open positions", "daily loss limit") or why.startswith("kill"):
                    break
                continue
            self._try_enter(sym, self.gate_dir[sym], now)

    def _try_enter(self, sym: str, direction: int, now: float) -> None:
        if self.fx:
            self._try_enter_fx(sym, direction, now)
            return
        ch = self.chains.get(sym)
        uq = self.gw.underlying.get(sym)
        if not ch or not ch.specs or not uq:
            self.block[sym] = "no option chain"
            return
        right = "C" if direction > 0 else "P"
        cands = sorted((s for s in ch.specs if s.right == right), key=lambda s: abs(s.strike - uq.mid))
        for spec in cands:
            oq = self.gw.options.get(spec.key)
            if not oq or not oq.fresh(now, self.cfg.stale_s):
                continue
            mid = oq.mid
            if mid < self.cfg.min_option_price or oq.spread / mid > self.cfg.max_spread_pct:
                continue
            px = mid + self.cfg.entry_aggression * (oq.ask - mid)
            tick = option_tick(px)
            px = max(oq.bid, round_to(px, tick, "up"))
            if self.cfg.entry_aggression >= 1.0:
                px = round(px + self.cfg.entry_slippage_ticks * tick, 2)  # still fills at the ask
            else:
                px = min(oq.ask, px)
            self._pid += 1
            pos = Position(self._pid, sym, spec, direction, self.cfg.quantity,
                           self.snaps[sym].score, sent_ts=now)
            oid = self.gw.next_oid()
            pos.entry_oid = oid
            self.orders[oid] = (pos, "entry")
            self.active[sym] = pos
            self.risk.record_entry(sym, now)
            self.gw.place(OrderReq(oid, spec, "BUY", pos.want_qty, px, "entry"))
            self.note(f"ENTRY   BUY  {spec.label} x{pos.want_qty} lmt {px:.2f} "
                      f"(score {pos.signal:+.2f}, spread {oq.spread / mid:.1%})", now=now)
            return
        self.block[sym] = "no liquid option"

    def _try_enter_fx(self, sym: str, direction: int, now: float) -> None:
        """Trade the pair itself: buy on a bullish book, sell short on a bearish one."""
        c = self.cfg
        ch = self.chains.get(sym)
        q = self.gw.underlying.get(sym)
        if not ch or not ch.specs:
            self.block[sym] = "no contract"
            return
        if not q or not q.fresh(now, c.stale_s) or q.mid <= 0:
            self.block[sym] = "no quote"
            return
        spec: FxSpec = ch.specs[0]
        spread_bps = q.spread / q.mid * 1e4
        if spread_bps > c.fx_max_spread_bps:
            self.block[sym] = f"spread {spread_bps:.1f} bp"
            return
        rate = self.usd_per(spec.quote)
        if rate is None:
            self.block[sym] = f"no USD rate for {spec.quote}"
            return
        if self.cost_gate is not None and not self._cost_gate_ok(sym, spec, q, rate, now):
            return
        tick = spec.min_tick
        if direction > 0:
            px = round_to(q.ask, tick, "up") + c.entry_slippage_ticks * tick
        else:
            px = round_to(q.bid, tick, "down") - c.entry_slippage_ticks * tick
        px = round(px, 8)
        self._pid += 1
        pos = Position(self._pid, sym, spec, direction, c.fx_quantity, self.snaps[sym].score,
                       sent_ts=now, side=direction, mult=1.0, usd_rate=rate)
        oid = self.gw.next_oid()
        pos.entry_oid = oid
        self.orders[oid] = (pos, "entry")
        self.active[sym] = pos
        self.risk.record_entry(sym, now)
        pos.signal_mid = q.mid
        self.probes.append({"pos": pos, "sym": sym, "dir": direction, "score": pos.signal, "t0": now,
                            "mid0": q.mid, "spread": spread_bps, "moves": {}})
        self.gw.place(OrderReq(oid, spec, pos.open_action, pos.want_qty, px, "entry"))
        self.note(f"ENTRY   {pos.open_action:<4} {sym} x{pos.want_qty:,} lmt {self._px(sym, px)} "
                  f"(score {pos.signal:+.2f}, spread {spread_bps:.2f} bp)", now=now)

    def _cost_gate_ok(self, sym: str, spec: FxSpec, q, rate: float, now: float) -> bool:
        """Enter only when the recorded expected move beats spread + round-trip commission + margin."""
        c = self.cfg
        notional = c.fx_quantity * q.mid * rate                      # USD value of one leg
        comm_bps = round_trip_commission_bps(notional, c.fx_commission_bps, c.fx_commission_min)
        spread_bps = q.spread / q.mid * 1e4
        # Entering and leaving both cross the spread: that is `spread_bps` in total, not one side.
        d = self.cost_gate.check(sym, self.snaps[sym].score, spread_bps, comm_bps,
                                 c.fx_gate_margin_bps, c.fx_gate_min_samples)
        self.gate_stats["checks"] += 1
        gap = d.expected_bps - d.cost_bps
        best = self.gate_stats["closest"]
        if d.n >= c.fx_gate_min_samples and (best is None or gap > best[0]):
            self.gate_stats["closest"] = (gap, sym, d.expected_bps, d.cost_bps)
        if d.ok:
            self.gate_stats["passed"] += 1
            return True
        self.block[sym] = d.why
        if now - self._gate_note_ts > 120:
            self._gate_note_ts = now
            gs = self.gate_stats
            near = (f"; closest: {gs['closest'][1]} expected {gs['closest'][2]:+.2f} bp vs cost {gs['closest'][3]:.2f} bp"
                    if gs["closest"] else "")
            self.note(f"cost gate: {gs['checks']} signal checks, {gs['passed']} passed{near}", now=now)
        return False

    # ---- entry probes: what did price do after each entry attempt? ------------
    def _probes_tick(self, now: float) -> None:
        if not self.probes:
            return
        keep = []
        hs = self.cfg.probe_horizons_s
        for pr in self.probes:
            q = self.gw.underlying.get(pr["sym"])
            age = now - pr["t0"]
            if q and q.valid and q.fresh(now, self.cfg.stale_s):
                for h in hs:
                    if h not in pr["moves"] and age >= h:
                        pr["moves"][h] = pr["dir"] * (q.mid / pr["mid0"] - 1.0) * 1e4
            if len(pr["moves"]) == len(hs) or age > max(hs) + 30:
                self._finish_probe(pr, now)
            else:
                keep.append(pr)
        self.probes = keep

    def _finish_probe(self, pr: dict, now: float) -> None:
        pos: Position = pr["pos"]
        filled = pos.qty > 0
        m = pr["moves"]
        try:
            self.store.add_probe(self.run_id, pr["t0"], pr["sym"], pr["dir"], pr["score"], int(filled),
                                 pr["spread"], pr["mid0"], *(m.get(h) for h in self.cfg.probe_horizons_s))
        except Exception:  # noqa: BLE001
            pass
        if not filled:
            txt = ", ".join(f"{h:g}s {m[h]:+.2f}" for h in self.cfg.probe_horizons_s if h in m)
            self.note(f"MISSED  {pos.open_action:<4} {pr['sym']} (score {pr['score']:+.2f}): mid moved, in signal direction, {txt} bp "
                      "after the entry was sent", now=now)

    # ---- kill switch -------------------------------------------------------
    def kill(self, reason: str) -> None:
        self.risk.kill(reason)
        self.note(f"KILL SWITCH: {reason}", "warn")
        self.flatten(reason="KILL")

    def flatten(self, reason: str = "FLATTEN") -> None:
        now = time.time()
        for pos in list(self.active.values()):
            if pos.state == "opening" and not pos.cancel_sent:
                pos.cancel_sent = True
                self.gw.cancel(pos.entry_oid)
            elif pos.state == "open":
                self.begin_exit(pos, reason, now, force_market=True)

    def resume(self) -> str | None:
        if self.day_pnl(time.time()) <= -self.cfg.max_daily_loss:
            return "daily loss limit reached - restart the app to reset"
        self.risk.resume()
        self.note("trading resumed", now=time.time())
        return None

    # ---- accounting --------------------------------------------------------
    def pos_pnl(self, pos: Position, now: float) -> float:
        if pos.qty <= 0:
            return 0.0
        remaining = pos.qty - pos.exit_qty
        oq = self._quote(pos.spec)
        mark = (oq.bid if pos.side > 0 else oq.ask) if oq and oq.valid else pos.entry_px
        if self.fx:
            pos.usd_rate = self.usd_per(pos.spec.quote) or pos.usd_rate
        gross = pos.exit_notional - pos.entry_px * pos.exit_qty + (mark - pos.entry_px) * remaining
        return pos.side * gross * pos.mult * pos.usd_rate - pos.commission

    def realized(self) -> float:
        return sum(p.net for p in self.closed)

    def unrealized(self, now: float) -> float:
        return sum(self.pos_pnl(p, now) for p in self.active.values())

    def day_pnl(self, now: float) -> float:
        return self.realized() + self.unrealized(now)

    def _housekeeping(self, now: float) -> None:
        self._probes_tick(now)
        if now - self._eq_ts >= 2.0:
            self._eq_ts = now
            r, u = self.realized(), self.unrealized(now)
            self.equity.append((round(now, 1), round(r + u, 2)))
            self.store.add_equity(self.run_id, now, r, u)
        if not self.risk.killed and self.day_pnl(now) <= -self.cfg.max_daily_loss:
            self.kill("daily loss limit hit")

    # ---- UI snapshot -------------------------------------------------------
    def trade_row(self, p: Position) -> dict:
        return {"pid": p.pid, "symbol": p.sym, "contract": p.spec.label, "direction": p.direction,
                "qty": p.qty, "entry_px": round(p.entry_px, 6), "exit_px": round(p.exit_px, 6),
                "dp": price_decimals(p.sym),
                "entry_ts": p.fill_ts, "exit_ts": p.close_ts, "reason": p.exit_reason,
                "signal": round(p.signal, 3), "gross": round(p.gross_realized, 2),
                "commission": round(p.commission, 2), "net": round(p.net, 2)}

    def snapshot(self, now: float) -> dict:
        gst = self.gw.status()
        wins = sum(1 for p in self.closed if p.net > 0)
        n = len(self.closed)
        realized, unreal = self.realized(), self.unrealized(now)
        syms = []
        for s in self.cfg.symbols:
            q = self.gw.underlying.get(s)
            sn: Snapshot | None = self.snaps.get(s)
            book = self.gw.books.get(s)
            pos = self.active.get(s)
            chg = ((q.mid / q.close - 1) * 100) if q and q.close > 0 and q.mid > 0 else None
            syms.append({
                "sym": s,
                "dp": price_decimals(s),
                "last": round(q.mid, 6) if q and q.valid else None,
                "bid": q.bid if q else None, "ask": q.ask if q else None,
                "bid_size": q.bid_size if q else None, "ask_size": q.ask_size if q else None,
                "chg": round(chg, 2) if chg is not None else None,
                "feat": sn.to_dict() if sn else None,
                "signal": self.gate_dir.get(s, 0),
                "block": self.block.get(s),
                "pos": pos.state if pos else None,
                "hist": list(self.hist[s]),
                "book": ({"bids": book.bids[: self.cfg.depth_levels], "asks": book.asks[: self.cfg.depth_levels]}
                         if book and now - book.ts < 5 else None),
            })
        positions = []
        for p in self.active.values():
            oq = self._quote(p.spec)
            positions.append({
                "sym": p.sym, "contract": p.spec.label, "dir": p.direction, "state": p.state, "qty": p.qty,
                "dp": price_decimals(p.sym) if self.fx else 2,
                "entry": round(p.entry_px, 6), "bid": oq.bid if oq else None, "ask": oq.ask if oq else None,
                "pnl": round(self.pos_pnl(p, now), 2),
                "held": round(now - p.fill_ts, 1) if p.fill_ts else 0.0, "reason": p.exit_reason})
        acct = self.gw.account_info()
        return {
            "ts": now, "mode": self.cfg.mode, "asset": self.cfg.asset, "gateway": gst,
            "session": {"state": self.session[0], "msg": self.session[1]},
            "risk": {"killed": self.risk.killed, "reason": self.risk.kill_reason,
                     "open": len(self.active), "max_open": self.cfg.max_open_positions,
                     "per_min": self.risk.entries_last_minute(now), "max_per_min": self.cfg.max_entries_per_min,
                     "loss_limit": self.cfg.max_daily_loss},
            "kpi": {"day_pnl": round(realized + unreal, 2), "realized": round(realized, 2),
                    "unrealized": round(unreal, 2), "commission": round(sum(p.commission for p in self.closed), 2),
                    "trades": n, "wins": wins, "win_rate": round(wins / n * 100, 1) if n else None,
                    "avg_net": round(realized / n, 2) if n else None,
                    "unfilled": self.unfilled, "rejected": self.rejected,
                    "net_liq": acct.get("NetLiquidation"), "buying_power": acct.get("BuyingPower")},
            "cost_gate": ({"on": True, "ready": self.cost_gate.ready, "horizon_s": self.cost_gate.horizon_s,
                           **self.gate_stats} if self.cost_gate is not None else {"on": False}),
            "symbols": syms, "positions": positions,
            "trades": [self.trade_row(p) for p in reversed(self.closed[-80:])],
            "equity": list(self.equity)[-400:],
            "log": list(self.logs)[:40],
            "config": {k: getattr(self.cfg, k) for k in (
                "entry_threshold", "take_profit_pct", "stop_loss_pct", "max_hold_s", "quantity",
                "max_open_positions", "max_entries_per_min", "max_daily_loss",
                "fx_quantity", "fx_take_profit_bps", "fx_stop_loss_bps", "fx_max_spread_bps")},
        }
