"""Compare public market data with weather forecasts and keep a local paper ledger."""
import argparse
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

import requests

import main as strategy
from kalshi_market_data import DataError, KalshiClient, decimal
from weather_contracts import STATIONS, is_tradeable, parse_weather_contract, settlement_payout
from weather_forecasts import MODEL, fit_probability, forecast_times, get_station_forecast, load_calibration_pairs

LOG = logging.getLogger(__name__)
BOOK_MAX_AGE = timedelta(seconds=15)


@dataclass(frozen=True)
class Fill:
    action: str
    side: str
    quantity: int
    price: Decimal
    fee: Decimal
    net_edge: Decimal

    @property
    def cash_change(self):
        gross = self.quantity * self.price
        return (gross if self.action == "sell" else -gross) - self.fee


def taker_fee(price, quantity, multiplier, action):
    gross = price * quantity
    revenue = gross if action == "sell" else -gross
    trade_fee = (Decimal(".07") * multiplier * quantity * price * (1 - price)).quantize(
        Decimal(".000001"), rounding=ROUND_CEILING,
    )
    change = (revenue - trade_fee).quantize(Decimal(".0001"), rounding=ROUND_FLOOR)
    return revenue - change


def quote_fill(action, side, quantity, level, fair, multiplier):
    fee = taker_fee(level.price, quantity, multiplier, action)
    if action == "buy":
        edge = strategy.entry_edge(fair, level.price + fee / quantity)
    else:
        edge = level.price - fee / quantity - fair
    return Fill(action, side, quantity, level.price, fee, edge)


def evaluate_market(book, probability, cash, positions, multiplier):
    fair = {"yes": decimal(probability), "no": 1 - decimal(probability)}
    entry = decimal(strategy.EDGE_THRESHOLD)
    exit_buffer = decimal(strategy.EXIT_BUFFER)
    holdings = dict(positions)
    fills = []
    offers = []
    sold = set()
    edges = {}
    for side, value in fair.items():
        ask = book.ask(side)
        if ask is None or ask.quantity < 1:
            edges[side] = None
            continue
        one = quote_fill("buy", side, 1, ask, value, multiplier)
        edges[side] = one.net_edge
        # A rounded fee can shrink per contract at larger sizes.
        if value - ask.price > entry:
            offers.append((value - ask.price, side, ask))

    for side, value in fair.items():
        bid = book.bid(side)
        size = min(holdings.get(side, 0), int(bid.quantity)) if bid else 0
        if not size:
            continue
        sale = quote_fill("sell", side, size, bid, value, multiplier)
        if strategy.should_exit(value, bid.price - sale.fee / size, exit_buffer):
            fills.append(sale)
            sold.add(side)
            holdings[side] -= size
            cash += sale.cash_change

    reason = "no offer clears the fee-adjusted entry threshold and size limits"
    for _, side, ask in sorted(offers, reverse=True):
        current = holdings.get(side, 0)
        other = "no" if side == "yes" else "yes"
        opposite = holdings.get(other, 0)
        reversal = None
        available = cash
        if opposite:
            bid = book.bid(other)
            if other in sold or bid is None or int(bid.quantity) < opposite:
                reason = "insufficient bid depth to flatten opposing paper position"
                continue
            reversal = quote_fill("sell", other, opposite, bid, fair[other], multiplier)
            available += reversal.cash_change
        maximum = min(int(ask.quantity), strategy.POSITION_CAP - current)
        for size in range(maximum, 0, -1):
            buy = quote_fill("buy", side, size, ask, fair[side], multiplier)
            effective = -buy.cash_change / size
            allowed = strategy.calculate_kelly_size(
                float(fair[side]), float(effective), float(available), current,
                strategy.POSITION_CAP, strategy.KELLY_FRACTION,
            )
            if (buy.net_edge <= entry or size > allowed
                    or -buy.cash_change > available * decimal(strategy.MAX_CASH_FRACTION)):
                continue
            if reversal:
                fills.append(reversal)
            fills.append(buy)
            return fills, edges, "order-book price and depth clear paper strategy limits"
    return fills, edges, reason


