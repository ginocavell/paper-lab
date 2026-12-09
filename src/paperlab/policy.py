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
}


def load(path=None):
    policy = json.loads(json.dumps(DEFAULTS))
    if path and os.path.exists(path):
        with open(path) as f:
            policy.update(json.load(f))
    return policy


def for_account(policy, name):
    """Global policy merged with any per-account override."""
    merged = {k: v for k, v in policy.items() if k != "accounts"}
    merged.update(policy.get("accounts", {}).get(name, {}))
    return merged
