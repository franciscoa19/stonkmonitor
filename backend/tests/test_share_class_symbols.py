"""Share-class tickers reach each source in the spelling it accepts.

Alpaca writes a share class with a dot (HEI.A) and rejects the dash; Yahoo
writes it with a dash (HEI-A) and calls HEI.A delisted (both checked read-only
on 2026-12-15). The research scan passed one spelling to both: Yahoo's HEI-A,
LEN-B, MOG-A and MOG-B came back from Alpaca as "invalid underlying symbols",
and Nasdaq's HEI.A found nothing at Yahoo. The broker parts drive the real SDK
against a local server (nothing leaves 127.0.0.1); Yahoo and Nasdaq are fakes.
"""
from datetime import date, datetime, time
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, unquote, urlsplit

import pandas as pd
import pytest

import symbols
from market_time import ET
from feeds import earnings_calendar as cal
from signals import earnings_scanner as scanner
from test_connection_retry import CONTRACTS, FlakyBroker, lookup, market_data, read
from test_earnings_calendar import day, nasdaq  # noqa: F401  (fixture)
from trading.alpaca_trader import AlpacaTrader
from feeds.alpaca_feed import AlpacaFeed


# ── the spellings ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("given", ["HEI.A", "HEI-A", "hei-a", " HEI/A ", "hei.a"])
def test_every_spelling_of_a_share_class_maps_to_each_source(given):
    assert symbols.canonical(given) == "HEI.A"
    assert symbols.alpaca(given) == "HEI.A"
    assert symbols.yahoo(given) == "HEI-A"


@pytest.mark.parametrize("plain", ["AAPL", "nke", " MU "])
def test_an_ordinary_ticker_is_only_tidied(plain):
    assert symbols.canonical(plain) == symbols.alpaca(plain) == symbols.yahoo(plain) == plain.strip().upper()


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_no_ticker_stays_empty(empty):
    assert symbols.canonical(empty) == symbols.alpaca(empty) == symbols.yahoo(empty) == ""


# ── Alpaca: option contracts and market data ───────────────────────────────

class Recorder(FlakyBroker):
    """Answers like the broker and keeps each request's decoded path."""

    def __init__(self, body):
        self.paths = []

        def answer(path):
            self.paths.append(unquote(path))
            return body(path) if callable(body) else body
        super().__init__([], body=answer)


@pytest.fixture
def servers():
    started = []
    yield started
    for server in started:
        server.close()


@pytest.mark.parametrize("given", ["HEI-A", "HEI.A", "hei-a"])
def test_option_contracts_are_asked_for_with_alpacas_spelling(servers, given):
    server = Recorder(CONTRACTS)
    servers.append(server)
    trader = AlpacaTrader("test-key", "test-secret", paper=True)
    trader.client._base_url = server.url
    assert len(lookup_for(trader, given)) == 1
    (path,) = server.paths
    assert parse_qs(urlsplit(path).query)["underlying_symbols"] == ["HEI.A"]


def lookup_for(trader, ticker):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(trader.get_option_contracts, ticker,
                           date(2026, 11, 1), date(2026, 11, 30), "call").result(timeout=15)


def class_share_data(path):
    """market_data's answers for AMZN, relabelled as Alpaca would for HEI.A."""
    return market_data(path).replace(b'"AMZN"', b'"HEI.A"')


FEED_READS = {
    "latest trade": (lambda f: read(f.get_latest_trade, "HEI-A"), lambda r: r["price"] == 238.84),
    "latest quote": (lambda f: read(f.get_latest_quote, "HEI-A"), lambda r: r["bid"] == 232.11),
    "bars": (lambda f: read(f.get_bars, "HEI-A"), lambda r: [b["c"] for b in r] == [236.5]),
    "daily close": (lambda f: read(f.get_daily_close, "HEI-A", "2026-10-29",
                                   now=datetime(2026, 10, 30, 12)), lambda r: r == 236.5),
    "option chain": (lambda f: read(f.get_option_chain, "HEI-A"),
                     lambda r: [c["underlying"] for c in r] == ["HEI.A"]),
}


@pytest.mark.parametrize("name", FEED_READS)
def test_market_data_is_asked_for_and_read_back_with_alpacas_spelling(servers, name):
    call, ok = FEED_READS[name]
    server = Recorder(class_share_data)
    servers.append(server)
    feed = AlpacaFeed("test-key", "test-secret")
    feed.stock_client._base_url = feed.option_client._base_url = server.url
    assert ok(call(feed))
    assert server.paths and all("HEI-A" not in p for p in server.paths)
    assert all("HEI.A" in p for p in server.paths)


# ── Yahoo: the per-ticker scan ─────────────────────────────────────────────

