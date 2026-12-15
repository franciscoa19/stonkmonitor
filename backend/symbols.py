"""Share-class ticker spellings for each data source.

A company with more than one listed share class has a suffix letter, and the
sources write it differently:

    Nasdaq calendar, Alpaca   HEI.A   LEN.B   BRK.B
    Yahoo (yfinance)          HEI-A   LEN-B   BRK-B

Checked read-only on 2026-12-15. Alpaca answers ``HEI-A`` with "invalid
underlying symbols" (option contracts), "asset not found" and "invalid symbol"
(market data). Yahoo answers ``HEI.A`` with "possibly delisted" and no option
expiries. Each source therefore rejected the names the other one supplied: the
research scan sent Yahoo's ``HEI-A`` / ``LEN-B`` / ``MOG-A`` / ``MOG-B`` to
Alpaca, and Nasdaq's ``HEI.A`` to Yahoo.

The bot's own spelling is the dotted one, which Nasdaq and the broker share:
that is what the calendar, the ledger and the broker's positions use. Convert
at the edge, right before a request to Yahoo or Alpaca, and nowhere else.
"""


def canonical(ticker) -> str:
    """The bot's spelling: upper case, share class after a dot (``HEI.A``)."""
    return str(ticker or "").strip().upper().replace("-", ".").replace("/", ".")


def alpaca(ticker) -> str:
    """Alpaca's stock and option-underlying symbol (``HEI.A``)."""
    return canonical(ticker)


def yahoo(ticker) -> str:
    """Yahoo's symbol (``HEI-A``)."""
    return canonical(ticker).replace(".", "-")
