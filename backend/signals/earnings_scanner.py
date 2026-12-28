"""
Earnings IV/RV Scanner — adapted from trade calculator

Strategy: sell premium (straddle/strangle) before earnings when:
  1. Liquidity OK        — 30-day avg volume >= 1.5M
  2. IV expensive vs RV  — iv30 / yang_zhang_rv30 >= 1.25
  3. Term structure inverted — front-to-45d slope <= -0.00406
                              (earnings-driven front-month IV spike)

When all 3 pass → SELL setup (score 8.0+)
When ts_slope + 1 other pass → CONSIDER (score 6.0)
Signal includes expected_move from front-month straddle price

Data source: yfinance (free, no key needed, options chains + OHLC)
Run: once per 30 min per ticker to avoid rate limits
"""
import logging
import asyncio
import math
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Optional

import numpy as np
from scipy.interpolate import interp1d

import symbols
from market_time import ET, et_today
from signals.iv_executor import is_pre_earnings_entry_window

logger = logging.getLogger(__name__)

# Shared with the immutable measurement capture; values are unchanged.
MIN_AVG_VOLUME = 1_500_000
MIN_IV_RV_RATIO = 1.25
MAX_TS_SLOPE = -0.00406

# yfinance logs routine "no earnings dates / no fundamentals" conditions at
# ERROR (e.g. for ETFs like SPY/QQQ, which legitimately have no earnings). Our
# code handles those by returning None, so silence yfinance's own logger to
# keep the backend log clean — the whole point of the UW-optional cleanup.
logging.getLogger("yfinance").setLevel(logging.CRITICAL)


# ── Core quant functions (ported from calculator.py) ─────────────────────────

def yang_zhang(price_data, window: int = 30, trading_periods: int = 252) -> float:
    """
    Yang-Zhang historical volatility estimator.
    Uses OHLC data — more accurate than close-to-close (handles gaps).
    Returns annualized volatility as a decimal (e.g. 0.32 = 32%).
    """
    log_ho = (price_data["High"]  / price_data["Open"]).apply(np.log)
    log_lo = (price_data["Low"]   / price_data["Open"]).apply(np.log)
    log_co = (price_data["Close"] / price_data["Open"]).apply(np.log)

    log_oc    = (price_data["Open"] / price_data["Close"].shift(1)).apply(np.log)
    log_oc_sq = log_oc ** 2
    log_cc    = (price_data["Close"] / price_data["Close"].shift(1)).apply(np.log)
    log_cc_sq = log_cc ** 2

    rs = log_ho * (log_ho - log_co) + log_lo * (log_lo - log_co)

    close_vol  = log_cc_sq.rolling(window, center=False).sum() * (1.0 / (window - 1))
    open_vol   = log_oc_sq.rolling(window, center=False).sum() * (1.0 / (window - 1))
    window_rs  = rs.rolling(window, center=False).sum()        * (1.0 / (window - 1))

    k      = 0.34 / (1.34 + (window + 1) / (window - 1))
    result = (open_vol + k * close_vol + (1 - k) * window_rs).apply(np.sqrt) * np.sqrt(trading_periods)
    return float(result.iloc[-1])


def build_term_structure(dtes: list, ivs: list):
    """Linear-interpolated IV term structure. Clamps outside observed range."""
    d = np.array(dtes)
    v = np.array(ivs)
    idx = d.argsort()
    d, v = d[idx], v[idx]

    spline = interp1d(d, v, kind="linear", fill_value="extrapolate")

    def term(dte: float) -> float:
        if dte < d[0]:  return float(v[0])
        if dte > d[-1]: return float(v[-1])
        return float(spline(dte))

    return term


