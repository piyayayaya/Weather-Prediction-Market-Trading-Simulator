# Weather Prediction-Market Trading Simulator

This Python project estimates probabilities for binary weather events and compares those probabilities with market prices. The default mode simulates a Philadelphia precipitation contract and generates research outputs. An opt-in paper mode evaluates supported Kalshi daily precipitation contracts against public production quotes. Paper fills and balances are local simulations. Neither mode submits orders or needs Kalshi credentials.

## Installation

Use Python 3.10 or newer. From the repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Both modes use Requests. The synthetic price model uses SciPy, and its optional charts use Matplotlib. Paper mode uses the standard library for decimal arithmetic, time zones, and SQLite.

## Usage

### Synthetic market

```sh
python main.py
```

The synthetic contract asks whether Philadelphia receives at least 0.50 inches of total precipitation on the target day. The script fetches and aligns daily historical weather, runs walk-forward forecast validation, and prints one forecast-derived probability for tomorrow. It then generates synthetic forecast and price paths, simulates trading through resolution, and runs an efficient-market control, a market-efficiency sweep, and a Kelly sizing sweep. The command writes CSVs and available figures under `results/` relative to the working directory. For headless chart generation, run `MPLBACKEND=Agg python main.py`.

### Kalshi paper mode

Use the target **weather date at the station** for a currently active supported market:

```sh
python main.py --kalshi-paper --station CLICMH --date YYYY-MM-DD
python main.py --kalshi-paper --station CLICMH --date YYYY-MM-DD --ledger paper.sqlite3
```

The supported decision window starts at **20:00 UTC on the previous day** and ends at the start of the contract's local weather day. Choose `CLICMH` for Columbus or `CLIPHL` for Philadelphia when a matching listing is available. Columbus is the default. The adapter skips dates during daylight time while the designated source's reporting window remains unverified. It does not price monthly precipitation, temperatures, snowfall, or unsupported daily contracts.

The JSON output includes the ticker, contract rules, observation and exchange times, forecast run and total, calibration diagnostics, actual order-book quotes and depth, estimated fair values, fee-adjusted edge, and the simulated decision. Without a ledger, the command evaluates a fresh $100 paper account and prints any modeled fills. With a ledger, it uses shared paper cash and inventory by ticker and reconciles open positions on later invocations. Use a separate ledger per station. If there is no fresh eligible market to evaluate, the command can still reconcile pending ledger positions before reporting the evaluation failure.

## Architecture

| File | Role |
|---|---|
| `main.py` | Default entry point, synthetic weather and price paths, empirical probability and calibration, shared edge and Kelly calculations, synthetic execution, and reporting. |
| `kalshi_market_data.py` | Public REST GET requests with cursor pagination, bounded retries, and fixed-point order-book normalization. |
| `weather_contracts.py` | Recognizes the supported daily precipitation rule template, checks station/date/strike metadata, maps the weather window, and reads the final payout. |
| `weather_forecasts.py` | Retrieves the archived GFS run, aggregates the station forecast, matches historical Kalshi outcomes, and fits the probability model with settlement-time filters. |
| `paper_trading.py` | Compares probabilities with current quotes, applies estimated fees and risk limits, simulates fills, and optionally records decisions and settlements in a local SQLite journal. |
| `tests/test_kalshi_paper.py` | Offline checks for contract matching, forecast aggregation, settlement-time exclusions, order-book parsing, risk limits, and repeat settlement. |

## Data and mathematical methodology

### Forecast probabilities

For forecast total `F`, historical matched forecast errors are `observed precipitation − forecast precipitation`. For each error `e`, the model forms `max(0, F + e)` and applies the contract's event condition. The fraction satisfying the condition is the raw YES probability. The calibrated estimate is `(1 − λ) × historical event rate + λ × raw probability`. An expanding-window search chooses `λ` from 0.0 through 1.0 using the Brier score, the mean squared error of probabilities against binary outcomes. YES fair value is the calibrated probability in dollars per $1 contract. NO fair value is its complement.

