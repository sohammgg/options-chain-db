"""Look up upcoming earnings dates from Finnhub's free earnings calendar.

Environment variables:
    FINNHUB_API_KEY   Finnhub API key. If unset, the earnings check is skipped.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date

log = logging.getLogger("collector.earnings")
API_URL = "https://finnhub.io/api/v1/calendar/earnings"

HOUR_LABELS = {"bmo": "before open", "amc": "after close", "dmh": "during market"}


@dataclass
class Earnings:
    ticker: str
    date: date
    hour: str  # "bmo", "amc", "dmh" or ""

    @property
    def label(self) -> str:
        when = HOUR_LABELS.get(self.hour, "")
        return f"{self.date:%d %b}" + (f" ({when})" if when else "")

    def hits(self, expiry: date) -> bool:
        """True if this report lands while a contract expiring on `expiry` is still open."""
        if self.date < expiry:
            return True
        # A report after the close on expiry day comes after the option has expired.
        return self.date == expiry and self.hour != "amc"


def _get(params: dict, token: str, attempts: int = 3) -> dict:
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    # Token goes in a header, not the URL, so it never appears in logs.
    req = urllib.request.Request(url, headers={"X-Finnhub-Token": token})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            if attempt == attempts:
                raise
            log.warning("Finnhub request failed (%s), retrying", exc)
            time.sleep(2 * attempt)
    raise RuntimeError("unreachable")


def next_earnings(tickers: list[str], start: date, end: date) -> tuple[dict[str, Earnings], str | None]:
    """Return ({ticker: next Earnings in [start, end]}, status note or None).

    Never raises: on a missing key or API error it returns what it has plus a note.
    """
    token = os.environ.get("FINNHUB_API_KEY")
    if not token:
        return {}, "Earnings check off (FINNHUB_API_KEY not set)."

    found: dict[str, Earnings] = {}
    errors: list[str] = []
    for ticker in tickers:
        try:
            data = _get({"from": start.isoformat(), "to": end.isoformat(), "symbol": ticker}, token)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: earnings lookup failed: %s", ticker, exc)
            errors.append(ticker)
            continue
        dates = []
        for item in data.get("earningsCalendar") or []:
            if (item.get("symbol") or "").upper() != ticker.upper() or not item.get("date"):
                continue
            try:
                dates.append(Earnings(ticker, date.fromisoformat(item["date"]),
                                      (item.get("hour") or "").lower()))
            except ValueError:
                continue
        if dates:
            found[ticker] = min(dates, key=lambda e: e.date)

    note = f"Earnings check failed for: {', '.join(errors)}." if errors else None
    return found, note
