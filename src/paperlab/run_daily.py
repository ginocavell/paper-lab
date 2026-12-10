"""Daily runner.

Usage (normally run by the GitHub Action after the market closes):
    python -m paperlab.run_daily                       # fetch real data, step forward from the latest day
    python -m paperlab.run_daily --csv bars.csv        # use a CSV instead of the API (offline)
    python -m paperlab.run_daily --replay-from 2025-01-02   # replay history with the control strategies

Each trading day is stepped in this order:
  1. fill queued orders at today's open      4. queue exit orders (horizon reached, or stop-out)
  2. mark every account to today's close     5. strategies queue new orders (fill on a LATER day)
  3. score predictions whose horizon ended   6. write takeaways, export dashboard data

After stepping, if the AI is switched on in config/policy.json ("ai": {"enabled": true}), the run also publishes
today's packet (docs/packet.txt) and ingests any new rating files from data/ai_inbox/.
"""
import argparse
import datetime as dt
import json
import os
import sys

from . import ai, data, db, export, features, journal, policy as pol_mod
from .engine import Engine
from .strategies import STRATEGIES


# The original 15-stock universe: the live controls depend on these, so failing to load one is fatal.
ORIGINAL_CORE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "JPM", "XOM", "UNH", "COST", "HD", "PG", "LLY"]


def get_meta(conn, key):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def set_meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def market_closed_through(now=None):
    """Latest date whose daily bar is final: today only once the US market has closed (4:30 PM ET), else yesterday."""
    now = now or dt.datetime.now(dt.timezone.utc)
    et = ai._et()
    local = now.astimezone(et)
    day = local.date() if (local.hour, local.minute) >= (16, 30) else local.date() - dt.timedelta(days=1)
    return day.isoformat()


def step(conn, engine, policy, date):
    for s in STRATEGIES:
        engine.create_account(s.account, date)
    engine.process_day(date)
    engine.queue_stops(date)
    for pid in journal.resolve_due(conn, date, policy["benchmark"], policy.get("sectors")):
        o = conn.execute("SELECT account, symbol, fill_qty FROM orders WHERE prediction_id=? AND side='buy' AND status='filled'",
                         (pid,)).fetchone()
        if o and o["fill_qty"]:
            held = engine.position_qty(o["account"], o["symbol"])
            pending = conn.execute(
                "SELECT COALESCE(SUM(qty),0) s FROM orders WHERE account=? AND symbol=? AND side='sell' AND status='pending'",
                (o["account"], o["symbol"])).fetchone()["s"]
            qty = int(min(o["fill_qty"], held - pending))  # a stop-out may already have sold some or all of it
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
    ap.add_argument("--lookback-days", type=int, default=150, help="how far back to fetch on a normal run")
    ap.add_argument("--criteria", default="config/criteria.json")
    ap.add_argument("--inbox", default="data/ai_inbox")
    ap.add_argument("--packet-out", default="docs/packet.txt")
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
        wanted = list(dict.fromkeys(list(policy["universe"]) + list(policy.get("sector_etfs", [])) + [bench]))
        core = set([bench, "QQQ"] + list(policy.get("sector_etfs", [])) + ORIGINAL_CORE)
        warnings = []
        rows = data.fetch_alpaca_bars(wanted, start, key, secret, core=core, warnings=warnings)
        print(f"fetched {data.store_bars(conn, rows)} bars for {len({r[0] for r in rows})} symbols")
        for w in warnings:
            print("WARNING:", w)
        set_meta(conn, "data_warnings", json.dumps(warnings))

    last = get_meta(conn, "last_processed")
    dates = trading_dates(conn, bench, last)
    if not args.csv and not args.replay_from:
        # never score a day whose bar is still forming (e.g. a manual run during market hours)
        limit = market_closed_through()
        dates = [d for d in dates if d <= limit]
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

    notes = []
    if policy["ai"]["enabled"]:
        done = get_meta(conn, "last_processed")
        if done:
            packet = ai.build_packet(conn, engine, policy, done)
            os.makedirs(os.path.dirname(os.path.abspath(args.packet_out)), exist_ok=True)
            with open(args.packet_out, "w") as f:
                f.write(ai.render_prompt(packet, policy))
            print(f"packet for {done} ({len(packet['candidates'])} stocks, sha {packet['sha']}) -> {args.packet_out}")
        for fname, status, msg in ai.ingest_inbox(conn, engine, policy, args.inbox,
                                                  commit_time=os.environ.get("COMMIT_TIME") or None):
            print(f"inbox {fname}: {status}: {msg}")
        bad = journal.verify(conn)
        if bad:
            sys.exit(f"INTEGRITY FAILURE: prediction records altered: {bad}")
    else:
        notes.append("The AI is switched off. Only the control accounts are running.")
    warn = get_meta(conn, "data_warnings")
    if warn and json.loads(warn):
        notes.append("Some tickers could not be loaded and were skipped: " + "; ".join(json.loads(warn)))
    last_done = get_meta(conn, "last_processed")
    if last_done:
        n_el = len(features.eligible(conn, policy, last_done))
        notes.append(f"{n_el} stocks passed the liquidity filter on {last_done}.")
    criteria = None
    if args.criteria and os.path.exists(args.criteria):
        with open(args.criteria) as f:
            criteria = json.load(f)
    export.write(conn, policy, args.out, criteria, notes)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