def paper_account(connection, ticker):
    cash = decimal(strategy.STARTING_CASH)
    positions = {"yes": 0, "no": 0}
    for row in connection.execute("SELECT payload FROM journal ORDER BY rowid"):
        event = json.loads(row[0])
        for fill in event.get("paper_fills", []):
            signed = fill["quantity"] if fill["action"] == "buy" else -fill["quantity"]
            cash -= signed * decimal(fill["price"]) + decimal(fill["fee"])
            if event["ticker"] == ticker:
                positions[fill["side"]] += signed
        if "settlement_credit" in event:
            cash += decimal(event["settlement_credit"])
            if event["ticker"] == ticker:
                positions = {"yes": 0, "no": 0}
    return cash, positions


class PaperLedger:
    def __init__(self, connection, station):
        self.connection = connection
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS journal (id TEXT PRIMARY KEY, payload TEXT)")
            connection.execute("CREATE TABLE IF NOT EXISTS settings (station TEXT PRIMARY KEY)")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT station FROM settings").fetchone()
            if row and row[0] != station:
                raise DataError("Use a separate paper ledger for a different station")
            if row is None:
                connection.execute("INSERT INTO settings VALUES (?)", (station,))

    def record(self, identity, payload):
        self.connection.execute(
            "INSERT INTO journal VALUES (?, ?)", (identity, json.dumps(payload, default=str)),
        )

    def reconcile(self, client):
        rows = self.connection.execute("SELECT payload FROM journal ORDER BY rowid")
        tickers = {event["ticker"] for (payload,) in rows
                   if (event := json.loads(payload)).get("paper_fills")}
        for ticker in sorted(tickers):
            _, positions = paper_account(self.connection, ticker)
            if not any(positions.values()):
                continue
            try:
                payout = settlement_payout(client.get_market(ticker))
            except (ValueError, KeyError, TypeError) as exc:
                LOG.warning("Paper position %s remains pending: %s", ticker, exc)
                continue
            if payout is not None:
                with self.connection:
                    self.connection.execute("BEGIN IMMEDIATE")
                    _, positions = paper_account(self.connection, ticker)
                    if any(positions.values()):
                        credit = positions["yes"] * payout + positions["no"] * (1 - payout)
                        self.record("settlement:" + ticker, {
                            "ticker": ticker, "yes_payout": str(payout),
                            "settlement_credit": str(credit),
                            "recorded_at": datetime.now(timezone.utc).isoformat(),
                        })


def find_contract(client, series, day, station):
    event = f"KXRAIN-{day:%y%b%d}".upper()
    matches = []
    for market in client.list_weather_markets(event_ticker=event, status="open"):
        try:
            contract = parse_weather_contract(market, series)
        except (ValueError, KeyError, TypeError) as exc:
            LOG.debug("Skipping %s: %s", market.get("ticker"), exc)
            continue
        if contract.station_id == station and contract.day == day:
            matches.append(contract)
    if not matches:
        raise DataError(f"No supported open daily rain market for {station} on {day}")
    exact = [c for c in matches if c.strike == Decimal(".50") and c.inclusive]
    matches = exact or matches
    if len(matches) != 1:
        raise DataError("Multiple eligible contracts match the requested station and date")
    return matches[0]


