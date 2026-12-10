"""Turn the database into docs/data.json for the static dashboard, including the statistics that matter.

Why the statistics look the way they do: predictions made on the same day about different stocks are NOT independent
(the whole market moves together), and 5-day windows overlap. So "number of predictions" overstates how much we know.
The honest sample size is closer to the number of distinct trading days, and the right skill test for a daily ranking
is the information coefficient (IC): each day, how well do the model's probabilities rank that day's stocks by what
they actually did relative to the market? We average that over days.
"""
import datetime as dt
import json
import math
import os
import statistics


def _max_drawdown(values):
    peak, worst = None, 0.0
    for v in values:
        peak = v if peak is None else max(peak, v)
        worst = min(worst, v / peak - 1)
    return worst


def _plan(p):
    try:
        return json.loads(p["plan_json"])
    except (TypeError, ValueError):
        return {}


def p_beat(p):
    return p["confidence"] if p["direction"] == "up" else 1 - p["confidence"]


def _ranks(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x, y):
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def information_coefficient(resolved, min_names=8):
    """Mean daily rank correlation between stated probability of beating the market and what actually happened."""
    by_day = {}
    for p in resolved:
        by_day.setdefault(p["created_date"], []).append(p)
    ics = []
    for day, ps in sorted(by_day.items()):
        if len(ps) < min_names:
            continue
        ic = spearman([p_beat(p) for p in ps], [p["ret"] - p["spy_ret"] for p in ps])
        if ic is not None:
            ics.append(ic)
    out = {"days": len(ics), "mean": None, "t": None, "t_conservative": None}
    if ics:
        out["mean"] = sum(ics) / len(ics)
    if len(ics) >= 5:
        sd = statistics.stdev(ics)
        if sd > 0:
            out["t"] = out["mean"] / (sd / math.sqrt(len(ics)))
            hz = statistics.mean(p["horizon_days"] for p in resolved)
            # overlapping horizons make neighbouring days near-copies; shrink t by sqrt(horizon) to be conservative
            out["t_conservative"] = out["t"] / math.sqrt(max(hz, 1))
    return out


def calibration(resolved):
    bins = [(0.0, 0.55), (0.55, 0.60), (0.60, 0.70), (0.70, 1.01)]
    out = []
    for lo, hi in bins:
        ps = [p for p in resolved if lo <= p["confidence"] < hi]
        if ps:
            out.append({"range": f"{lo:.2f}-{min(hi, 1):.2f}", "n": len(ps),
                        "avg_confidence": sum(p["confidence"] for p in ps) / len(ps),
                        "hit_rate": sum(p["hit"] for p in ps) / len(ps)})
    return out


def prediction_stats(preds):
    resolved = [p for p in preds if p["status"] == "resolved"]
    n = len(resolved)
    traded = [p for p in resolved if _plan(p).get("trade")]
    scored_only = [p for p in resolved if not _plan(p).get("trade")]
    ex = [p["excess"] for p in resolved]
    ex_sec = [p["excess_sector"] for p in resolved if p["excess_sector"] is not None]
    avg = lambda xs: (sum(xs) / len(xs)) if xs else None  # noqa: E731
    top5 = None
    if n >= 30 and sum(ex) > 0:
        top5 = sum(sorted(ex, reverse=True)[:5]) / sum(ex)
    weeks = {(p["symbol"], dt.date.fromisoformat(p["created_date"]).isocalendar()[:2]) for p in resolved}
    return {
        "predictions": len(preds), "resolved": n, "traded_resolved": len(traded),
        "hit_rate": avg([p["hit"] for p in resolved]),
        "beat_spy_rate": avg([1 if e > 0 else 0 for e in ex]),
        "avg_excess_vs_spy": avg(ex),
        "median_excess_vs_spy": statistics.median(ex) if ex else None,
        "avg_excess_vs_sector": avg(ex_sec),
        "excess_stdev": statistics.stdev(ex) if n >= 2 else None,
        "top5_share_of_excess": top5,
        "avg_excess_traded": avg([p["excess"] for p in traded]),
        "avg_excess_not_traded": avg([p["excess"] for p in scored_only]),
        "avg_brier": avg([p["brier"] for p in resolved]),
        "distinct_days": len({p["created_date"] for p in resolved}),
        "distinct_stock_weeks": len(weeks),
        "ic": information_coefficient(resolved) if n else {"days": 0, "mean": None, "t": None, "t_conservative": None},
        "calibration": calibration(resolved),
    }


