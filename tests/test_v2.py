"""Tests for v2: wider universe, risk rules, rule baselines, sector-relative scoring, AI intake, statistics, migration."""
import datetime as dt
import json
import os
import random
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from paperlab import ai, data, db, export, features, journal, policy as pol_mod, run_daily, strategies  # noqa: E402
from paperlab.engine import Engine  # noqa: E402
from test_paperlab import POLICY_PATH, synth_bars, weekdays  # noqa: E402

STOCKS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "JPM", "XOM", "UNH", "COST", "HD", "PG", "LLY", "TSLA"]
ETFS = ["SPY", "QQQ", "XLK", "XLC", "XLY", "XLP", "XLV", "XLF", "XLE", "XLI", "XLB", "XLU", "XLRE"]
DATES = weekdays("2025-01-02", 90)

LEGACY_SCHEMA = """
CREATE TABLE bars(symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, PRIMARY KEY(symbol, date));
CREATE TABLE accounts(name TEXT PRIMARY KEY, start_cash REAL, cash REAL, created TEXT);
CREATE TABLE positions(account TEXT, symbol TEXT, qty REAL, avg_cost REAL, PRIMARY KEY(account, symbol));
CREATE TABLE orders(id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, symbol TEXT, side TEXT, qty REAL, order_type TEXT,
  limit_price REAL, created_date TEXT, status TEXT, prediction_id INTEGER, fill_date TEXT, fill_price REAL, fill_qty REAL, reason TEXT);
CREATE TABLE equity(account TEXT, date TEXT, cash REAL, positions_value REAL, equity REAL, PRIMARY KEY(account, date));
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE predictions(id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, created_date TEXT, symbol TEXT, direction TEXT,
  horizon_days INTEGER, confidence REAL, thesis TEXT, inputs_snapshot TEXT, model_version TEXT, plan_json TEXT, hash TEXT,
  status TEXT DEFAULT 'open', entry_date TEXT, entry_price REAL, exit_date TEXT, exit_price REAL, ret REAL, spy_ret REAL,
  excess REAL, hit INTEGER, brier REAL, takeaway TEXT, takeaway_date TEXT);
CREATE TRIGGER predictions_no_delete BEFORE DELETE ON predictions BEGIN SELECT RAISE(ABORT, 'predictions cannot be deleted'); END;
"""


try:
    from zoneinfo import ZoneInfo
    ZoneInfo("America/New_York")
    HAVE_TZ = True
except Exception:  # pragma: no cover
    HAVE_TZ = False


def put(conn, sym, dates, closes, opens=None, vols=None):
    rows = []
    for i, (d, c) in enumerate(zip(dates, closes)):
        o = opens[i] if opens else c
        v = vols[i] if vols else 1e6
        rows.append((sym, d, o, max(o, c) * 1.001, min(o, c) * 0.999, c, v))
    data.store_bars(conn, rows)


def lab(symbols=None, n=90, ai_on=False, max_candidates=12, tweak=None):
    policy = pol_mod.load(POLICY_PATH)
    policy["ai"]["enabled"] = ai_on
    policy["packet"]["max_candidates"] = max_candidates
    if tweak:
        tweak(policy)
    conn = db.connect(":memory:")
    data.store_bars(conn, synth_bars(symbols or (STOCKS + ETFS), start=DATES[0], n=n))
    return conn, Engine(conn, policy), policy


class MigrationTests(unittest.TestCase):
    def test_legacy_database_upgrades_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            c = sqlite3.connect(path)
            c.executescript(LEGACY_SCHEMA)
            c.execute("INSERT INTO predictions(account,created_date,symbol,direction,horizon_days,confidence,thesis,"
                      "inputs_snapshot,model_version,plan_json,hash) VALUES ('random_control','2026-12-09','HD','up',5,0.5,'t','{}','m','{}','h')")
            c.commit()
            c.close()
            conn = db.connect(path)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(predictions)")}
            self.assertTrue({"sector_ret", "excess_sector"} <= cols)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 1)
            db.connect(path)  # second connect must be a harmless no-op
            conn.execute("UPDATE predictions SET status='resolved' WHERE id=1")
            with self.assertRaises(sqlite3.DatabaseError):  # the new sector columns are locked once resolved
                conn.execute("UPDATE predictions SET sector_ret=0.5 WHERE id=1")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM predictions WHERE id=1")


