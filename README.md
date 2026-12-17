<div align="center">

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0d1117,50:00ff9c,100:0d1117&height=200&section=header&text=LOB%20Trader&fontSize=60&fontColor=00ff9c&fontAlignY=40&desc=order-book%20pressure%20%E2%86%92%20NASDAQ-100%20options%20%26%20spot%20FX%20%E2%80%A2%20paper%20only&descSize=16&descColor=c9d1d9&descAlignY=62" alt="LOB Trader" />

![Python](https://img.shields.io/badge/Python-3.x-3776AB?style=for-the-badge&logo=python&logoColor=white&labelColor=0d1117)
![FastAPI](https://img.shields.io/badge/FastAPI-WebSocket-009688?style=for-the-badge&logo=fastapi&logoColor=white&labelColor=0d1117)
![IBKR](https://img.shields.io/badge/Interactive%20Brokers-TWS%20API-D6001C?style=for-the-badge&labelColor=0d1117)
![Mode](https://img.shields.io/badge/mode-PAPER%20ONLY-00ff9c?style=for-the-badge&labelColor=0d1117)

</div>

Paper-trades **options on the ten most liquid NASDAQ-100 stocks** through the Interactive Brokers
TWS API, using **limit-order-book pressure on the underlying** as the signal, and shows everything
in a live web dashboard. The same engine also trades **spot FX on IDEALPRO** (`--asset fx`).

> [!WARNING]
> **Paper trading only.** The code refuses live ports (4001/7496) and refuses to run unless every
> account on the session is a paper account (`DU…`).

Watchlist: `NVDA TSLA AAPL AMZN META MSFT GOOGL AVGO AMD NFLX` (edit `trader/config.py`).

## Why this is interesting

Most retail "bots" show a profitable backtest and stop there. This one is built around the opposite
question: **does the signal beat what it costs to trade?** It records the live book, measures the
signal offline, and has a **cost gate** that blocks any entry whose recorded expected move (minus one
standard error) doesn't clear spread + round-trip commission. With today's data it blocks everything.
That result is written down on purpose.

## Architecture

```mermaid
flowchart LR
    subgraph feed[Market data]
        IB[IBKR gateway<br/>L2 depth / top of book]
        SIM[Synthetic market]
    end
    IB --> F
    SIM --> F
    F[features.py<br/>depth-weighted imbalance<br/>microprice offset<br/>2 s momentum] --> S{score ∈ -1..1<br/>≥ 0.55 for 3 ticks}
    S --> CG[costgate.py<br/>edge − 1σ > spread + fees]
    CG --> R[risk.py<br/>caps · cooldown<br/>kill switch · session clock]
    R --> E[engine.py<br/>orders + position ledger]
    E --> IB
    E --> DB[(SQLite<br/>trades · exits · probes)]
    E --> UI[FastAPI + WebSocket<br/>live dashboard]
```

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

## How it trades

1. **Signal** (per stock, ~10 Hz): depth-weighted book imbalance (L2 if your account has depth,
   otherwise top-of-book sizes) + microprice offset + 2-second momentum → `score ∈ [-1, 1]`.
2. **Gate:** `|score| ≥ 0.55` for 3 consecutive ticks.
3. **Contract:** buy a near-ATM **call** (bullish) or **put** (bearish), expiry 2–14 days out; skip if
   the option spread is wider than 6 % of mid or the premium is under $0.30.
4. **Entry:** marketable limit at the ask (+1 tick of protection); cancel if unfilled after 2.5 s.
5. **Exit:** +4 % take-profit, −3 % stop (marked at the bid), 25 s time stop, or signal flip; exits
   are limit-at-bid, re-priced every 1.5 s, escalating to market.
6. **Risk:** ≤ 5 open positions, 1 per stock, ≤ 20 entries/min, 3 s per-stock cooldown, $500 daily
   loss limit (auto kill-switch), no entries in the first 5 / last 15 minutes of the session,
   positions flattened before the close.

All numbers live in `trader/config.py`.

## FX mode (free real-time data)

US stock and option quotes need paid IBKR subscriptions. IDEALPRO **spot FX** quotes and
**L2 depth** are free, so the same order-book engine can also trade currency pairs:

```powershell
# simulated FX market
.\.venv\Scripts\python.exe run.py --asset fx

# IBKR paper, IDEALPRO pairs (USD.JPY EUR.JPY NZD.USD by default; the cost gate is on)
.\.venv\Scripts\python.exe run.py --asset fx --mode ib --max-entries-per-min 5
```

What changes in FX mode:

- **Instrument:** the pair itself, not an option. A bullish book **buys** the pair, a bearish book
  **sells it short**; exits buy back / sell out.
- **Size:** 100,000 base-currency units per trade (`--fx-quantity`). IB's FX commission is about
  0.2 bp of value with a **$2 minimum per order**, so smaller trades pay a much higher rate.
- **Exits in basis points:** +2.0 bp take-profit, −1.5 bp stop (marked at the price you could close
  at), plus the same 25 s time stop and signal-flip exit.
- **Spread filter:** skip if the spread is wider than 1.0 bp.
- **P&L in USD:** JPY P&L is converted with the live USD.JPY rate (EUR.JPY needs USD.JPY in the
  watchlist). USD.MXN is no longer in the default watchlist (its ~1 bp spread cost over half of the
  first paper run's loss); ask for it with `--symbols` if you want it.
- **Session:** Sunday 17:00 – Friday 17:00 ET; flatten 16:45 ET, no trading 16:55–17:15 ET (daily rollover).
- Only these pairs (and USD.MXN) stream with `ibapi` 9.81 from pip; EUR.USD, GBP.USD, crypto and others fail
  with IB error 10285 until `ibapi` is upgraded to IB's newer client.

## What the first live paper run taught

A 20-minute run on the IBKR paper account (threshold 0.30) **lost $225 net**: 21 round trips, 1 winner,
$86 of it commission. The price moved against the entries by ~0.2 bp at mid, and spread plus
commission added another ~0.9 bp. So the code now does the following:

- **Cost gate** (`trader/costgate.py`, on by default with `--mode ib`, `--cost-gate off` to disable):
  an entry is allowed only if the *recorded* expected move for that pair and score bucket, minus one
  standard error, beats spread + round-trip commission + 0.1 bp. Build the model from recordings
  with `scripts\build_cost_gate.py`. With today's data it blocks everything, which is the point.
- **Marketable exits:** every FX exit except take-profit is sent as a market order immediately; a
  take-profit limit rests for one cycle, then goes to market. Exits are no longer cancel-and-resent.
- **Exit diagnostics:** each exit logs trigger→order and order→fill time, order status changes and
  slippage against the price that triggered it; a watchdog re-sends an unacknowledged cancel and
  logs `EXIT SLOW` when an exit has not filled after 6 s. Stored in the `exits` table.
- **Entry probes:** after every entry attempt (filled or not) the mid-price move in the signal's
  direction is recorded at 5, 10 and 25 s (`entry_probes` table, `MISSED` lines in the log). If the
  unfilled entries show a better move than the filled ones, our limit orders are being left behind
  when the signal is right.
- **Offline experiments** (`scripts\experiment_signal.py`): cost gate, a refit score with an
  order-flow-imbalance feature, and a volatility filter, all trained on the first 60 % of a recording
  and judged on the last 40 %.
- **Post-mortem** of any run: `.\.venv\Scripts\python.exe scripts\analyze_run.py`.

## Measuring the signal before trading it

Record the live book and the trader's score (no orders), then test whether the score predicts the
next seconds of price by more than it costs to trade:

```powershell
# record IDEALPRO FX (Ctrl+C to stop, or --hours N); CSV goes to data\recordings\
.\.venv\Scripts\python.exe scripts\record_book.py --asset fx --hours 20

# analyze one or more recordings -> prints a report and saves <file>_report.md
.\.venv\Scripts\python.exe scripts\analyze_recording.py data\recordings\fx_ib_YYYYMMDD_HHMMSS.csv
```

The report shows each feature's correlation with the forward move (1-60 s), the average move by
score bucket, and a back-test that trades like the bot: cross the spread in and out, pay IB
commission, one position per symbol, for several thresholds and holding times. Depth is pinned to
the first three symbols while recording, so their rows always have L2. Stop the trader first: both
need IB's ~3 depth slots. Log out of the live IBKR account everywhere, or IB cuts the paper data.

## Dashboard

KPIs (day P&L, trades/min vs. cap, win rate, open positions, commissions), the 10-stock watchlist
with live book-imbalance meters and signals, an order-book ladder + price/score charts for the
selected stock, open positions, the trade blotter, the equity curve, an activity log, and
**Flatten / Kill switch / Resume** buttons. Vanilla JS, no CDN.

## Layout

```
run.py                    launcher (CLI flags: --mode, --port, --max-entries-per-min, ...)
trader/engine.py          brain: features -> signal -> risk -> orders -> position ledger
trader/features.py        LOB features          trader/strategy.py   entry gate + exit rules
trader/costgate.py        recorded-edge vs. cost gate
trader/risk.py            limits, kill switch, session clock
trader/ib_gateway.py      IBKR (ibapi) gateway  trader/sim_gateway.py synthetic market
trader/server.py          FastAPI + WebSocket   trader/store.py      SQLite (data/trader.db)
ui/index.html             dashboard (vanilla JS, no CDN)
scripts/                  record_book, analyze_recording, analyze_run, build_cost_gate,
                          experiment_signal, ib_order_smoke_test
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

<div align="center">
<sub>Not financial advice. Research code. Paper money only.</sub>
</div>
