"""Control strategies. These exist to (1) prove the plumbing and (2) set the bar the AI must beat.

Contract: generate(engine, conn, date) is called AFTER the day's close and may only queue orders
(which fill on a later day). Strategies never see future data.
"""
import datetime as dt
import random

from . import features, journal
from .engine import whole_shares


def eligible_today(engine, conn, date):
    """Liquidity-filtered stocks with features for `date`, cached per day on the engine."""
    cache = getattr(engine, "_elig", None)
    if cache and cache[0] == date:
        return cache[1]
    feats = features.eligible(conn, engine.policy, date)
    engine._elig = (date, feats)
    return feats


def week_key(date):
    iso = dt.date.fromisoformat(date).isocalendar()
    return f"{iso[0]}-W{iso[1]}"


def already_ran_this_week(conn, key, date):
    """True if `key` already fired this ISO week; otherwise marks it as fired."""
    wk = week_key(date)
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row and row["value"] == wk:
        return True
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, wk))
    conn.commit()
    return False


def open_or_held(engine, conn, account):
    held = {p["symbol"] for p in engine.positions(account)}
    opened = {r["symbol"] for r in conn.execute(
        "SELECT symbol FROM predictions WHERE account=? AND status='open'", (account,))}
    return held | opened


def enter_long(engine, conn, account, date, sym, horizon, confidence, thesis, snapshot, model_version, plan=None):
    """Record a relative 'beats the market' call and, if every risk rule passes, queue the buy.
    Calls blocked by a rule are still recorded (and scored) so selection effects of the rules stay visible."""
    qty = engine.suggest_qty(account, sym, date)
    blocked = None
    if qty < 1:
        blocked = "position size rounds to zero shares"
    else:
        blocked = engine.precheck(account, sym, "buy", qty, date)
    plan = dict(plan or {}, target="relative", qty=qty)
    if blocked:
        plan["blocked"] = blocked
    pid = journal.add_prediction(conn, account, date, sym, "up", horizon, confidence, thesis, snapshot,
                                 model_version, plan=plan, trade=blocked is None)
    if blocked is None:
        engine.submit_order(account, sym, "buy", qty, date, prediction_id=pid,
                            reason=f"{model_version} (prediction {pid})")
    else:
        engine.log_rejection(account, sym, "buy", max(qty, 0), date, pid, blocked)
    return pid


class SpyHold:
    """Buy SPY once and hold. A correct engine must track SPY's real return (minus entry slippage)."""
    account = "spy_hold"

    def generate(self, engine, conn, date):
        if conn.execute("SELECT 1 FROM orders WHERE account=?", (self.account,)).fetchone():
            return
        px = engine.last_close("SPY", date)
        qty = whole_shares(0.97 * engine.cash(self.account), px)
        if qty:
            engine.submit_order(self.account, "SPY", "buy", qty, date, reason="buy and hold benchmark")


class RandomControl:
    """Picks random stocks from the universe. The AI has to beat this, or it has no demonstrated skill."""
    account = "random_control"

    def generate(self, engine, conn, date):
        cfg = engine.policy["random_control"]
        d = dt.date.fromisoformat(date)
        week = f"{d.isocalendar()[0]}-W{d.isocalendar()[1]}"
        key = "random_control_last_week"
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row and row["value"] == week:
            return
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, week))
        conn.commit()
        rng = random.Random(f"{cfg['seed']}-{date}")
        skip = open_or_held(engine, conn, self.account)
        # same pool the AI sees: liquid single stocks (falls back to the full universe on old configs)
        pool = sorted(s for s in eligible_today(engine, conn, date) if s not in skip)
        for sym in rng.sample(pool, min(cfg["picks_per_week"], len(pool))):
            px = engine.last_close(sym, date)
            qty = whole_shares(cfg["position_pct"] * engine.equity_now(self.account, date), px)
            if qty < 1:
                continue
            pid = journal.add_prediction(
                conn, self.account, date, sym, "up", cfg["horizon_days"], 0.5,
                thesis="Random control pick. No view; exists as the benchmark the AI must beat.",
                inputs_snapshot={"last_close": px, "method": "seeded random sample of universe"},
                model_version="random-control-v1", plan={"size_pct": cfg["position_pct"], "target": "relative"})
            engine.submit_order(self.account, sym, "buy", qty, date, prediction_id=pid,
                                reason=f"random control pick (prediction {pid})")


class MomentumRule:
    """Simple rules baseline #1: each week buy the two strongest 60-day performers (skipping the latest 5 days).
    If the AI cannot beat a mechanical rule like this, it adds nothing."""
    account = "momentum_rule"

    def generate(self, engine, conn, date):
        cfg = engine.policy["rule_baselines"]["momentum"]
        if already_ran_this_week(conn, "momentum_rule_last_week", date):
            return
        skip = open_or_held(engine, conn, self.account)
        feats = eligible_today(engine, conn, date)
        ranked = sorted((s for s, f in feats.items() if f["mom"] is not None and s not in skip),
                        key=lambda s: -feats[s]["mom"])
        for sym in ranked[:cfg["picks_per_week"]]:
            f = feats[sym]
            enter_long(engine, conn, self.account, date, sym, cfg["horizon_days"], 0.5,
                       thesis=(f"Rule: top {cfg['picks_per_week']} by {cfg['lookback_days']}-day momentum "
                               f"(skipping last {cfg['skip_days']} days). Momentum was {f['mom'] * 100:+.1f}%. No discretion."),
                       snapshot={"features": _round(f), "rule": "momentum"}, model_version="momentum-rule-v1")


class GapRule:
    """Simple rules baseline #2: post-surprise drift. Buy stocks that gapped up on heavy volume and held the gap
    (a rough price-only proxy for a positive earnings or news surprise)."""
    account = "gap_rule"

    def generate(self, engine, conn, date):
        cfg = engine.policy["rule_baselines"]["gap"]
        skip = open_or_held(engine, conn, self.account)
        feats = eligible_today(engine, conn, date)
        hits = [s for s, f in feats.items()
                if s not in skip and f["gap"] is not None and f["vol_ratio"] is not None
                and f["gap"] >= cfg["min_gap_pct"] and f["vol_ratio"] >= cfg["min_volume_ratio"]
                and f["day_ret"] is not None and f["day_ret"] >= 0]
        for sym in sorted(hits, key=lambda s: -feats[s]["gap"])[:cfg["picks_per_day"]]:
            f = feats[sym]
            enter_long(engine, conn, self.account, date, sym, cfg["horizon_days"], 0.5,
                       thesis=(f"Rule: gapped up {f['gap'] * 100:.1f}% at the open on {f['vol_ratio']:.1f}x normal volume "
                               "and held the gain through the close. Buy and hold for the post-surprise drift. No discretion."),
                       snapshot={"features": _round(f), "rule": "gap"}, model_version="gap-rule-v1")


def _round(f):
    return {k: (round(v, 5) if isinstance(v, float) else v) for k, v in f.items()}


STRATEGIES = [SpyHold(), RandomControl(), MomentumRule(), GapRule()]
