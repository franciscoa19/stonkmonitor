"""Exercise the real SDK/requests path with fake transport responses and local sockets."""
import json
import threading
import time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import requests
from requests.adapters import HTTPAdapter

import sdk_timeouts
from feeds.alpaca_feed import AlpacaFeed
from trading.alpaca_trader import AlpacaTrader
from test_connection_retry import CONTRACTS, FEED_READS, market_data
from test_execution_safety import database  # noqa: F401


@pytest.fixture
def wire(monkeypatch):
    calls, failures = [], []

    def send(adapter, request, **kwargs):
        calls.append((request, kwargs))
        if failures:
            raise failures.pop(0)("local fake timeout")
        path = urlsplit(request.url).path
        if path.endswith("/account"):
            data = {"id": "00000000-0000-0000-0000-000000000001", "account_number": "fake",
                    "status": "ACTIVE", "equity": "100000", "cash": "50000",
                    "buying_power": "200000", "options_buying_power": "40000",
                    "non_marginable_buying_power": "30000"}
        elif path.endswith("/positions"):
            data = [{"asset_id": "00000000-0000-0000-0000-000000000002", "symbol": "AAPL",
                     "exchange": "NASDAQ", "asset_class": "us_equity", "avg_entry_price": "100",
                     "qty": "2", "side": "long", "cost_basis": "200", "market_value": "220",
                     "current_price": "110", "unrealized_pl": "20", "unrealized_plpc": "0.1"}]
        elif path.endswith("/options/contracts"):
            data = json.loads(CONTRACTS)
        elif urlsplit(request.url).hostname == "data.alpaca.markets":
            data = json.loads(market_data(request.url))
        else:
            pytest.fail(f"Unexpected fake request: {path}")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(data).encode()
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return calls, failures


def read(trader, name):
    if name == "contracts":
        return trader.get_option_contracts("TEST", date(2026, 11, 1), date(2026, 11, 30), "call")
    return getattr(trader, name)()


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("name", ["get_account", "get_positions", "contracts"])
def test_real_sdk_reads_have_transport_timeouts(wire, paper, name):
    calls, _ = wire
    trader = AlpacaTrader("unused", "unused", paper=paper)
    assert read(trader, name)
    assert len(calls) == 1
    request, kwargs = calls[0]
    assert request.method == "GET"
    assert kwargs["timeout"] == (5, 20)
    assert trader.client._session.get_adapter(request.url).max_retries.total == 0


@pytest.mark.parametrize("name,empty", [("get_account", {}), ("get_positions", [])])
@pytest.mark.parametrize("error", [requests.ConnectTimeout, requests.ReadTimeout])
def test_reads_stop_after_two_timeouts_and_recover_next_cycle(wire, name, empty, error):
    calls, failures = wire
    failures.extend([error, error])
    trader = AlpacaTrader("unused", "unused")
    assert read(trader, name) == empty
    assert len(calls) == 2
    result = read(trader, name)
    assert len(calls) == 3
    assert all(kwargs["timeout"] == (5, 20) for _, kwargs in calls)
    if name == "get_account":
        assert result["equity"] == 100000 and result["options_buying_power"] == 40000
    else:
        assert result[0]["symbol"] == "AAPL" and result[0]["pnl"] == 20


async def test_timeout_cannot_supply_an_entry_risk_budget(wire, database, monkeypatch):
    from config import Settings
    from db import DatabaseError
    from trading.account_risk import account_limits_snapshot

    calls, failures = wire
    failures.extend([requests.ReadTimeout, requests.ReadTimeout])
    trader = AlpacaTrader("unused", "unused")
    monkeypatch.setattr(trader, "get_open_orders_raw", lambda: [])
    monkeypatch.setattr(trader, "get_positions_raw", lambda: [])
    settings = Settings(_env_file=None, alpaca_api_key="unused", alpaca_secret_key="unused")
    with pytest.raises(DatabaseError):
        await account_limits_snapshot(database, trader, settings)
    assert len(calls) == 2
    assert all(kwargs["timeout"] == (5, 20) for _, kwargs in calls)