class FeatureTests(unittest.TestCase):
    def test_features_ignore_the_future(self):
        conn, _, _ = lab(["AAPL", "SPY"])
        f1 = features.features(conn, "AAPL", DATES[40])
        data.store_bars(conn, [("AAPL", DATES[41], 1.0, 1.0, 1.0, 1.0, 1.0)])  # a crash AFTER the date
        f2 = features.features(conn, "AAPL", DATES[40])
        self.assertEqual(f1, f2)
        self.assertIsNone(features.features(conn, "AAPL", "2030-01-01"))  # no bar on that date

    def test_liquidity_and_history_filters(self):
        policy = pol_mod.load(POLICY_PATH)
        conn = db.connect(":memory:")
        D = DATES[:40]
        put(conn, "AAPL", D, [100.0] * 40)                          # liquid
        put(conn, "MSFT", D, [3.0] * 40)                            # penny price
        put(conn, "NVDA", D, [100.0] * 40, vols=[100.0] * 40)       # illiquid ($10k a day)
        put(conn, "AMZN", D[-10:], [100.0] * 10)                    # too little history
        put(conn, "SPY", D, [100.0] * 40)
        got = features.eligible(conn, policy, D[-1])
        self.assertEqual(sorted(got), ["AAPL"])

    def test_candidate_sample_is_seeded_and_unbiased_in_size(self):
        feats = {f"S{i}": {} for i in range(100)}
        a = features.sample_candidates(feats, 60, 7, "2026-12-17")
        b = features.sample_candidates(feats, 60, 7, "2026-12-17")
        c = features.sample_candidates(feats, 60, 7, "2026-12-18")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 60)
        self.assertNotEqual(a, c)  # different day, different sample: coverage rotates


class RiskRuleTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.eng, self.policy = lab(["AAPL", "MSFT", "NVDA", "SPY"])
        self.d = DATES

    def test_volatility_sizing_shrinks_jumpy_stocks(self):
        rng = random.Random(3)
        calm = [100 * (1 + 0.001 * ((i % 2) - 0.5)) for i in range(90)]
        wild, px = [], 100.0
        for _ in range(90):
            px *= 1 + rng.choice([-0.05, 0.05])
            wild.append(px)
        put(self.conn, "AAPL", self.d, calm)
        put(self.conn, "NVDA", self.d, wild)
        self.eng.create_account("ai_news", self.d[0])
        q_calm = self.eng.suggest_qty("ai_news", "AAPL", self.d[60]) * calm[60]
        q_wild = self.eng.suggest_qty("ai_news", "NVDA", self.d[60]) * wild[60]
        self.assertLess(q_wild, 0.5 * q_calm)
        self.assertLessEqual(q_calm, 0.10 * 100000 + 1)  # never above the max position size

    def test_sector_cap_blocks_the_fourth_tech_stock(self):
        self.policy["accounts"]["ai_news"]["max_sector_pct"] = 0.25
        for s in ("AAPL", "MSFT", "NVDA"):
            put(self.conn, s, self.d, [100.0] * 90)
        self.eng.create_account("ai_news", self.d[0])
        res = []
        for s in ("AAPL", "MSFT", "NVDA"):
            res.append(self.eng.submit_order("ai_news", s, "buy", 90, self.d[60])[1])  # 9% each, all XLK
        self.assertEqual(res, ["pending", "pending", "rejected"])
        why = self.conn.execute("SELECT reason FROM orders WHERE status='rejected'").fetchone()[0]
        self.assertEqual(why, "exceeds sector cap")

    def test_precheck_matches_what_submit_would_do(self):
        put(self.conn, "AAPL", self.d, [100.0] * 90)
        self.eng.create_account("ai_news", self.d[0])
        self.assertIsNone(self.eng.precheck("ai_news", "AAPL", "buy", 10, self.d[60]))
        self.assertEqual(self.eng.precheck("ai_news", "AAPL", "buy", 10_000, self.d[60]), "exceeds max position size")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)  # dry run leaves no trace

    def test_stop_out_sells_after_a_big_drop_and_horizon_exit_does_not_double_sell(self):
        closes = [100.0] * 60 + [100.0, 100.0, 100.0, 88.0] + [88.0] * 26
        put(self.conn, "AAPL", self.d, closes)
        self.eng.create_account("ai_news", self.d[0])
        self.eng.submit_order("ai_news", "AAPL", "buy", 50, self.d[60])
        self.eng.process_day(self.d[61])               # filled at the open
        self.assertEqual(self.eng.position_qty("ai_news", "AAPL"), 50)
        self.assertEqual(self.eng.queue_stops(self.d[62]), 0)   # no stop yet
        self.eng.process_day(self.d[63])
        self.assertEqual(self.eng.queue_stops(self.d[63]), 1)   # closed -12% vs cost: stop queued
        self.assertEqual(self.eng.queue_stops(self.d[63]), 0)   # not queued twice
        self.eng.process_day(self.d[64])
        self.assertEqual(self.eng.position_qty("ai_news", "AAPL"), 0)

    def test_controls_have_no_stop_or_sector_cap(self):
        for acct in ("random_control", "spy_hold"):
            pol = self.eng.pol(acct)
            self.assertIsNone(pol["stop_loss_pct"])
            self.assertEqual(pol["max_sector_pct"], 1.0)


