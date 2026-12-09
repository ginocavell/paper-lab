"""Daily runner.

Usage (normally run by the GitHub Action after the market closes):
    python -m paperlab.run_daily                       # fetch real data, step forward from the latest day
    python -m paperlab.run_daily --csv bars.csv        # use a CSV instead of the API (offline)
    python -m paperlab.run_daily --replay-from 2025-01-02   # replay history with the control strategies

Each trading day is stepped in this order:
  1. fill queued orders at today's open      4. queue exit orders for resolved predictions
  2. mark every account to today's close     5. strategies queue new orders (fill on a LATER day)
  3. score predictions whose horizon ended   6. write takeaways, export dashboard data
"""
import argparse
import datetime as dt
import os
import sys

from . import data, db, export, journal, policy as pol_mod
from .engine import Engine
from .strategies import STRATEGIES


def get_meta(conn, key):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def set_meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def step(conn, engine, policy, date):
    for s in STRATEGIES:
        engine.create_account(s.account, date)
    engine.process_day(date)
    for pid in journal.resolve_due(conn, date, policy["benchmark"]):
        o = conn.execute("SELECT account, symbol, fill_qty FROM orders WHERE prediction_id=? AND side='buy' AND status='filled'",
                         (pid,)).fetchone()
        if o and o["fill_qty"]:
            held = engine.position_qty(o["account"], o["symbol"])
            qty = int(min(o["fill_qty"], held))
            if qty > 0:
                engine.submit_order(o["account"], o["symbol"], "sell", qty, date, prediction_id=pid,
                                    reason=f"exit at horizon (prediction {pid})")
    for s in STRATEGIES:
        s.generate(engine, conn, date)
    journal.write_takeaways(conn, date)
    set_meta(conn, "last_processed", date)


def trading_dates(conn, benchmark, after, upto=None):
    q = "SELECT date FROM bars WHERE symbol=? AND date>?"
    args = [benchmark, after or ""]
    if upto:
        q += " AND date<=?"
        args.append(upto)
    return [r["date"] for r in conn.execute(q + " ORDER BY date", args)]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/paperlab.db")
    ap.add_argument("--policy", default="config/policy.json")
    ap.add_argument("--out", default="docs/data.json")
    ap.add_argument("--csv", help="load bars from CSV instead of the Alpaca API")
    ap.add_argument("--replay-from", help="YYYY-MM-DD: replay history from this date (control strategies only)")
    ap.add_argument("--lookback-days", type=int, default=30, help="how far back to fetch on a normal run")
    args = ap.parse_args(argv)

    policy = pol_mod.load(args.policy)
    conn = db.connect(args.db)
    engine = Engine(conn, policy)
    bench = policy["benchmark"]

    if args.csv:
        data.load_csv(conn, args.csv)
    else:
        key, secret = os.environ.get("ALPACA_KEY_ID"), os.environ.get("ALPACA_SECRET")
        if not (key and secret):
            sys.exit("Set ALPACA_KEY_ID and ALPACA_SECRET (free Alpaca account), or pass --csv.")
        start = args.replay_from or (dt.date.today() - dt.timedelta(days=args.lookback_days)).isoformat()
        rows = data.fetch_alpaca_bars(sorted(set(policy["universe"]) | {bench}), start, key, secret)
        print(f"fetched {data.store_bars(conn, rows)} bars")

    last = get_meta(conn, "last_processed")
    dates = trading_dates(conn, bench, last)
    if not dates:
        print("no new trading days")
    else:
        if last is None and not args.replay_from:
            dates = dates[-1:]  # first run: start forward from the latest day only
        elif last is None and args.replay_from:
            dates = [d for d in dates if d >= args.replay_from]
        for d in dates:
            step(conn, engine, policy, d)
        print(f"processed {len(dates)} day(s), through {dates[-1]}")

    bad = journal.verify(conn)
    if bad:
        sys.exit(f"INTEGRITY FAILURE: prediction records altered: {bad}")
    export.write(conn, policy, args.out)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