@pytest.mark.parametrize("recovered", [False, True])
def test_order_timeout_is_not_reposted_and_keeps_client_identity(wire, monkeypatch, recovered):
    calls, failures = wire
    failures.append(requests.ReadTimeout)
    trader = AlpacaTrader("unused", "unused")
    lookups = []

    def lookup(client_id):
        lookups.append(client_id)
        return {"id": "accepted", "status": "new"} if recovered else {"error": "not found"}

    monkeypatch.setattr(trader, "get_order_by_client_id", lookup)
    result = trader.market_order("AAPL", 1, "buy", client_order_id="stable-request")
    assert len(calls) == 1 and calls[0][0].method == "POST"
    assert calls[0][1]["timeout"] == (5, 20)
    assert json.loads(calls[0][0].body)["client_order_id"] == "stable-request"
    assert lookups == ["stable-request"]
    if recovered:
        assert result["id"] == "accepted"
    else:
        assert result["ambiguous"] is True


def test_explicit_timeout_is_preserved_and_other_sessions_are_unchanged(wire):
    calls, _ = wire
    trader = AlpacaTrader("unused", "unused")
    trader.client._session.get("https://paper-api.alpaca.markets/v2/account", timeout=(1, 2))
    assert calls[0][1]["timeout"] == (1, 2)
    with requests.Session() as unrelated:
        assert type(unrelated.get_adapter("https://example.test")) is HTTPAdapter


@pytest.mark.parametrize("name", FEED_READS)
def test_market_data_reads_have_transport_timeouts(wire, name):
    """The expiry-day hold-or-close decision awaits a stock price from here."""
    calls, _ = wire
    call, expected = FEED_READS[name]
    assert call(AlpacaFeed("unused", "unused")) == expected
    assert len(calls) == 1 and calls[0][0].method == "GET"
    assert calls[0][1]["timeout"] == (5, 20)


def test_a_price_read_that_times_out_is_no_price_and_the_next_one_works(wire):
    calls, failures = wire
    failures.extend([requests.ReadTimeout, requests.ReadTimeout])    # trade, then quote
    feed = AlpacaFeed("unused", "unused")
    assert feed.get_spot("AMZN") is None
    assert len(calls) == 2                                           # a read timeout is not retried
    assert feed.get_spot("AMZN") == 238.84


def test_certificates_are_still_verified(wire):
    calls, _ = wire
    AlpacaTrader("unused", "unused").get_account()
    AlpacaFeed("unused", "unused").get_latest_trade("AMZN")
    assert len(calls) == 2
    assert all(urlsplit(request.url).scheme == "https" and kwargs["verify"] not in (False, None)
               for request, kwargs in calls)


@pytest.fixture
def silent_server(monkeypatch):
    """Accepts every request and never answers. The short limits below are what
    release the caller; if they are not applied it finishes late, not forever."""
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            release.wait(3)
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(sdk_timeouts, "SDK_REQUEST_TIMEOUT", (0.1, 0.05))
    clients = []

    def point(*sdk_clients):
        for client in sdk_clients:
            client._base_url = f"http://127.0.0.1:{server.server_port}"
            client._session.trust_env = False
            clients.append(client)

    yield point
    release.set()
    for client in clients:
        client._session.close()
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_a_server_that_never_answers_releases_the_sdk_read(silent_server):
    trader = AlpacaTrader("unused", "unused")
    silent_server(trader.client)
    start = time.monotonic()
    assert trader.get_account() == {}
    assert time.monotonic() - start < 2


def test_a_server_that_never_answers_releases_every_price_read(silent_server):
    feed = AlpacaFeed("unused", "unused")
    silent_server(feed.stock_client, feed.option_client)
    for read_once, empty in [(lambda: feed.get_spot("AMZN"), None),
                             (lambda: feed.get_daily_close("AMZN", "2026-10-29",
                                                           now=datetime(2026, 10, 30, 12)), None),
                             (lambda: feed.get_option_chain("AMZN"), [])]:
        start = time.monotonic()
        assert read_once() == empty
        assert time.monotonic() - start < 2
