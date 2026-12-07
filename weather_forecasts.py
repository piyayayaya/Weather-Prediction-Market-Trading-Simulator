"""Fit the daily precipitation model from archived runs and exchange outcomes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import logging

import requests

import main as strategy
from kalshi_market_data import DataError, decimal, get_json, timestamp
from weather_contracts import STATIONS, WeatherContract, parse_weather_contract, settlement_payout

RUN_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
MODEL = "gfs_seamless"
LOG = logging.getLogger(__name__)


def forecast_times(contract):
    run = datetime.combine(contract.day - timedelta(days=1), time(12), timezone.utc)
    # Fixed decision window: allow eight hours for model publication.
    return run, run + timedelta(hours=8)


def window_total(contract, payload):
    if payload["hourly_units"]["precipitation"] != "inch" or payload["utc_offset_seconds"] != 0:
        raise DataError("Forecast must use inches and UTC")
    hourly = payload["hourly"]
    amounts = dict(zip(hourly["time"], hourly["precipitation"], strict=True))
    if len(amounts) != len(hourly["time"]):
        raise DataError("Duplicate forecast timestamp")
    hour = contract.start + timedelta(hours=1)
    total = 0
    # Open-Meteo hourly precipitation is accumulated over the preceding hour.
    while hour <= contract.end:
        value = decimal(amounts.get(hour.strftime("%Y-%m-%dT%H:%M")))
        if value < 0:
            raise DataError("Negative forecast precipitation")
        total += value
        hour += timedelta(hours=1)
    return float(total)


def get_station_forecast(contract, as_of):
    run, cutoff = forecast_times(contract)
    if not cutoff <= as_of < contract.start:
        raise DataError("Outside the supported day-ahead decision window")
    station = STATIONS[contract.station_id]
    payload = get_json(requests, RUN_URL, {
        "latitude": station.latitude, "longitude": station.longitude,
        "run": run.strftime("%Y-%m-%dT%H:%M"), "models": MODEL,
        "timezone": "GMT", "forecast_hours": 48,
        "precipitation_unit": "inch", "hourly": "precipitation",
    })
    return window_total(contract, payload)


@dataclass(frozen=True)
class CalibrationPair:
    contract: WeatherContract
    forecast: float
    actual: float
    decided_at: datetime
    settled_at: datetime


def load_calibration_pairs(client, series, target, cutoff):
    candidates = {}
    minimum_day = target.day - timedelta(days=65)
    station_suffix = target.ticker.rsplit("-", 1)[1]
    for market in client.list_weather_markets(
        status="settled", min_close_ts=int((target.start - timedelta(days=66)).timestamp()),
    ):
        if not market["ticker"].endswith("-" + station_suffix):
            continue
        try:
            # Settlement timestamps may be absent from list payloads.
            if not market.get("settlement_ts"):
                market = client.get_market(market["ticker"])
            contract = parse_weather_contract(market, series)
            if (contract.station_id != target.station_id
                    or (contract.strike, contract.inclusive) != (target.strike, target.inclusive)
                    or not minimum_day <= contract.day < target.day):
                continue
            settled_at = timestamp(market["settlement_ts"])
            if settled_at > cutoff:
                continue
            actual = decimal(market["expiration_value"])
            payout = settlement_payout(market)
            if actual < 0 or payout is None or payout != int(contract.is_yes(actual)):
                continue
            candidates[contract.day] = (contract, float(actual), settled_at)
        except (ValueError, KeyError, TypeError) as exc:
            LOG.debug("Skipping calibration market %s: %s", market.get("ticker"), exc)

    def pair(candidate):
        contract, actual, settled_at = candidate
        _, decided_at = forecast_times(contract)
        try:
            forecast = get_station_forecast(contract, decided_at)
        except (ValueError, KeyError, TypeError) as exc:
            LOG.warning("Skipping archived forecast for %s: %s", contract.day, exc)
            return None
        return CalibrationPair(contract, forecast, actual, decided_at, settled_at)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [row for row in pool.map(pair, (candidates[d] for d in sorted(candidates))) if row]


def fit_probability(contract, forecast, pairs):
    forecasts = [row.forecast for row in pairs]
    actuals = [row.actual for row in pairs]
    strike = float(contract.strike)
    options = dict(predicate=contract.is_yes, modeled_predicate=contract.modeled_yes,
                   decided_at=[row.decided_at for row in pairs],
                   settled_at=[row.settled_at for row in pairs])
    if len(pairs) < 26:
        raise DataError(f"Only {len(pairs)} matched calibration pairs; at least 26 required")
    base_rate, yes, no = strategy.calculate_event_base_rate(actuals, strike, contract.is_yes)
    if min(yes, no) < 3:
        raise DataError("Fewer than three historical outcomes on one side")
    weight, scores = strategy.choose_shrinkage_lambda(
        forecasts, actuals, strike, minimum_evaluations=5, **options,
    )
    if not scores:
        raise DataError("Insufficient time-aligned calibration predictions")
    _, _, errors = strategy.analyze_forecast_errors(forecasts, actuals)
    raw = strategy.empirical_event_probability(forecast, errors, contract.modeled_yes)
    validation = None
    if any(len(strategy.training_indices(i, options["decided_at"], options["settled_at"])) >= 25
           for i in range(25, len(pairs))):
        validation = strategy.run_calibrated_walk_forward_validation(
            [row.contract.day.isoformat() for row in pairs], forecasts, actuals, strike,
            minimum_training_days=25, **options,
        )
        validation = {key: validation[key] for key in (
            "predictions", "yes_days", "baseline_brier", "raw_brier", "calibrated_brier",
        )}
    return {
        "probability_yes": strategy.shrink_probability(raw, base_rate, weight),
        "raw_probability_yes": raw, "base_rate": base_rate, "lambda": weight,
        "sample_size": len(pairs), "yes_days": yes,
        "first_calibration_date": pairs[0].contract.day.isoformat(),
        "last_calibration_date": pairs[-1].contract.day.isoformat(),
        "validation": validation,
    }
