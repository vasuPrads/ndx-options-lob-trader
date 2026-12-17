import time

from trader.config import Config
from trader.engine import Engine, option_tick, round_to
from trader.features import SymbolFeatures, book_imbalance, l1_imbalance, microprice_signal
from trader.models import Book, Quote
from trader.risk import RiskManager, session_state
from trader.sim_gateway import SimGateway
from trader.store import Store
from trader.strategy import EntryGate, exit_reason


def cfg(**kw) -> Config:
    base = dict(mode="sim", enforce_session=False, sim_seed=7, db_path=":memory:")
    base.update(kw)
    return Config(**base)


# ---- features ---------------------------------------------------------------
def test_imbalance_signs():
    assert l1_imbalance(Quote(10, 10.01, 900, 100)) > 0.5
    assert l1_imbalance(Quote(10, 10.01, 100, 900)) < -0.5
    book = Book(bids=[(10, 500)] * 5, asks=[(10.01, 100)] * 5)
    assert book_imbalance(book, 5) > 0.5


def test_microprice_leans_toward_thin_side():
    # big bid size => fair price drifts toward the ask => positive
    assert microprice_signal(Quote(10.00, 10.02, 1000, 100)) > 0
    assert microprice_signal(Quote(10.00, 10.02, 100, 1000)) < 0


def test_score_bullish_and_bearish():
    f = SymbolFeatures()
    for i in range(10):
        s = f.update(Quote(10, 10.01, 1000, 100, ts=i), None, float(i))
    assert s.score > 0.5
    f.reset()
    for i in range(10):
        s = f.update(Quote(10, 10.01, 100, 1000, ts=i), None, float(i))
    assert s.score < -0.5


# ---- strategy / risk -----------------------------------------------------------
def test_entry_gate_needs_confirmation():
    g = EntryGate(0.5, 3)
    assert [g.update(0.9), g.update(0.9), g.update(0.9)] == [0, 0, 1]
    assert g.update(0.1) == 0          # drop below threshold resets
    assert g.update(-0.9) == 0         # flip side restarts the count


def test_exit_reasons():
    c = cfg()
    assert exit_reason(1, 1.00, 1.05, 1, 0.8, c) == "TP"
    assert exit_reason(1, 1.00, 0.94, 1, 0.8, c) == "SL"
    assert exit_reason(1, 1.00, 0.96, 1, 0.8, c) == "SL"        # -4 % is past the -3 % stop
    assert exit_reason(1, 1.00, 0.98, 1, 0.8, c) is None        # -2 % is still inside it
    assert exit_reason(1, 1.00, 1.00, 99, 0.8, c) == "TIME"
    assert exit_reason(1, 1.00, 1.00, 1, -0.6, c) == "FLIP"
    assert exit_reason(-1, 1.00, 1.00, 1, 0.6, c) == "FLIP"
    assert exit_reason(1, 1.00, 1.01, 1, 0.8, c) is None


def test_risk_checks():
    c = cfg(max_open_positions=2, max_entries_per_min=3, symbol_cooldown_s=5)
    r = RiskManager(c)
    now = 1000.0
    assert r.check_entry("A", now, 0, 0, "open") is None
    assert r.check_entry("A", now, 2, 0, "open") == "max open positions"
    assert r.check_entry("A", now, 0, -c.max_daily_loss, "open") == "daily loss limit"
    assert r.check_entry("A", now, 0, 0, "closed") == "market closed"
    r.record_entry("A", now)
    assert r.check_entry("A", now + 1, 0, 0, "open") == "symbol cooldown"
    r.record_entry("B", now + 1)
    r.record_entry("C", now + 2)
    assert r.check_entry("D", now + 3, 0, 0, "open") == "entry rate cap"
    assert r.check_entry("D", now + 70, 0, 0, "open") is None   # window rolled
    r.kill("test")
    assert r.check_entry("D", now + 70, 0, 0, "open").startswith("kill switch")


def test_session_state_et():
    c = Config()
    # Mon 2026-11-23 10:30 ET = 15:30 UTC
    import calendar
    ts = calendar.timegm((2026, 11, 23, 15, 30, 0))
    assert session_state(ts, c)[0] == "open"
    assert session_state(ts - 3600 * 1.2, c)[0] == "closed"           # 09:18 ET
    assert session_state(calendar.timegm((2026, 11, 23, 14, 32, 0)), c)[0] == "pre"   # 09:32 ET
    assert session_state(calendar.timegm((2026, 11, 23, 20, 50, 0)), c)[0] == "post"   # 15:50 ET
    assert session_state(calendar.timegm((2026, 11, 22, 15, 30, 0)), c)[0] == "closed"  # Sunday


