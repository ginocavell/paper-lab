"""Market data in. Real prices only; nothing is generated here.

fetch_alpaca_bars() uses Alpaca's free market-data API (IEX feed, split/dividend adjusted).
Note: the IEX feed is one venue, so prices can differ slightly from the consolidated tape.
"""
import csv
import json
import urllib.parse
import urllib.request

ALPACA_BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"


def fetch_alpaca_bars(symbols, start, key, secret, end=None, feed="iex"):
    """Return rows of (symbol, date, open, high, low, close, volume)."""
    params = {
        "symbols": ",".join(symbols),
        "timeframe": "1Day",
        "start": start,
        "adjustment": "all",
        "feed": feed,
        "limit": 10000,
    }
    if end:
        params["end"] = end
    rows, token = [], None
    while True:
        q = dict(params)
        if token:
            q["page_token"] = token
        req = urllib.request.Request(
            ALPACA_BARS_URL + "?" + urllib.parse.urlencode(q),
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        for sym, bars in (data.get("bars") or {}).items():
            for b in bars:
                rows.append((sym, b["t"][:10], b["o"], b["h"], b["l"], b["c"], b["v"]))
        token = data.get("next_page_token")
        if not token:
            break
    return rows


def store_bars(conn, rows):
    conn.executemany(
        "INSERT OR REPLACE INTO bars(symbol,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    return len(rows)


def load_csv(conn, path):
    """CSV columns: symbol,date,open,high,low,close,volume (for offline runs and tests)."""
    with open(path, newline="") as f:
        rows = [
            (r["symbol"], r["date"], float(r["open"]), float(r["high"]), float(r["low"]),
             float(r["close"]), float(r.get("volume") or 0))
            for r in csv.DictReader(f)
        ]
    return store_bars(conn, rows)
