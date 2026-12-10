"""SQLite storage. Prediction records are protected by triggers so they cannot be edited or deleted."""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars(
  symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY(symbol, date));
CREATE TABLE IF NOT EXISTS accounts(name TEXT PRIMARY KEY, start_cash REAL, cash REAL, created TEXT);
CREATE TABLE IF NOT EXISTS positions(
  account TEXT, symbol TEXT, qty REAL, avg_cost REAL, PRIMARY KEY(account, symbol));
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, symbol TEXT, side TEXT, qty REAL,
  order_type TEXT, limit_price REAL, created_date TEXT, status TEXT, prediction_id INTEGER,
  fill_date TEXT, fill_price REAL, fill_qty REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS equity(
  account TEXT, date TEXT, cash REAL, positions_value REAL, equity REAL,
  PRIMARY KEY(account, date));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS predictions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account TEXT, created_date TEXT, symbol TEXT, direction TEXT, horizon_days INTEGER,
  confidence REAL, thesis TEXT, inputs_snapshot TEXT, model_version TEXT, plan_json TEXT, hash TEXT,
  status TEXT DEFAULT 'open',
  entry_date TEXT, entry_price REAL, exit_date TEXT, exit_price REAL,
  ret REAL, spy_ret REAL, excess REAL, hit INTEGER, brier REAL,
  takeaway TEXT, takeaway_date TEXT,
  sector_ret REAL, excess_sector REAL);
CREATE TABLE IF NOT EXISTS snapshots(date TEXT PRIMARY KEY, sha TEXT, packet_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ingest_log(
  file TEXT PRIMARY KEY, file_sha TEXT, status TEXT, message TEXT, processed_at TEXT);

CREATE TRIGGER IF NOT EXISTS predictions_core_immutable
BEFORE UPDATE OF account, created_date, symbol, direction, horizon_days, confidence,
  thesis, inputs_snapshot, model_version, plan_json, hash ON predictions
BEGIN SELECT RAISE(ABORT, 'prediction record is immutable'); END;

CREATE TRIGGER IF NOT EXISTS predictions_outcome_locked
BEFORE UPDATE OF entry_date, entry_price, exit_date, exit_price, ret, spy_ret, excess, hit, brier
ON predictions WHEN OLD.status IN ('resolved', 'void')
BEGIN SELECT RAISE(ABORT, 'resolved outcome is locked'); END;

CREATE TRIGGER IF NOT EXISTS predictions_takeaway_once
BEFORE UPDATE OF takeaway ON predictions WHEN OLD.takeaway IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'takeaway already written'); END;

CREATE TRIGGER IF NOT EXISTS predictions_no_delete
BEFORE DELETE ON predictions
BEGIN SELECT RAISE(ABORT, 'predictions cannot be deleted'); END;
"""


# Added after the first release. Older databases get these columns/triggers on connect (safe to repeat).
LATE_COLUMNS = [("predictions", "sector_ret", "REAL"), ("predictions", "excess_sector", "REAL")]
LATE_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS predictions_outcome_locked_sector
BEFORE UPDATE OF sector_ret, excess_sector ON predictions WHEN OLD.status IN ('resolved', 'void')
BEGIN SELECT RAISE(ABORT, 'resolved outcome is locked'); END;
"""


def migrate(conn):
    for table, col, typ in LATE_COLUMNS:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.executescript(LATE_TRIGGERS)
    conn.commit()


def connect(path):
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn
