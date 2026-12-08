"""Look up upcoming earnings dates for each collected ticker.

Sources, in order:
    1. Finnhub free earnings calendar (needs FINNHUB_API_KEY)
    2. Yahoo Finance calendar via yfinance, for symbols Finnhub returns nothing for
       (for example Korean listings such as 000660.KS)

ETFs have no earnings of their own, so a ticker can be mapped to the companies
that drive it with EARNINGS_PROXIES:
    EARNINGS_PROXIES="DRAM:MU,000660.KS,005930.KS;SMH:NVDA,TSM"
A mapped ticker uses only its proxies. Unmapped tickers use their own symbol.

Environment variables:
    FINNHUB_API_KEY    Optional. Without it, only Yahoo is used.
    EARNINGS_PROXIES   Optional. Default: DRAM:MU,000660.KS,005930.KS
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime

log = logging.getLogger("collector.earnings")
API_URL = "https://finnhub.io/api/v1/calendar/earnings"
DEFAULT_PROXIES = "DRAM:MU,000660.KS,005930.KS"

HOUR_LABELS = {"bmo": "before open", "amc": "after close", "dmh": "during market"}
NAMES = {"MU": "Micron", "000660.KS": "SK Hynix", "005930.KS": "Samsung"}


@dataclass
class Earnings:
    symbol: str  # company whose earnings this is
    date: date
    hour: str  # "bmo", "amc", "dmh" or "" if unknown
    source: str  # "finnhub" or "yahoo"

    @property
    def name(self) -> str:
        return NAMES.get(self.symbol, self.symbol)

    @property
    def label(self) -> str:
        when = HOUR_LABELS.get(self.hour, "")
        return f"{self.date:%d %b}" + (f" ({when})" if when else "")

    @property
    def short_label(self) -> str:
        """e.g. '17 Dec (amc)'; fits the narrow Telegram layout."""
        return f"{self.date:%d %b}" + (f" ({self.hour})" if self.hour in HOUR_LABELS else "")

    def hits(self, expiry: date) -> bool:
        """True if this report lands while a contract expiring on `expiry` is still open."""
        if self.date < expiry:
            return True
        # A report after the close on expiry day comes after the option has expired.
        return self.date == expiry and self.hour != "amc"


def parse_proxies(raw: str | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in (raw or "").split(";"):
        if ":" not in part:
            continue
        ticker, syms = part.split(":", 1)
        symbols = [s.strip().upper() for s in syms.split(",") if s.strip()]
        if ticker.strip() and symbols:
            out[ticker.strip().upper()] = symbols
    return out


def _finnhub(symbol: str, start: date, end: date, token: str, attempts: int = 3) -> list[Earnings]:
    params = {"from": start.isoformat(), "to": end.isoformat(), "symbol": symbol}
    # Token goes in a header, not the URL, so it never appears in logs.
    req = urllib.request.Request(f"{API_URL}?{urllib.parse.urlencode(params)}",
                                 headers={"X-Finnhub-Token": token})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == attempts:
                raise
            log.warning("Finnhub %s failed (%s), retrying", symbol, exc)
            time.sleep(2 * attempt)
    out = []
    for item in data.get("earningsCalendar") or []:
        if (item.get("symbol") or "").upper() != symbol or not item.get("date"):
            continue
        try:
            out.append(Earnings(symbol, date.fromisoformat(item["date"]),
                                (item.get("hour") or "").lower(), "finnhub"))
        except ValueError:
            continue
    return out


def _yahoo(symbol: str) -> list[Earnings]:
    import yfinance as yf

    cal = yf.Ticker(symbol).calendar
    raw = cal.get("Earnings Date") if isinstance(cal, dict) else None
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    out = []
    for d in raw:
        if isinstance(d, datetime):
            d = d.date()
        if isinstance(d, date):
            out.append(Earnings(symbol, d, "", "yahoo"))
    return out


def next_earnings(tickers: list[str], start: date, end: date
                  ) -> tuple[dict[str, list[Earnings]], str | None]:
    """Return ({ticker: [next Earnings per company, in [start, end]]}, status note or None).

    Never raises: failures are summarised in the note.
    """
    token = os.environ.get("FINNHUB_API_KEY")
    proxies = parse_proxies(os.environ.get("EARNINGS_PROXIES", DEFAULT_PROXIES))

    cache: dict[str, Earnings | None] = {}
    failed: list[str] = []

    def lookup(symbol: str) -> Earnings | None:
        if symbol in cache:
            return cache[symbol]
        found: list[Earnings] = []
        finnhub_err = yahoo_err = None
        if token:
            try:
                found = _finnhub(symbol, start, end, token)
            except Exception as exc:  # noqa: BLE001
                finnhub_err = exc
        if not found:
            try:
                found = _yahoo(symbol)
            except Exception as exc:  # noqa: BLE001
                yahoo_err = exc
        if not found and (finnhub_err or yahoo_err) and (finnhub_err or not token):
            log.warning("%s: earnings lookup failed (finnhub: %s, yahoo: %s)",
                        symbol, finnhub_err, yahoo_err)
            failed.append(NAMES.get(symbol, symbol))
        in_window = [e for e in found if start <= e.date <= end]
        cache[symbol] = min(in_window, key=lambda e: e.date) if in_window else None
        return cache[symbol]

    result: dict[str, list[Earnings]] = {}
    for ticker in tickers:
        hits = [e for e in (lookup(s) for s in proxies.get(ticker, [ticker])) if e]
        if hits:
            result[ticker] = sorted(hits, key=lambda e: e.date)

    notes = []
    if not token:
        notes.append("Source: Yahoo only\n(FINNHUB_API_KEY not set)")
    if failed:
        notes.append("Lookup failed:\n" + "\n".join(f"  {n}" for n in failed))
    return result, "\n".join(notes) or None
