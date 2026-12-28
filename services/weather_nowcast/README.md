# Weather nowcast

Trades Kalshi's daily high temperature markets for 19 US cities, on paper only.
It has no Kalshi login and no code that can send an order.

## How it decides

Five times an hour, from 10:30 to 15:50 local standard time, for each city:

1. Read the airport reports (METAR) from the city's station and its neighbors.
2. Estimate the chance of each possible high for the day.
3. Predict how far Kalshi's average expected high will move in the next three hours.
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
python training/download.py data --quotes-from 2025-01-02 --quotes-to 2026-12-22 --every 3
python training/train.py data --save 3
```

`train.py` prints the profit on past days before it saves anything. Use a new version number each
time: every version gets its own paper account, so results are never mixed.

## Expected profit

Version 2, bought one minute after the decision, each month tested with a model trained only on
earlier months:

| Cities | Days | Trades | Cents per contract after fees | 95% range |
| --- | --- | --- | --- | --- |
| 16 new cities | every third day of 2026 | 3,351 | +6.3 | +4.7 to +7.9 |
| LA, Chicago, Miami | July 2025 to December 2026 | 2,607 | +4.4 | +2.7 to +6.2 |

The rule was written down before anyone looked at the new cities' prices. The three original cities
were used to design it, so their number is less reliable. In October and November 2026 the new
cities made about nothing. Markets are thin: a median of 73 contracts traded in the ten minutes
after a decision.

Version 2 was trained on all of LA, Chicago and Miami, and on the days of the other cities where
`date.toordinal() % 3 == 0`. The other days of 2026 are still unseen, so keep them for a final check.
