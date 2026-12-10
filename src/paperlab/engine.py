"""Paper broker with deliberately pessimistic fills.

Rules (documented in README):
  * An order placed on day D can only fill on a LATER trading day, at that day's open (no lookahead).
  * Market orders pay slippage against you (bps, configurable per symbol).
  * Limit orders fill only if price trades THROUGH the limit (strictly), never on a mere touch.
  * Every order is checked against the risk policy first. Rejections are logged, not hidden.
  * max_trades_per_day limits NEW ENTRIES (buys). Exits are never blocked by it.
  * All orders are day orders: unfilled orders expire at the end of the fill day.
  * Optional per-account rules (config/policy.json): sector cap, volatility-based sizing, stop-out exits.
    Sizing and stops live here, in code, so the AI can request a view but cannot choose its own bet size.
"""
import math

from . import policy as pol_mod


class Engine:
    def __init__(self, conn, policy):
        self.conn = conn
        self.policy = policy

    # ---------- basic lookups ----------
    def pol(self, account):
        return pol_mod.for_account(self.policy, account)

    def create_account(self, name, date, cash=None):
        if self.conn.execute("SELECT 1 FROM accounts WHERE name=?", (name,)).fetchone():
            return
        cash = float(cash if cash is not None else self.policy["start_cash"])
        self.conn.execute(
            "INSERT INTO accounts(name,start_cash,cash,created) VALUES (?,?,?,?)", (name, cash, cash, date)
        )
        self.conn.commit()

    def bar(self, symbol, date):
        return self.conn.execute("SELECT * FROM bars WHERE symbol=? AND date=?", (symbol, date)).fetchone()

    def last_close(self, symbol, date):
        r = self.conn.execute(
            "SELECT close FROM bars WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1", (symbol, date)
        ).fetchone()
        return r["close"] if r else None

    def cash(self, account):
        return self.conn.execute("SELECT cash FROM accounts WHERE name=?", (account,)).fetchone()["cash"]

    def position_qty(self, account, symbol):
        r = self.conn.execute(
            "SELECT qty FROM positions WHERE account=? AND symbol=?", (account, symbol)
        ).fetchone()
        return r["qty"] if r else 0.0

    def positions(self, account):
        return self.conn.execute(
            "SELECT symbol, qty, avg_cost FROM positions WHERE account=? AND qty>0 ORDER BY symbol", (account,)
        ).fetchall()

    def equity_now(self, account, date):
        total = self.cash(account)
        for p in self.positions(account):
            px = self.last_close(p["symbol"], date)
            total += p["qty"] * (px if px is not None else p["avg_cost"])
        return total

    def slippage(self, symbol):
        s = self.policy.get("slippage_bps", {})
        bps = s.get("per_symbol", {}).get(symbol, s.get("default", 5))
        return bps / 10000.0

    # ---------- risk checks and order entry ----------
    def _halt_reason(self, account, date, pol):
        rows = self.conn.execute(
            "SELECT equity FROM equity WHERE account=? AND date<=? ORDER BY date", (account, date)
        ).fetchall()
        if not rows:
            return None
        values = [r["equity"] for r in rows]
        cur, peak = values[-1], max(values)
        if cur <= peak * (1 - pol["max_drawdown_pct"]):
            return "max drawdown halt"
        if len(values) >= 2 and cur <= values[-2] * (1 - pol["daily_loss_limit_pct"]):
            return "daily loss halt"
        return None

    def _reject(self, account, symbol, side, qty, order_type, limit_price, date, pred_id, reason):
        cur = self.conn.execute(
            "INSERT INTO orders(account,symbol,side,qty,order_type,limit_price,created_date,status,prediction_id,reason)"
            " VALUES (?,?,?,?,?,?,?,'rejected',?,?)",
            (account, symbol, side, qty, order_type, limit_price, date, pred_id, reason),
        )
        self.conn.commit()
        return cur.lastrowid

    def sector_of(self, symbol):
        return (self.policy.get("sectors") or {}).get(symbol)

    def _sector_value(self, account, sector, date):
        total = 0.0
        for p in self.positions(account):
            if self.sector_of(p["symbol"]) == sector:
                total += p["qty"] * (self.last_close(p["symbol"], date) or p["avg_cost"])
        for o in self.conn.execute(
            "SELECT symbol, qty FROM orders WHERE account=? AND side='buy' AND status='pending'", (account,)
        ):
            if self.sector_of(o["symbol"]) == sector:
                total += o["qty"] * (self.last_close(o["symbol"], date) or 0)
        return total

    def _check(self, account, symbol, side, qty, date, order_type="market", limit_price=None):
        """Return None if the order passes every risk rule, otherwise the rejection reason."""
        pol = self.pol(account)
        if symbol not in pol["universe"]:
            return "symbol not in universe"
        if side not in ("buy", "sell") or qty is None or qty <= 0 or qty != int(qty):
            return "invalid side or quantity (whole shares only)"
        if order_type not in ("market", "limit") or (order_type == "limit" and not limit_price):
            return "invalid order type"
        ref = self.last_close(symbol, date)
        if ref is None:
            return "no price data"

        if side == "sell":
            pending_sells = self.conn.execute(
                "SELECT COALESCE(SUM(qty),0) s FROM orders WHERE account=? AND symbol=? AND side='sell' AND status='pending'",
                (account, symbol),
            ).fetchone()["s"]
            if qty > self.position_qty(account, symbol) - pending_sells:
                return "cannot sell more than held (no shorting)"
            return None
        halt = self._halt_reason(account, date, pol)
        if halt:
            return halt
        n_today = self.conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE account=? AND created_date=? AND side='buy' AND status!='rejected'",
            (account, date),
        ).fetchone()["c"]
        if n_today >= pol["max_trades_per_day"]:
            return "max trades per day reached"
        eq = self.equity_now(account, date)
        pending_buy_val = sum(
            o["qty"] * (self.last_close(o["symbol"], date) or 0)
            for o in self.conn.execute(
                "SELECT symbol, qty FROM orders WHERE account=? AND side='buy' AND status='pending'", (account,)
            )
        )
        new_pos_val = (self.position_qty(account, symbol) + qty) * ref
        if new_pos_val > pol["max_position_pct"] * eq:
            return "exceeds max position size"
        sector = self.sector_of(symbol)
        if sector and pol.get("max_sector_pct", 1.0) < 1.0:
            if self._sector_value(account, sector, date) + qty * ref > pol["max_sector_pct"] * eq:
                return "exceeds sector cap"
        cash_after = self.cash(account) - pending_buy_val - qty * ref * (1 + self.slippage(symbol))
        if cash_after < pol["cash_floor_pct"] * eq:
            return "would breach cash floor"
        return None

    def precheck(self, account, symbol, side, qty, date, order_type="market", limit_price=None):
        """Dry run of the risk checks. Lets a caller decide whether a call can be traded before it is recorded."""
        return self._check(account, symbol, side, qty, date, order_type, limit_price)

    def log_rejection(self, account, symbol, side, qty, date, prediction_id, reason):
        """Record a trade that was blocked by a rule outside the engine (for example the earnings rule)."""
        return self._reject(account, symbol, side, qty, "market", None, date, prediction_id, reason)

    def submit_order(self, account, symbol, side, qty, date, order_type="market",
                     limit_price=None, prediction_id=None, reason=""):
        """Validate against the policy and queue the order. Returns (order_id, status)."""
        why = self._check(account, symbol, side, qty, date, order_type, limit_price)
        if why:
            return self._reject(account, symbol, side, qty, order_type, limit_price, date,
                                prediction_id, why), "rejected"
        cur = self.conn.execute(
            "INSERT INTO orders(account,symbol,side,qty,order_type,limit_price,created_date,status,prediction_id,reason)"
            " VALUES (?,?,?,?,?,?,?,'pending',?,?)",
            (account, symbol, side, qty, order_type, limit_price, date, prediction_id, reason),
        )
        self.conn.commit()
        return cur.lastrowid, "pending"

    # ---------- sizing and stops (decided by code, never by the AI) ----------
    def daily_vol(self, symbol, date, n=None):
        n = n or self.policy["sizing"]["vol_lookback"]
        rows = self.conn.execute(
            "SELECT close FROM bars WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT ?", (symbol, date, n + 1)
        ).fetchall()
        closes = [r["close"] for r in reversed(rows)]
        rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
        if len(rets) < 10:
            return None
        m = sum(rets) / len(rets)
        return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))

    def suggest_qty(self, account, symbol, date):
        """Shares to buy: a fixed share of equity, or less for volatile stocks when vol_sizing is on."""
        pol = self.pol(account)
        px = self.last_close(symbol, date)
        if not px:
            return 0
        eq = self.equity_now(account, date)
        dollars = pol["max_position_pct"] * eq
        if pol.get("vol_sizing"):
            sz = self.policy["sizing"]
            vol = max(self.daily_vol(symbol, date) or sz["default_vol"], sz["min_vol"])
            dollars = min(dollars, eq * sz["risk_per_position_pct"] / vol)
        dollars -= self.position_qty(account, symbol) * px
        return whole_shares(dollars, px)

    def queue_stops(self, date):
        """After the close, queue a sell for any position that closed at or below its stop. Fills next open."""
        n = 0
        for a in self.conn.execute("SELECT name FROM accounts").fetchall():
            stop = self.pol(a["name"]).get("stop_loss_pct")
            if not stop:
                continue
            for p in self.positions(a["name"]):
                px = self.last_close(p["symbol"], date)
                if px is None or px > p["avg_cost"] * (1 - stop):
                    continue
                pending = self.conn.execute(
                    "SELECT COALESCE(SUM(qty),0) s FROM orders WHERE account=? AND symbol=? AND side='sell' AND status='pending'",
                    (a["name"], p["symbol"])).fetchone()["s"]
                qty = int(p["qty"] - pending)
                if qty > 0:
                    self.submit_order(a["name"], p["symbol"], "sell", qty, date,
                                      reason=f"stop-out: closed {px / p['avg_cost'] - 1:+.1%} vs cost")
                    n += 1
        return n

    # ---------- the daily step ----------
    def process_day(self, date):
        """Fill queued orders at today's open, then mark every account to today's close."""
        pending = self.conn.execute(
            "SELECT * FROM orders WHERE status='pending' AND created_date<? "
            "ORDER BY CASE side WHEN 'sell' THEN 0 ELSE 1 END, id",
            (date,),
        ).fetchall()
        for o in pending:
            self._try_fill(o, date)
        self._mark_all(date)
        self.conn.commit()

    def _close_order(self, oid, status, reason=None, date=None, price=None, qty=None):
        self.conn.execute(
            "UPDATE orders SET status=?, reason=COALESCE(?,reason), fill_date=?, fill_price=?, fill_qty=? WHERE id=?",
            (status, reason, date, price, qty, oid),
        )

    def _try_fill(self, o, date):
        bar = self.bar(o["symbol"], date)
        if bar is None:
            self._close_order(o["id"], "expired", "no price bar on fill day")
            return
        slip = self.slippage(o["symbol"])
        buy = o["side"] == "buy"
        if o["order_type"] == "market":
            px = bar["open"] * (1 + slip if buy else 1 - slip)
        else:
            lim = o["limit_price"]
            if buy and bar["low"] < lim:
                px = min(bar["open"], lim)
            elif (not buy) and bar["high"] > lim:
                px = max(bar["open"], lim)
            else:
                self._close_order(o["id"], "expired", "limit not traded through")
                return
        fee = self.pol(o["account"]).get("fee_per_trade", 0.0)
        qty = o["qty"]
        if buy:
            cost = qty * px + fee
            if cost > self.cash(o["account"]):
                self._close_order(o["id"], "rejected", "insufficient cash at fill")
                return
            self.conn.execute("UPDATE accounts SET cash=cash-? WHERE name=?", (cost, o["account"]))
            held = self.position_qty(o["account"], o["symbol"])
            if held:
                avg = self.conn.execute(
                    "SELECT avg_cost FROM positions WHERE account=? AND symbol=?", (o["account"], o["symbol"])
                ).fetchone()["avg_cost"]
                new_avg = (held * avg + qty * px) / (held + qty)
                self.conn.execute(
                    "UPDATE positions SET qty=?, avg_cost=? WHERE account=? AND symbol=?",
                    (held + qty, new_avg, o["account"], o["symbol"]),
                )
            else:
                self.conn.execute(
                    "INSERT OR REPLACE INTO positions(account,symbol,qty,avg_cost) VALUES (?,?,?,?)",
                    (o["account"], o["symbol"], qty, px),
                )
        else:
            held = self.position_qty(o["account"], o["symbol"])
            qty = min(qty, held)
            if qty <= 0:
                self._close_order(o["id"], "rejected", "nothing to sell at fill")
                return
            self.conn.execute(
                "UPDATE accounts SET cash=cash+? WHERE name=?", (qty * px - fee, o["account"])
            )
            left = held - qty
            if left > 0:
                self.conn.execute(
                    "UPDATE positions SET qty=? WHERE account=? AND symbol=?", (left, o["account"], o["symbol"])
                )
            else:
                self.conn.execute(
                    "DELETE FROM positions WHERE account=? AND symbol=?", (o["account"], o["symbol"])
                )
        self._close_order(o["id"], "filled", None, date, px, qty)

    def _mark_all(self, date):
        for a in self.conn.execute("SELECT name FROM accounts").fetchall():
            cash = self.cash(a["name"])
            pv = 0.0
            for p in self.positions(a["name"]):
                px = self.last_close(p["symbol"], date)
                pv += p["qty"] * (px if px is not None else p["avg_cost"])
            self.conn.execute(
                "INSERT OR REPLACE INTO equity(account,date,cash,positions_value,equity) VALUES (?,?,?,?,?)",
                (a["name"], date, cash, pv, cash + pv),
            )


def whole_shares(dollars, price):
    return int(math.floor(dollars / price)) if price and price > 0 else 0
