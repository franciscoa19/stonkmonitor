"""A condor is opened only on an earnings date the company has announced.

Nasdaq refused the bot from 2026-12-17, so by 12-20 every watchlist date came
from Yahoo, where 18 of the 33 January ones were estimates — and nothing told
them apart from announced ones (BLK, estimated for 2027-01-14, would have been
traded). Nasdaq's own list has the same flaw: a date without a report time is
its guess. Estimates still count for scanning, alerts and research. Which dates
count as announced is tested in test_earnings_calendar.py. No network.
"""
from datetime import date, timedelta
from types import SimpleNamespace as NS

import pytest

from market_time import et_today
from signals import earnings_scanner as scanner
from signals.measurement_capture import SETUP_FIELDS
from test_account_limits import settings
from test_blank_chain import EXPIRIES, FakeTicker, good
from test_execution_safety import database, session  # noqa: F401  (fixtures)


def setup_for(**overrides):
    fields = dict(ticker="BLK", price=1000.0, avg_volume=2e6, iv30=0.5, rv30=0.3, iv30_rv30=1.6,
                  ts_slope=-0.02, expected_move="5.0%", vol_ok=True, iv_expensive=True, ts_inverted=True,
                  next_earnings_date=(et_today() + timedelta(days=1)).isoformat())
    return scanner.EarningsSetup(**{**fields, **overrides})


@pytest.fixture
def entry(database, session, monkeypatch):
    """What maybe_execute_condor would go on to open, with every other rule met."""
    monkeypatch.setattr(session, "opening_quotes_settling", lambda: False)
    monkeypatch.setattr(session, "is_rth_now", lambda: True)
    monkeypatch.setattr(session, "db", database)
    monkeypatch.setattr(session, "settings", settings(iv_exec_enabled=True))
    opened = []

    async def open_condor(setup, s, ticker):
        opened.append(ticker)
    monkeypatch.setattr(session, "_open_condor", open_condor)

    async def attempt(setup):
        await session.maybe_execute_condor(setup)
        return opened
    return attempt


async def test_an_announced_date_can_open_a_condor(entry):
    assert await entry(setup_for(earnings_date_announced=True)) == ["BLK"]


async def test_an_estimated_date_cannot_and_the_log_says_why(entry, caplog):
    setup = setup_for()                                 # the default is "not announced"
    with caplog.at_level("INFO", logger="main"):
        assert await entry(setup) == []
    assert (f"IV-exec skip BLK: earnings date {setup.next_earnings_date} "
            "is not confirmed as announced") in caplog.text


@pytest.mark.parametrize("flag", [None, 0, 1, "yes"])
async def test_anything_but_true_is_not_announced(entry, flag):
    assert await entry(setup_for(earnings_date_announced=flag)) == []


async def test_a_setup_that_does_not_say_is_not_announced(entry):
    assert await entry(NS(ticker="BLK", recommendation="SELL_PREMIUM", earnings_report_time="pre",
                          next_earnings_date=(et_today() + timedelta(days=1)).isoformat())) == []


async def test_a_date_outside_the_window_is_not_reported_as_unannounced(entry, caplog):
    """The scan looks a week ahead: most names there are still estimates."""
    far = setup_for(next_earnings_date=(et_today() + timedelta(days=5)).isoformat())
    with caplog.at_level("INFO", logger="main"):
        assert await entry(far) == []
    assert "announced" not in caplog.text


# ── From Yahoo's answer to the setup ────────────────────────────────────────
@pytest.mark.parametrize("estimate", [False, True])
async def test_the_scan_carries_whether_the_date_is_announced(monkeypatch, estimate):
    import yfinance
    from datetime import datetime
    from feeds import earnings_calendar
    from market_time import ET

    today, report = date(2026, 11, 12), date(2026, 11, 13)
    at = datetime(2026, 11, 13, 8, 30, tzinfo=ET).timestamp()

    class Yahoo(FakeTicker):
        ticker = "BLK"
        info = {"earningsTimestampStart": at, "earningsTimestampEnd": at,
                "isEarningsDateEstimate": estimate}
        calendar = {"Earnings Date": [report]}

        def get_earnings_dates(self, limit):
            return None

    monkeypatch.setattr(yfinance, "Ticker", lambda _t: Yahoo([good(i) for i in range(len(EXPIRIES))]))
    monkeypatch.setattr(earnings_calendar, "get_earnings_record", lambda _t: None)
    monkeypatch.setattr(scanner, "et_today", lambda *a: today)
    monkeypatch.setattr(scanner, "_RT_CACHE", {})
    monkeypatch.setattr(scanner, "_ED_CACHE", {})
    setup = await scanner.scan_ticker("BLK")
    assert setup.next_earnings_date == "2026-11-13"
    assert setup.earnings_date_announced is (not estimate)
    assert setup.earnings_report_time == (None if estimate else "pre")
    assert setup.to_dict()["earnings_date_announced"] is (not estimate)


# ── Scanning and research keep using estimates ──────────────────────────────
def test_an_estimated_date_still_counts_for_alerts_and_research():
    setup = setup_for()
    assert scanner.is_sell_eligible(setup, 7)
    assert scanner.passes_all_sell_gates(setup, 7)
    assert scanner.is_near_earnings(setup, 7)


def test_research_captures_record_whether_the_date_was_announced():
    assert "earnings_date_announced" in SETUP_FIELDS
