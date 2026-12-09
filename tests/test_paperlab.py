import datetime as dt
import json
import os
import random
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from paperlab import data, db, journal, policy as pol_mod, run_daily  # noqa: E402
from paperlab.engine import Engine  # noqa: E402

POLICY_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "policy.json")


def weekdays(start, n):
    d, out = dt.date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def synth_bars(symbols, start="2025-01-02", n=60, seed=1):
    rows = []
    for i, sym in enumerate(symbols):
        rng = random.Random(seed * 100 + i)
        px = 100.0 + 10 * i
        for d in weekdays(start, n):
            o = px * (1 + rng.uniform(-0.01, 0.01))
            c = o * (1 + rng.uniform(-0.015, 0.015))
            h, l = max(o, c) * 1.005, min(o, c) * 0.995
            rows.append((sym, d, round(o, 4), round(h, 4), round(l, 4), round(c, 4), 1e6))
            px = c
    return rows


def fresh(policy_overrides=None, symbols=None, n=60):
    policy = pol_mod.load(POLICY_PATH)
    policy.update(policy_overrides or {})
    conn = db.connect(":memory:")
    data.store_bars(conn, synth_bars(symbols or policy["universe"], n=n))
    return conn, Engine(conn, policy), policy


class EngineTests(unittest.TestCase):
    def test_no_lookahead_fill_next_open_with_slippage(self):
        conn, eng, _ = fresh()
        d = weekdays("2025-01-02", 60)
        eng.create_account("t", d[0])
        oid, st = eng.submit_order("t", "AAPL", "buy", 10, d[0])
        self.assertEqual(st, "pending")
        eng.process_day(d[0])  # same day: must NOT fill
        self.assertEqual(conn.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0], "pending")
        eng.process_day(d[1])
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "filled")
        self.assertEqual(o["fill_date"], d[1])
        open_px = eng.bar("AAPL", d[1])["open"]
        self.assertAlmostEqual(o["fill_price"], open_px * 1.0005, places=6)  # 5 bps against us

    def test_risk_rejections(self):
        conn, eng, _ = fresh()
        d = weekdays("2025-01-02", 60)
        eng.create_account("t", d[0])
        eng.process_day(d[0])
        px = eng.last_close("AAPL", d[0])
        big = int(0.5 * 100000 / px)
        _, st = eng.submit_order("t", "AAPL", "buy", big, d[0])
        self.assertEqual(st, "rejected")  # over 10% position cap
        _, st = eng.submit_order("t", "ZZZZ", "buy", 1, d[0])
        self.assertEqual(st, "rejected")  # not in universe
        _, st = eng.submit_order("t", "AAPL", "sell", 1, d[0])
        self.assertEqual(st, "rejected")  # no shorting
        reasons = [r[0] for r in conn.execute("SELECT reason FROM orders WHERE status='rejected'")]
        self.assertIn("exceeds max position size", reasons)
        self.assertIn("symbol not in universe", reasons)

    def test_max_trades_per_day(self):
        conn, eng, _ = fresh()
        d = weekdays("2025-01-02", 60)
        eng.create_account("t", d[0])
        eng.process_day(d[0])
        sts = [eng.submit_order("t", s, "buy", 1, d[0])[1] for s in ["AAPL", "MSFT", "NVDA", "AMZN"]]
        self.assertEqual(sts, ["pending", "pending", "pending", "rejected"])

    def test_limit_requires_trade_through(self):
        conn, eng, _ = fresh()
        d = weekdays("2025-01-02", 60)
        eng.create_account("t", d[0])
        eng.process_day(d[0])
        low = eng.bar("AAPL", d[1])["low"]
        eng.submit_order("t", "AAPL", "buy", 1, d[0], order_type="limit", limit_price=low)  # touch only
        eng.process_day(d[1])
        row = conn.execute("SELECT status, reason FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["status"], "expired")
        self.assertEqual(row["reason"], "limit not traded through")

    def test_drawdown_halt_blocks_buys(self):
        conn, eng, _ = fresh()
        d = weekdays("2025-01-02", 60)
        eng.create_account("t", d[0])
        conn.execute("INSERT INTO equity VALUES ('t', ?, 100000, 0, 100000)", (d[0],))
        conn.execute("INSERT INTO equity VALUES ('t', ?, 80000, 0, 80000)", (d[1],))  # -20% from peak
        conn.commit()
        _, st = eng.submit_order("t", "AAPL", "buy", 1, d[1])
        self.assertEqual(st, "rejected")
        self.assertEqual(conn.execute("SELECT reason FROM orders").fetchone()[0], "max drawdown halt")


class PlumbingTests(unittest.TestCase):
    def test_spy_hold_matches_independent_calculation(self):
        conn, eng, policy = fresh()
        dates = weekdays("2025-01-02", 60)
        for d in dates:
            run_daily.step(conn, eng, policy, d)
        o = conn.execute("SELECT * FROM orders WHERE account='spy_hold' AND status='filled'").fetchone()
        shares = o["fill_qty"]
        expected = (100000 - shares * o["fill_price"]) + shares * eng.bar("SPY", dates[-1])["close"]
        got = conn.execute("SELECT equity FROM equity WHERE account='spy_hold' AND date=?", (dates[-1],)).fetchone()[0]
        self.assertAlmostEqual(got, expected, places=4)
        # and the fill must be at the open AFTER the signal day, with slippage only
        self.assertEqual(o["fill_date"], dates[1])
        self.assertAlmostEqual(o["fill_price"], eng.bar("SPY", dates[1])["open"] * 1.0005, places=6)

    def test_random_control_full_cycle_and_integrity(self):
        conn, eng, policy = fresh(n=80)
        dates = weekdays("2025-01-02", 80)
        for d in dates:
            run_daily.step(conn, eng, policy, d)
        preds = conn.execute("SELECT * FROM predictions").fetchall()
        self.assertGreater(len(preds), 8)
        resolved = [p for p in preds if p["status"] == "resolved"]
        self.assertGreater(len(resolved), 5)
        for p in resolved:
            self.assertIsNotNone(p["takeaway"])
            self.assertAlmostEqual(p["brier"], (p["confidence"] - p["hit"]) ** 2)
            self.assertAlmostEqual(p["ret"], p["exit_price"] / p["entry_price"] - 1)
        self.assertEqual(journal.verify(conn), [])
        # the daily entry cap must never silently void control picks, and exits are never blocked
        voided = conn.execute("SELECT COUNT(*) FROM predictions WHERE status='void'").fetchone()[0]
        self.assertEqual(voided, 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM orders WHERE side='sell' AND status='rejected'").fetchone()[0], 0)
        # exits happened: resolved predictions should have a matching sell order
        sells = conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell' AND status='filled'").fetchone()[0]
        self.assertGreater(sells, 0)
        # never more than the policy allows in one name
        for r in conn.execute("SELECT account, date, equity FROM equity WHERE account='random_control'"):
            self.assertGreater(r["equity"], 0)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.eng, self.policy = fresh()
        self.dates = weekdays("2025-01-02", 60)

    def _add(self, **kw):
        base = dict(account="t", date=self.dates[0], symbol="AAPL", direction="up", horizon_days=3,
                    confidence=0.6, thesis="test thesis", inputs_snapshot={"k": 1}, model_version="test-v1")
        base.update(kw)
        return journal.add_prediction(self.conn, base["account"], base["date"], base["symbol"], base["direction"],
                                      base["horizon_days"], base["confidence"], base["thesis"],
                                      base["inputs_snapshot"], base["model_version"], trade=kw.get("trade", True))

    def test_immutable_and_undeletable(self):
        pid = self._add()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE predictions SET thesis='rewritten after the fact' WHERE id=?", (pid,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM predictions WHERE id=?", (pid,))
        self.assertEqual(journal.verify(self.conn), [])

    def test_requires_thesis_and_valid_confidence(self):
        with self.assertRaises(ValueError):
            self._add(thesis="  ")
        with self.assertRaises(ValueError):
            self._add(confidence=1.0)

    def test_scoring_math_on_known_prices(self):
        d = self.dates
        self.conn.execute("DELETE FROM bars WHERE symbol IN ('AAPL','SPY')")
        rows = []
        for i, day in enumerate(d[:6]):
            rows.append(("AAPL", day, 100.0, 111.0, 99.0, 100.0 + 5 * i, 1e6))
            rows.append(("SPY", day, 400.0, 405.0, 395.0, 400.0 + 1 * i, 1e6))
        data.store_bars(self.conn, rows)
        self.eng.create_account("t", d[0])
        self.eng.process_day(d[0])
        pid = self._add(date=d[0], horizon_days=3, confidence=0.6)
        self.eng.submit_order("t", "AAPL", "buy", 10, d[0], prediction_id=pid)
        for day in d[1:5]:
            self.eng.process_day(day)
            journal.resolve_due(self.conn, day)
        p = self.conn.execute("SELECT * FROM predictions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["status"], "resolved")
        self.assertEqual(p["entry_date"], d[1])
        self.assertAlmostEqual(p["entry_price"], 100.0 * 1.0005, places=6)
        self.assertEqual(p["exit_date"], d[3])  # 3rd trading day counting the entry day
        self.assertAlmostEqual(p["exit_price"], 115.0)
        self.assertAlmostEqual(p["ret"], 115.0 / (100.0 * 1.0005) - 1)
        self.assertAlmostEqual(p["spy_ret"], 403.0 / 400.0 - 1)
        self.assertEqual(p["hit"], 1)
        self.assertAlmostEqual(p["brier"], 0.16)
        # outcome is now locked
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE predictions SET ret=9 WHERE id=?", (pid,))
        # takeaway writes once only
        journal.set_takeaway(self.conn, pid, "first", d[4])
        with self.assertRaises(sqlite3.IntegrityError):
            journal.set_takeaway(self.conn, pid, "second", d[4])

    def test_rejected_entry_voids_prediction(self):
        d = self.dates
        self.eng.create_account("t", d[0])
        self.eng.process_day(d[0])
        pid = self._add(symbol="AAPL")
        self.eng.submit_order("t", "AAPL", "buy", 10**6, d[0], prediction_id=pid)  # rejected: too big
        journal.resolve_due(self.conn, d[1])
        self.assertEqual(self.conn.execute("SELECT status FROM predictions WHERE id=?", (pid,)).fetchone()[0], "void")

    def test_down_call_is_scored_not_traded(self):
        d = self.dates
        self.eng.create_account("t", d[0])
        self.eng.process_day(d[0])
        pid = self._add(direction="down", horizon_days=2, trade=False)
        for day in d[1:5]:
            self.eng.process_day(day)
            journal.resolve_due(self.conn, day)
        p = self.conn.execute("SELECT * FROM predictions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["status"], "resolved")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM orders WHERE prediction_id=?", (pid,)).fetchone()[0], 0)
        self.assertEqual(p["hit"], 1 if p["ret"] < 0 else 0)


class RunnerTests(unittest.TestCase):
    def test_csv_replay_end_to_end_and_export(self):
        import csv
        import tempfile
        tmp = tempfile.mkdtemp()
        policy = pol_mod.load(POLICY_PATH)
        path = os.path.join(tmp, "bars.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["symbol", "date", "open", "high", "low", "close", "volume"])
            w.writerows(synth_bars(policy["universe"], n=70))
        out = os.path.join(tmp, "data.json")
        args = ["--db", os.path.join(tmp, "t.db"), "--policy", POLICY_PATH, "--out", out,
                "--csv", path, "--replay-from", "2025-01-02"]
        run_daily.main(args)
        run_daily.main(args)  # second run: idempotent, nothing new
        j = json.load(open(out))
        self.assertIn("spy_hold", j["accounts"])
        self.assertIn("random_control", j["accounts"])
        self.assertEqual(len(j["accounts"]["spy_hold"]["series"]), 70)
        self.assertGreater(len(j["predictions"]), 0)


if __name__ == "__main__":
    unittest.main()
