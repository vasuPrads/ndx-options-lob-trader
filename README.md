# NDX Options · LOB Trader

Paper-trades **options on the ten most liquid NASDAQ-100 stocks** through the Interactive Brokers
TWS API, using **limit-order-book pressure on the underlying** as the signal, and shows everything
in a live web dashboard.

> **Paper trading only.** The code refuses live ports (4001/7496) and refuses to run unless every
> account on the session is a paper account (`DU…`).

Watchlist: `NVDA TSLA AAPL AMZN META MSFT GOOGL AVGO AMD NFLX` (edit `trader/config.py`).

## Quick start (Windows / PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 1) Synthetic market - works anywhere, any time. Opens http://127.0.0.1:8000
.\.venv\Scripts\python.exe run.py

# 2) Your IBKR paper session (Gateway paper 4002 or TWS paper 7497, auto-detected)
.\.venv\Scripts\python.exe run.py --mode ib

# Tests (virtual clock, ~15 s)
.\.venv\Scripts\python.exe -m pytest -q
```

## What the dashboard shows

KPIs (day P&L, trades/min vs. cap, win rate, open positions, commissions), the 10-stock watchlist
with live book-imbalance meters and signals, an order-book ladder + price/score charts for the
selected stock, open positions, the trade blotter, the equity curve, an activity log, and
**Flatten / Kill switch / Resume** buttons.

## How it trades

1. **Signal** (per stock, ~10 Hz): depth-weighted book imbalance (L2 if your account has depth,
   otherwise top-of-book sizes) + microprice offset + 2-second momentum → `score ∈ [-1, 1]`.
2. **Gate:** `|score| ≥ 0.55` for 3 consecutive ticks.
3. **Contract:** buy a near-ATM **call** (bullish) or **put** (bearish), expiry 2–14 days out; skip if
   the option spread is wider than 6 % of mid or the premium is under $0.30.
4. **Entry:** marketable limit at the ask (+1 tick of protection); cancel if unfilled after 2.5 s.
5. **Exit:** +4 % take-profit, −5 % stop (marked at the bid), 25 s time stop, or signal flip; exits
   are limit-at-bid, re-priced every 1.5 s, escalating to market.
6. **Risk:** ≤ 5 open positions, 1 per stock, ≤ 20 entries/min, 3 s per-stock cooldown, $500 daily
   loss limit (auto kill-switch), no entries in the first 5 / last 15 minutes of the session,
   positions flattened before the close.

All numbers live in `trader/config.py`.

## Layout

```
run.py                    launcher (CLI flags: --mode, --port, --max-entries-per-min, ...)
trader/engine.py          brain: features -> signal -> risk -> orders -> position ledger
trader/features.py        LOB features          trader/strategy.py   entry gate + exit rules
trader/risk.py            limits, kill switch, session clock
trader/ib_gateway.py      IBKR (ibapi) gateway  trader/sim_gateway.py synthetic market
trader/server.py          FastAPI + WebSocket   trader/store.py      SQLite (data/trader.db)
ui/index.html             dashboard (vanilla JS, no CDN)
scripts/ib_order_smoke_test.py   place + cancel one non-fillable paper order
```

## Things to know before trusting any result

- **Real-time data is required.** With delayed (15-min) quotes the engine blocks every entry. You
  need US equity + OPRA option streaming subscriptions on the live account, and market-data sharing
  to the paper account enabled (Account Management → Settings).
- **L2 depth is optional.** Without a depth subscription (e.g. NASDAQ TotalView) the engine
  automatically falls back to top-of-book sizes — a weaker signal.
- **Gateway must allow orders:** untick *Configure → Settings → API → Settings → Read-Only API*.
- **Commissions dominate at this frequency.** 20 round trips/min is roughly $26+/min in option
  commissions on IB tiered pricing (≈$0.65/contract, $1 min per order), plus the bid-ask spread.
  The $500 daily-loss limit can be reached by costs alone.
- **Paper fills are optimistic** (no queue position, no market impact), and the sim feed is rigged so
  book pressure predicts price. Neither paper P&L nor sim P&L is evidence of a real edge.
- Positions are not recovered across restarts; close anything left open in Gateway/TWS.
- US market holidays are not in the session clock (stale-quote checks still stop entries).