class ScoringTests(unittest.TestCase):
    def test_relative_hit_and_sector_excess(self):
        conn, eng, policy = lab(["SPY", "AAPL", "XLK"])
        D = DATES
        put(conn, "SPY", D, [100.0] * 30 + [100 + i for i in range(1, 61)], opens=[100.0] * 90)       # SPY rises
        put(conn, "XLK", D, [100.0] * 90)                                                              # sector flat
        up = [100.0] * 30 + [100 + 0.5 * i for i in range(1, 61)]  # AAPL rises, but less than SPY
        put(conn, "AAPL", D, up, opens=[100.0] * 30 + [100 + 0.5 * i for i in range(0, 60)])
        a = journal.add_prediction(conn, "t", D[30], "AAPL", "up", 5, 0.7, "x", {}, "m",
                                   plan={"target": "relative"}, trade=False)
        b = journal.add_prediction(conn, "t", D[30], "AAPL", "up", 5, 0.7, "x", {}, "m", trade=False)  # legacy absolute
        journal.resolve_due(conn, D[45], "SPY", policy["sectors"])
        ra = conn.execute("SELECT * FROM predictions WHERE id=?", (a,)).fetchone()
        rb = conn.execute("SELECT * FROM predictions WHERE id=?", (b,)).fetchone()
        self.assertEqual(ra["hit"], 0)   # went up, but trailed SPY: wrong on a relative call
        self.assertEqual(rb["hit"], 1)   # same move scored the old absolute way: right
        self.assertLess(ra["excess"], 0)
        self.assertGreater(ra["excess_sector"], 0)  # but it beat its (flat) sector fund
        self.assertAlmostEqual(ra["excess_sector"], ra["ret"] - ra["sector_ret"], places=9)
        self.assertAlmostEqual(ra["brier"], (0.7 - 0) ** 2, places=9)