def _filter_exp_dates(dates: list) -> list:
    """Keep expiries from nearest to first date >= 45 days out."""
    today   = et_today()
    cutoff  = today + timedelta(days=45)
    sorted_ = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in dates)

    for i, d in enumerate(sorted_):
        if d >= cutoff:
            arr = [x.strftime("%Y-%m-%d") for x in sorted_[: i + 1]]
            if arr and arr[0] == today.strftime("%Y-%m-%d"):
                arr = arr[1:]
            return arr if arr else []

    return []


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class EarningsSetup:
    ticker:          str
    price:           float
    avg_volume:      float
    iv30:            float       # implied vol at 30 DTE
    rv30:            float       # Yang-Zhang realized vol (30-day)
    iv30_rv30:       float       # ratio — above 1.25 is expensive premium
    ts_slope:        float       # term structure slope (neg = inverted)
    expected_move:   Optional[str]  # e.g. "4.23%"

    # Pass/fail
    vol_ok:          bool        # avg_volume >= 1.5M
    iv_expensive:    bool        # iv30_rv30 >= 1.25
    ts_inverted:     bool        # ts_slope <= -0.00406

    next_earnings_date: Optional[str] = None   # YYYY-MM-DD
    # "pre" (before market) or "post" (after close), from Nasdaq's calendar or a
    # confirmed Yahoo time; None when neither says.
    earnings_report_time: Optional[str] = None
    # The company has given this date (Yahoo confirms it, or Nasdaq lists a report
    # time). An estimate is good enough to scan and log, never to open a trade.
    earnings_date_announced: bool = False

    @property
    def passes(self) -> int:
        return sum([self.vol_ok, self.iv_expensive, self.ts_inverted])

    @property
    def recommendation(self) -> str:
        if self.vol_ok and self.iv_expensive and self.ts_inverted:
            return "SELL_PREMIUM"       # strong: all 3 pass
        if self.ts_inverted and self.passes >= 2:
            return "CONSIDER"           # marginal: ts + 1 other
        return "AVOID"

    @property
    def score(self) -> float:
        if self.recommendation == "SELL_PREMIUM": return 8.0
        if self.recommendation == "CONSIDER":     return 6.0
        return 0.0

    def to_dict(self) -> dict:
        return {
            "ticker":        self.ticker,
            "price":         round(self.price, 2),
            "avg_volume":    round(self.avg_volume),
            "iv30_pct":      round(self.iv30 * 100, 1),
            "rv30_pct":      round(self.rv30 * 100, 1),
            "iv30_rv30":     round(self.iv30_rv30, 3),
            "ts_slope":      round(self.ts_slope, 6),
            "expected_move": self.expected_move,
            "vol_ok":        self.vol_ok,
            "iv_expensive":  self.iv_expensive,
            "ts_inverted":   self.ts_inverted,
            "passes":        self.passes,
            "recommendation":self.recommendation,
            "score":         self.score,
            "next_earnings_date": self.next_earnings_date,
            "earnings_report_time": self.earnings_report_time,
            "earnings_date_announced": self.earnings_date_announced,
        }


# Earnings dates change ~once a quarter, but yfinance's get_earnings_dates()
# rate-limits hard when the scanner loop hits it for every watchlist name each
# cycle — which silently drops the date and forces the crude signal+7d resolve
# fallback. So cache per ticker: a real date is good for days; a miss (ETF with
# no earnings, or a throttled failure) is re-checked sooner so a transient 429
# doesn't stick as None.
_ED_CACHE: dict = {}                # ticker -> (date_str_or_None, fetched_epoch)
_ED_TTL_HIT = 5 * 86400            # 5 days for a resolved date
_ED_TTL_MISS = 6 * 3600            # 6 h for a None (ETF or transient failure)
_RT_CACHE: dict = {}                # ticker -> (lookup day, (confirmed date, timing), fetched_epoch)
_RT_TTL = 3600


def _confirmed_yahoo_event(stock) -> tuple[Optional[str], Optional[str]]:
    """A confirmed single Yahoo timestamp, split into Eastern date and timing.

    Remembered for an hour. A read that failed is not: it says nothing about the
    date, and remembering it would keep a trade blocked past the next scan.
    """
    import time as _t
    today = et_today().isoformat()
    sym = getattr(stock, "ticker", None) or ""
    now = _t.time()
    hit = _RT_CACHE.get(sym)
    if hit is not None and hit[0] == today and 0 <= now - hit[2] < _RT_TTL:
        return hit[1]
    value = (None, None)
    try:
        info = stock.info or {}
        start, end = info.get("earningsTimestampStart"), info.get("earningsTimestampEnd")
        if (info.get("isEarningsDateEstimate") is False
                and type(start) in (int, float) and start == end):
            at = datetime.fromtimestamp(start, ET)
            minute = at.hour * 60 + at.minute
            timing = None
            if 4 * 60 <= minute < 9 * 60 + 30:
                timing = "pre"
            elif 16 * 60 <= minute < 20 * 60:
                timing = "post"
            value = (at.date().isoformat(), timing)
    except Exception:
        return None, None
    if sym:
        _RT_CACHE[sym] = (today, value, now)
    return value


