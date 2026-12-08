# Options Chain Collector

A daily snapshot of Yahoo Finance option chains, stored in Supabase Postgres.

- **Tickers:** `DRAM`, `MU`, `SMH` (configurable)
- **Expiries:** today to 50 calendar days out (configurable)
- **Schedule:** 23:00 SGT (15:00 UTC), Monday to Friday, via GitHub Actions, plus manual runs
- **Skips:** weekends and NYSE holidays (based on the New York date)
- **Alerts:** Telegram message on success, skip or failure

## Files

| File | Purpose |
| --- | --- |
| `collector.py` | Fetches chains with yfinance and writes rows to Postgres |
| `notify.py` | Sends the run summary to Telegram |
| `sql/schema.sql` | Creates the `options_chain_snapshots` table and indexes |
| `.github/workflows/collect-options.yml` | Scheduled and manual GitHub Actions workflow |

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

The scheduled run starts on its own once the workflow file is on the default branch.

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
- **Timing:** 23:00 SGT is 10:00 ET in US winter and 11:00 ET in US summer. Snapshots are taken during the US session, so quotes are live intraday values. GitHub can start scheduled runs 5 to 30 minutes late at busy times.
- **Holidays:** uses the `holidays` package NYSE calendar (includes Good Friday). Early-close days are not skipped.
- **Data quality:** Yahoo data is free and unofficial. Expect occasional zero bids, stale last prices and placeholder IVs (such as `1e-05`) on illiquid strikes. Filter on `bid > 0` or `open_interest > 0` in analysis.
- **Storage:** each run writes roughly a few thousand rows depending on the chains. Supabase free tier allows 500 MB, so monitor table size over time.