class RuleBaselineTests(unittest.TestCase):
    def test_momentum_picks_the_two_strongest(self):
        conn, eng, policy = lab(["SPY", "AAPL", "MSFT", "NVDA", "AMZN"] + ETFS[2:], n=90)
        D = DATES
        slopes = {"AAPL": 0.6, "MSFT": 0.1, "NVDA": 0.3, "AMZN": -0.2}
        for s, k in slopes.items():
            put(conn, s, D, [100 + k * i for i in range(90)])
        eng.create_account("momentum_rule", D[0])
        strategies.MomentumRule().generate(eng, conn, D[80])
        picks = {r["symbol"] for r in conn.execute("SELECT symbol FROM predictions WHERE account='momentum_rule'")}
        self.assertEqual(picks, {"AAPL", "NVDA"})
        strategies.MomentumRule().generate(eng, conn, D[81])  # same week: no second batch
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM predictions WHERE account='momentum_rule'").fetchone()[0], 2)

    def test_gap_rule_needs_gap_and_volume_and_holding_the_gain(self):
        conn, eng, policy = lab(["SPY", "AAPL", "MSFT", "NVDA"] + ETFS[2:], n=90)
        D = DATES
        flat = [100.0] * 90
        put(conn, "AAPL", D, flat[:80] + [106.0] + flat[81:], opens=flat[:80] + [105.0] + flat[81:],
            vols=[1e6] * 80 + [4e6] + [1e6] * 9)                     # gap +5%, 4x volume, closes above open: qualifies
        put(conn, "MSFT", D, flat[:80] + [106.0] + flat[81:], opens=flat[:80] + [105.0] + flat[81:])  # gap but no volume
        put(conn, "NVDA", D, flat[:80] + [102.0] + flat[81:], opens=flat[:80] + [105.0] + flat[81:],
            vols=[1e6] * 80 + [4e6] + [1e6] * 9)                     # gap + volume but faded
        eng.create_account("gap_rule", D[0])
        strategies.GapRule().generate(eng, conn, D[80])
        picks = [r["symbol"] for r in conn.execute("SELECT symbol FROM predictions WHERE account='gap_rule'")]
        self.assertEqual(picks, ["AAPL"])

    def test_random_control_draws_from_the_eligible_pool(self):
        conn, eng, policy = lab(["SPY"] + STOCKS)
        eng.create_account("random_control", DATES[0])
        strategies.RandomControl().generate(eng, conn, DATES[70])
        picks = {r["symbol"] for r in conn.execute("SELECT symbol FROM predictions WHERE account='random_control'")}
        self.assertEqual(len(picks), 2)
        self.assertTrue(picks <= set(STOCKS))  # never SPY/QQQ


class StatsTests(unittest.TestCase):
    def test_spearman_known_values_and_ties(self):
        self.assertAlmostEqual(export.spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(export.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)
        self.assertIsNone(export.spearman([1, 1, 1], [1, 2, 3]))  # no information in a constant ranking
        self.assertAlmostEqual(export.spearman([1, 2, 2, 3], [1, 2, 2, 3]), 1.0)

    def test_ic_uses_days_not_predictions_and_skips_thin_days(self):
        rows = []
        for day in range(6):
            for k in range(10):  # ten names a day; probabilities perfectly ranked against returns
                rows.append({"created_date": f"2026-01-{day + 5:02d}", "direction": "up", "confidence": 0.5 + k * 0.01,
                             "ret": 0.01 * k + 0.001 * day, "spy_ret": 0.0, "horizon_days": 5})
        rows.append({"created_date": "2026-02-01", "direction": "up", "confidence": 0.6, "ret": 0.1, "spy_ret": 0.0, "horizon_days": 5})
        ic = export.information_coefficient(rows)
        self.assertEqual(ic["days"], 6)             # the lone prediction day is skipped
        self.assertAlmostEqual(ic["mean"], 1.0)
        self.assertIsNone(ic["t"])                  # zero spread across days: no t-stat rather than a fake one

    def test_down_calls_flip_probability(self):
        self.assertAlmostEqual(export.p_beat({"direction": "down", "confidence": 0.7}), 0.3)

    def test_criteria_are_pending_until_enough_days(self):
        crit = json.load(open(os.path.join(os.path.dirname(POLICY_PATH), "criteria.json")))
        stats = {"distinct_days": 10, "resolved": 100, "avg_brier": 0.24,
                 "ic": {"mean": 0.05, "t_conservative": 3.0, "days": 10}}
        acc = {"ai_blind": {"stats": stats, "series": [["2026-12-17", 100000.0], ["2026-12-18", 101000.0]], "max_drawdown": -0.01}}
        out = export.evaluate_criteria(crit, acc)
        perf = [i for i in out["items"] if "IC" in i["name"] or "Brier" in i["name"]]
        self.assertTrue(perf and all(i["status"] == "pending" for i in perf))
        stats.update(distinct_days=70, resolved=900)
        out = export.evaluate_criteria(crit, acc)
        self.assertTrue(all(i["status"] == "pass" for i in out["items"] if "IC" in i["name"]))


class DataFetchTests(unittest.TestCase):
    def test_bad_ticker_is_skipped_but_core_failures_are_fatal(self):
        def fake(symbols, start, key, secret, end, feed):
            if any(s == "ZZZZ" for s in symbols):
                raise urllib.error.HTTPError("u", 400, "invalid symbol", {}, None)
            return [(s, "2026-12-01", 1, 1, 1, 1, 1) for s in symbols]
        warns = []
        with mock.patch.object(data, "_fetch_chunk", fake):
            rows = data.fetch_alpaca_bars(["SPY", "ZZZZ", "AAPL"], "2026-12-01", "k", "s", core={"SPY"}, warnings=warns, chunk=3)
            self.assertEqual({r[0] for r in rows}, {"SPY", "AAPL"})
            self.assertEqual(warns, ["skipped ZZZZ: HTTP 400"])
            with self.assertRaises(urllib.error.HTTPError):
                data.fetch_alpaca_bars(["SPY", "ZZZZ"], "2026-12-01", "k", "s", core={"SPY", "ZZZZ"}, chunk=2)

    def test_server_errors_are_not_swallowed(self):
        def boom(*a, **k):
            raise urllib.error.HTTPError("u", 500, "server", {}, None)
        with mock.patch.object(data, "_fetch_chunk", boom):
            with self.assertRaises(urllib.error.HTTPError):
                data.fetch_alpaca_bars(["AAPL"], "2026-12-01", "k", "s")


@unittest.skipUnless(HAVE_TZ, 'no timezone database on this machine')
class MarketHoursTests(unittest.TestCase):
    def test_today_counts_only_after_the_close(self):
        utc = dt.timezone.utc
        mid_day = dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc)      # 1:00 PM ET: bar still forming
        evening = dt.datetime(2026, 12, 10, 22, 30, tzinfo=utc)     # 5:30 PM ET: final
        self.assertEqual(run_daily.market_closed_through(mid_day), "2026-12-09")
        self.assertEqual(run_daily.market_closed_through(evening), "2026-12-10")
        summer = dt.datetime(2026, 7, 10, 20, 15, tzinfo=utc)       # 4:15 PM EDT: not yet
        self.assertEqual(run_daily.market_closed_through(summer), "2026-07-09")


