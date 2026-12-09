"""Daily options chain collector.

Pulls the full Yahoo Finance options chain (via yfinance) for a set of tickers,
keeps expiries within MAX_DAYS_TO_EXPIRY days, and writes one row per contract
to a Supabase Postgres table.

Environment variables:
    DATABASE_URL          Postgres connection string (required unless --dry-run)
    TICKERS               Comma-separated symbols (default: DRAM,MU,SMH)
    MAX_DAYS_TO_EXPIRY    Expiry window in calendar days (default: 50)
    SUMMARY_FILE          Optional path; a short run summary is written here
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, TypeVar
from zoneinfo import ZoneInfo

import holidays
import pandas as pd
import yfinance as yf

import earnings
import picks

NY_TZ = ZoneInfo("America/New_York")
TABLE = "public.options_chain_snapshots"
COLUMNS = (
    "snapshot_ts",
    "ticker",
    "spot_price",
    "expiry",
    "strike",
    "option_type",
    "contract_symbol",
    "bid",
    "ask",
    "mid",
    "last_price",
    "last_trade_date",
    "volume",
    "open_interest",
    "implied_vol",
)

log = logging.getLogger("collector")
T = TypeVar("T")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def retry(fn: Callable[[], T], what: str, attempts: int = 4, base_delay: float = 2.0) -> T:
    """Call fn with exponential backoff. Re-raises the last error."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - yfinance raises many types
            if attempt == attempts:
                log.error("%s failed after %d attempts: %s", what, attempts, exc)
                raise
            delay = base_delay * 2 ** (attempt - 1)
            log.warning("%s failed (attempt %d/%d): %s. Retrying in %.0fs",
                        what, attempt, attempts, exc, delay)
            time.sleep(delay)
    raise RuntimeError("unreachable")


def is_us_market_holiday(d: date) -> bool:
    return d in holidays.financial_holidays("NYSE", years=d.year)


def clean_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def clean_int(v: Any) -> int | None:
    f = clean_float(v)
    return None if f is None else int(f)


def clean_ts(v: Any) -> datetime | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    ts = pd.Timestamp(v)
    if pd.isna(ts):
        return None
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.to_pydatetime()


def compute_mid(bid: float | None, ask: float | None) -> float | None:
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return None
    return round((bid + ask) / 2, 4)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
@dataclass
class TickerResult:
    ticker: str
    spot: float | None = None
    expiries: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    error: str | None = None
    rv: float | None = None  # 20-day realized volatility, annualized
    stats: "PriceStats | None" = None


def get_spot(tk: yf.Ticker) -> float | None:
    try:
        price = clean_float(tk.fast_info["last_price"])
        if price:
            return round(price, 4)
    except Exception as exc:  # noqa: BLE001
        log.debug("fast_info failed: %s", exc)
    hist = tk.history(period="5d", interval="1d")
    if hist.empty:
        raise RuntimeError("no price history returned")
    close = clean_float(hist["Close"].iloc[-1])
    return None if close is None else round(close, 4)


@dataclass
class PriceStats:
    """Built from completed daily closes (today's unfinished bar is dropped)."""
    rv: float | None = None            # 20-day realized volatility, annualized
    ma20: float | None = None
    ma20_slope_pct: float | None = None  # % change of the 20D MA over SLOPE_DAYS
    ma50: float | None = None


def price_stats(tk: yf.Ticker, today_ny: date, rv_days: int = 20,
                slope_days: int | None = None) -> PriceStats:
    slope_days = slope_days or int(os.environ.get("TREND_SLOPE_DAYS", "5"))
    hist = tk.history(period="6mo", interval="1d")
    if hist.empty:
        return PriceStats()
    closes: list[float] = []
    for ts, c in zip(hist.index, hist["Close"].tolist()):
        if pd.Timestamp(ts).date() >= today_ny:
            continue  # skip today's partial bar
        f = clean_float(c)
        if f and f > 0:
            closes.append(f)

    out = PriceStats()
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])][-rv_days:]
    if len(rets) >= 10:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        out.rv = math.sqrt(var) * math.sqrt(252) or None
    if len(closes) >= 20:
        out.ma20 = sum(closes[-20:]) / 20
    if len(closes) >= 20 + slope_days:
        prev = sum(closes[-20 - slope_days:-slope_days]) / 20
        out.ma20_slope_pct = (out.ma20 / prev - 1) * 100
    if len(closes) >= 50:
        out.ma50 = sum(closes[-50:]) / 50
    return out


def frame_to_rows(df: pd.DataFrame, *, snapshot_ts: datetime, ticker: str,
                  spot: float | None, expiry: date, option_type: str) -> list[tuple]:
    rows: list[tuple] = []
    for rec in df.to_dict("records"):
        strike = clean_float(rec.get("strike"))
        symbol = rec.get("contractSymbol")
        if strike is None or not symbol:
            continue
        bid = clean_float(rec.get("bid"))
        ask = clean_float(rec.get("ask"))
        rows.append((
            snapshot_ts,
            ticker,
            spot,
            expiry,
            strike,
            option_type,
            symbol,
            bid,
            ask,
            compute_mid(bid, ask),
            clean_float(rec.get("lastPrice")),
            clean_ts(rec.get("lastTradeDate")),
            clean_int(rec.get("volume")),
            clean_int(rec.get("openInterest")),
            clean_float(rec.get("impliedVolatility")),
        ))
    return rows