def test_tick_rounding():
    assert option_tick(2.99) == 0.01 and option_tick(3.0) == 0.05
    assert round_to(3.02, 0.05, "up") == 3.05
    assert round_to(3.02, 0.05, "down") == 3.0


# ---- end to end on the simulated market -------------------------------------------
def run_sim(seconds: int, **kw):
    c = cfg(**kw)
    gw = SimGateway(c)
    eng = Engine(c, gw, Store(":memory:"))       # loop=None -> synchronous chain resolve
    now = time.time()
    gw.step(now)
    for _ in range(int(seconds / 0.1)):
        now += 0.1
        gw.step(now)
        eng.step(now)
    return eng, gw, now


def test_sim_trades_and_accounting_balance():
    eng, gw, now = run_sim(300)
    assert eng.closed, "engine should have completed trades on the synthetic market"
    # every closed trade is fully closed and has sane prices
    for p in eng.closed:
        assert p.exit_qty == p.qty > 0
        assert p.entry_px > 0 and p.exit_px > 0
        assert p.commission >= 1.0
    # ledger equals the sum of the parts
    assert abs(eng.realized() - sum(p.net for p in eng.closed)) < 1e-9
    # risk limits respected
    assert len(eng.active) <= eng.cfg.max_open_positions
    assert max_entries_in_any_minute(eng) <= eng.cfg.max_entries_per_min
    # snapshot is JSON-serialisable
    import json
    json.dumps(eng.snapshot(now))


def max_entries_in_any_minute(eng) -> int:
    ts = sorted(p.sent_ts for p in eng.closed)
    return max((sum(1 for t in ts if t0 <= t < t0 + 60) for t0 in ts), default=0)


def test_kill_switch_flattens_and_blocks():
    eng, gw, now = run_sim(120)
    eng.kill("test")
    for _ in range(80):
        now += 0.1
        gw.step(now)
        eng.step(now)
    assert not eng.active, "kill switch must flatten everything"
    n = len(eng.closed)
    for _ in range(100):
        now += 0.1
        gw.step(now)
        eng.step(now)
    assert len(eng.closed) == n and not eng.active, "no new entries while killed"


def test_daily_loss_limit_trips_kill():
    eng, gw, now = run_sim(300, max_daily_loss=1.0)    # absurdly tight
    assert eng.risk.killed
    assert "daily loss" in eng.risk.kill_reason


# ---- FX mode ----------------------------------------------------------------------
def test_fx_exit_reasons_long_and_short():
    from trader.strategy import fx_exit_reason
    c = cfg(asset="fx")                      # TP 2.0 bp, SL 1.5 bp
    e = 100.0
    assert fx_exit_reason(1, e, e * (1 + 2.1e-4), 1, 0.8, c) == "TP"
    assert fx_exit_reason(1, e, e * (1 - 1.6e-4), 1, 0.8, c) == "SL"
    assert fx_exit_reason(1, e, e * (1 + 1.0e-4), 1, 0.8, c) is None
    # short: profit when the price falls, loss when it rises
    assert fx_exit_reason(-1, e, e * (1 - 2.1e-4), 1, -0.8, c) == "TP"
    assert fx_exit_reason(-1, e, e * (1 + 1.6e-4), 1, -0.8, c) == "SL"
    assert fx_exit_reason(-1, e, e, 1, 0.6, c) == "FLIP"
    assert fx_exit_reason(-1, e, e, 99, -0.8, c) == "TIME"