- **Synthetic inputs.** Open-Meteo Previous Runs supplies hourly precipitation at a 24-hour lead. The code sums available complete days and matches them with Open-Meteo Historical Weather daily gridded precipitation. Its historical date range is fixed in the script. The live Forecast API supplies tomorrow's amount for the printed snapshot. Four updates per synthetic scenario use a damped odds revision. The baseline market uses a separate, noisier synthetic weather signal, a normal-tail probability model, slow midpoint adjustment, noise, and a fixed spread. [Open-Meteo Previous Runs](https://open-meteo.com/en/docs/previous-runs-api) · [Historical Weather](https://open-meteo.com/en/docs/historical-weather-api) · [Forecast API](https://open-meteo.com/en/docs)
- **Paper inputs.** Open-Meteo Single Runs supplies the archived 12:00 UTC GFS run from the day before the weather date, with an assumed eight-hour availability allowance. Hourly precipitation is accumulated over the preceding hour, so the code sums hours ending after the weather window opens and through its end. Training pairs use same-station Kalshi finalized contracts with matching threshold semantics and reported precipitation. The contract's settlement timestamp must precede or equal the decision cutoff for an outcome to enter a training fold. Model-projected amounts are rounded to hundredths of an inch as an approximation to the source's reporting convention. Missing forecast values skip the evaluation. [Open-Meteo Single Runs](https://open-meteo.com/en/docs/single-runs-api)
- **Contract semantics.** The verified Columbus example, `KXRAIN-26DEC07-CMH`, resolves YES for reported total precipitation strictly greater than 0 inches. The Weather Company is the source, and the listing counts trace amounts and missing daily reported values as zero. The code preserves the comparison operator. The observation day, trading close, expected expiration, and actual settlement are distinct. Settlement follows Kalshi's finalized payout, including a published scalar payout when available. [Columbus daily rain event](https://kalshi.com/markets/kxrain/where-will-it-rain-daily/kxrain-26dec07) · [Daily precipitation contract terms](https://assets.kalshi.com/contract_terms/RAINGLOBALPERIOD.pdf)

### Quotes, signals, and accounting

Kalshi returns dollar prices and fixed-point contract counts. A price of `0.0500` is five cents. Each ask is `$1 − the opposite side's best bid`, with the opposite level's quantity. The last trade is displayed separately from executable quotes. Paper entry uses `fair value − ask − fee per contract` and must exceed $0.08. A held position can exit when `bid − fee per contract − fair value` exceeds $0.02. The spread is reflected in the bid and ask prices.

For a proposed buy with all-in price `c` and estimated probability `p`, full Kelly is `(p − c) / (1 − c)`. Paper mode applies half Kelly, a 40% available-cash cap **per purchase**, and a 50-contract position cap. It simulates whole-contract fills up to displayed size at the best level. The taker fee uses the series multiplier and the quadratic fee `0.07 × multiplier × quantity × price × (1 − price)`, with direct-member balance rounding. Paper purchases debit gross cost plus fees, sales credit proceeds less fees, and settled YES and NO positions pay the finalized YES payout and its complement, respectively. [Kalshi public market data quick start](https://docs.kalshi.com/getting_started/quick_start_market_data) · [Order-book API](https://docs.kalshi.com/api-reference/market/get-market-orderbook) · [Fee schedule](https://kalshi.com/fee-schedule) · [Fee rounding](https://docs.kalshi.com/getting_started/fee_rounding)

## Verification and limitations

Run the offline suite with:

```sh
python -m unittest discover -s tests -v
```

On December 6, 2026, the paper path retrieved production quotes for `KXRAIN-26DEC07-CMH` and matched an archived GFS run to 34 finalized historical contracts. The forecast was 0.016 inches and model YES probability was 82.35%. At 21:51:35 UTC, the NO ask was $0.05 for 10 contracts. The simulator recorded a paper buy of 10 NO contracts, estimated $0.0333 in fees, and reduced the $100 paper balance to $99.4667. Separate ledger checks used actual finalized YES and NO payouts from December 5 and December 3 on seeded paper positions and confirmed repeat reconciliation did not credit again. These are execution and accounting checks, with only eight outer validation forecasts in the live model fit.

- **Quote freshness and fills.** The 15-second guard measures local time since the order-book request began. It does not verify exchange event time, sequence, cache age, or quote persistence at a real execution venue. Full snapshots are available at evaluation time, with no timestamped historical book replay. The ledger suppresses the same ticker/run/top-of-book fingerprint but distinct snapshots can show the same underlying liquidity. Queue priority, latency slippage, deeper book walking, and maker fills are outside the model.
- **Costs and portfolio risk.** Fees assume a direct Kalshi member and one simulated best-level fill. Series fee changes during a run, market-specific waivers, and multi-fill rounding are not fully modeled. The paper ledger tracks cash and inventory with a shared cash balance per station. It does not publish a marked-to-market portfolio, exposure across related contracts, maximum drawdown, or portfolio Kelly. The 40% cap is per purchase and repeated purchases can deploy more than that cumulatively.
- **Settlement coverage.** Normal finalized YES and NO payouts were checked with actual responses. Scalar settlement is covered by an offline fixture only. Reconciliation uses the current market endpoint and has no historical-endpoint fallback after older records age out. It runs when the CLI is invoked. There is no background service.
- **Forecast timing and data quality.** The settlement-time filter excludes known outcomes unavailable at each model cutoff. The GFS initialization time and fixed publication allowance are not an independently recorded availability timestamp, and the archived response is not a preserved decision-time snapshot. The winter weather window is inferred from the local station date and checked against the example's published dates. The model does not independently verify every station reporting window or simulate trace and missing reporting. Restricting calibration to usable settled and matched records can introduce selection bias.
- **Forecast and trading evidence.** The paper model pools a short station-specific residual history. A single market and eight validation forecasts do not establish generalizable skill, profitability, or realized execution quality. In the synthetic mode, daily totals built from fixed-lead hourly forecasts can combine values from different issue times, and training rows are ordered by weather date rather than publication time. The synthetic market deliberately gives the trader an assumed information advantage and reuses historical weather in scenario generation. Synthetic P&L is conditional on those assumptions. Saved outputs can differ on reruns because the program refetches the input data. The synthetic summary also uses different zero tests for win/loss and flat rates, so floating-point values very close to zero can enter both categories.
