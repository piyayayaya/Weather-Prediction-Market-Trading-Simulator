"""Public Kalshi and weather HTTP reads, with bounded retries."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import time

import requests

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
LOG = logging.getLogger(__name__)


class DataError(ValueError):
    """A provider response cannot safely be used."""


def get_json(session, url, params=None):
    for attempt in range(3):
        try:
            response = session.get(url, params=params, timeout=(5, 20))
            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()
                return response.json()
            reason = f"HTTP {response.status_code}"
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdecimal() and int(retry_after) > 15:
                raise DataError(f"{url}: {reason}; retry later")
            delay = max(2 ** attempt, int(retry_after) if retry_after.isdecimal() else 0)
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
            delay = 2 ** attempt
        except (requests.RequestException, ValueError) as exc:
            raise DataError(f"{url}: {exc}") from exc
        if attempt < 2:
            LOG.warning("%s: %s, retrying in %ss", url, reason, delay)
            time.sleep(delay)
    raise DataError(f"{url}: {reason} after three attempts")


def decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise DataError(f"Invalid decimal: {value!r}") from exc
    if not number.is_finite():
        raise DataError("Non-finite decimal")
    return number


def timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("missing UTC offset")
        return result.astimezone(timezone.utc)
    except (AttributeError, ValueError) as exc:
        raise DataError(f"Invalid timestamp: {value!r}") from exc


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class Book:
    received_at: datetime
    yes_bids: tuple[Level, ...]
    no_bids: tuple[Level, ...]

    def bid(self, side):
        levels = self.yes_bids if side == "yes" else self.no_bids
        return levels[0] if levels else None

    def ask(self, side):
        opposite = self.bid("no" if side == "yes" else "yes")
        return Level(1 - opposite.price, opposite.quantity) if opposite else None


def normalize_order_book(data, price_ranges, received_at):
    ranges = [(decimal(r["start"]), decimal(r["end"]), decimal(r["step"])) for r in price_ranges]
    if not ranges or any(not 0 <= start < end <= 1 or step <= 0 for start, end, step in ranges):
        raise DataError("Invalid market price grid")

    def levels(side):
        result = {}
        raw = data["orderbook_fp"][side + "_dollars"]
        for price, quantity in raw:
            price, quantity = decimal(price), decimal(quantity)
            if not 0 < price < 1 or quantity <= 0 or quantity % Decimal(".01"):
                raise DataError("Invalid book price or quantity")
            if not any(start <= price <= end and (price - start) % step == 0
                       for start, end, step in ranges):
                raise DataError("Off-grid book price")
            if price in result:
                raise DataError("Duplicate book price level")
            result[price] = quantity
        return tuple(Level(price, result[price]) for price in sorted(result, reverse=True))

    book = Book(received_at, levels("yes"), levels("no"))
    if book.bid("yes") and book.bid("no") and book.bid("yes").price + book.bid("no").price >= 1:
        raise DataError("Locked or crossed order book")
    return book


class KalshiClient:
    def __init__(self, session):
        self.session = session

    def _get(self, path, params=None):
        return get_json(self.session, BASE_URL + path, params)

    def get_series(self, ticker):
        return self._get(f"/series/{ticker}")["series"]

    def get_event(self, ticker):
        return self._get(f"/events/{ticker}")["event"]

    def get_market(self, ticker):
        return self._get(f"/markets/{ticker}")["market"]

    def get_order_book(self, market):
        started_at = datetime.now(timezone.utc)
        data = self._get(f"/markets/{market['ticker']}/orderbook")
        return normalize_order_book(data, market["price_ranges"], started_at)

    def list_weather_markets(self, series="KXRAIN", **filters):
        cursor = ""
        seen = set()
        while True:
            data = self._get("/markets", dict(series_ticker=series, limit=1000, cursor=cursor, **filters))
            yield from data["markets"]
            cursor = data.get("cursor")
            if not cursor:
                return
            if cursor in seen:
                raise DataError("Kalshi returned a repeated pagination cursor")
            seen.add(cursor)
