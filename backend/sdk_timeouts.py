"""Network time limits for the Alpaca SDK's clients (requests underneath).

alpaca-py sends every request without a timeout. A request the server has
acknowledged but never answers — or whose answer was lost while the Mac slept —
then waits for ever, and so does the loop that asked: condor management awaits
the stock price before its expiry-day hold-or-close decision, forced close
included. The trading client and both market-data clients use this transport.
The raw-REST path in `trading/alpaca_trader.py` has its own timeout.
"""
from requests.adapters import HTTPAdapter

SDK_REQUEST_TIMEOUT = (5, 20)  # connect timeout, read inactivity timeout (seconds)


class SDKTimeoutAdapter(HTTPAdapter):
    """Apply a network timeout where alpaca-py leaves requests' timeout unset.

    Session.request passes timeout=None explicitly, so setdefault would leave
    the SDK unbounded. Adapter retries stay disabled, especially for orders.
    """

    def send(self, request, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = SDK_REQUEST_TIMEOUT
        return super().send(request, **kwargs)


def bound(client):
    """Give one SDK client's session the time limits, and return the client.

    Scoped to that client: never change requests' global behavior, or implement
    a timeout by abandoning a worker thread.
    """
    for scheme in ("https://", "http://"):
        client._session.mount(scheme, SDKTimeoutAdapter(max_retries=0))
    return client
