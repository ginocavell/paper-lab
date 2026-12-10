# Paper Lab (v2)

A paper-trading lab you own. It pulls real market prices, simulates a broker with **deliberately pessimistic fills**, and keeps an **immutable journal** of every prediction: what was predicted, why, what the model saw, whether it was right, and a takeaway. Version 2 widens the stock list, adds risk rules and two mechanical baselines, and adds a free, manual way to feed an AI's ratings in every day.

## What runs

| Account | What it does | Why it exists |
|---|---|---|
| `spy_hold` | Buys the S&P 500 fund and holds | "Just invest normally" |
| `random_control` | 2 random liquid stocks a week, held 5 days | "Monkey with darts". No stops, no sizing rules: a pure picking baseline |
| `momentum_rule` | Weekly: the 2 strongest 60-day performers (skipping the last 5 days) | A mechanical rule the AI must beat |
| `gap_rule` | Buys stocks that gapped up 4%+ on 2x volume and held it (post-surprise drift) | A second mechanical rule |
| `ai_blind` | AI rates **every** stock in the daily packet from price data only, trades its top confident calls | Does AI judgment beat the rules? |
| `ai_news` | AI researches up to 8 stocks with web search, rates them, trades its top confident calls | Does news research add anything over `ai_blind`? |

`momentum_rule`, `gap_rule`, `ai_blind`, `ai_news` share the same risk layer (below). `spy_hold` and `random_control` stay unmodified on purpose.

## The experiment (locked in `config/criteria.json` before the AI starts. Do not edit afterwards.)

The main skill test is the **IC (information coefficient)**: each day, the rank correlation between the AI's probability that a stock beats the market and what each stock actually did against the market, averaged over days. 0 means no skill.

Pass requires, once there are **60 trading days** and **500 resolved AI predictions**:
1. Mean daily IC of at least **0.03** with a conservative t of at least **2** (t is divided by the square root of the horizon, because 5-day windows overlap).
2. AI account return beats `random_control`, `momentum_rule` and `gap_rule` over the same window, after costs.
3. Max drawdown within 15%. Average Brier score below 0.25.
4. Even then, go live only with a small fraction of intended size.

**Stop rule:** after 40 trading days, if the mean IC is at or below 0, stop and write up what was learned.

**Be honest about what this can show.** With about 60 days, this can only confirm a *large* edge. Missing the bar means "no big edge found", not "no edge". If it is inconclusive but the IC is positive, extend to 120+ days instead of moving the goalposts. More predictions per day does not change this much: the stocks move together, and the number of distinct days is the real sample size.

## Daily flow

Each trading day after the close, in this order: queued orders fill at today's open, accounts are marked to the close, predictions whose horizon ended are scored, exits and stop-outs are queued, strategies queue new orders (which fill on a **later** day), takeaways are written, the dashboard data is exported. A bar for a day still in progress is **never** processed (a manual run during market hours is safe).

### Fill rules (pessimistic on purpose)
| Rule | Why |
|---|---|
| Orders fill at the **next** trading day's open, never the price the strategy saw | No lookahead |
| Market orders pay slippage: **5 bps** for SPY/QQQ and the original 15 large caps, **15 bps** default, **25 bps** for volatile or thin names | Real fills are worse than quotes, especially in smaller stocks |
| Limit orders fill only if price trades **strictly through** the limit | A touch is not a fill |
| Whole shares, day orders, long-only, no leverage, no options | Fewer ways to blow up |

### Risk layer (`config/policy.json`): enforced in code. The AI cannot change it or pick its own size.
- Universe whitelist, max position **10%**, cash floor **10%**, max **3 new entries per day** (exits never blocked), daily loss halt 2%, drawdown halt 15%.
- **Volatility sizing:** position = 0.15% of equity risked per 1 daily standard deviation, capped at 10%. A 4%-a-day stock gets a smaller bet than a 1%-a-day stock.
- **Sector cap:** at most 30% of the account in one sector (using sector funds as the map).
- **Stop-out:** a position that closes 8% below cost is sold at the next open. Predictions still score "hold to horizon", so the call and the rule are measured separately.
- **Earnings rule** (`ai_news` only): a buy is blocked if earnings fall inside the holding window, or the date is "unknown". The model reports the date, so this rule is only as good as its research (it is logged with sources so it can be audited).
- A blocked trade is **still recorded and scored** as a rating, and the block reason is shown. That keeps the rules from silently hiding results.

