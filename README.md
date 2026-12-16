# Options Chain Collector

A daily snapshot of Yahoo Finance option chains, stored in Supabase Postgres.

- **Tickers:** `DRAM`, `MU`, `SMH` (configurable)
- **Expiries:** today to 50 calendar days out (configurable)
- **Schedule:** manual runs only (Actions > Collect options chains > Run workflow). The automatic GitHub schedule was removed because it ran 10 to 15 hours late.
- **Skips:** weekends and NYSE holidays (based on the New York date)
- **Alerts:** Telegram message on success, skip or failure

## Files

| File | Purpose |
| --- | --- |
| `collector.py` | Fetches chains with yfinance and writes rows to Postgres |
| `picks.py` | Picks the best put and call to sell per ticker for the Telegram summary |
| `earnings.py` | Looks up upcoming earnings dates (Finnhub, then Yahoo), including ETF proxy companies |
| `notify.py` | Sends the run summary to Telegram |
| `sql/schema.sql` | Creates the `options_chain_snapshots` table and indexes |
| `.github/workflows/collect-options.yml` | GitHub Actions workflow, run manually |

## Stored columns

| Column | Source |
| --- | --- |
| `snapshot_ts` | Run time (UTC), the same for every row in a run |
| `ticker`, `spot_price` | Underlying symbol and its last price at run time |
| `expiry`, `strike`, `option_type` (`C`/`P`), `contract_symbol` | Contract identity |
| `bid`, `ask`, `mid` | Quotes. `mid` is `(bid + ask) / 2`, null if either side is 0 or missing |
| `last_price`, `last_trade_date` | Last trade |
| `volume`, `open_interest` | As reported by Yahoo |
| `implied_vol` | Yahoo `impliedVolatility`, as a decimal (0.45 = 45%) |

## Setup

### 1. Create the table in Supabase

1. Open your project, then **SQL Editor**.
2. Paste the contents of `sql/schema.sql` and run it.

The script enables row level security with no policies. This blocks access through the public REST API. The collector connects as the `postgres` role, which is not affected.

### 2. Get the connection string

1. In Supabase, click **Connect** at the top of the project page.
2. Copy the **Session pooler** URI. It looks like:
   ```
   postgresql://postgres.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
   ```
3. Replace `<password>` with your database password.

Use the pooler, not the direct connection. The direct host is IPv6 only, and GitHub-hosted runners do not support IPv6.

### 3. Create a Telegram bot

1. Message **@BotFather** in Telegram, send `/newbot` and follow the prompts. Save the bot token.
2. Send any message to your new bot (or add it to a group).
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy `chat.id` from the response. Group ids start with `-`.

### 4. Add GitHub secrets and variables

In the repository, go to **Settings > Secrets and variables > Actions**.

**Secrets** (required):

| Name | Value |
| --- | --- |
| `DATABASE_URL` | Session pooler URI from step 2 |
| `TELEGRAM_BOT_TOKEN` | Bot token from step 3 |
| `TELEGRAM_CHAT_ID` | Chat id from step 3 |
| `FINNHUB_API_KEY` | Optional. Free key from finnhub.io. Earnings fall back to Yahoo without it |

**Variables** (optional, on the **Variables** tab):

| Name | Default |
| --- | --- |
| `TICKERS` | `DRAM,MU,SMH` |
| `MAX_DAYS_TO_EXPIRY` | `50` |

### 5. Test it

1. Go to **Actions > Collect options chains > Run workflow**.
2. Tick **force** if today is a weekend or holiday in New York.
3. Check the Telegram message and query the table:
   ```sql
   select ticker, count(*), count(distinct expiry), max(snapshot_ts)
   from options_chain_snapshots
   group by ticker;
   ```


## Wheel picks in the Telegram message

After each successful collection, the message lists the best **cash-secured put** and **covered call** to sell per ticker.

**Filters**
- Bid and ask both above 0, spread no wider than 25% of mid (50% for ASX, whose thin monthly options quote wider). Per-ticker limits come from `PICK_MAX_SPREAD_PCT_BY_TICKER`, for example `ASX:50,SOFI:20`.
- Open interest of at least 10
- Yahoo IV between 1% and 500% (drops placeholder values)
- |delta| between 0.20 and 0.30, using Black-Scholes delta from Yahoo IV and a 4% risk-free rate
- 1 to 50 days to expiry

**Ranking:** highest **score**, the premium compared with the stock's expected move.
- Fill: `mid - 25% of (ask - bid)`. Sellers usually fill a little below mid, so wide quotes are penalised.
- Score: `fill / (spot * RV * sqrt(T))`, where RV is the stock's 20-day realized volatility and T is time to expiry in years. Shown as a %: a score of 25 means the premium is 25% of a one-standard-deviation move over the contract's life.
- The score does not depend on days to expiry, so 1-day contracts no longer win just because their yield is annualized. It rewards contracts priced above how much the stock actually moves.
- If RV is unavailable, the contract's own IV is used instead and IV/RV shows `n/a`.
- **IV/RV:** the contract's implied volatility divided by RV. Above 1 means options are priced richer than recent movement, which favours selling.
- Annualized yield is calculated but not shown in the message:
  - Put: `fill / strike * 365 / DTE` (capital = cash secured at the strike)
  - Call: `fill / spot * 365 / DTE` (capital = value of the shares held)

**Trend lines** (under each spot price), from completed daily closes; today's unfinished bar is excluded:
- **% vs 20D MA:** how far spot is above (+) or below (-) the 20-day moving average.
- **20D slope:** change in the 20-day MA over the last 5 trading days. `rising` above +0.5%, `falling` below -0.5%, otherwise `flat`. Adjust with repository variables `TREND_SLOPE_DAYS` and `TREND_FLAT_PCT`.
- **50D:** whether spot is above or below the 50-day moving average.
- Shows `n/a` when there is not enough price history.

