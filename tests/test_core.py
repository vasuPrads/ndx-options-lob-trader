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
