"""SQLite persistence: trades, equity curve, event log."""
from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  run_id INTEGER, pid INTEGER, mode TEXT, symbol TEXT, contract TEXT, direction INTEGER,
  qty INTEGER, entry_px REAL, exit_px REAL, entry_ts REAL, exit_ts REAL, reason TEXT,
  signal REAL, gross REAL, commission REAL, net REAL,
  PRIMARY KEY (run_id, pid)
);
CREATE TABLE IF NOT EXISTS equity (run_id INTEGER, ts REAL, realized REAL, unrealized REAL);
CREATE TABLE IF NOT EXISTS events (run_id INTEGER, ts REAL, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS exits (
  run_id INTEGER, pid INTEGER, symbol TEXT, reason TEXT, trig_ts REAL, sent_ts REAL, fill_ts REAL,
  trig_mark REAL, exit_px REAL, slip_bps REAL, orders INTEGER, market INTEGER
);
CREATE TABLE IF NOT EXISTS entry_probes (
  run_id INTEGER, ts REAL, symbol TEXT, direction INTEGER, score REAL, filled INTEGER, spread_bps REAL,
  mid0 REAL, move_5 REAL, move_10 REAL, move_25 REAL
);
"""


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)
            self._db.commit()

    def add_trade(self, run_id: int, mode: str, t: dict) -> None:
        self._exec(
            "INSERT OR REPLACE INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, t["pid"], mode, t["symbol"], t["contract"], t["direction"], t["qty"],
             t["entry_px"], t["exit_px"], t["entry_ts"], t["exit_ts"], t["reason"], t["signal"],
             t["gross"], t["commission"], t["net"]),
        )

    def update_commission(self, run_id: int, pid: int, commission: float, net: float) -> None:
        self._exec("UPDATE trades SET commission=?, net=? WHERE run_id=? AND pid=?",
                   (commission, net, run_id, pid))

    def add_exit(self, run_id, pid, symbol, reason, trig_ts, sent_ts, fill_ts, trig_mark, exit_px,
                 slip_bps, orders, market) -> None:
        self._exec("INSERT INTO exits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (run_id, pid, symbol, reason, trig_ts, sent_ts, fill_ts, trig_mark, exit_px, slip_bps,
                    orders, market))

    def add_probe(self, run_id, ts, symbol, direction, score, filled, spread_bps, mid0, m5, m10, m25) -> None:
        self._exec("INSERT INTO entry_probes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (run_id, ts, symbol, direction, score, filled, spread_bps, mid0, m5, m10, m25))

    def add_equity(self, run_id: int, ts: float, realized: float, unrealized: float) -> None:
        self._exec("INSERT INTO equity VALUES (?,?,?,?)", (run_id, ts, realized, unrealized))

    def add_event(self, run_id: int, ts: float, level: str, msg: str) -> None:
        self._exec("INSERT INTO events VALUES (?,?,?,?)", (run_id, ts, level, msg))

    def recent_trades(self, limit: int = 200) -> list:
        with self._lock:
            cur = self._db.execute(
                "SELECT run_id,pid,mode,symbol,contract,direction,qty,entry_px,exit_px,entry_ts,exit_ts,"
                "reason,signal,gross,commission,net FROM trades ORDER BY exit_ts DESC LIMIT ?", (limit,))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._db.close()