def inspect_market(client, day, station, ledger=None):
    if ledger:
        ledger.reconcile(client)
    series = client.get_series("KXRAIN")
    if series["fee_type"] != "quadratic":
        raise DataError("Unverified taker fee schedule for this series")
    multiplier = decimal(series["fee_multiplier"])
    if multiplier < 0:
        raise DataError("Negative fee multiplier")

    contract = find_contract(client, series, day, station)
    now = datetime.now(timezone.utc)
    run, cutoff = forecast_times(contract)
    forecast = get_station_forecast(contract, now)
    pairs = load_calibration_pairs(client, series, contract, cutoff)
    fit = fit_probability(contract, forecast, pairs)

    market = client.get_market(contract.ticker)
    if parse_weather_contract(market, series) != contract:
        raise DataError("Contract changed during evaluation")
    book = client.get_order_book(market)
    latest = client.get_market(contract.ticker)
    if (parse_weather_contract(latest, series) != contract
            or latest["price_ranges"] != market["price_ranges"]):
        raise DataError("Contract or price grid changed during quote retrieval")
    probability = fit["probability_yes"]
    quotes = {
        side: {
            name: asdict(level) if level else None
            for name, level in (("bid", book.bid(side)), ("ask", book.ask(side)))
        }
        for side in ("yes", "no")
    }
    snapshot = {
        "ticker": contract.ticker, "station": station, "weather_date": day.isoformat(),
        "rules": market["rules_primary"], "settlement_source": series["settlement_sources"],
        "contract_terms_url": series["contract_terms_url"],
        "observation_start": contract.start.isoformat(), "observation_end": contract.end.isoformat(),
        "market_status": latest["status"], "open_time": latest["open_time"],
        "close_time": latest["close_time"],
        "expected_expiration_time": latest.get("expected_expiration_time"),
        "latest_expiration_time": latest.get("latest_expiration_time"),
        "market_url": f"https://kalshi.com/markets/kxrain/where-will-it-rain-daily/{market['event_ticker'].lower()}",
        "forecast_model": MODEL, "forecast_run_utc": run.isoformat(),
        "calibration_cutoff_utc": cutoff.isoformat(), "forecast_inches": forecast,
        "forecast_fit": fit, "fair_values_dollars": {"yes": probability, "no": 1 - probability},
        "last_trade_dollars": latest.get("last_price_dollars"),
        "book_requested_at_utc": book.received_at.isoformat(),
        "quotes": quotes, "order_book_bids": {"yes": [asdict(x) for x in book.yes_bids],
                                            "no": [asdict(x) for x in book.no_bids]},
        "fee_type": series["fee_type"], "fee_multiplier": multiplier,
        "paper_only": True, "ledger_enabled": ledger is not None,
    }
    signature = json.dumps([contract.ticker, run.isoformat(), quotes], default=str, sort_keys=True)
    identity = hashlib.sha256(signature.encode()).hexdigest()

    def decision(cash, positions):
        checked_at = datetime.now(timezone.utc)
        snapshot.update(paper_cash_before=cash, paper_positions_before=positions,
                        decision_at_utc=checked_at.isoformat())
        if checked_at - book.received_at > BOOK_MAX_AGE or not is_tradeable(latest, checked_at):
            snapshot.update(decision="NO TRADE", reason="market closed or quote too old", paper_fills=[])
            return
        fills, edges, reason = evaluate_market(book, probability, cash, positions, multiplier)
        snapshot.update(
            fee_adjusted_buy_edge_dollars_for_one_contract=edges,
            decision=", ".join(f"{f.action.upper()} {f.quantity} {f.side.upper()}" for f in fills)
            if fills else "NO TRADE",
            reason=reason, paper_fills=[asdict(fill) for fill in fills],
        )

    if not ledger:
        decision(decimal(strategy.STARTING_CASH), {"yes": 0, "no": 0})
    else:
        with ledger.connection:
            ledger.connection.execute("BEGIN IMMEDIATE")
            previous = ledger.connection.execute("SELECT 1 FROM journal WHERE id = ?", (identity,))
            if previous.fetchone():
                snapshot.update(decision="NO TRADE", reason="book already processed", paper_fills=[])
            else:
                decision(*paper_account(ledger.connection, contract.ticker))
                if "fee_adjusted_buy_edge_dollars_for_one_contract" in snapshot:
                    ledger.record(identity, snapshot)
    return snapshot


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="Weather date at the station")
    parser.add_argument("--station", choices=sorted(STATIONS), default="CLICMH")
    parser.add_argument("--ledger", type=Path, help="Optional local SQLite paper ledger")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        with requests.Session() as session:
            client = KalshiClient(session)
            if args.ledger:
                with closing(sqlite3.connect(args.ledger)) as connection:
                    snapshot = inspect_market(client, args.date, args.station, PaperLedger(connection, args.station))
            else:
                snapshot = inspect_market(client, args.date, args.station)
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
        LOG.error("Paper evaluation skipped: %s", exc)
        return 1
    print(json.dumps(snapshot, indent=2, default=str))
    return 0
