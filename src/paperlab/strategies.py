"""Control strategies. These exist to (1) prove the plumbing and (2) set the bar the AI must beat.

Contract: generate(engine, conn, date) is called AFTER the day's close and may only queue orders
(which fill on a later day). Strategies never see future data.
"""
import datetime as dt
import random

from . import journal
from .engine import whole_shares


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
        key = f"random_control_last_week"
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row and row["value"] == week:
            return
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, week))
        conn.commit()
        rng = random.Random(f"{cfg['seed']}-{date}")
        pol = engine.pol(self.account)
        held = {p["symbol"] for p in engine.positions(self.account)}
        open_syms = {r["symbol"] for r in conn.execute(
            "SELECT symbol FROM predictions WHERE account=? AND status='open'", (self.account,))}
        pool = [s for s in pol["universe"] if s != engine.policy["benchmark"] and s not in held | open_syms]
        for sym in rng.sample(pool, min(cfg["picks_per_week"], len(pool))):
            px = engine.last_close(sym, date)
            qty = whole_shares(cfg["position_pct"] * engine.equity_now(self.account, date), px)
            if qty < 1:
                continue
            pid = journal.add_prediction(
                conn, self.account, date, sym, "up", cfg["horizon_days"], 0.5,
                thesis="Random control pick. No view; exists as the benchmark the AI must beat.",
                inputs_snapshot={"last_close": px, "method": "seeded random sample of universe"},
                model_version="random-control-v1", plan={"size_pct": cfg["position_pct"]})
            engine.submit_order(self.account, sym, "buy", qty, date, prediction_id=pid,
                                reason=f"random control pick (prediction {pid})")


STRATEGIES = [SpyHold(), RandomControl()]
