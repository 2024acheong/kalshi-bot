"""
Trains the models, checks them on months they have not seen, and saves them.

    python training/train.py data             # check only
    python training/train.py data --save 3    # also save the models as version 3
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
from bisect import bisect_left, bisect_right
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from weather_nowcast import strategy
from weather_nowcast.cities import CITIES, DAY_SECONDS, City
from weather_nowcast.features import (
    DECISION_MINUTES,
    build_features,
    is_decision_time,
)
from weather_nowcast.metar import Report, parse_report, round_half_up
from weather_nowcast.model import MAX_RISE, rise_probabilities
from weather_nowcast.strategy import Quote, Range

MODEL_FOLDER = Path(__file__).parents[1] / "weather_nowcast" / "trained"
FIRST_DAY = date(2023, 1, 2)
MIN_HOURLY_REPORTS_PER_DAY = 20
TARGET_SECONDS = 3 * 3600
MONTHS_BEFORE_FIRST_TEST = 6
FILL_DELAYS_MINUTES = (0, 1, 5)

HIGH_ROUNDS = 300
HIGH_PARAMS = {
    "objective": "binary",
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 300,
    "feature_fraction": 0.5,
    "bagging_fraction": 0.6,
    "bagging_freq": 1,
    "lambda_l2": 5,
    "num_threads": 1,
    "verbose": -1,
}
MOVE_ROUNDS = 80
MOVE_PARAMS = {
    "objective": "l2",
    "learning_rate": 0.04,
    "num_leaves": 15,
    "min_data_in_leaf": 200,
    "feature_fraction": 0.5,
    "bagging_fraction": 0.7,
    "bagging_freq": 1,
    "lambda_l2": 10,
    "num_threads": 1,
    "verbose": -1,
}
NOT_FEATURES = ["city", "day", "now", "settled_high", "price_move", "chances", "event"]
# These mean something different in each city, so the shared model cannot use them.
NOT_MOVE_FEATURES = re.compile(r"reported_high|wd|n\d+_.*")


def load_reports(folder: Path, station: str) -> list[Report]:
    reports = [
        parse_report(*json.loads(line))
        for path in sorted(folder.glob(f"reports_{station}_*.jsonl"))
        for line in path.open()
    ]
    return sorted(reports, key=lambda report: report.time)


def day_slice(reports: list[Report], times: list[float], start: float) -> list[Report]:
    return reports[bisect_left(times, start) : bisect_right(times, start + DAY_SECONDS)]


def reported_high(reports: list[Report], day_start: float) -> int | None:
    """The day's high from the reports alone, for days without a Kalshi market."""
    temps = [r.temp_f for r in reports if r.temp_f is not None and r.time < day_start + DAY_SECONDS]
    if len(temps) < MIN_HOURLY_REPORTS_PER_DAY:
        return None
    temps += [
        r.six_hour_max_f
        for r in reports
        if r.six_hour_max_f is not None and r.time - 6 * 3600 >= day_start - 900
    ]
    return max(round_half_up(temp) for temp in temps)


def build_rows(folder: Path, city: City) -> pd.DataFrame:
    highs = json.loads((folder / f"highs_{city.code}.json").read_text())
    stations = [load_reports(folder, name) for name in (city.station, *city.neighbors)]
    times = [[report.time for report in reports] for reports in stations]
    last_day = city.day_at(times[0][-1] - DAY_SECONDS)

    rows = []
    for number in range((last_day - FIRST_DAY).days + 1):
        day = FIRST_DAY + timedelta(days=number)
        start = city.day_start(day)
        station, *neighbors = (
            day_slice(reports, t, start) for reports, t in zip(stations, times, strict=True)
        )
        fallback = reported_high(station, start)
        high = highs.get(f"{day:%y%b%d}".upper(), fallback)
        if fallback is None or high is None:
            continue
        for hour in range(24):
            for minute in DECISION_MINUTES:
                now = start + hour * 3600 + minute * 60
                if not is_decision_time(now, start):
                    continue
                features = build_features(
                    now=now, day_start=start, station=station, neighbors=neighbors
                )
                if features:
                    rows.append({"day": day, "now": now, "settled_high": high, **features})
    return pd.DataFrame(rows)