**Bias tag** (next to each spot price): one word suggesting which side to sell.

| Indicator | +1 (toward PUTS) | -1 (toward CALLS) |
| --- | --- | --- |
| 20D slope | rising | falling |
| 50D MA | spot above | spot below |
| Stretch vs 20D MA | more than 5% below (oversold) | more than 5% above (stretched) |
| Option pricing | best put score at least 1.25x the best call | best call score at least 1.25x the best put |

- **PUTS:** total of +2 or more. **CALLS:** -2 or less. **NEUTRAL:** anything in between.
- **AVOID:** earnings land before every pick for that ticker expires. This overrides the points.
- Missing data (for example `trend n/a`) scores 0.
- Adjust with repository variables `BIAS_STRETCH_PCT` (default `5`) and `BIAS_SCORE_RATIO` (default `1.25`).

**Message layout** (on success; illustrative numbers). Headings and contract lines are sent **bold**; detail lines are sent in fixed-width font so they align. Telegram cannot bold text inside a fixed-width block, so each line is formatted separately. Lines stay within about 31 characters to fit a phone screen.
```
SPOT                                  (bold)
DRAM  39.82  bias: PUTS               (bold)
      +4.1% vs 20D MA
      20D rising | above 50D
SOFI  13.08  bias: NEUTRAL            (bold)
      -2.3% vs 20D MA
      20D flat | below 50D

SELL PUT                              (bold)
DRAM  11 Dec 38P @ 0.76  3d           (bold)
      delta -0.29 | 5% OTM
      15% sprd | OI 1,240
      IV/RV 0.89 | score 17
      ! Micron 17 Dec (amc)
SOFI  11 Dec 12.5P @ 0.15  3d         (bold)
      delta -0.25 | 4% OTM
      6% sprd | OI 12.3k
      IV/RV 1.63 | score 27

SELL CALL                             (bold)
...

EARNINGS (next 50d)                   (bold)
DRAM  Micron 17 Dec (amc)
      SK Hynix 27 Jan

delta 0.20-0.30, 1-50 DTE
max sprd 25% (ASX 50%)
@ = mid price
OI = open interest
score = premium as % of
  stock's 1sd move (by RV)
ranked by score
IV/RV > 1: options rich
! = earnings before expiry
bias = trend + pricing pts
AVOID = earnings < expiries

Snapshot 09 Dec 14:52 UTC
DRAM  10 exp | 949 rows
SOFI  7 exp | 421 rows
Rows written: 1,450

SUCCESS: data saved.                  (bold)
```
`amc` = after close, `bmo` = before open.

Failed, skipped or cancelled runs start with a `[Options collector] FAILED` (or `SKIPPED`, `CANCELLED`) line instead, so problems stand out.

**Earnings warnings:** the message shows the next earnings dates within the pick window and flags any pick whose expiry comes after a report. A report after the close on expiry day is not flagged, because the option has already expired.

- **Sources:** Finnhub's free earnings calendar if `FINNHUB_API_KEY` is set, then Yahoo Finance for any symbol Finnhub returns nothing for. Without a key, Yahoo alone is used.
- **ETF proxies:** an ETF has no earnings of its own, so it can be mapped to the companies that drive it. By default, DRAM uses Micron (`MU`), SK Hynix (`000660.KS`) and Samsung (`005930.KS`).
- **Changing the mapping:** set a repository variable `EARNINGS_PROXIES`, for example `DRAM:MU,000660.KS,005930.KS;SMH:NVDA,TSM`. Separate tickers with `;`, and companies with `,`. Use Yahoo symbols.

**Tuning** (optional repository variables): `PICK_DELTA_MIN`, `PICK_DELTA_MAX`, `PICK_MIN_DTE`, `PICK_MAX_DTE`, `PICK_MAX_SPREAD_PCT`, `PICK_MAX_SPREAD_PCT_BY_TICKER` (default `ASX:50`), `PICK_MIN_OI`, `PICK_FILL_SPREAD_FRAC` (default `0.25`; `0` ranks on mid, `0.5` on bid).

The picks are a mechanical screen on free Yahoo data. They do not account for earnings dates, dividends or assignment risk.

## Running locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export DATABASE_URL='postgresql://...'
python collector.py --dry-run   # fetch and parse only
python collector.py             # fetch and write
python collector.py --force     # ignore weekend/holiday check
```

## Behaviour notes

- **Retries:** each Yahoo call (spot, expiry list, each chain) is retried 4 times with exponential backoff (2, 4, 8 s). The database write is retried 4 times (5, 10, 20 s).
- **Partial failures:** if one ticker fails, the others are still written. The run then exits with an error so you get a failure alert listing the ticker.
- **Idempotency:** rows are unique on `(snapshot_ts, contract_symbol)`. A manual re-run creates a new snapshot with its own timestamp.
- **Timing:** run it while the US market is open (22:30 to 05:00 SGT in US winter, 21:30 to 04:00 SGT in US summer) to capture live quotes. Runs outside market hours save the last closing quotes.
- **Holidays:** uses the `holidays` package NYSE calendar (includes Good Friday). Early-close days are not skipped.
- **Data quality:** Yahoo data is free and unofficial. Expect occasional zero bids, stale last prices and placeholder IVs (such as `1e-05`) on illiquid strikes. Filter on `bid > 0` or `open_interest > 0` in analysis.
- **Storage:** each run writes roughly a few thousand rows depending on the chains. Supabase free tier allows 500 MB, so monitor table size over time.