### Universe and liquidity
About 127 liquid US stocks across 11 sectors, from mega-caps to less-covered names, chosen **before** any results and not to be tuned on results. Each day the code filters by price (at least $5), history (at least 25 bars) and liquidity (average dollar volume of the free IEX feed, which is only a few percent of total volume, so the threshold is set low). The dashboard shows how many stocks passed. Tickers that cannot be loaded are skipped and noted; the 15 original stocks, SPY, QQQ and sector funds are required.

## How the AI intake works (free; costs a few minutes a day and some of your Claude usage)

Switch it on only after the controls have completed a full cycle: set `config/ai_switch.json` to `{"enabled": true}`.

1. The daily run publishes a **packet**: market context plus a price table for a seeded random sample of 60 eligible stocks (a different sample each day, so no cherry-picking). Open `.../packet.html` on your site.
2. **Copy the packet**, paste it into a **new** Claude chat. Claude replies with JSON (the `blind` ratings). Click the button to save it as `data/ai_inbox/<date>-blind.json` and commit.
3. Optional: type `go` in the same chat. Claude uses web search on up to 8 stocks and replies with the `news` JSON. Save it as `<date>-news.json`.
4. Within about a minute the workflow ingests it. The dashboard's "Rating files received" list shows accepted or rejected, with the reason.

Rules enforced on every file: tied to the exact packet by its hash; must be committed **before 9:30 AM ET** on the next weekday (later is rejected, since the model could then know things the entry price did not); the blind file must cover (almost) every stock in the packet; ratings are probabilities of **beating SPY** over a horizon (2, 3, 5, 10 or 20 days); a thesis is required; news ratings require a source and an earnings date. Trades come only from the top confident "up" calls (probability at least 0.60, at most 3 a day), sized by code.

## The journal

Every prediction stores: account, date, symbol, direction, horizon, **confidence (stated probability)**, **thesis**, **inputs snapshot**, model and prompt version, and a plan. Database triggers make these fields **impossible to edit or delete**, a hash detects tampering, and the daily run **fails loudly** if any record changed. After the horizon: entry/exit, return, SPY's return, sector fund's return, excess return against both, hit/miss, **Brier score**, and a takeaway written **once**. Older predictions are scored "did it rise"; new ones "did it beat SPY".

## Setup (one-time upgrade from v1)

1. Upload the files from this folder to your repo (replace existing files). **Do not upload or delete `data/paperlab.db`.** It is your live database and the upgrade migrates it automatically.
2. Replace `.github/workflows/daily.yml` with the version in `WORKFLOW_daily.yml` (edit the file on GitHub with the pencil icon and paste). It adds the "run when a rating file is saved" trigger.
3. *Actions tab → Daily paper-lab run → Run workflow* once. Check the log says how many stocks were fetched and the dashboard shows the new accounts.

Secrets and the GitHub Pages setup are unchanged from v1 (`ALPACA_KEY_ID`, `ALPACA_SECRET`, Pages from `main` / `docs`).

## Run locally / tests

```
python -m unittest discover -s tests                  # 44 tests, standard library only
PYTHONPATH=src python -m paperlab.run_daily --csv my_bars.csv --replay-from 2025-01-02
```

## Known limits (read these)

- **The live Alpaca call could not be tested from the build environment** (no outbound access), including the multi-symbol fetch and the skip-bad-ticker fallback. They were tested with simulated responses. The first real run is the real test. The 15 original stocks are required, so a failure there stops the run loudly rather than corrupting the controls.
- **Self-reported research.** The news arm's headlines and earnings dates come from the model itself. They are stored and can be spot-checked, not verified automatically. Same-chat ordering (blind first, then news) relies on following the instructions.
- The blind and news arms are the same model, so their comparison is paired but not independent.
- Free IEX data is one venue. Volume and prices can differ from the consolidated tape. Fine for multi-day horizons, not for fast trading.
- Prices are dividend- and split-adjusted and refreshed daily, so a dividend inside a holding window slightly favors the benchmark (about 0.3% for SPY's quarterly payout).
- Paper results are an upper bound. Real small-cap fills are worse than simulated ones.
- The database grows with every rating (roughly 1 MB per 1,000 ratings). Fine for a few months; tell Claude if the repository gets large.
- Predictions on the same day are correlated, and 5-day windows overlap. See the note on sample size above.