def fetch_ticker(ticker: str, snapshot_ts: datetime, today_ny: date,
                 max_days: int, pause: float) -> TickerResult:
    res = TickerResult(ticker=ticker)
    tk = yf.Ticker(ticker)

    res.spot = retry(lambda: get_spot(tk), f"{ticker} spot")
    try:  # used for scoring and trend lines only, so a failure must not fail the ticker
        res.stats = retry(lambda: price_stats(tk, today_ny), f"{ticker} price history", attempts=2)
        res.rv = res.stats.rv
    except Exception:  # noqa: BLE001
        res.stats, res.rv = None, None
    all_expiries = retry(lambda: list(tk.options), f"{ticker} expiry list")
    if not all_expiries:
        raise RuntimeError("Yahoo returned no option expiries")

    for exp_str in all_expiries:
        exp = date.fromisoformat(exp_str)
        if 0 <= (exp - today_ny).days <= max_days:
            res.expiries.append(exp_str)

    for exp_str in res.expiries:
        chain = retry(lambda e=exp_str: tk.option_chain(e), f"{ticker} chain {exp_str}")
        exp = date.fromisoformat(exp_str)
        for df, otype in ((chain.calls, "C"), (chain.puts, "P")):
            res.rows.extend(frame_to_rows(df, snapshot_ts=snapshot_ts, ticker=ticker,
                                          spot=res.spot, expiry=exp, option_type=otype))
        time.sleep(pause)  # be polite to Yahoo

    log.info("%s: spot=%s, %d expiries, %d contracts",
             ticker, res.spot, len(res.expiries), len(res.rows))
    return res


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def write_rows(dsn: str, rows: list[tuple]) -> int:
    import psycopg  # imported here so --dry-run works without a DB driver

    sql = (
        f"insert into {TABLE} ({', '.join(COLUMNS)}) "
        f"values ({', '.join(['%s'] * len(COLUMNS))}) "
        "on conflict (snapshot_ts, contract_symbol) do nothing"
    )

    def _write() -> int:
        # prepare_threshold=None keeps this compatible with Supabase's
        # transaction-mode pooler (port 6543) as well as session mode (5432).
        with psycopg.connect(dsn, connect_timeout=20, prepare_threshold=None) as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)
            conn.commit()
        return len(rows)

    return retry(_write, "database write", attempts=4, base_delay=5.0)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def write_summary(text: str) -> None:
    path = os.environ.get("SUMMARY_FILE")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.strip() + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true",
                        help="run even on weekends and US market holidays")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and parse but do not write to the database")
    parser.add_argument("--pause", type=float, default=0.5,
                        help="seconds to sleep between expiry requests (default 0.5)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    tickers = [t.strip().upper() for t in
               os.environ.get("TICKERS", "DRAM,MU,SMH").split(",") if t.strip()]
    max_days = int(os.environ.get("MAX_DAYS_TO_EXPIRY", "50"))
    dsn = os.environ.get("DATABASE_URL")

    snapshot_ts = datetime.now(timezone.utc).replace(microsecond=0)
    today_ny = snapshot_ts.astimezone(NY_TZ).date()

    if not args.force:
        if today_ny.weekday() >= 5:
            msg = f"Skipped: {today_ny} is a weekend in New York."
            log.info(msg)
            write_summary(msg)
            return 0
        if is_us_market_holiday(today_ny):
            name = holidays.financial_holidays("NYSE", years=today_ny.year).get(today_ny)
            msg = f"Skipped: {today_ny} is a US market holiday ({name})."
            log.info(msg)
            write_summary(msg)
            return 0

    if not dsn and not args.dry_run:
        log.error("DATABASE_URL is not set")
        write_summary("Failed: DATABASE_URL is not set.")
        return 2

    results: list[TickerResult] = []
    for ticker in tickers:
        try:
            results.append(fetch_ticker(ticker, snapshot_ts, today_ny, max_days, args.pause))
        except Exception as exc:  # noqa: BLE001
            log.exception("%s: fetch failed", ticker)
            results.append(TickerResult(ticker=ticker, error=str(exc)[:200]))

    all_rows = [r for res in results for r in res.rows]
    failed = [res for res in results if res.error]

    db_error = None
    written = 0
    if all_rows and not args.dry_run:
        try:
            written = write_rows(dsn, all_rows)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001
            log.exception("database write failed")
            db_error = str(exc)[:300]

    lines: list[str] = []
    if all_rows:
        try:
            cfg = picks.Settings.from_env()
            er_dates, er_note = earnings.next_earnings(
                [res.ticker for res in results if res.rows],
                today_ny, today_ny + timedelta(days=cfg.max_dte))
            lines.append(picks.format_picks(
                picks.best_picks(all_rows, snapshot_ts, today_ny, cfg,
                                 rvs={res.ticker: res.rv for res in results}),
                cfg, er_dates, er_note,
                spots={res.ticker: res.spot for res in results},
                trends={res.ticker: res.stats for res in results}))
        except Exception as exc:  # noqa: BLE001 - picks must never fail the run
            log.exception("pick selection failed")
            lines.append(f"Pick selection failed: {exc}")
        lines.append("")

    w = max((len(r.ticker) for r in results), default=4) + 2
    lines.append(f"Snapshot {snapshot_ts:%d %b %H:%M} UTC")
    for res in results:
        if res.error:
            lines.append(f"{res.ticker:<{w}}ERROR: {res.error}")
        else:
            lines.append(f"{res.ticker:<{w}}{len(res.expiries)} exp | {len(res.rows):,} rows")
    if args.dry_run:
        lines.append(f"Dry run: {len(all_rows):,} rows, not saved")
    elif db_error:
        lines.append(f"DB write FAILED: {db_error}")
    else:
        lines.append(f"Rows written: {written:,}")
    summary = "\n".join(lines)
    print(summary)
    write_summary(summary)

    if db_error or failed or not all_rows:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
