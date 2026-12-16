"""Pick the best wheel-strategy contract to sell per ticker from one snapshot.

For each ticker it picks one cash-secured put and one covered call:
    1. Keep two-sided, reasonably tight, liquid quotes with a sane Yahoo IV.
    2. Compute Black-Scholes delta from Yahoo IV.
    3. Keep contracts with |delta| inside the target range and DTE inside the window.
    4. Rank by score (premium vs the stock's expected move) and take the top one.

Score (DTE-neutral, so 1-day contracts do not win just because yields are annualized):
    score = fill / (spot * RV * sqrt(T))
    RV = 20-day realized volatility of the underlying. A high score means the premium is
    large relative to how much the stock actually moves over the contract's life.
    If RV is unavailable, the contract's own IV is used instead (and IV/RV shows n/a).

Realistic fill (sellers usually fill a little below mid):
    fill = mid - PICK_FILL_SPREAD_FRAC * (ask - bid)

Annualized yield, at the fill price (shown, not used for ranking):
    put  = fill / strike * 365 / DTE   (capital = cash secured at the strike)
    call = fill / spot   * 365 / DTE   (capital = value of 100 shares held)

Settings (environment variables, all optional):
    PICK_DELTA_MIN       default 0.20
    PICK_DELTA_MAX       default 0.30
    PICK_MIN_DTE         default 1
    PICK_MAX_DTE         default 50
    PICK_MAX_SPREAD_PCT  default 25   (ask - bid) / mid, in percent
    PICK_MAX_SPREAD_PCT_BY_TICKER  default ASX:50   per-ticker overrides, e.g. ASX:50,SOFI:20
    PICK_MIN_OI          default 10   minimum open interest
    PICK_FILL_SPREAD_FRAC default 0.25 share of the spread given up below mid
    RISK_FREE_RATE       default 0.04 used for delta
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
SECONDS_PER_YEAR = 365 * 24 * 3600

# Positions in the row tuples built by collector.frame_to_rows (see collector.COLUMNS).
SPOT, EXPIRY, STRIKE, OTYPE, BID, ASK, MID, VOLUME, OI, IV = 2, 3, 4, 5, 7, 8, 9, 12, 13, 14
TICKER = 1


def _parse_ticker_pcts(raw: str | None) -> dict:
    """'ASX:50, SOFI:20' -> {'ASX': 50.0, 'SOFI': 20.0}. Bad entries are ignored."""
    out = {}
    for part in (raw or "").split(","):
        if ":" in part:
            t, v = part.split(":", 1)
            try:
                out[t.strip().upper()] = float(v)
            except ValueError:
                continue
    return out


@dataclass
class Settings:
    delta_min: float = 0.20
    delta_max: float = 0.30
    min_dte: int = 1
    max_dte: int = 50
    max_spread_pct: float = 25.0
    min_oi: int = 10
    risk_free: float = 0.04
    fill_spread_frac: float = 0.25
    spread_by_ticker: dict = field(default_factory=lambda: {"ASX": 50.0})

    def max_spread_for(self, ticker: str) -> float:
        return self.spread_by_ticker.get(ticker.upper(), self.max_spread_pct)

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(
            delta_min=float(e("PICK_DELTA_MIN", cls.delta_min)),
            delta_max=float(e("PICK_DELTA_MAX", cls.delta_max)),
            min_dte=int(e("PICK_MIN_DTE", cls.min_dte)),
            max_dte=int(e("PICK_MAX_DTE", cls.max_dte)),
            max_spread_pct=float(e("PICK_MAX_SPREAD_PCT", cls.max_spread_pct)),
            min_oi=int(e("PICK_MIN_OI", cls.min_oi)),
            risk_free=float(e("RISK_FREE_RATE", cls.risk_free)),
            fill_spread_frac=float(e("PICK_FILL_SPREAD_FRAC", cls.fill_spread_frac)),
            spread_by_ticker=_parse_ticker_pcts(e("PICK_MAX_SPREAD_PCT_BY_TICKER", "ASX:50")),
        )


@dataclass
class Pick:
    ticker: str
    option_type: str
    expiry: date
    strike: float
    dte: int
    delta: float
    mid: float
    bid: float
    ask: float
    iv: float
    oi: int | None
    volume: int | None
    ann_yield: float
    spot: float
    fill: float = 0.0
    spread_pct: float = 0.0
    score: float = 0.0
    rv: float | None = None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_delta(spot: float, strike: float, t_years: float, iv: float, r: float, otype: str) -> float:
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * math.sqrt(t_years))
    return _norm_cdf(d1) if otype == "C" else _norm_cdf(d1) - 1.0


def _years_to_expiry(snapshot_ts: datetime, expiry: date) -> float:
    close = datetime.combine(expiry, time(16, 0), tzinfo=NY_TZ)
    secs = (close - snapshot_ts).total_seconds()
    return max(secs, 3600) / SECONDS_PER_YEAR  # floor at one hour to avoid divide-by-zero


def best_picks(rows: list[tuple], snapshot_ts: datetime, today_ny: date,
               cfg: Settings | None = None,
               rvs: dict[str, float | None] | None = None) -> dict[str, dict[str, Pick | None]]:
    """Return {ticker: {"P": Pick|None, "C": Pick|None}} for every ticker in rows.

    rvs: optional {ticker: annualized realized volatility} used for the score.
    """
    cfg = cfg or Settings.from_env()
    rvs = rvs or {}
    out: dict[str, dict[str, Pick | None]] = {}

    for row in rows:
        ticker, otype = row[TICKER], row[OTYPE]
        slot = out.setdefault(ticker, {"P": None, "C": None})

        spot, strike, bid, ask, mid, iv = (row[SPOT], row[STRIKE], row[BID],
                                           row[ASK], row[MID], row[IV])
        if not spot or not strike or mid is None or not bid or not ask or iv is None:
            continue
        if not (0.01 < iv < 5.0):
            continue  # Yahoo uses placeholders like 1e-05 on dead strikes
        spread_pct = (ask - bid) / mid * 100
        if spread_pct > cfg.max_spread_for(ticker):
            continue
        oi = row[OI]
        if (oi or 0) < cfg.min_oi:
            continue

        dte = (row[EXPIRY] - today_ny).days
        if not (cfg.min_dte <= dte <= cfg.max_dte):
            continue

        t_years = _years_to_expiry(snapshot_ts, row[EXPIRY])
        delta = bs_delta(spot, strike, t_years, iv, cfg.risk_free, otype)
        if not (cfg.delta_min <= abs(delta) <= cfg.delta_max):
            continue

        capital = strike if otype == "P" else spot
        fill = mid - cfg.fill_spread_frac * (ask - bid)
        ann = fill / capital * 365 / dte
        rv = rvs.get(ticker)
        vol = rv if rv else iv
        score = fill / (spot * vol * math.sqrt(t_years))

        current = slot[otype]
        if current is None or score > current.score:
            slot[otype] = Pick(ticker=ticker, option_type=otype, expiry=row[EXPIRY],
                               strike=strike, dte=dte, delta=delta, mid=mid, bid=bid,
                               ask=ask, iv=iv, oi=oi, volume=row[VOLUME],
                               ann_yield=ann, spot=spot, fill=fill,
                               spread_pct=spread_pct, score=score, rv=rv)
    return out


def _fmt_strike(k: float) -> str:
    return f"{k:g}"


def _fmt_oi(oi: int | None) -> str:
    """Compact open interest so lines stay narrow: 1,240 / 12.3k / 1.2M."""
    n = oi or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"


def bias_points(spot: float | None, st, slot: dict) -> int:
    """Positive favours selling puts, negative favours selling calls.

    +1/-1 each for: 20D slope rising/falling, spot above/below 50D MA,
    spot more than BIAS_STRETCH_PCT below/above the 20D MA (oversold/stretched),
    and the best put scoring at least BIAS_SCORE_RATIO times the best call (or vice versa).
    """
    flat = float(os.environ.get("TREND_FLAT_PCT", "0.5"))
    stretch = float(os.environ.get("BIAS_STRETCH_PCT", "5"))
    ratio = float(os.environ.get("BIAS_SCORE_RATIO", "1.25"))
    pts = 0
    if spot and st is not None:
        if st.ma20_slope_pct is not None:
            pts += (st.ma20_slope_pct > flat) - (st.ma20_slope_pct < -flat)
        if st.ma50:
            pts += 1 if spot >= st.ma50 else -1
        if st.ma20:
            dist = (spot / st.ma20 - 1) * 100
            pts += (dist < -stretch) - (dist > stretch)
    put, call = slot.get("P"), slot.get("C")
    if put and call and put.score > 0 and call.score > 0:
        if put.score >= ratio * call.score:
            pts += 1
        elif call.score >= ratio * put.score:
            pts -= 1
    return pts


def bias_tag(spot: float | None, st, slot: dict, ers: list) -> str:
    """One word: AVOID, PUTS, CALLS or NEUTRAL."""
    picked = [p for p in (slot.get("P"), slot.get("C")) if p]
    if picked and all(any(e.hits(p.expiry) for e in ers) for p in picked):
        return "AVOID"  # earnings land before every pick expires
    pts = bias_points(spot, st, slot)
    return "PUTS" if pts >= 2 else "CALLS" if pts <= -2 else "NEUTRAL"


def _trend_lines(spot: float | None, st) -> list[str]:
    """e.g. ['+4.1% vs 20D MA', '20D rising | above 50D']."""
    if not spot or st is None or not st.ma20:
        return ["trend n/a"]
    flat = float(os.environ.get("TREND_FLAT_PCT", "0.5"))
    out = [f"{(spot / st.ma20 - 1) * 100:+.1f}% vs 20D MA"]
    if st.ma20_slope_pct is None:
        slope = "20D n/a"
    elif st.ma20_slope_pct > flat:
        slope = "20D rising"
    elif st.ma20_slope_pct < -flat:
        slope = "20D falling"
    else:
        slope = "20D flat"
    ma50 = "50D n/a" if not st.ma50 else ("above 50D" if spot >= st.ma50 else "below 50D")
    out.append(f"{slope} | {ma50}")
    return out


def _fmt_price(x: float | None) -> str:
    return "n/a" if x is None else f"{x:,.2f}"


def format_picks(picks: dict[str, dict[str, Pick | None]], cfg: Settings | None = None,
                 earnings: dict | None = None, earnings_note: str | None = None,
                 spots: dict[str, float | None] | None = None,
                 trends: dict | None = None) -> str:
    """Narrow Telegram block: SPOT, SELL PUT, SELL CALL, EARNINGS.

    Lines stay around 27 characters so they fit a phone screen in fixed-width font.
    earnings: optional {ticker: [earnings.Earnings]} used to flag picks that span a report.
    spots:    optional {ticker: spot}; tickers listed here are shown even without picks.
    trends:   optional {ticker: collector.PriceStats} for the moving-average lines.
    """
    cfg = cfg or Settings.from_env()
    earnings = earnings or {}
    spots = dict(spots or {})
    for t, slot in picks.items():
        if spots.get(t) is None:
            spots[t] = next((p.spot for p in slot.values() if p), None)
    tickers = list(spots)
    w = max((len(t) for t in tickers), default=4) + 2
    pad = " " * w

    def who(e, t: str) -> str:
        return ("Earnings" if e.symbol == t else e.name) + " " + e.short_label

    # Lines wrapped in ** are sent bold (normal font); all other lines in fixed-width font.
    lines = ["**SPOT**"]
    for t in tickers:
        bias = bias_tag(spots[t], (trends or {}).get(t), picks.get(t) or {}, earnings.get(t) or [])
        lines.append(f"**{t:<{w}}{_fmt_price(spots[t])}  bias: {bias}**")
        lines.extend(f"{pad}{x}" for x in _trend_lines(spots[t], (trends or {}).get(t)))

    for otype, title in (("P", "SELL PUT"), ("C", "SELL CALL")):
        lines.append("")
        lines.append(f"**{title}**")
        for t in tickers:
            p = (picks.get(t) or {}).get(otype)
            if p is None:
                lines.append(f"{t:<{w}}none met filters")
                continue
            otm = abs(p.strike / p.spot - 1) * 100
            lines.append(f"**{t:<{w}}{p.expiry:%d %b} {_fmt_strike(p.strike)}{otype} "
                         f"@ {p.mid:.2f}  {p.dte}d**")
            ivrv = f"{p.iv / p.rv:.2f}" if p.rv else "n/a"
            lines.append(f"{pad}delta {p.delta:+.2f} | {otm:.0f}% OTM")
            lines.append(f"{pad}{p.spread_pct:.0f}% sprd | OI {_fmt_oi(p.oi)}")
            lines.append(f"{pad}IV/RV {ivrv} | score {p.score * 100:.0f}")
            for e in earnings.get(t) or []:
                if e.hits(p.expiry):
                    lines.append(f"{pad}! {who(e, t)}")

    er_lines = []
    for t in tickers:
        for i, e in enumerate(earnings.get(t) or []):
            er_lines.append(f"{t if i == 0 else '':<{w}}{who(e, t)}")
    if er_lines or earnings_note:
        lines.append("")
        lines.append(f"**EARNINGS (next {cfg.max_dte}d)**")
        lines.extend(er_lines or ["None found."])
        if earnings_note:
            lines.append(earnings_note)

    lines.append("")
    lines.append(f"delta {cfg.delta_min:.2f}-{cfg.delta_max:.2f}, {cfg.min_dte}-{cfg.max_dte} DTE")
    overrides = [f"{t} {v:g}%" for t, v in cfg.spread_by_ticker.items() if t in tickers]
    lines.append(f"max sprd {cfg.max_spread_pct:g}%" + (f" ({', '.join(overrides)})" if overrides else ""))
    lines.append("@ = mid price")
    lines.append("OI = open interest")
    lines.append("score = premium as % of")
    lines.append("  stock's 1sd move (by RV)")
    lines.append("ranked by score")
    lines.append("IV/RV > 1: options rich")
    lines.append("! = earnings before expiry")
    lines.append("bias = trend + pricing pts")
    lines.append("AVOID = earnings < expiries")
    return "\n".join(lines)