def test_fx_session_clock():
    import calendar
    c = Config(asset="fx")
    # times in UTC; ET = UTC-5 in December
    assert session_state(calendar.timegm((2026, 12, 7, 15, 0, 0)), c)[0] == "open"      # Mon 10:00 ET
    assert session_state(calendar.timegm((2026, 12, 8, 3, 0, 0)), c)[0] == "open"       # Mon 22:00 ET
    assert session_state(calendar.timegm((2026, 12, 7, 21, 50, 0)), c)[0] == "post"     # 16:50 ET
    assert session_state(calendar.timegm((2026, 12, 7, 22, 5, 0)), c)[0] == "closed"    # 17:05 ET rollover
    assert session_state(calendar.timegm((2026, 12, 11, 22, 30, 0)), c)[0] == "closed"  # Fri 17:30 ET
    assert session_state(calendar.timegm((2026, 12, 12, 15, 0, 0)), c)[0] == "closed"   # Saturday
    assert session_state(calendar.timegm((2026, 12, 13, 21, 0, 0)), c)[0] == "closed"   # Sun 16:00 ET
    assert session_state(calendar.timegm((2026, 12, 13, 22, 30, 0)), c)[0] == "open"    # Sun 17:30 ET


def test_fx_position_pnl_signs_and_usd_conversion():
    from trader.engine import Position
    from trader.models import FxSpec
    # short 100k USD.JPY: sold 160.000, bought back 159.900 -> +10,000 JPY -> at 1/159.9 USD per JPY
    p = Position(1, "USD.JPY", FxSpec("USD.JPY", min_tick=0.005), -1, 100_000, -0.7,
                 side=-1, mult=1.0, usd_rate=1 / 159.9)
    p.qty, p.entry_notional = 100_000, 100_000 * 160.0
    p.exit_qty, p.exit_notional = 100_000, 100_000 * 159.9
    assert abs(p.gross_realized - 10_000 / 159.9) < 1e-6
    assert p.open_action == "SELL" and p.close_action == "BUY"
    # long NZD.USD loses 2 pips on 100k -> -$20 (quote currency is USD)
    q = Position(2, "NZD.USD", FxSpec("NZD.USD"), 1, 100_000, 0.7, side=1, mult=1.0)
    q.qty, q.entry_notional = 100_000, 100_000 * 0.5402
    q.exit_qty, q.exit_notional = 100_000, 100_000 * 0.5400
    assert abs(q.gross_realized + 20.0) < 1e-6


def test_fx_sim_trades_long_and_short_with_balanced_ledger():
    import json
    c = cfg(asset="fx", symbols=["USD.JPY", "EUR.JPY", "NZD.USD", "USD.MXN"])
    gw = SimGateway(c)
    sent = []
    real_place = gw.place
    gw.place = lambda req: (sent.append(req), real_place(req))
    eng = Engine(c, gw, Store(":memory:"))
    now = time.time()
    gw.step(now)
    for _ in range(3000):
        now += 0.1
        gw.step(now)
        eng.step(now)
    assert eng.closed, "FX engine should complete trades on the synthetic market"
    # every limit price we send respects the pair's IB order tick (fills may sit between ticks)
    for req in sent:
        if req.limit is not None:
            t = req.spec.min_tick
            assert abs(req.limit / t - round(req.limit / t)) < 1e-6, (req.spec.symbol, req.limit, t)
    sides = {p.side for p in eng.closed}
    assert sides == {1, -1}, "should both buy and sell short"
    for p in eng.closed:
        assert p.exit_qty == p.qty == eng.cfg.fx_quantity
        assert p.mult == 1.0 and p.side == p.direction
        assert p.commission >= 2 * eng.cfg.fx_commission_min - 1e-9   # $2 min on entry and exit
    assert abs(eng.realized() - sum(p.net for p in eng.closed)) < 1e-9
    assert len(eng.active) <= eng.cfg.max_open_positions
    snap = eng.snapshot(now)
    assert snap["asset"] == "fx" and {s["dp"] for s in snap["symbols"]} == {3, 5}
    json.dumps(snap)


def test_fx_kill_switch_flattens_shorts_too():
    eng, gw, now = run_sim(120, asset="fx", symbols=["USD.JPY", "NZD.USD"])
    eng.kill("test")
    for _ in range(80):
        now += 0.1
        gw.step(now)
        eng.step(now)
    assert not eng.active


def test_ib_depth_reset_317_is_not_a_permission_failure():
    from trader.ib_gateway import IBGateway
    from trader.models import Book
    gw = IBGateway(cfg(mode="ib", asset="fx", symbols=["USD.JPY"]), 4002)
    gw._depth_req[1013] = "USD.JPY"
    gw._depth_by_sym["USD.JPY"] = 1013
    gw._depth_raw["USD.JPY"] = {"bids": [(160.1, 1e6)], "asks": [(160.2, 1e6)]}
    gw.books["USD.JPY"] = Book([(160.1, 1e6)], [(160.2, 1e6)], 0.0)
    for _ in range(3):
        gw._on_error(1013, 317, "Market depth data has been RESET.")
    assert gw.depth_available, "317 is routine - depth must stay on"
    assert gw._depth_raw["USD.JPY"] == {"bids": [], "asks": []} and "USD.JPY" not in gw.books


