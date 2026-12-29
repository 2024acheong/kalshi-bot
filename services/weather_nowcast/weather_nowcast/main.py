"""
Trades Kalshi's daily high temperature markets on paper.

    python -m weather_nowcast.main              # run all day, save paper trades to Supabase
    python -m weather_nowcast.main --dry-run    # print one decision per city and stop
"""

from __future__ import annotations

import argparse
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from dotenv import load_dotenv

from weather_nowcast import strategy
from weather_nowcast.cities import CITIES, City
from weather_nowcast.features import DECISION_MINUTES, build_features, is_decision_time
from weather_nowcast.feeds import Feeds
from weather_nowcast.ledger import PaperLedger
from weather_nowcast.model import NowcastModel
from weather_nowcast.strategy import ORDER_CONTRACTS, Quote, Trade

FILL_DELAY_SECONDS = 60
SETTLEMENT_BATCH_SIZE = 50
DECISION_WORKERS = 4

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Decision:
    city: str
    event_ticker: str
    time: float
    features: dict[str, float]
    quotes: dict[str, Quote]
    probabilities: dict[str, float]
    model_mean: float
    market_mean: float
    price_move: float
    trades: list[Trade]

    def details(self) -> dict:
        details = asdict(self)
        # Missing inputs are NaN, which JSON cannot hold.
        details["features"] = {
            name: round(float(value), 3) if value == value else None
            for name, value in self.features.items()
        }
        details["time"] = datetime.fromtimestamp(self.time, timezone.utc).isoformat()
        return details


def decide(feeds: Feeds, model: NowcastModel, city: City, now: float) -> Decision | None:
    day = city.day_at(now)
    event_ticker = city.event_ticker(day)
    ranges = feeds.ranges(event_ticker)
    if len(ranges) != strategy.MARKETS_PER_EVENT:
        logger.warning("%s has %d markets, skipping it", event_ticker, len(ranges))
        return None

    reports = feeds.reports((city.station, *city.neighbors))
    features = build_features(
        now=now,
        day_start=city.day_start(day),
        station=reports[city.station],
        neighbors=[reports[neighbor] for neighbor in city.neighbors],
    )
    if features is None:
        logger.warning("Too few reports from %s today, skipping it", city.station)
        return None

    books = feeds.order_books([r.ticker for r in ranges])
    quotes = {r.ticker: books[r.ticker].quote() for r in ranges}
    market = strategy.market_probabilities(quotes)
    market_mean = strategy.mean_high(ranges, market)
    chances = strategy.range_probabilities(ranges, model.high_probabilities(city.code, features))
    model_mean = strategy.mean_high(ranges, chances)
    move = model.price_move(features, model_mean=model_mean, market_mean=market_mean)
    probabilities = strategy.shift_probabilities(ranges, market, move)
    return Decision(
        city=city.code,
        event_ticker=event_ticker,
        time=now,
        features=features,
        quotes=quotes,
        probabilities=probabilities,
        model_mean=model_mean,
        market_mean=market_mean,
        price_move=move,
        trades=strategy.pick_trades(quotes, probabilities),
    )


def fill(feeds: Feeds, ledger: PaperLedger, decision: Decision) -> None:
    trades = [t for t in decision.trades if t.ticker not in ledger.unsettled_tickers]
    if not trades:
        return
    books = feeds.order_books([trade.ticker for trade in trades])
    delay = time.time() - decision.time
    for trade in trades:
        asks = books[trade.ticker].asks(trade.side)
        contracts, price = strategy.fill_from_asks(asks, ORDER_CONTRACTS)
        if not contracts:
            logger.info("Nothing left to buy: %s %s", trade.side, trade.ticker)
            continue
        ledger.record_fill(
            trade,
            contracts=contracts,
            price=price,
            delay_seconds=delay,
            details={
                "city": decision.city,
                "price_move": decision.price_move,
                "model_mean": decision.model_mean,
                "market_mean": decision.market_mean,
                "contracts_at_best_price": asks[0][1],
            },
        )
        logger.info("Paper buy: %d %s %s at %.3f", contracts, trade.side, trade.ticker, price)


def settle(feeds: Feeds, ledger: PaperLedger) -> None:
    tickers = sorted(ledger.unsettled_tickers)
    for start in range(0, len(tickers), SETTLEMENT_BATCH_SIZE):
        for market in feeds.markets_by_ticker(tickers[start : start + SETTLEMENT_BATCH_SIZE]):
            yes_value = market.get("settlement_value_dollars")
            # Results can still be disputed until a market is finalized.
            if market["status"] == "finalized" and yes_value not in (None, ""):
                ledger.settle(market["ticker"], Decimal(str(yes_value)))
                logger.info("Settled %s, YES pays %s", market["ticker"], yes_value)


def next_decision_time(now: float) -> float:
    hour = now - now % 3600
    times = [hour + minute * 60 for minute in DECISION_MINUTES] + [
        hour + 3600 + DECISION_MINUTES[0] * 60
    ]
    return next(moment for moment in times if moment > now)


def run_once(feeds: Feeds, model: NowcastModel, ledger: PaperLedger, now: float) -> None:
    open_cities = [
        city for city in CITIES if is_decision_time(now, city.day_start(city.day_at(now)))
    ]

    def try_to_decide(city: City) -> Decision | None:
        try:
            return decide(feeds, model, city, now)
        except Exception:
            logger.exception("Decision failed for %s", city.code)
            return None

    with ThreadPoolExecutor(DECISION_WORKERS) as pool:
        decisions = [d for d in pool.map(try_to_decide, open_cities) if d]
    for decision in decisions:
        try:
            ledger.record_decision(decision.details())
        except Exception:
            logger.exception("Could not save the decision for %s", decision.city)

    if decisions:
        time.sleep(max(now + FILL_DELAY_SECONDS - time.time(), 0))
    for decision in decisions:
        try:
            fill(feeds, ledger, decision)
        except Exception:
            logger.exception("Paper fill failed for %s", decision.city)

    try:
        settle(feeds, ledger)
    except Exception:
        logger.exception("Settlement check failed")


def dry_run(feeds: Feeds, model: NowcastModel) -> None:
    now = time.time()
    for city in CITIES:
        decision = decide(feeds, model, city, now)
        if decision is None:
            print(f"{city.code}: no decision")
            continue
        print(
            f"{decision.event_ticker}: model {decision.model_mean:.1f}F, "
            f"market {decision.market_mean:.1f}F, "
            f"expected move {decision.price_move:+.2f}F"
        )
        for ticker, quote in decision.quotes.items():
            chance = decision.probabilities[ticker]
            print(f"  {ticker}: {quote.yes_bid:.2f} / {quote.yes_ask:.2f}, ours {chance:.2f}")
        for trade in decision.trades:
            print(f"  would buy {trade.side} {trade.ticker} at {trade.price:.2f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx logs every request at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    model = NowcastModel.load()
    with httpx.Client(timeout=15, headers={"User-Agent": "weather-nowcast"}) as client:
        feeds = Feeds(client)
        if args.dry_run:
            dry_run(feeds, model)
            return
        ledger = PaperLedger(model.version)
        logger.info("Paper trading with model version %d", model.version)
        while True:
            now = next_decision_time(time.time())
            time.sleep(max(now - time.time(), 0))
            run_once(feeds, model, ledger, now)


if __name__ == "__main__":
    main()
