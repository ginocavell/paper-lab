"""Turn the database into docs/data.json for the static dashboard."""
import datetime as dt
import json
import os


def _max_drawdown(values):
    peak, worst = None, 0.0
    for v in values:
        peak = v if peak is None else max(peak, v)
        worst = min(worst, v / peak - 1)
    return worst


def build(conn, policy):
    bench = policy["benchmark"]
    accounts = {}
    for a in conn.execute("SELECT * FROM accounts ORDER BY name").fetchall():
        eq = conn.execute("SELECT date, equity FROM equity WHERE account=? ORDER BY date", (a["name"],)).fetchall()
        series = [[r["date"], round(r["equity"], 2)] for r in eq]
        preds = conn.execute("SELECT * FROM predictions WHERE account=?", (a["name"],)).fetchall()
        resolved = [p for p in preds if p["status"] == "resolved"]
        n = len(resolved)
        accounts[a["name"]] = {
            "start_cash": a["start_cash"],
            "series": series,
            "total_return": (series[-1][1] / a["start_cash"] - 1) if series else 0.0,
            "max_drawdown": _max_drawdown([s[1] for s in series]) if series else 0.0,
            "predictions": len(preds),
            "resolved": n,
            "hit_rate": (sum(p["hit"] for p in resolved) / n) if n else None,
            "avg_excess_vs_spy": (sum(p["excess"] for p in resolved) / n) if n else None,
            "avg_brier": (sum(p["brier"] for p in resolved) / n) if n else None,
            "positions": [dict(symbol=p["symbol"], qty=p["qty"], avg_cost=round(p["avg_cost"], 2))
                          for p in conn.execute("SELECT symbol,qty,avg_cost FROM positions WHERE account=? AND qty>0", (a["name"],))],
        }
    # benchmark line, rebased to the first account's start
    spy = conn.execute("SELECT date, close FROM bars WHERE symbol=? ORDER BY date", (bench,)).fetchall()
    first_dates = [acc["series"][0][0] for acc in accounts.values() if acc["series"]]
    start = min(first_dates) if first_dates else None
    spy_series = []
    if start:
        spy = [r for r in spy if r["date"] >= start]
        if spy:
            base = spy[0]["close"]
            spy_series = [[r["date"], round(100000 * r["close"] / base, 2)] for r in spy]
    preds = [dict(r) for r in conn.execute("SELECT * FROM predictions ORDER BY id DESC LIMIT 500").fetchall()]
    orders = [dict(r) for r in conn.execute(
        "SELECT * FROM orders WHERE status IN ('rejected') ORDER BY id DESC LIMIT 50").fetchall()]
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "benchmark": bench,
        "benchmark_series": spy_series,
        "accounts": accounts,
        "predictions": preds,
        "rejected_orders": orders,
        "notes": [
            "Paper results are optimistic: real fills are usually worse. Fill rules here are deliberately pessimistic, but treat results as an upper bound.",
            "Small samples are mostly luck. Do not draw conclusions from weeks of data.",
        ],
    }


def write(conn, policy, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(build(conn, policy), f, indent=1, default=str)