def test_ib_competing_live_session_blocks_until_ticks_return():
    import time as _t
    from trader.ib_gateway import IBGateway
    gw = IBGateway(cfg(mode="ib", asset="fx", symbols=["USD.JPY"]), 4002)
    gw.port = 4002
    gw._md[5] = ("u", "USD.JPY")
    gw._on_error(5, 10197, "No market data during competing live session")
    assert gw.status()["data_blocked"]
    _t.sleep(0.01)
    gw._on_tick(5, 1, 160.1, price=True)       # real-time bid tick arrives again
    st = gw.status()
    assert not st["data_blocked"] and not st["message"].startswith("No market data")


def test_engine_resubscribes_while_data_blocked():
    eng, gw, now = run_sim(5, asset="fx", symbols=["USD.JPY"])
    calls = []
    gw.resubscribe = lambda: calls.append(1)
    real_status = gw.status
    gw.status = lambda: {**real_status(), "data_blocked": True}
    for _ in range(700):                       # 70 s
        now += 0.1
        gw.step(now)
        eng.step(now)
    assert len(calls) == 3                     # at 0 s, 30 s, 60 s
    assert all(b.startswith("no market data") for b in eng.block.values())


# ---- fixes after the first 20-minute FX paper run ---------------------------------
def test_fx_default_universe_drops_usdmxn():
    from trader.config import FX_UNIVERSE
    assert "USD.MXN" not in FX_UNIVERSE and len(FX_UNIVERSE) == 3


def test_round_trip_commission_matches_ib_fx_schedule():
    from trader.costgate import round_trip_commission_bps
    assert abs(round_trip_commission_bps(100_000) - 0.4) < 1e-9          # $2 minimum per order, both ways
    assert abs(round_trip_commission_bps(53_400) - 4.0 / 53_400 * 1e4) < 1e-9
    assert round_trip_commission_bps(0) == 0.0
    assert round_trip_commission_bps(5_000_000) > 0.4 - 1e-9              # >$1M: 0.2 bp, not the minimum


def _model(mean, se=0.0, n=100):
    return {"horizon_s": 25.0, "buckets": {"USD.JPY": [
        {"lo": 0.2, "hi": 0.4, "n": n, "n_raw": n * 20, "mean_bps": mean, "se_bps": se},
        {"lo": 0.4, "hi": 1.01, "n": 5, "n_raw": 50, "mean_bps": 9.0, "se_bps": 0.0}]}}


def test_cost_gate_decisions():
    from trader.costgate import CostGate
    assert not CostGate(None).check("USD.JPY", 0.3, 0.2, 0.4, 0.1).ok              # no model: block everything
    low = CostGate(_model(0.05, 0.02))
    d = low.check("USD.JPY", 0.3, 0.2, 0.4, 0.1)                                    # 0.03 bp vs 0.7 bp cost
    assert not d.ok and "expected" in d.why and abs(d.cost_bps - 0.7) < 1e-9
    assert low.check("USD.JPY", -0.3, 0.2, 0.4, 0.1).expected_bps == d.expected_bps  # sign of the score does not matter
    assert not low.check("USD.JPY", 0.5, 0.2, 0.4, 0.1).ok                          # too few samples in that bucket
    assert not low.check("USD.JPY", 0.1, 0.2, 0.4, 0.1).ok                          # below the lowest bucket
    assert not low.check("NZD.USD", 0.3, 0.2, 0.4, 0.1).ok                          # pair not in the model
    assert CostGate(_model(2.0, 0.2)).check("USD.JPY", 0.3, 0.2, 0.4, 0.1).ok       # 1.8 bp beats 0.7 bp
    assert not CostGate(_model(0.75, 0.2)).check("USD.JPY", 0.3, 0.2, 0.4, 0.1).ok  # mean - SE = 0.55 < 0.7


