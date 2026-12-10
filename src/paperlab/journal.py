"""The prediction journal: every prediction is written down BEFORE the outcome and never edited.

Lifecycle: add_prediction() -> (engine fills the entry order) -> resolve_due() scores it -> a takeaway is
written once. Database triggers (see db.py) block edits to the original record, locked outcomes and deletes.
"""
import hashlib
import json

CORE_FIELDS = ["account", "created_date", "symbol", "direction", "horizon_days",
               "confidence", "thesis", "inputs_snapshot", "model_version", "plan_json"]


def _hash(fields):
    blob = json.dumps({k: fields[k] for k in CORE_FIELDS}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def add_prediction(conn, account, date, symbol, direction, horizon_days, confidence,
                   thesis, inputs_snapshot, model_version, plan=None, trade=True):
    """confidence = your stated probability (0-1) that the direction call is correct."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be 'up' or 'down'")
    if not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be strictly between 0 and 1")
    if not thesis or not thesis.strip():
        raise ValueError("a prediction needs a thesis (why)")
    plan = dict(plan or {})
    plan["trade"] = bool(trade and direction == "up")  # long-only: 'down' calls are scored, not traded
    fields = {
        "account": account, "created_date": date, "symbol": symbol, "direction": direction,
        "horizon_days": int(horizon_days), "confidence": float(confidence), "thesis": thesis,
        "inputs_snapshot": inputs_snapshot if isinstance(inputs_snapshot, str) else json.dumps(inputs_snapshot, sort_keys=True),
        "model_version": model_version, "plan_json": json.dumps(plan, sort_keys=True),
    }
    cur = conn.execute(
        "INSERT INTO predictions(account,created_date,symbol,direction,horizon_days,confidence,thesis,"
        "inputs_snapshot,model_version,plan_json,hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        tuple(fields[k] for k in CORE_FIELDS) + (_hash(fields),),
    )
    conn.commit()
    return cur.lastrowid


def verify(conn):
    """Return ids of predictions whose stored hash no longer matches their content (should be empty)."""
    bad = []
    for r in conn.execute("SELECT * FROM predictions").fetchall():
        if _hash({k: r[k] for k in CORE_FIELDS}) != r["hash"]:
            bad.append(r["id"])
    return bad


def _benchmark_dates(conn, benchmark, start, end):
    return [r["date"] for r in conn.execute(
        "SELECT date FROM bars WHERE symbol=? AND date>=? AND date<=? ORDER BY date", (benchmark, start, end))]


def _void(conn, pid):
    conn.execute("UPDATE predictions SET status='void' WHERE id=?", (pid,))


def _target(p):
    """'absolute' (did the stock rise?) for older predictions, 'relative' (did it beat the benchmark?) if the plan says so."""
    try:
        return json.loads(p["plan_json"]).get("target", "absolute")
    except (TypeError, ValueError):
        return "absolute"


def resolve_due(conn, date, benchmark="SPY", sectors=None):
    """Score every open prediction whose horizon has completed by `date`. Returns resolved prediction ids.

    Hit rule: 'absolute' calls are right if the stock moved the called way; 'relative' calls are right if the stock
    beat (up) or trailed (down) the benchmark over the same window. Sector-relative excess is stored as well.
    """
    sectors = sectors or {}
    resolved = []
    for p in conn.execute("SELECT * FROM predictions WHERE status='open' ORDER BY id").fetchall():
        plan = json.loads(p["plan_json"])
        entry_date = entry_price = None
        if plan.get("trade"):
            o = conn.execute(
                "SELECT * FROM orders WHERE prediction_id=? AND side='buy' ORDER BY id LIMIT 1", (p["id"],)
            ).fetchone()
            if o is None or o["status"] in ("rejected", "expired"):
                _void(conn, p["id"])
                continue
            if o["status"] == "pending":
                continue
            entry_date, entry_price = o["fill_date"], o["fill_price"]
        else:  # scored-only call: enter at next trading day's open, no slippage
            nxt = conn.execute(
                "SELECT date FROM bars WHERE symbol=? AND date>? ORDER BY date LIMIT 1", (benchmark, p["created_date"])
            ).fetchone()
            if nxt is None or nxt["date"] > date:
                continue
            b = conn.execute("SELECT open FROM bars WHERE symbol=? AND date=?", (p["symbol"], nxt["date"])).fetchone()
            if b is None:
                _void(conn, p["id"])
                continue
            entry_date, entry_price = nxt["date"], b["open"]

        days = _benchmark_dates(conn, benchmark, entry_date, date)
        if len(days) < p["horizon_days"]:
            continue
        exit_date = days[p["horizon_days"] - 1]
        xb = conn.execute("SELECT close FROM bars WHERE symbol=? AND date=?", (p["symbol"], exit_date)).fetchone()
        sb0 = conn.execute("SELECT open FROM bars WHERE symbol=? AND date=?", (benchmark, entry_date)).fetchone()
        sb1 = conn.execute("SELECT close FROM bars WHERE symbol=? AND date=?", (benchmark, exit_date)).fetchone()
        if not (xb and sb0 and sb1):
            continue
        ret = xb["close"] / entry_price - 1
        spy_ret = sb1["close"] / sb0["open"] - 1
        sign = 1 if p["direction"] == "up" else -1
        excess = sign * (ret - spy_ret)
        hit = 1 if (excess if _target(p) == "relative" else sign * ret) > 0 else 0
        brier = (p["confidence"] - hit) ** 2
        sector_ret = excess_sector = None
        etf = sectors.get(p["symbol"])
        if etf:
            e0 = conn.execute("SELECT open FROM bars WHERE symbol=? AND date=?", (etf, entry_date)).fetchone()
            e1 = conn.execute("SELECT close FROM bars WHERE symbol=? AND date=?", (etf, exit_date)).fetchone()
            if e0 and e1:
                sector_ret = e1["close"] / e0["open"] - 1
                excess_sector = sign * (ret - sector_ret)
        conn.execute(
            "UPDATE predictions SET status='resolved', entry_date=?, entry_price=?, exit_date=?, exit_price=?,"
            " ret=?, spy_ret=?, excess=?, hit=?, brier=?, sector_ret=?, excess_sector=? WHERE id=?",
            (entry_date, entry_price, exit_date, xb["close"], ret, spy_ret, excess, hit, brier,
             sector_ret, excess_sector, p["id"]),
        )
        resolved.append(p["id"])
    conn.commit()
    return resolved


def auto_takeaway(p):
    """Rules-based takeaway used until the AI post-mortem is plugged in. Separates outcome from process."""
    try:
        traded = json.loads(p["plan_json"]).get("trade")
    except (TypeError, ValueError):
        traded = True
    if not traded and "control" not in (p["model_version"] or ""):  # scored-only rating: keep it to one line
        return (f"{p['symbol']} {p['ret'] * 100:+.1f}% vs SPY {p['spy_ret'] * 100:+.1f}% ({p['excess'] * 100:+.1f}% for the call). "
                f"{'Right' if p['hit'] else 'Wrong'} at {p['confidence'] * 100:.0f}% confidence, Brier {p['brier']:.2f}. "
                "Scored-only rating: judge the model by its daily ranking skill (IC), not one name.")
    move = "rose" if p["ret"] > 0 else "fell"
    what = "beat/lagged the market as called" if _target(p) == "relative" else "moved the called way"
    out = (f"Outcome: {p['symbol']} {move} {abs(p['ret']) * 100:.1f}% over {p['horizon_days']} trading days "
           f"vs SPY {p['spy_ret'] * 100:+.1f}%. Call was {'correct' if p['hit'] else 'wrong'} ({what}).")
    if p["sector_ret"] is not None:
        out += f" Sector fund returned {p['sector_ret'] * 100:+.1f}% over the same window."
    cal = f" Stated confidence {p['confidence'] * 100:.0f}% scored Brier {p['brier']:.3f} (0.250 = coin flip)."
    if "control" in (p["model_version"] or ""):
        lesson = " Process: control pick with no real thesis, so this result is noise by construction."
    else:
        lesson = " Process: judge the reasoning against the saved snapshot, not the result. One outcome is not evidence of skill."
    return out + cal + lesson


def write_takeaways(conn, date):
    n = 0
    for p in conn.execute(
        "SELECT * FROM predictions WHERE status='resolved' AND takeaway IS NULL ORDER BY id"
    ).fetchall():
        conn.execute("UPDATE predictions SET takeaway=?, takeaway_date=? WHERE id=?",
                     (auto_takeaway(p), date, p["id"]))
        n += 1
    conn.commit()
    return n


def set_takeaway(conn, pid, text, date):
    """Write a takeaway once (for the AI post-mortem later). Raises if one already exists."""
    conn.execute("UPDATE predictions SET takeaway=?, takeaway_date=? WHERE id=? AND status='resolved'",
                 (text, date, pid))
    conn.commit()
