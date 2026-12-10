"""Risk policy: the rules the agent can request trades under but cannot change."""
import json
import os

DEFAULTS = {
    "start_cash": 100000,
    "benchmark": "SPY",
    "universe": ["SPY"],
    "max_position_pct": 0.10,
    "cash_floor_pct": 0.10,
    "max_trades_per_day": 3,
    "daily_loss_limit_pct": 0.02,
    "max_drawdown_pct": 0.15,
    "slippage_bps": {"default": 5, "per_symbol": {}},
    "fee_per_trade": 0.0,
    "accounts": {},
    "random_control": {"picks_per_week": 2, "position_pct": 0.05, "horizon_days": 5, "seed": 42},
    # --- added in v2 (all defaults are permissive so older configs and tests keep working) ---
    "sectors": {},            # symbol -> sector ETF; its keys define the tradable STOCK universe
    "sector_etfs": [],
    "liquidity": {"min_price": 0.0, "min_avg_dollar_volume": 0.0, "lookback_days": 20, "min_history_bars": 1},
    "sizing": {"risk_per_position_pct": 0.0015, "vol_lookback": 20, "min_vol": 0.008, "default_vol": 0.02},
    "max_sector_pct": 1.0,    # per-account: cap on one sector's share of equity
    "stop_loss_pct": None,    # per-account: auto-exit when a position is this far below its cost
    "vol_sizing": False,      # per-account: size positions by volatility
    "earnings_rule": False,   # per-account: block buys if earnings fall inside the holding window
    "rule_baselines": {
        "momentum": {"picks_per_week": 2, "lookback_days": 60, "skip_days": 5, "horizon_days": 5},
        "gap": {"min_gap_pct": 0.04, "min_volume_ratio": 2.0, "picks_per_day": 2, "horizon_days": 5},
    },
    "ai": {"enabled": False, "min_confidence_to_trade": 0.60, "max_buys_per_day": 3,
           "allowed_horizons": [2, 3, 5, 10, 20], "news_max_names": 8},
    "packet": {"max_candidates": 60, "seed": 7},
}


def load(path=None):
    policy = json.loads(json.dumps(DEFAULTS))
    if path and os.path.exists(path):
        with open(path) as f:
            policy.update(json.load(f))
        # A one-line file so the AI can be switched on from the GitHub website without editing the big config.
        switch = os.path.join(os.path.dirname(os.path.abspath(path)), "ai_switch.json")
        if os.path.exists(switch):
            with open(switch) as f:
                policy["ai"] = dict(policy["ai"], enabled=bool(json.load(f).get("enabled", False)))
    return policy


def for_account(policy, name):
    """Global policy merged with any per-account override."""
    merged = {k: v for k, v in policy.items() if k != "accounts"}
    merged.update(policy.get("accounts", {}).get(name, {}))
    return merged
