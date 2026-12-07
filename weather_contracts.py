"""Contract interpretation for the verified daily precipitation listing."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo

from kalshi_market_data import DataError, decimal, timestamp

RULE = re.compile(
    r"If the total precipitation at (?P<station>[A-Z]+) in .+? in "
    r"(?P<date>[A-Za-z]{3} \d{1,2}, \d{4}) is (?P<comparison>strictly greater than|at least) "
    r"(?P<strike>\d+(?:\.\d+)?) inches, then the market resolves to Yes\."
)
TICKER = re.compile(r"KXRAIN-\d{2}[A-Z]{3}\d{2}-[A-Z0-9]+")


@dataclass(frozen=True)
class Station:
    latitude: float
    longitude: float
    timezone: str


STATIONS = {
    "CLICMH": Station(39.998, -82.892, "America/New_York"),
    "CLIPHL": Station(39.872, -75.241, "America/New_York"),
}


@dataclass(frozen=True)
class WeatherContract:
    ticker: str
    station_id: str
    day: date
    strike: Decimal
    inclusive: bool
    start: datetime
    end: datetime

    def is_yes(self, reported):
        amount = decimal(reported)
        return amount >= self.strike if self.inclusive else amount > self.strike

    def modeled_yes(self, modeled_amount):
        # Model approximation to reporting in hundredths. Official labels are used as published.
        reported = decimal(modeled_amount).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        return self.is_yes(reported)


def parse_weather_contract(market, series):
    ticker = market["ticker"]
    match = RULE.fullmatch(market.get("rules_primary", "").strip())
    if not TICKER.fullmatch(ticker) or market["market_type"] != "binary" or not match:
        raise DataError(f"{ticker}: unsupported contract rules")
    if decimal(market["notional_value_dollars"]) != 1:
        raise DataError(f"{ticker}: unsupported payout notional")
    station_id = match["station"]
    if station_id not in STATIONS:
        raise DataError(f"{ticker}: station {station_id} is not configured")
    sources = {s["name"] for s in series["settlement_sources"]}
    secondary = market.get("rules_secondary", "").lower()
    if (sources != {"The Weather Company"} or "weather company" not in secondary
            or "trace" not in secondary or "counted as 0 inches" not in secondary):
        raise DataError(f"{ticker}: unverified settlement source or reporting rules")
    day = datetime.strptime(match["date"], "%b %d, %Y").date()
    event = f"KXRAIN-{day:%y%b%d}".upper()
    if market["event_ticker"] != event or not ticker.startswith(event + "-"):
        raise DataError(f"{ticker}: rules date conflicts with ticker")
    inclusive = match["comparison"] == "at least"
    expected_strike_type = "greater_or_equal" if inclusive else "greater"
    strike = decimal(match["strike"])
    if market.get("strike_type") != expected_strike_type or decimal(market["floor_strike"]) != strike:
        raise DataError(f"{ticker}: rules threshold conflicts with metadata")
    zone = ZoneInfo(STATIONS[station_id].timezone)
    local_start = datetime.combine(day, time.min, zone)
    local_end = datetime.combine(day + timedelta(days=1), time.min, zone)
    if local_start.dst() or local_end.dst():
        raise DataError(f"{ticker}: reporting window during daylight time is unverified")
    start = local_start.astimezone(timezone.utc)
    end = local_end.astimezone(timezone.utc)
    return WeatherContract(ticker, station_id, day, strike, inclusive, start, end)


def settlement_payout(market):
    if market["status"] != "finalized":
        return None
    if "settlement_value_dollars" in market:
        payout = decimal(market["settlement_value_dollars"])
    elif market.get("result") in {"yes", "no"}:
        payout = Decimal(int(market["result"] == "yes"))
    else:
        raise DataError("Final market has no supported payout")
    if not 0 <= payout <= 1:
        raise DataError("Settlement payout outside [0, 1]")
    return payout


def is_tradeable(market, now):
    return (market["status"] == "active"
            and timestamp(market["open_time"]) <= now < timestamp(market["close_time"]))