def _value_on_or_before(series, date):
    last = None
    for d, v in series:
        if d <= date:
            last = v
        else:
            break
    return last


def window_return(series, start):
    """Return of an equity series from `start` (inclusive) to its end, or None."""
    if not series:
        return None
    base = _value_on_or_before(series, start) or series[0][1]
    return series[-1][1] / base - 1


def evaluate_criteria(criteria, accounts):
    """Compare the pre-registered success criteria (config/criteria.json) to the live numbers."""
    if not criteria:
        return None
    ai_names = [n for n in ("ai_blind", "ai_news") if n in accounts]
    if not ai_names:
        return {"locked": criteria.get("locked"), "status": "AI not started", "items": []}
    items = []
    days = max((accounts[n]["stats"]["distinct_days"] for n in ai_names), default=0)
    resolved = max((accounts[n]["stats"]["resolved"] for n in ai_names), default=0)
    items.append({"name": f"At least {criteria['min_trading_days']} trading days of resolved AI predictions",
                  "status": "pass" if days >= criteria["min_trading_days"] else "pending", "detail": f"{days} so far"})
    items.append({"name": f"At least {criteria['min_resolved_predictions']} resolved AI predictions",
                  "status": "pass" if resolved >= criteria["min_resolved_predictions"] else "pending",
                  "detail": f"{resolved} so far"})
    enough = days >= criteria["min_trading_days"]
    for n in ai_names:
        s, a = accounts[n]["stats"], accounts[n]
        ic = s["ic"]
        ok = ic["mean"] is not None and ic["mean"] >= criteria["ic_mean_min"] and \
            (ic["t_conservative"] or 0) >= criteria["ic_t_conservative_min"]
        items.append({"name": f"{n}: daily IC >= {criteria['ic_mean_min']} with conservative t >= {criteria['ic_t_conservative_min']}",
                      "status": ("pass" if ok else "fail") if enough else "pending",
                      "detail": "IC %s, t %s over %d days" % (
                          "n/a" if ic["mean"] is None else f"{ic['mean']:.3f}",
                          "n/a" if ic["t_conservative"] is None else f"{ic['t_conservative']:.2f}", ic["days"])})
        start = a["series"][0][0] if a["series"] else None
        for base in ("random_control", "momentum_rule", "gap_rule"):
            if base in accounts and start:
                mine = window_return(a["series"], start)
                theirs = window_return(accounts[base]["series"], start)
                if mine is not None and theirs is not None:
                    items.append({"name": f"{n} return beats {base} (same window, after costs)",
                                  "status": ("pass" if mine > theirs else "fail") if enough else "pending",
                                  "detail": f"{mine * 100:+.1f}% vs {theirs * 100:+.1f}%"})
        dd_ok = a["max_drawdown"] >= -criteria["max_drawdown_pct"]
        items.append({"name": f"{n}: max drawdown within {criteria['max_drawdown_pct'] * 100:.0f}%",
                      "status": "pass" if dd_ok else "fail", "detail": f"{a['max_drawdown'] * 100:.1f}%"})
        b = s["avg_brier"]
        items.append({"name": f"{n}: average Brier below {criteria['avg_brier_max']}",
                      "status": ("pass" if (b is not None and b < criteria["avg_brier_max"]) else "fail") if enough else "pending",
                      "detail": "n/a" if b is None else f"{b:.3f}"})
    stop = criteria.get("stop", {})
    stop_flag = None
    if stop and days >= stop["after_trading_days"]:
        for n in ai_names:
            ic = accounts[n]["stats"]["ic"]["mean"]
            if ic is not None and ic <= stop["if_mean_ic_at_or_below"]:
                stop_flag = f"{n}: mean IC {ic:.3f} after {days} trading days. The pre-set stop rule says to stop and write up what was learned."
    return {"locked": criteria.get("locked"), "items": items, "stop_flag": stop_flag,
            "note": criteria.get("note")}


