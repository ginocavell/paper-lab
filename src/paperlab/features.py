"""Price features and the liquidity-filtered stock universe.

Everything here looks only at bars dated on or before `date`, so nothing can leak the future.
Volume comes from the free IEX feed (one venue, a few percent of total volume), so liquidity thresholds in the
policy are set against IEX dollars traded, not consolidated volume.
"""
import math
import random


def stock_universe(policy):
    """Tradable single stocks. With a sector map, those are its keys; otherwise everything but the benchmark."""
    sectors = policy.get("sectors") or {}
    if sectors:
        return [s for s in policy["universe"] if s in sectors]
    return [s for s in policy["universe"] if s != policy["benchmark"]]


def _bars(conn, symbol, date, n):
    rows = conn.execute(
        "SELECT date, open, high, low, close, volume FROM bars WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT ?",
        (symbol, date, n),
    ).fetchall()
    return list(reversed(rows))


def _ret(closes, k):
    return closes[-1] / closes[-1 - k] - 1 if len(closes) > k and closes[-1 - k] else None


def _stdev(xs):
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def features(conn, symbol, date, lookback_days=20, mom_lookback=60, mom_skip=5):
    """Feature dict for `symbol` as of the close of `date`, or None if it has no bar on that date."""
    need = max(lookback_days, mom_lookback + mom_skip) + 2
    rows = _bars(conn, symbol, date, need)
    if len(rows) < 2 or rows[-1]["date"] != date:
        return None
    closes = [r["close"] for r in rows]
    last, prev = rows[-1], rows[-2]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(max(1, len(closes) - lookback_days), len(closes))]
    window = rows[-lookback_days:]
    prior = rows[-lookback_days - 1:-1]
    avg_vol_prior = sum(r["volume"] for r in prior) / len(prior) if prior else None
    adv = sum(r["close"] * r["volume"] for r in window) / len(window)
    mom = None
    if len(closes) > mom_lookback + mom_skip:
        a, b = closes[-1 - mom_skip - mom_lookback], closes[-1 - mom_skip]
        mom = b / a - 1 if a else None
    high20 = max(r["high"] for r in window)
    f = {
        "symbol": symbol, "date": date, "price": last["close"], "n_bars": len(rows),
        "ret_1d": _ret(closes, 1), "ret_5d": _ret(closes, 5), "ret_20d": _ret(closes, 20),
        "mom": mom,
        "vol_20": _stdev(rets) if len(rets) >= 10 else None,
        "gap": last["open"] / prev["close"] - 1 if prev["close"] else None,
        "day_ret": last["close"] / last["open"] - 1 if last["open"] else None,
        "vol_ratio": last["volume"] / avg_vol_prior if avg_vol_prior else None,
        "dist_high_20": last["close"] / high20 - 1 if high20 else None,
        "adv_dollar": adv,
    }
    return f


def eligible(conn, policy, date):
    """{symbol: features} for stocks that pass the price, history and liquidity filters on `date`."""
    liq = policy.get("liquidity", {})
    out = {}
    for sym in stock_universe(policy):
        f = features(conn, sym, date, liq.get("lookback_days", 20))
        if f is None:
            continue
        if f["price"] < liq.get("min_price", 0) or f["n_bars"] < liq.get("min_history_bars", 1):
            continue
        if f["adv_dollar"] < liq.get("min_avg_dollar_volume", 0):
            continue
        out[sym] = f
    return out


def sample_candidates(feats, max_n, seed, date):
    """Seeded random subset (no cherry-picking), so every stock gets rated over time."""
    syms = sorted(feats)
    if len(syms) <= max_n:
        return syms
    return sorted(random.Random(f"{seed}-{date}").sample(syms, max_n))


def sector_returns(conn, policy, date):
    out = {}
    for etf in policy.get("sector_etfs", []):
        closes = [r["close"] for r in _bars(conn, etf, date, 22)]
        if len(closes) >= 2:
            out[etf] = {"ret_1d": _ret(closes, 1), "ret_5d": _ret(closes, 5), "ret_20d": _ret(closes, 20)}
    return out


def market_regime(conn, policy, date):
    bench = policy["benchmark"]
    rows = _bars(conn, bench, date, 61)
    if len(rows) < 2:
        return {}
    closes = [r["close"] for r in rows]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(max(1, len(closes) - 20), len(closes))]
    sma50 = sum(closes[-50:]) / len(closes[-50:]) if len(closes) >= 50 else None
    return {
        "benchmark": bench, "ret_1d": _ret(closes, 1), "ret_5d": _ret(closes, 5), "ret_20d": _ret(closes, 20),
        "realized_vol_20d_daily": _stdev(rets) if len(rets) >= 10 else None,
        "drawdown_from_60d_high": closes[-1] / max(closes) - 1,
        "above_50d_avg": (closes[-1] > sma50) if sma50 else None,
    }
