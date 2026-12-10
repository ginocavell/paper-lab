"""AI intake (manual mode, free).

Each evening the daily run publishes a PACKET: market context plus a price-feature table for a seeded random sample of
liquid stocks. You paste it into a Claude chat. Claude answers with JSON ratings. You save that JSON as a file under
data/ai_inbox/ in the repo; the workflow ingests it right away.

Two arms are scored side by side:
  * blind  - rates EVERY stock in the packet from the price table alone (no news). Scored, and its top picks are traded.
  * news   - researches a handful of stocks with web search, then rates them. Scored, and its top picks are traded.
Comparing the two tells us whether news research adds anything.

Honesty rules enforced here:
  * ratings are tied to one exact packet by its hash, so the data the model saw is on record;
  * a file must be committed before 9:30 AM ET on the next weekday, or it is rejected (it could otherwise use
    information that postdates the entry price);
  * the blind arm must cover (almost) every stock in the packet, so it cannot cherry-pick only the ones it likes;
  * position size, sector cap, stops and the earnings rule are applied by code, not by the model.
"""
import datetime as dt
import hashlib
import json
import os

from . import features, journal

PACKET_VERSION = "packet-v1"
MIN_BLIND_COVERAGE = 0.95


def _et():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:  # tzdata missing: fall back to standard time
        return dt.timezone(dt.timedelta(hours=-5))


def next_weekday(date_str):
    d = dt.date.fromisoformat(date_str) + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def entry_cutoff(packet_date):
    """UTC moment after which a file for this packet is too late (9:30 AM ET on the next weekday)."""
    d = next_weekday(packet_date)
    return dt.datetime.combine(d, dt.time(9, 30), tzinfo=_et()).astimezone(dt.timezone.utc)


# ---------------------------------------------------------------- packet
def _r(x, nd=5):
    return round(x, nd) if isinstance(x, float) else x