def build(conn, policy, criteria=None, extra_notes=None):
    bench = policy["benchmark"]
    accounts = {}
    for a in conn.execute("SELECT * FROM accounts ORDER BY name").fetchall():
        eq = conn.execute("SELECT date, equity FROM equity WHERE account=? ORDER BY date", (a["name"],)).fetchall()
        series = [[r["date"], round(r["equity"], 2)] for r in eq]
        preds = conn.execute("SELECT * FROM predictions WHERE account=?", (a["name"],)).fetchall()
        st = prediction_stats(preds)
        accounts[a["name"]] = {
            "start_cash": a["start_cash"],
            "series": series,
            "total_return": (series[-1][1] / a["start_cash"] - 1) if series else 0.0,
            "max_drawdown": _max_drawdown([s[1] for s in series]) if series else 0.0,
            "predictions": st["predictions"], "resolved": st["resolved"],
            "hit_rate": st["hit_rate"], "avg_excess_vs_spy": st["avg_excess_vs_spy"], "avg_brier": st["avg_brier"],
            "stats": st,
            "positions": [dict(symbol=p["symbol"], qty=p["qty"], avg_cost=round(p["avg_cost"], 2))
                          for p in conn.execute("SELECT symbol,qty,avg_cost FROM positions WHERE account=? AND qty>0", (a["name"],))],
        }
    spy = conn.execute("SELECT date, close FROM bars WHERE symbol=? ORDER BY date", (bench,)).fetchall()
    first_dates = [acc["series"][0][0] for acc in accounts.values() if acc["series"]]
    start = min(first_dates) if first_dates else None
    spy_series = []
    if start:
        spy = [r for r in spy if r["date"] >= start]
        if spy:
            base = spy[0]["close"]
            spy_series = [[r["date"], round(100000 * r["close"] / base, 2)] for r in spy]

    # The journal can hold thousands of scored-only ratings. Ship every recent traded/control call, plus a recent sample
    # of the rest. Full-population statistics above are computed from the database, not from this list.
    preds, n_traded, n_other = [], 0, 0
    for r in conn.execute("SELECT * FROM predictions ORDER BY id DESC").fetchall():
        d = dict(r)
        plan = _plan(r)
        d["traded"] = bool(plan.get("trade"))
        d["blocked"] = plan.get("blocked")
        d["target"] = plan.get("target", "absolute")
        d.pop("plan_json", None)
        if d["traded"] and n_traded < 300:
            n_traded += 1
        elif not d["traded"] and n_other < 150:
            n_other += 1
        else:
            continue
        preds.append(d)
    orders = [dict(r) for r in conn.execute(
        "SELECT * FROM orders WHERE status IN ('rejected') ORDER BY id DESC LIMIT 60").fetchall()]
    ingest = [dict(r) for r in conn.execute("SELECT file, status, message, processed_at FROM ingest_log ORDER BY processed_at DESC LIMIT 20")]
    pk = conn.execute("SELECT date, sha FROM snapshots ORDER BY date DESC LIMIT 1").fetchone()
    notes = [
        "Paper results are optimistic: real fills are usually worse. Fill rules here are deliberately pessimistic, but treat results as an upper bound.",
        "Predictions on the same day are correlated, so the honest sample size is the number of distinct days, not the number of predictions.",
    ] + list(extra_notes or [])
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "benchmark": bench,
        "benchmark_series": spy_series,
        "accounts": accounts,
        "predictions": preds,
        "rejected_orders": orders,
        "ingest_log": ingest,
        "latest_packet": dict(pk) if pk else None,
        "criteria": evaluate_criteria(criteria, accounts),
        "notes": notes,
    }


def write(conn, policy, path, criteria=None, extra_notes=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(build(conn, policy, criteria, extra_notes), f, indent=1, default=str)