def fit_high(rows: pd.DataFrame) -> lgb.Booster:
    """One training example for every degree the high did or did not rise further."""
    rows = rows[rows.settled_high >= rows.reported_high]
    rise = (rows.settled_high - rows.reported_high).astype(int).to_numpy()
    examples = np.minimum(rise, MAX_RISE - 1) + 1
    source = np.repeat(np.arange(len(rows)), examples)
    step = np.concatenate([np.arange(n) for n in examples])
    inputs = feature_columns(rows).drop(columns="reported_high").iloc[source].assign(k=step)
    data = lgb.Dataset(inputs.astype(float), (rise[source] > step).astype(int))
    return lgb.train(HIGH_PARAMS, data, HIGH_ROUNDS)


def add_chances(rows: pd.DataFrame, booster: lgb.Booster) -> pd.DataFrame:
    inputs = feature_columns(rows)
    rises = np.column_stack(
        [
            booster.predict(inputs.assign(k=k)[booster.feature_name()].astype(float))
            for k in range(MAX_RISE)
        ]
    )
    chances = [
        rise_probabilities(int(high), row)
        for high, row in zip(rows.reported_high, rises, strict=True)
    ]
    return rows.assign(chances=chances)


def fit_move(rows: pd.DataFrame) -> lgb.Booster:
    rows = rows[rows.price_move.notna()]
    inputs = feature_columns(rows)
    inputs = inputs[[c for c in inputs if not NOT_MOVE_FEATURES.fullmatch(c)]].astype(float)
    return lgb.train(MOVE_PARAMS, lgb.Dataset(inputs, rows.price_move), MOVE_ROUNDS)


def feature_columns(rows: pd.DataFrame) -> pd.DataFrame:
    return rows.drop(columns=[name for name in NOT_FEATURES if name in rows])


class Event:
    """One day's six markets with their past quotes."""

    def __init__(self, markets: list[dict]) -> None:
        self.ranges = [Range.from_market(market) for market in markets]
        self.won = {market["ticker"]: market["result"] == "yes" for market in markets}
        self._quotes = {market["ticker"]: market["quotes"] for market in markets}
        self._times = {
            ticker: [quote[0] for quote in quotes] for ticker, quotes in self._quotes.items()
        }

    def quotes_at(self, now: float) -> dict[str, Quote] | None:
        found = {}
        for ticker, quotes in self._quotes.items():
            index = bisect_right(self._times[ticker], now) - 1
            if index < 0:
                return None
            found[ticker] = Quote(*quotes[index][1:])
        return found

    def market_mean(self, now: float) -> float | None:
        quotes = self.quotes_at(now)
        if quotes is None:
            return None
        return strategy.mean_high(self.ranges, strategy.market_probabilities(quotes))


def load_events(folder: Path, city: City) -> dict[date, Event]:
    by_day: dict[date, list[dict]] = {}
    for line in (folder / f"quotes_{city.code}.jsonl").open():
        market = json.loads(line)
        by_day.setdefault(date.fromisoformat(market["day"]), []).append(market)
    return {
        day: Event(markets)
        for day, markets in by_day.items()
        if len(markets) == strategy.MARKETS_PER_EVENT
    }


def add_market(rows: pd.DataFrame, events: dict[date, Event]) -> pd.DataFrame:
    kept = []
    for row in rows.to_dict("records"):
        event = events.get(row["day"])
        mean = event.market_mean(row["now"]) if event else None
        if mean is None:
            continue
        chances = strategy.range_probabilities(event.ranges, row["chances"])
        model_mean = strategy.mean_high(event.ranges, chances)
        later = event.market_mean(row["now"] + TARGET_SECONDS)
        kept.append(
            row
            | {
                "event": event,
                "mm": model_mean,
                "mk": mean,
                "mdiff": model_mean - mean,
                "price_move": later - mean,
            }
        )
    return pd.DataFrame(kept)


def simulate(rows: pd.DataFrame, moves: np.ndarray) -> pd.DataFrame:
    """First trade per market, held to settlement, bought some minutes after the decision."""
    trades = []
    traded = set()
    for (_, row), move in zip(rows.iterrows(), moves, strict=True):
        event = row.event
        quotes = event.quotes_at(row.now)
        probabilities = strategy.shift_probabilities(
            event.ranges, strategy.market_probabilities(quotes), move
        )
        for trade in strategy.pick_trades(quotes, probabilities):
            if trade.ticker in traded:
                continue
            traded.add(trade.ticker)
            won = event.won[trade.ticker] == (trade.side == "yes")
            result = {
                "day": row.day,
                "now": row.now,
                "ticker": trade.ticker,
                "side": trade.side,
                "price": trade.price,
            }
            for delay in FILL_DELAYS_MINUTES:
                quote = event.quotes_at(row.now + delay * 60)[trade.ticker]
                price = quote.yes_ask if trade.side == "yes" else 1 - quote.yes_bid
                result[f"profit_{delay}"] = (
                    won - price - strategy.fee_per_contract(price) if 0 < price < 1 else np.nan
                )
            trades.append(result)
    return pd.DataFrame(trades)