def _fetch_next_earnings_date(stock) -> Optional[str]:
    """Uncached lookup: nearest FUTURE earnings date (YYYY-MM-DD) or None.
    One retry with backoff on failure to ride out yfinance rate limiting.
    Tries get_earnings_dates(), falls back to .calendar."""
    import time as _t
    today = et_today()

    def _as_date(x):
        return x.date() if hasattr(x, "date") else x

    for attempt in range(2):       # initial try + one retry
        try:
            df = stock.get_earnings_dates(limit=16)
            if df is not None and not df.empty:
                future = sorted(
                    d for d in (_as_date(i) for i in df.index) if d and d >= today)
                if future:
                    return future[0].isoformat()
            break                  # df resolved but no future date — genuine, stop retrying
        except Exception:
            if attempt == 0:
                _t.sleep(1.5)      # runs in the scan_ticker executor thread, not the loop
                continue
    try:
        cal = stock.calendar
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if ed:
            d = _as_date(ed[0] if isinstance(ed, (list, tuple)) else ed)
            if d and d >= today:
                return d.isoformat()
    except Exception:
        pass
    return None


def is_sell_eligible(setup, max_days_to_earnings: int,
                     now: Optional[datetime] = None) -> bool:
    """A scored setup is a real earnings sell-premium candidate only when:
      • it scores (recommendation != AVOID),
      • IV/RV is finite and positive (guards broken 0/NaN/∞ vol rows), and
      • a KNOWN, still-upcoming earnings print is within max_days_to_earnings.
    This filters the far-dated, cheap-IV, and no-earnings (ETF) noise that
    otherwise pollutes the signal feed, the eval log, and would mis-fire trades
    if the tight execution window weren't there. Returns False for None setups."""
    if getattr(setup, "recommendation", "AVOID") == "AVOID":
        return False
    try:
        ivrv = float(getattr(setup, "iv30_rv30", 0) or 0)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(ivrv) or ivrv <= 0:
        return False
    return is_near_earnings(setup, max_days_to_earnings, now=now)


def passes_all_sell_gates(setup, max_days_to_earnings: int,
                          now: Optional[datetime] = None) -> bool:
    """Strict validation cohort; CONSIDER remains alert/execution-policy eligible."""
    return (getattr(setup, "recommendation", None) == "SELL_PREMIUM"
            and is_sell_eligible(setup, max_days_to_earnings, now=now))


def is_near_earnings(setup, max_days_to_earnings: int,
                     now: Optional[datetime] = None) -> bool:
    """A known, still-upcoming earnings print is within the window.

    This remains weaker than :func:`is_sell_eligible`: it ignores the three
    signal-quality gates to define the "sell everything" baseline. It does not
    include a report that has already occurred, however; a same-day entry is
    valid only before a confirmed after-close print.
    """
    edate = getattr(setup, "next_earnings_date", None)
    if not edate:
        return False
    try:
        from datetime import date as _d
        days = (_d.fromisoformat(edate) - et_today(now)).days
    except Exception:
        return False
    if days < 0 or days > max_days_to_earnings:
        return False
    if days > 0:
        return True

    # The baseline and execution paths must share this same-day safety rule.
    return is_pre_earnings_entry_window(
        edate, getattr(setup, "earnings_report_time", None),
        max_days_to_earnings, now=now)