def test_the_scan_asks_yahoo_for_the_dashed_name_and_keeps_the_bots(monkeypatch):
    import yfinance
    from test_blank_chain import FakeTicker, TODAY, good, EXPIRIES

    asked = []

    def ticker(symbol):
        asked.append(symbol)
        return FakeTicker([good(i) for i in range(len(EXPIRIES))])

    monkeypatch.setattr(yfinance, "Ticker", ticker)
    monkeypatch.setattr(scanner, "et_today", lambda *a: TODAY)
    monkeypatch.setattr(scanner, "_next_earnings_info", lambda _s: ("2026-11-12", "post", True))
    for given in ("HEI.A", "hei-a"):
        setup = scanner._compute_sync(symbols.canonical(given))
        assert setup.ticker == "HEI.A"
    assert asked == ["HEI-A", "HEI-A"]


async def test_scan_ticker_reports_the_bots_spelling(monkeypatch):
    seen = []
    monkeypatch.setattr(scanner, "_compute_sync", lambda t: seen.append(t))
    await scanner.scan_ticker_with_reason(" hei-a ")
    assert seen == ["HEI.A"]


def test_a_yahoo_object_finds_its_nasdaq_row(nasdaq, monkeypatch):
    """yf.Ticker("HEI-A").ticker is "HEI-A"; the Nasdaq row is under HEI.A.
    (This fixture's rows are never verified, so Yahoo confirms the date.)"""
    nasdaq.days = {day(3): [("HEI.A", "time-after-hours")]}
    monkeypatch.setattr(scanner, "et_today", lambda: date.fromisoformat(day(0)))
    monkeypatch.setattr(scanner, "_ED_CACHE", {})
    monkeypatch.setattr(scanner, "_RT_CACHE", {})
    monkeypatch.setattr(scanner, "_fetch_next_earnings_date",
                        lambda _s: pytest.fail("fell back to Yahoo's per-ticker date"))
    at = datetime.combine(date.fromisoformat(day(3)), time(16, 5), tzinfo=ET).timestamp()
    stock = NS(ticker="HEI-A", info={"earningsTimestampStart": at, "earningsTimestampEnd": at,
                                     "isEarningsDateEstimate": False})
    assert cal.get_earnings_record("HEI-A")["date"] == day(3)
    assert scanner._next_earnings_info(stock) == (day(3), "post", True)


# ── the research calendar ──────────────────────────────────────────────────

def yahoo_calendar(monkeypatch, frame):
    import yfinance
    monkeypatch.setattr(yfinance, "Calendars", lambda: NS(get_earnings_calendar=lambda **_: frame))


def test_yahoo_calendar_names_come_back_in_the_bots_spelling(nasdaq, monkeypatch):
    nasdaq.refused = {"all"}
    yahoo_calendar(monkeypatch, pd.DataFrame(
        {"Event Start Date": [f"{day(1)}T21:00:00+00:00"] * 3, "Marketcap": [2e10] * 3},
        index=["HEI-A", "LEN-B", "NKE"]))
    rows = cal.get_measurement_reporters(3, min_market_cap=1e10)
    assert sorted(r["ticker"] for r in rows) == ["HEI.A", "LEN.B", "NKE"]


def test_one_company_from_both_calendars_is_one_candidate(nasdaq, monkeypatch):
    nasdaq.days = {day(1): [("HEI.A", "time-after-hours")]}
    nasdaq.refused = {day(2)}
    yahoo_calendar(monkeypatch, pd.DataFrame(
        {"Event Start Date": [f"{day(2)}T21:00:00+00:00"], "Marketcap": [2e10]}, index=["HEI-A"]))
    rows = cal.get_measurement_reporters(3, min_market_cap=1e9)
    assert [(r["ticker"], r["date"]) for r in rows] == [("HEI.A", day(1))]


def test_a_watchlist_name_is_excluded_whichever_way_it_is_spelled(nasdaq, monkeypatch):
    nasdaq.days = {day(1): [("HEI.A", "time-after-hours")]}
    nasdaq.refused = {day(2)}
    yahoo_calendar(monkeypatch, pd.DataFrame(
        {"Event Start Date": [f"{day(2)}T21:00:00+00:00"], "Marketcap": [2e10]}, index=["HEI-A"]))
    assert cal.get_measurement_reporters(3, min_market_cap=1e9, exclude={"hei-a"}) == []
    assert cal.get_upcoming_reporters(3, exclude={"HEI-A"}) == []


# ── the watchlist ──────────────────────────────────────────────────────────

async def test_the_watchlist_stores_one_spelling(monkeypatch):
    import main
    from api import routes

    stored = set()
    monkeypatch.setattr(main, "db", NS(
        add_watchlist=lambda t: _done(stored.add(t)),
        remove_watchlist=lambda t: _done(stored.discard(t))))
    monkeypatch.setattr(routes, "_watchlist", [])
    await routes.add_to_watchlist(routes.WatchlistRequest(ticker="brk-b"))
    assert routes._watchlist == ["BRK.B"] and stored == {"BRK.B"}
    await routes.add_to_watchlist(routes.WatchlistRequest(ticker="BRK.B"))
    assert routes._watchlist == ["BRK.B"]
    await routes.remove_from_watchlist("BRK-B")
    assert routes._watchlist == [] and stored == set()


async def _done(_):
    return None