def test_cost_gate_blocks_entries_in_engine_unless_edge_beats_cost():
    from trader.costgate import CostGate
    blocked = {"horizon_s": 25.0, "buckets": {s: [{"lo": 0.2, "hi": 1.01, "n": 500, "n_raw": 9000,
                                                     "mean_bps": 0.05, "se_bps": 0.01}]
                                                for s in ("USD.JPY", "EUR.JPY", "NZD.USD")}}
    c = cfg(asset="fx", symbols=["USD.JPY", "EUR.JPY", "NZD.USD"], fx_cost_gate=True,
            fx_gate_model="data/models/__does_not_exist__.json", entry_threshold=0.30)
    for model, expect_trades in ((blocked, False), ({**blocked, "buckets": {
            s: [{**r, "mean_bps": 30.0} for r in rows] for s, rows in blocked["buckets"].items()}}, True)):
        gw = SimGateway(c)
        eng = Engine(c, gw, Store(":memory:"))
        eng.cost_gate = CostGate(model)
        now = time.time()
        gw.step(now)
        for _ in range(1500):
            now += 0.1
            gw.step(now)
            eng.step(now)
        assert bool(eng.closed or eng.active) == expect_trades
        if not expect_trades:
            assert eng.gate_stats["checks"] > 0 and eng.gate_stats["passed"] == 0
            assert any(str(b).startswith("cost gate") for b in eng.block.values())


def test_cost_gate_without_model_blocks_and_says_so():
    c = cfg(asset="fx", symbols=["USD.JPY"], fx_cost_gate=True, fx_gate_model="data/models/__does_not_exist__.json")
    eng = Engine(c, SimGateway(c), Store(":memory:"))
    assert not eng.cost_gate.ready
    assert any("no model" in l["msg"] for l in eng.logs)


def test_fx_exits_are_marketable_immediately_except_tp():
    c = cfg(asset="fx", symbols=["USD.JPY", "EUR.JPY", "NZD.USD"])
    gw = SimGateway(c)
    sent = []
    real_place = gw.place
    gw.place = lambda req: (sent.append(req), real_place(req))
    eng = Engine(c, gw, Store(":memory:"))
    now = time.time()
    gw.step(now)
    for _ in range(3000):
        now += 0.1
        gw.step(now)
        eng.step(now)
    exits = [r for r in sent if r.tag.startswith("exit:")]
    assert exits and eng.closed
    for r in exits:
        if r.tag != "exit:TP":
            assert r.limit is None, f"{r.tag} must be a market order, got limit {r.limit}"
    # every closed position carries the trigger bookkeeping used for the slippage report
    for p in eng.closed:
        assert p.trig_ts > 0 and p.exit_first_ts >= p.trig_ts and p.trig_mark > 0
    assert any("slippage" in l["msg"] for l in eng.logs if l["msg"].startswith("CLOSED"))
    rows = eng.store._db.execute("SELECT COUNT(*) FROM exits").fetchone()[0]
    assert rows == len(eng.closed)


def test_stuck_exit_watchdog_resends_cancel_and_warns():
    from trader.engine import Position
    from trader.models import FxSpec
    eng, gw, now = run_sim(2, asset="fx", symbols=["USD.JPY"])
    cancels = []
    gw.cancel = lambda oid: cancels.append(oid)
    pos = Position(1, "USD.JPY", FxSpec("USD.JPY", 1, 0.005), 1, 100_000, 0.4, state="closing")
    pos.exit_oid, pos.exit_first_ts, pos.exit_sent_ts = 5, 100.0, 100.0
    pos.replace_pending, pos.exit_cancel_ts, pos.exit_reason = True, 100.0, "TIME"
    eng._watch_exit(pos, 101.0)
    assert cancels == []                         # not yet unacknowledged long enough
    eng._watch_exit(pos, 103.0)
    assert cancels == [5]                        # cancel re-sent after 2 s
    eng._watch_exit(pos, 107.0)
    assert pos.slow_warned and any(l["msg"].startswith("EXIT SLOW") for l in eng.logs)


def test_entry_probes_record_price_move_for_filled_and_unfilled_entries():
    eng, gw, now = run_sim(300, asset="fx", symbols=["USD.JPY", "EUR.JPY", "NZD.USD"])
    rows = eng.store._db.execute(
        "SELECT filled, move_5, move_10, move_25 FROM entry_probes").fetchall()
    assert rows, "every entry attempt should leave a probe"
    assert all(r[1] is not None and r[2] is not None and r[3] is not None for r in rows)
    assert {r[0] for r in rows} <= {0, 1}