def unseen_rows(rows: pd.DataFrame, events: dict[date, Event]) -> pd.DataFrame:
    """Rows with a market, with chances from a model trained only on earlier years."""
    result = []
    years = rows.day.map(lambda day: day.year)
    for year in sorted({day.year for day in events}):
        booster = fit_high(rows[years < year])
        tested = rows[(years == year) & rows.day.isin(events.keys())]
        result.append(add_market(add_chances(tested, booster), events))
    return pd.concat(result)


def prepare_city(city: City, folder: Path) -> tuple[pd.DataFrame, str, date]:
    rows = build_rows(folder, city)
    unseen = unseen_rows(rows, load_events(folder, city)).assign(city=city.code)
    return unseen, fit_high(rows).model_to_string(), rows.day.max()


def test_by_month(rows: pd.DataFrame) -> pd.DataFrame:
    """Simulated trades in each month, from a model trained only on earlier months."""
    month = rows.day.map(lambda day: (day.year, day.month))
    trades = []
    for tested in sorted(month.unique())[MONTHS_BEFORE_FIRST_TEST:]:
        booster = fit_move(rows[month < tested])
        for city, group in rows[month == tested].groupby("city"):
            moves = booster.predict(group[booster.feature_name()].astype(float))
            trades.append(simulate(group, moves).assign(city=city, year=tested[0]))
    return pd.concat(trades)


def report(trades: pd.DataFrame) -> None:
    groups = [("all", trades), *trades.groupby("year"), *trades.groupby("city")]
    print("Profit per contract after fees, in cents, with a 95% range")
    for name, group in groups:
        cells = []
        for delay in FILL_DELAYS_MINUTES:
            profit = group[["day", f"profit_{delay}"]].dropna()
            mean, low, high = mean_range(profit.day, profit[f"profit_{delay}"])
            cells.append(f"+{delay} min: {mean:+.1f} ({low:+.1f} to {high:+.1f})")
        print(f"{name}: {len(group)} trades, {', '.join(cells)}")


def mean_range(days: pd.Series, profit: pd.Series) -> tuple[float, float, float]:
    """Resamples whole days, because trades on the same day win and lose together."""
    by_day = profit.groupby(days).agg(["sum", "count"]).to_numpy()
    picks = np.random.default_rng(0).integers(0, len(by_day), (4000, len(by_day)))
    totals = by_day[picks].sum(axis=1)
    means = 100 * totals[:, 0] / totals[:, 1]
    return 100 * profit.mean(), *np.percentile(means, [2.5, 97.5])


def save(version: int, models: dict[str, str], trained_to: date) -> None:
    for name, text in models.items():
        path = MODEL_FOLDER / f"{name}.txt.gz"
        path.write_bytes(gzip.compress(text.encode(), mtime=0))
    info = {
        "version": version,
        "cities": [city.code for city in CITIES],
        "trained_to": trained_to.isoformat(),
        "saved_at": datetime.now(timezone.utc).date().isoformat(),
    }
    (MODEL_FOLDER / "info.json").write_text(json.dumps(info, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--save", type=int, metavar="VERSION")
    parser.add_argument("--trades", type=Path, help="write the simulated trades to this CSV")
    args = parser.parse_args()

    with ProcessPoolExecutor() as pool:
        results = list(pool.map(partial(prepare_city, folder=args.folder), CITIES))
    rows = pd.concat([unseen for unseen, _, _ in results], ignore_index=True)
    trades = test_by_month(rows)
    report(trades)
    if args.trades:
        trades.to_csv(args.trades, index=False)
    if args.save is not None:
        models = {
            f"high_{city.code}": text for city, (_, text, _) in zip(CITIES, results, strict=True)
        }
        models["move"] = fit_move(rows).model_to_string()
        save(args.save, models, max(last for *_, last in results))


if __name__ == "__main__":
    main()