def build_packet(conn, engine, policy, date):
    """Create (once) and return the packet dict for `date`. An existing packet for the date is never overwritten."""
    row = conn.execute("SELECT packet_json FROM snapshots WHERE date=?", (date,)).fetchone()
    if row:
        return json.loads(row["packet_json"])
    feats = features.eligible(conn, policy, date)
    pk = policy.get("packet", {})
    names = features.sample_candidates(feats, pk.get("max_candidates", 60), pk.get("seed", 7), date)
    sectors = policy.get("sectors", {})
    cands = []
    for s in names:
        f = {k: _r(v) for k, v in feats[s].items() if k not in ("date", "n_bars")}
        f["sector"] = sectors.get(s)
        cands.append(f)
    packet = {
        "version": PACKET_VERSION, "date": date,
        "market": {k: _r(v) for k, v in features.market_regime(conn, policy, date).items()},
        "sectors": {k: {a: _r(b) for a, b in v.items()} for k, v in features.sector_returns(conn, policy, date).items()},
        "candidates": cands,
        "allowed_horizons": policy["ai"]["allowed_horizons"],
        "news_max_names": policy["ai"]["news_max_names"],
        "universe_size": len(feats),
    }
    blob = json.dumps(packet, sort_keys=True)
    sha = hashlib.sha256(blob.encode()).hexdigest()[:12]
    packet["sha"] = sha
    conn.execute("INSERT INTO snapshots(date, sha, packet_json, created_at) VALUES (?,?,?,?)",
                 (date, sha, json.dumps(packet, sort_keys=True),
                  dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")))
    conn.commit()
    return packet


SNAPSHOT_KEYS = ["price", "ret_1d", "ret_5d", "ret_20d", "vol_20", "gap", "vol_ratio", "dist_high_20", "sector"]


def compact(feat):
    """The slice of the packet row stored with each prediction (the full packet is stored once per day)."""
    return {k: (round(feat[k], 4) if isinstance(feat.get(k), float) else feat.get(k)) for k in SNAPSHOT_KEYS}


def _pct(x, nd=1):
    return "  n/a" if x is None else f"{x * 100:+.{nd}f}%"


def render_prompt(packet, policy):
    d, sha = packet["date"], packet["sha"]
    nxt = next_weekday(d).isoformat()
    n_news = packet["news_max_names"]
    hz = ", ".join(str(h) for h in packet["allowed_horizons"])
    m = packet["market"]
    lines = [
        f"PAPER LAB DAILY PACKET: {d} close (packet {sha})",
        "",
        "ROLE: You are the rating model in a paper-trading experiment. No real money moves and this is not advice.",
        "For each stock, estimate the probability that it OUTPERFORMS the S&P 500 (SPY) over the next N trading days.",
        "Most stocks sit near 0.50. Stay between 0.30 and 0.70 unless you have a specific, checkable reason.",
        "Ratings are scored with a calibration measure (Brier), so overconfidence is punished.",
        "",
        "TWO STEPS, in this chat:",
        "STEP 1 - BLIND. Use ONLY the table below. No web search, no recalled news. Reply with ONLY one JSON block",
        "  covering EVERY stock in the table (arm \"blind\").",
        f"STEP 2 - NEWS. After I type \"go\", you may use web search. Pick up to {n_news} stocks where news could matter",
        f"  most (earnings, analyst changes, filings, product or regulatory news). Use ONLY information published",
        f"  before 9:30 AM ET on {nxt}. Reply with ONLY one JSON block (arm \"news\").",
        "",
        "JSON FORMAT (blind):",
        "{\"arm\":\"blind\",\"packet_date\":\"%s\",\"packet_sha\":\"%s\",\"model\":\"<your model name>\"," % (d, sha),
        " \"ratings\":[{\"symbol\":\"AAPL\",\"p_beat\":0.52,\"horizon_days\":5,\"thesis\":\"<=25 words, why\"}, ...]}",
        "JSON FORMAT (news): same, with arm \"news\" and two extra fields on every rating:",
        "  \"next_earnings_date\":\"YYYY-MM-DD\" (or \"unknown\"), \"sources\":[\"Outlet, date, headline\", ...] (at least one).",
        f"Allowed horizon_days values: {hz}. Use 5 unless you have a reason. Output valid JSON only, no commentary.",
        "",
        "MARKET (SPY): 1d %s, 5d %s, 20d %s, drawdown from 60d high %s, above 50d average: %s" % (
            _pct(m.get("ret_1d")), _pct(m.get("ret_5d")), _pct(m.get("ret_20d")),
            _pct(m.get("drawdown_from_60d_high")), m.get("above_50d_avg")),
        "SECTOR FUNDS (1d / 5d / 20d): " + "; ".join(
            f"{k} {_pct(v['ret_1d'])}/{_pct(v['ret_5d'])}/{_pct(v['ret_20d'])}" for k, v in sorted(packet["sectors"].items())),
        "",
        "COLUMNS: symbol sector price | 1d 5d 20d returns | vol20 (daily stdev) | gap (today's open vs prior close) |",
        "  volx (today's volume vs 20d avg) | off20h (close vs 20d high)",
    ]
    for c in packet["candidates"]:
        lines.append("%-5s %-4s %8.2f | %s %s %s | %s | %s | %s | %s" % (
            c["symbol"], c.get("sector") or "-", c["price"], _pct(c["ret_1d"]), _pct(c["ret_5d"]), _pct(c["ret_20d"]),
            _pct(c["vol_20"]), _pct(c["gap"]), "n/a" if c["vol_ratio"] is None else f"{c['vol_ratio']:.1f}x",
            _pct(c["dist_high_20"])))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- ingest
class Reject(Exception):
    pass


def _strip_fences(text):
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _parse_commit_time(commit_time, now):
    if commit_time is None:
        return now
    if isinstance(commit_time, dt.datetime):
        t = commit_time
    else:
        t = dt.datetime.fromisoformat(str(commit_time).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def validate(doc, conn, policy, fname):
    """Return (arm, packet, ratings) or raise Reject with a plain-English reason."""
    if not isinstance(doc, dict):
        raise Reject("top level must be a JSON object")
    arm = doc.get("arm")
    if arm not in ("blind", "news"):
        raise Reject('"arm" must be "blind" or "news"')
    if f"-{arm}." not in fname:
        raise Reject(f'file name should end with -{arm}.json (got {fname})')
    pdate = doc.get("packet_date")
    row = conn.execute("SELECT packet_json FROM snapshots WHERE date=?", (pdate,)).fetchone()
    if not row:
        raise Reject(f"no packet exists for {pdate}")
    packet = json.loads(row["packet_json"])
    if doc.get("packet_sha") != packet["sha"]:
        raise Reject(f"packet_sha does not match (expected {packet['sha']}); the ratings must be for the exact packet")
    ratings = doc.get("ratings")
    if not isinstance(ratings, list) or not ratings:
        raise Reject('"ratings" must be a non-empty list')
    cands = {c["symbol"]: c for c in packet["candidates"]}
    allowed_h = set(policy["ai"]["allowed_horizons"])
    seen, clean = set(), []
    for i, r in enumerate(ratings):
        if not isinstance(r, dict):
            raise Reject(f"rating {i} is not an object")
        sym = r.get("symbol")
        if sym not in cands:
            raise Reject(f"rating {i}: {sym} is not in the packet")
        if sym in seen:
            raise Reject(f"{sym} is rated twice")
        seen.add(sym)
        try:
            p = float(r.get("p_beat"))
        except (TypeError, ValueError):
            raise Reject(f"{sym}: p_beat must be a number")
        if not (0.0 < p < 1.0):
            raise Reject(f"{sym}: p_beat must be between 0 and 1")
        h = r.get("horizon_days", 5)
        if h not in allowed_h:
            raise Reject(f"{sym}: horizon_days {h} not allowed ({sorted(allowed_h)})")
        thesis = (r.get("thesis") or "").strip()
        if not thesis:
            raise Reject(f"{sym}: needs a thesis")
        item = {"symbol": sym, "p_beat": min(max(p, 0.02), 0.98), "horizon_days": int(h), "thesis": thesis[:400]}
        if arm == "news":
            srcs = r.get("sources")
            if not isinstance(srcs, list) or not [s for s in srcs if str(s).strip()]:
                raise Reject(f"{sym}: news ratings need at least one source")
            ed = r.get("next_earnings_date")
            if ed != "unknown":
                try:
                    dt.date.fromisoformat(str(ed))
                except ValueError:
                    raise Reject(f'{sym}: next_earnings_date must be YYYY-MM-DD or "unknown"')
            item["sources"] = [str(s)[:200] for s in srcs][:6]
            item["next_earnings_date"] = ed
        clean.append(item)
    if arm == "blind":
        cover = len(seen) / len(cands)
        if cover < MIN_BLIND_COVERAGE:
            missing = sorted(set(cands) - seen)
            raise Reject(f"blind ratings must cover every stock in the packet ({cover:.0%} covered; missing {missing[:10]})")
    else:
        cap = packet["news_max_names"]
        if len(clean) > cap:
            raise Reject(f"news arm may research at most {cap} stocks (got {len(clean)})")
    return arm, packet, clean


def _earnings_block(rating, packet_date, horizon):
    ed = rating.get("next_earnings_date")
    if ed == "unknown":
        return "earnings date unknown"
    window_end = dt.date.fromisoformat(packet_date) + dt.timedelta(days=int(horizon * 7 / 5) + 2)
    e = dt.date.fromisoformat(ed)
    if dt.date.fromisoformat(packet_date) < e <= window_end:
        return f"earnings on {ed} fall inside the holding window"
    return None


def apply_ratings(conn, engine, policy, arm, packet, ratings, model):
    """Turn validated ratings into predictions (all scored) and orders (top confident 'up' calls only)."""
    account = f"ai_{arm}"
    date = packet["date"]
    engine.create_account(account, date)
    pol = engine.pol(account)
    cfg = policy["ai"]
    feats = {c["symbol"]: c for c in packet["candidates"]}
    mv = f"ai-{arm}-v1:{(model or 'claude-chat')[:40]}"

    def conf_dir(r):
        return ("up", r["p_beat"]) if r["p_beat"] >= 0.5 else ("down", 1 - r["p_beat"])

    ranked = sorted(ratings, key=lambda r: -r["p_beat"])
    want = [r for r in ranked if r["p_beat"] >= cfg["min_confidence_to_trade"]][:cfg["max_buys_per_day"]]
    want_syms = {r["symbol"] for r in want}
    held = {p["symbol"] for p in engine.positions(account)} | {
        o["symbol"] for o in conn.execute(
            "SELECT symbol FROM orders WHERE account=? AND side='buy' AND status='pending'", (account,))}
    n_trades = n_blocked = 0
    for r in ranked:  # strongest first so that sector/cash caps ration the best ideas
        direction, conf = conf_dir(r)
        sym = r["symbol"]
        plan = {"target": "relative", "arm": arm, "packet_sha": packet["sha"]}
        blocked, qty = None, 0
        if sym in want_syms:
            qty = engine.suggest_qty(account, sym, date)
            if sym in held:
                blocked = "already holding or buying this stock"
            elif qty < 1:
                blocked = "position size rounds to zero shares"
            elif pol.get("earnings_rule"):
                blocked = _earnings_block(r, date, r["horizon_days"])
            if not blocked:
                blocked = engine.precheck(account, sym, "buy", qty, date)
            plan["qty"] = qty
            if blocked:
                plan["blocked"] = blocked
        snapshot = {"packet_sha": packet["sha"], "arm": arm, "features": compact(feats[sym])}
        if arm == "news":
            snapshot["sources"] = r["sources"]
            snapshot["next_earnings_date"] = r["next_earnings_date"]
        trade = sym in want_syms and not blocked
        pid = journal.add_prediction(conn, account, date, sym, direction, r["horizon_days"], conf, r["thesis"],
                                     snapshot, mv, plan=plan, trade=trade)
        if trade:
            engine.submit_order(account, sym, "buy", qty, date, prediction_id=pid,
                                reason=f"{mv} (prediction {pid})")
            held.add(sym)
            n_trades += 1
        elif blocked:
            engine.log_rejection(account, sym, "buy", max(qty, 0), date, pid, blocked)
            n_blocked += 1
    return len(ratings), n_trades, n_blocked


def ingest_inbox(conn, engine, policy, inbox_dir, commit_time=None, now=None):
    """Process every new file in the inbox. Returns a list of (file, status, message)."""
    results = []
    if not os.path.isdir(inbox_dir):
        return results
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp = _parse_commit_time(commit_time, now)
    for fname in sorted(os.listdir(inbox_dir)):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(inbox_dir, fname)
        with open(path, "rb") as fh:
            raw = fh.read()
        sha = hashlib.sha256(raw).hexdigest()[:16]
        prev = conn.execute("SELECT * FROM ingest_log WHERE file=?", (fname,)).fetchone()
        if prev and (prev["status"] == "ingested" or prev["file_sha"] == sha):
            continue
        try:
            try:
                doc = json.loads(_strip_fences(raw.decode("utf-8")))
            except ValueError as e:
                raise Reject(f"not valid JSON: {e}")
            arm, packet, ratings = validate(doc, conn, policy, fname)
            cutoff = entry_cutoff(packet["date"])
            if stamp >= cutoff:
                raise Reject(f"too late: committed {stamp.isoformat(timespec='minutes')}, cutoff was "
                             f"{cutoff.isoformat(timespec='minutes')} (before the next open)")
            if conn.execute("SELECT 1 FROM predictions WHERE account=? AND created_date=?",
                            (f"ai_{arm}", packet["date"])).fetchone():
                raise Reject(f"ai_{arm} already has ratings for {packet['date']}")
            n, t, b = apply_ratings(conn, engine, policy, arm, packet, ratings, doc.get("model"))
            status, msg = "ingested", f"{n} ratings recorded, {t} trades queued, {b} trades blocked by rules"
        except Reject as e:
            status, msg = "rejected", str(e)
        conn.execute("INSERT OR REPLACE INTO ingest_log(file, file_sha, status, message, processed_at) VALUES (?,?,?,?,?)",
                     (fname, sha, status, msg, now.isoformat(timespec="seconds")))
        conn.commit()
        results.append((fname, status, msg))
    return results