def _next_earnings_info(stock) -> tuple[Optional[str], Optional[str], bool]:
    """Nearest future earnings `(date, report_time, announced)`.

    Two independent sources for resilience:
      1. Nasdaq calendar (date-keyed, shared cache — no per-ticker rate limit),
      2. Yahoo: the time it shows for a confirmed report, else its own date
         (cached 5d + one retry), which may be an estimate.

    `announced` is what allows a trade: Yahoo confirms the date, or a verified
    Nasdaq row carries a report time. Nasdaq fills days it has no announcement
    for with a guess, marked only by the missing time — 10 of 15 such dates
    differed from the confirmed one in its list of 2026-12-17 — so a confirmed
    Yahoo date replaces a future one.

    A Nasdaq row with a time is not overruled that way. Retained rows need a
    matching confirmed Yahoo date. A conflicting source or missing confirmation
    of retained same-day timing cannot open a condor; for conflicting future
    dates, withhold the date as well.
    """
    sym = getattr(stock, "ticker", None) or ""

    from feeds.earnings_calendar import get_earnings_record
    today = et_today().isoformat()
    record = get_earnings_record(sym)
    if record and record["verified"] and record["timing"] and record["date"] > today:
        return record["date"], record["timing"], True

    yahoo_date, yahoo_timing = _confirmed_yahoo_event(stock)
    if record:
        d, timing, verified = record["date"], record["timing"], record["verified"]
        if d > today and timing is None:
            if yahoo_date is not None and yahoo_date >= today:
                return yahoo_date, yahoo_timing, True
            return (d, None, False) if verified else (None, None, False)
        conflict = (yahoo_date is not None and yahoo_date != d
                    or timing is not None and yahoo_timing is not None and timing != yahoo_timing)
        if conflict or (not verified and yahoo_date != d):
            return (d, None, False) if d == today else (None, None, False)
        if yahoo_date == d:
            # On the day, an exact but unclassified Yahoo time is not corroboration.
            return d, (yahoo_timing if d == today else yahoo_timing or timing), True
        # Verified, due today, and Yahoo does not confirm any date.
        return d, timing, timing is not None

    if yahoo_date is not None and yahoo_date >= today:
        return yahoo_date, yahoo_timing, True

    # No announced date anywhere: Yahoo's own, cached + retried, for scanning only.
    import time as _t
    now = _t.time()
    hit = _ED_CACHE.get(sym)
    if hit is not None:
        val, ts = hit
        ttl = _ED_TTL_HIT if val else _ED_TTL_MISS
        if 0 <= now - ts < ttl and (val is None or val >= today):
            return val, None, False
    val = _fetch_next_earnings_date(stock)
    if sym:
        _ED_CACHE[sym] = (val, now)
    return val, None, False


def _next_earnings_date(stock) -> Optional[str]:
    """Compatibility wrapper for callers that only need the date."""
    return _next_earnings_info(stock)[0]


# ── Main scanner ──────────────────────────────────────────────────────────────

class QuotesNotReady(Exception):
    """Yahoo lists the front expiry but has no usable quote at the money yet."""


# Yahoo's IV for an unquoted contract is a placeholder (seen: 0.00001, 0.002,
# 0.004). A real equity option's IV is well above this floor.
MIN_QUOTED_IV = 0.01


def _quoted(row) -> bool:
    """A contract Yahoo actually has a two-sided market and an IV for.

    Overnight and for the first minutes after the open Yahoo shows bid = ask = 0
    with a placeholder IV (CSCO's whole chain on 2026-11-12 until about 09:35).
    """
    try:
        bid, ask, iv = float(row["bid"]), float(row["ask"]), float(row["impliedVolatility"])
    except (KeyError, TypeError, ValueError):
        return False
    return (math.isfinite(bid) and math.isfinite(ask) and math.isfinite(iv)
            and 0 < bid <= ask and iv >= MIN_QUOTED_IV)


async def scan_ticker_with_reason(ticker: str) -> tuple[Optional[EarningsSetup], Optional[str]]:
    """`scan_ticker`, plus why there is no setup: "quotes_not_ready" when the
    front expiry has no usable quote yet — unquoted, an empty side, or a read
    that failed (worth asking again soon) — "error" for anything else that
    failed, None when the scan ran."""
    ticker = symbols.canonical(ticker)
    if not ticker:
        return None, None

    try:
        result = await asyncio.get_event_loop().run_in_executor(
            None, _compute_sync, ticker
        )
        return result, None
    except QuotesNotReady as e:
        logger.debug(f"Earnings scan {ticker}: {e}")
        return None, "quotes_not_ready"
    except Exception as e:
        logger.debug(f"Earnings scan {ticker}: {e}")
        return None, "error"


async def scan_ticker(ticker: str) -> Optional[EarningsSetup]:
    """
    Run the full IV/RV earnings scan for one ticker.
    Returns EarningsSetup if enough data exists, else None — including while
    Yahoo has no two-sided quote on the front expiry (no data is not "AVOID").
    Runs yfinance in a thread so it doesn't block the event loop.
    """
    return (await scan_ticker_with_reason(ticker))[0]