def ratings_for(packet, hi=None, sources=False, earnings=None, horizon=5):
    hi = hi or {}
    out = []
    for c in packet["candidates"]:
        r = {"symbol": c["symbol"], "p_beat": hi.get(c["symbol"], 0.5), "horizon_days": horizon, "thesis": f"view on {c['symbol']}"}
        if sources:
            r["sources"] = ["Wire, 2025-03-01, headline"]
            r["next_earnings_date"] = earnings or "2099-01-01"
        out.append(r)
    return out


class AIIntakeTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.eng, self.policy = lab(ai_on=True, n=90)
        self.D = DATES[50]
        self.packet = ai.build_packet(self.conn, self.eng, self.policy, self.D)
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = self.tmp.name
        self.before = ai.entry_cutoff(self.D) - dt.timedelta(hours=2)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, doc):
        with open(os.path.join(self.inbox, name), "w") as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))

    def doc(self, arm, ratings, **kw):
        d = {"arm": arm, "packet_date": self.D, "packet_sha": self.packet["sha"], "model": "test", "ratings": ratings}
        d.update(kw)
        return d

    def ingest(self, commit_time=None):
        return ai.ingest_inbox(self.conn, self.eng, self.policy, self.inbox, commit_time=commit_time or self.before)

    def test_packet_is_stable_hashed_and_never_overwritten(self):
        again = ai.build_packet(self.conn, self.eng, self.policy, self.D)
        self.assertEqual(again["sha"], self.packet["sha"])
        self.assertEqual(len(self.packet["candidates"]), 12)
        text = ai.render_prompt(self.packet, self.policy)
        self.assertIn(self.packet["sha"], text)
        self.assertIn("STEP 1 - BLIND", text)
        syms = {c["symbol"] for c in self.packet["candidates"]}
        self.assertTrue(all(s in text for s in syms))
        self.assertNotIn("SPY ", "\n".join(text.split("\n")[30:]))  # the benchmark itself is not a candidate row

    def test_blind_file_records_every_rating_and_trades_only_the_top_confident(self):
        syms = [c["symbol"] for c in self.packet["candidates"]]
        hi = {syms[0]: 0.72, syms[1]: 0.66, syms[2]: 0.61, syms[3]: 0.605}   # four above the 0.60 bar, only 3 buys allowed
        hi[syms[4]] = 0.3                                                    # a 'down' call: scored, never traded
        self.write(f"{self.D}-blind.json", self.doc("blind", ratings_for(self.packet, hi)))
        res = self.ingest()
        self.assertEqual(res[0][1], "ingested", res)
        preds = self.conn.execute("SELECT * FROM predictions WHERE account='ai_blind'").fetchall()
        self.assertEqual(len(preds), 12)
        traded = [p for p in preds if json.loads(p["plan_json"])["trade"]]
        self.assertEqual(len(traded), 3)
        self.assertEqual({p["symbol"] for p in traded}, set(syms[:3]))
        down = [p for p in preds if p["symbol"] == syms[4]][0]
        self.assertEqual((down["direction"], round(down["confidence"], 2)), ("down", 0.7))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM orders WHERE account='ai_blind' AND status='pending'").fetchone()[0], 3)
        self.assertEqual(journal.verify(self.conn), [])
        self.assertEqual(self.ingest(), [])  # re-running does nothing

    def test_sizes_are_set_by_code_not_by_the_model(self):
        syms = [c["symbol"] for c in self.packet["candidates"]]
        r = ratings_for(self.packet, {syms[0]: 0.7})
        r[0]["qty"] = 100000  # the model tries to dictate a size: ignored
        self.write(f"{self.D}-blind.json", self.doc("blind", r))
        self.ingest()
        o = self.conn.execute("SELECT * FROM orders WHERE account='ai_blind'").fetchone()
        px = self.eng.last_close(o["symbol"], self.D)
        self.assertLessEqual(o["qty"] * px, 0.10 * 100000 + 1)

    def test_late_file_is_rejected(self):
        self.write(f"{self.D}-blind.json", self.doc("blind", ratings_for(self.packet)))
        res = self.ingest(commit_time=ai.entry_cutoff(self.D) + dt.timedelta(minutes=1))
        self.assertEqual(res[0][1], "rejected")
        self.assertIn("too late", res[0][2])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 0)

    @unittest.skipUnless(HAVE_TZ, 'no timezone database on this machine')
    def test_friday_packet_cutoff_is_monday_open(self):
        fri = "2026-12-11"
        cut = ai.entry_cutoff(fri).astimezone(ai._et())
        self.assertEqual((cut.date().isoformat(), cut.hour, cut.minute), ("2026-12-14", 9, 30))

    def test_bad_files_are_rejected_with_reasons(self):
        syms = [c["symbol"] for c in self.packet["candidates"]]
        cases = {
            f"{self.D}-blind.json": self.doc("blind", ratings_for(self.packet), packet_sha="deadbeef0000"),
            f"{self.D}-news.json": self.doc("news", ratings_for(self.packet)[:2]),              # news ratings need sources
        }
        self.write(f"{self.D}-blind.json", cases[f"{self.D}-blind.json"])
        self.write(f"{self.D}-news.json", cases[f"{self.D}-news.json"])
        self.write("2025-01-01-blind.json", "not json at all")
        res = {r[0]: r for r in self.ingest()}
        self.assertIn("packet_sha", res[f"{self.D}-blind.json"][2])
        self.assertIn("source", res[f"{self.D}-news.json"][2])
        self.assertIn("valid JSON", res["2025-01-01-blind.json"][2])
        # incomplete blind coverage (cherry-picking) is refused
        self.write(f"{self.D}-blind.json", self.doc("blind", ratings_for(self.packet)[:6]))
        self.assertIn("cover every stock", self.ingest()[0][2])
        # an unlisted stock, a bad probability and a bad horizon
        for bad in ({"symbol": "ZZZZ"}, {"p_beat": 1.4}, {"horizon_days": 7}):
            r = ratings_for(self.packet)
            r[0].update(bad)
            self.write(f"{self.D}-blind.json", self.doc("blind", r))
            self.assertEqual(self.ingest()[0][1], "rejected")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0], 0)

    def test_fixed_file_is_retried_and_code_fences_are_tolerated(self):
        self.write(f"{self.D}-blind.json", self.doc("blind", ratings_for(self.packet)[:3]))
        self.assertEqual(self.ingest()[0][1], "rejected")
        self.assertEqual(self.ingest(), [])  # unchanged bad file: not re-processed
        self.write(f"{self.D}-blind.json", "```json\n" + json.dumps(self.doc("blind", ratings_for(self.packet))) + "\n```")
        self.assertEqual(self.ingest()[0][1], "ingested")

    def test_news_arm_earnings_rule_blocks_trades_but_still_scores_them(self):
        syms = [c["symbol"] for c in self.packet["candidates"]]
        soon = (dt.date.fromisoformat(self.D) + dt.timedelta(days=3)).isoformat()
        r = ratings_for(self.packet, {syms[0]: 0.7, syms[1]: 0.68, syms[2]: 0.65}, sources=True)
        r = r[:8]
        r[0]["next_earnings_date"] = soon          # inside the window: blocked
        r[1]["next_earnings_date"] = "unknown"     # unknown: blocked
        r[2]["next_earnings_date"] = "2099-01-01"  # far away: allowed
        self.write(f"{self.D}-news.json", self.doc("news", r))
        self.assertEqual(self.ingest()[0][1], "ingested")
        by = {p["symbol"]: json.loads(p["plan_json"]) for p in self.conn.execute("SELECT * FROM predictions WHERE account='ai_news'")}
        self.assertFalse(by[syms[0]]["trade"])
        self.assertIn("earnings", by[syms[0]]["blocked"])
        self.assertIn("unknown", by[syms[1]]["blocked"])
        self.assertTrue(by[syms[2]]["trade"])
        self.assertEqual(len(by), 8)
        rej = [r["reason"] for r in self.conn.execute("SELECT reason FROM orders WHERE status='rejected'")]
        self.assertEqual(len(rej), 2)

    def test_news_arm_is_capped(self):
        r = ratings_for(self.packet, sources=True)  # all 12 > the 8-name research cap
        self.write(f"{self.D}-news.json", self.doc("news", r))
        self.assertIn("at most", self.ingest()[0][2])

    def test_end_to_end_ratings_resolve_and_feed_the_statistics(self):
        syms = [c["symbol"] for c in self.packet["candidates"]]
        self.write(f"{self.D}-blind.json", self.doc("blind", ratings_for(self.packet, {syms[0]: 0.7})))
        self.ingest()
        last = None
        for d in DATES[51:70]:
            self.eng.process_day(d)
            self.eng.queue_stops(d)
            journal.resolve_due(self.conn, d, "SPY", self.policy["sectors"])
            last = d
        preds = self.conn.execute("SELECT * FROM predictions WHERE account='ai_blind'").fetchall()
        self.assertTrue(all(p["status"] == "resolved" for p in preds))
        self.assertTrue(all(p["sector_ret"] is not None for p in preds))
        st = export.prediction_stats(preds)
        self.assertEqual(st["resolved"], 12)
        self.assertEqual(st["distinct_days"], 1)
        self.assertEqual(st["traded_resolved"], 1)
        self.assertEqual(st["ic"]["days"], 1)  # one day's cross-section of 12 names
        # the traded prediction entered at the actual fill price; scored-only ones at next open
        t = [p for p in preds if json.loads(p["plan_json"])["trade"]][0]
        fill = self.conn.execute("SELECT fill_price FROM orders WHERE prediction_id=?", (t["id"],)).fetchone()[0]
        self.assertEqual(t["entry_price"], fill)

    def test_nothing_happens_when_the_ai_is_switched_off(self):
        self.policy["ai"]["enabled"] = False
        conn, eng, policy = lab(ai_on=False)
        out = tempfile.mkdtemp()
        data.store_bars(conn, [])
        csvp = os.path.join(out, "b.csv")
        rows = synth_bars(STOCKS + ETFS, start=DATES[0], n=40)
        import csv as _csv
        with open(csvp, "w", newline="") as f:
            w = _csv.writer(f)
            w.writerow(["symbol", "date", "open", "high", "low", "close", "volume"])
            w.writerows(rows)
        os.makedirs(os.path.join(out, "inbox"))
        with open(os.path.join(out, "inbox", "x-blind.json"), "w") as f:
            f.write("{}")
        run_daily.main(["--db", os.path.join(out, "t.db"), "--policy", POLICY_PATH, "--csv", csvp,
                        "--out", os.path.join(out, "d.json"), "--packet-out", os.path.join(out, "packet.txt"),
                        "--inbox", os.path.join(out, "inbox"), "--criteria", "", "--replay-from", DATES[0]])
        self.assertFalse(os.path.exists(os.path.join(out, "packet.txt")))
        c = db.connect(os.path.join(out, "t.db"))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
