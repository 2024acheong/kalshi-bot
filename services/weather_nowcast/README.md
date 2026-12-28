# Weather nowcast

Trades Kalshi's daily high temperature markets for Los Angeles, Chicago and Miami, on paper only.
It has no Kalshi login and no code that can send an order.

## How it decides

Five times an hour, from 10:30 to 15:50 local standard time, for each city:

1. Read the airport reports (METAR) from the city's station and its neighbors.
2. Estimate the chance of each possible high for the day.
3. Predict how far Kalshi's average expected high will move in the next hour.
4. Shift Kalshi's own probabilities by that much. Buy a range if it is then worth at least
   2 cents more than its price and fee.
5. Fill the paper order one minute later, from the real order book, for up to 10 contracts.
   Hold it until the market settles.

Trades go in the same tables as the worker's, under the strategy name `weather_nowcast`. Leave that
`strategy_configs` row `disabled`: the worker runs every enabled row, and it cannot run this one.
Every decision is saved in `system_events` as `weather_nowcast_decision` for 30 days.

## Run it

```
python -m weather_nowcast.main --dry-run   # one decision per city, saves nothing
python -m weather_nowcast.main             # needs SUPABASE_URL and SUPABASE_SECRET_KEY
```

A dry run says "no decision" before about 6:00 local standard time, when there are too few reports.

## Train it

```
pip install -e "services/weather_nowcast[training]"
python training/download.py data --quotes-from 2025-01-02 --quotes-to 2026-12-22
python training/train.py data --save 2
```

`train.py` prints the profit on past days before it saves anything. Use a new version number each
time: every version gets its own paper account, so results are never mixed.

On 2025 and 2026 this rule made 2.7 cents per contract after fees when filled one minute late
(95% range 1.0 to 4.5, 2,511 trades) and 1.3 cents when filled five minutes late (-0.5 to 3.1).
The rule was chosen after looking at those years, so expect less from live trading.
