# Paper Lab

A paper-trading lab you own. It pulls real market prices, simulates a broker with **deliberately pessimistic fills**, and keeps an **immutable journal** of every prediction: what was predicted, why, what the model saw, whether it was right, and a takeaway.

**Status: step 1 of 4 (plumbing).** The only "predictors" are two controls: buy-and-hold SPY and weekly random picks. No AI is wired in yet. That is on purpose: prove the machinery is honest first, then add the AI, then compare it against these controls.

## The experiment (decide this before the AI runs, then do not change it)

Proposed success criteria. Edit them now, before step 3, and never after:

1. At least **3 months** and at least **50 resolved predictions** from the AI account.
2. AI account return **beats both** `spy_hold` and `random_control`, after the costs built into the simulator.
3. AI max drawdown stays inside the policy limit (15%).
4. AI average Brier score is **below 0.25** (better than saying "50%" every time) and the calibration holds: calls made at ~70% confidence are right about 70% of the time.
5. Even if all of the above pass, go live only with a small fraction of intended size. Paper fills are optimistic, and this is a small sample.

If the AI fails these, that is a valid and useful result.

## How it works

Each trading day, in this order:

1. Queued orders fill at **today's open**.
2. Every account is marked to **today's close**.
3. Predictions whose horizon has ended are **scored**.
4. Exit orders are queued for resolved predictions.
5. Strategies queue new orders. These fill on a **later** day.
6. Takeaways are written, `docs/data.json` is exported for the dashboard.

### Fill rules (pessimistic on purpose)
| Rule | Why |
|---|---|
| Orders fill at the **next** trading day's open, never the price the strategy saw | No lookahead |
| Market orders pay **5 bps** slippage against you (configurable per symbol, raise it for small caps) | Real fills are worse than quotes |
| Limit orders fill only if price trades **strictly through** the limit | A touch is not a fill |
| Whole shares only; day orders only | Simple and conservative |
| Long-only, no leverage, no options | Fewer ways to blow up |

### Risk policy (`config/policy.json`): enforced in code, not by the model
Universe whitelist, max position size (10%), cash floor (10%), max new entries per day (3, exits are never blocked), daily loss halt (2%), max drawdown halt (15%). The AI can only *request* trades. A rejected order is logged with its reason and shown on the dashboard.

### The prediction journal
Every prediction stores: account, date, symbol, direction, horizon, **confidence (your stated probability of being right)**, **thesis (why)**, **inputs snapshot (exactly what the model saw)**, model + prompt version, and a plan. Database triggers make these fields **impossible to edit or delete**, a hash detects tampering, and the daily run **fails loudly** if any record changed. After the horizon ends the system fills in: entry/exit, return, SPY's return, excess return, hit/miss, **Brier score** (calibration), and a takeaway that can be written **once**.

Takeaways today are rules-based. Step 3 swaps in an AI post-mortem that is shown *only* the frozen snapshot and the outcome, and is told to grade the reasoning, not the result. Treat any takeaway as a hypothesis, not a rule, until it holds across many samples.

## Setup (all free, no coding)

1. **Alpaca keys.** Make a free account at alpaca.markets, open the *paper* trading dashboard, and generate API keys. They are used only to read market data.
2. **GitHub repo.** Create a new **public** repository (GitHub Pages is free for public repos) and upload everything in this folder, including the hidden `.github` folder.
3. **Secrets.** In the repo: *Settings → Secrets and variables → Actions → New repository secret*. Add `ALPACA_KEY_ID` and `ALPACA_SECRET`. Never put keys in files.
4. **Allow the bot to save results.** *Settings → Actions → General → Workflow permissions → Read and write permissions → Save*.
5. **Turn on the dashboard.** *Settings → Pages → Deploy from a branch → `main` / `docs` → Save*.
6. **First run.** *Actions tab → "Daily paper-lab run" → Run workflow*. After that it runs by itself every weekday after the market closes.

The first live run starts **forward from the latest day**; it does not backfill history. That is deliberate, so the AI step can never be accused of hindsight.

## Run locally / tests

```
python -m unittest discover -s tests              # 13 tests, no dependencies
PYTHONPATH=src python -m paperlab.run_daily --csv my_bars.csv --replay-from 2025-01-02
```
Only the Python standard library is used.

## Known limits (read these)

- **The live Alpaca fetch could not be tested from the build environment** (no outbound access). The engine, journal, runner and dashboard were tested on synthetic prices; the first real run is the first real test of the data call. If it errors, the message will say why.
- Free IEX data comes from a single venue; prices can differ slightly from the consolidated tape. Fine for daily horizons.
- Prediction horizons are scored at the **close** of the last day, but exits fill at the **next open**, so P&L and prediction scores differ slightly by design.
- No dividends are paid into cash (prices are adjusted instead). No taxes or wash-sale rules are modeled.
- Paper results are an upper bound. Small samples are mostly luck.

## Step 3: plugging the AI in

The AI only needs to call two functions, the same ones the controls use:

```python
pid = journal.add_prediction(conn, "ai", date, symbol, "up", horizon_days, confidence,
                             thesis, inputs_snapshot, model_version)
engine.submit_order("ai", symbol, "buy", qty, date, prediction_id=pid)
```
Everything else (risk checks, fills, scoring, journal, dashboard) is already in place. Keep the AI to **one scheduled run per day** to control cost.