def _compute_sync(ticker: str) -> Optional[EarningsSetup]:
    """Blocking yfinance computation — call via run_in_executor."""
    import yfinance as yf

    # Yahoo spells a share class with a dash (HEI-A); HEI.A is "possibly
    # delisted" there. The setup keeps the bot's own spelling (symbols.py).
    stock = yf.Ticker(symbols.yahoo(ticker))

    # ── Check options exist ────────────────────────────────────────────
    try:
        all_dates = list(stock.options)
        if not all_dates:
            return None
    except Exception:
        return None

    exp_dates = _filter_exp_dates(all_dates)
    if not exp_dates:
        return None

    # ── Current price ──────────────────────────────────────────────────
    hist_1d = stock.history(period="1d")
    if hist_1d.empty:
        return None
    underlying = float(hist_1d["Close"].iloc[-1])

    # ── Build IV term structure + grab front straddle ──────────────────
    atm_ivs: dict[str, float] = {}
    straddle_price: Optional[float] = None

    # The front expiry carries the earnings premium and the expected move:
    # without a usable quote there — unquoted, an empty side, or a read that
    # failed — there is nothing to score, and the scan is no data, not a setup.
    for i, exp_date in enumerate(exp_dates):
        try:
            chain = stock.option_chain(exp_date)
            calls, puts = chain.calls, chain.puts
            if calls.empty or puts.empty:
                if i == 0:
                    raise QuotesNotReady(f"no contracts on one side of {exp_date} yet")
                continue

            call = calls.loc[(calls["strike"] - underlying).abs().idxmin()]
            put  = puts.loc[(puts["strike"]  - underlying).abs().idxmin()]
            # An unquoted contract still has a row, with bid/ask 0 and a
            # placeholder IV; averaging that in reads as "no premium at all".
            if not (_quoted(call) and _quoted(put)):
                if i == 0:
                    raise QuotesNotReady(f"no two-sided ATM quote on {exp_date} yet")
                continue
            atm_ivs[exp_date] = (float(call["impliedVolatility"])
                                 + float(put["impliedVolatility"])) / 2.0

            # Front month straddle for expected move
            if i == 0:
                straddle_price = ((float(call["bid"]) + float(call["ask"])) / 2.0
                                  + (float(put["bid"]) + float(put["ask"])) / 2.0)
        except QuotesNotReady:
            raise
        except Exception as e:
            if i == 0:
                raise QuotesNotReady(
                    f"front expiry {exp_date} could not be read: {type(e).__name__}") from e
            continue

    if straddle_price is None or exp_dates[0] not in atm_ivs:
        raise QuotesNotReady(f"no usable quote on the front expiry {exp_dates[0]}")

    if not atm_ivs:
        return None

    # ── DTE list + term spline ─────────────────────────────────────────
    today = et_today()
    dtes, ivs = [], []
    for exp, iv in atm_ivs.items():
        dte = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days
        dtes.append(dte)
        ivs.append(iv)

    if len(dtes) < 2:
        return None

    term = build_term_structure(dtes, ivs)
    iv30 = term(30)

    ts_slope = (term(45) - term(dtes[0])) / max(1, 45 - dtes[0])

    # ── Yang-Zhang realized vol ────────────────────────────────────────
    price_hist = stock.history(period="3mo")
    if len(price_hist) < 32:
        return None
    rv30 = yang_zhang(price_hist)

    iv30_rv30 = iv30 / rv30 if rv30 > 0 else 0.0

    # ── Volume ─────────────────────────────────────────────────────────
    avg_vol = float(price_hist["Volume"].rolling(30).mean().dropna().iloc[-1])

    expected_move = (
        f"{round(straddle_price / underlying * 100, 2)}%"
        if straddle_price
        else None
    )

    earnings_date, earnings_report_time, announced = _next_earnings_info(stock)
    return EarningsSetup(
        ticker       = ticker,
        price        = underlying,
        avg_volume   = avg_vol,
        iv30         = iv30,
        rv30         = rv30,
        iv30_rv30    = iv30_rv30,
        ts_slope     = ts_slope,
        expected_move= expected_move,
        vol_ok       = avg_vol   >= MIN_AVG_VOLUME,
        iv_expensive = iv30_rv30 >= MIN_IV_RV_RATIO,
        ts_inverted  = ts_slope  <= MAX_TS_SLOPE,
        next_earnings_date = earnings_date,
        earnings_report_time = earnings_report_time,
        earnings_date_announced = announced,
    )
