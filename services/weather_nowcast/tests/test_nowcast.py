from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from weather_nowcast import main, strategy
from weather_nowcast.cities import CITIES
from weather_nowcast.features import build_features, is_decision_time
from weather_nowcast.feeds import Feeds, OrderBook
from weather_nowcast.metar import Report, parse_report
from weather_nowcast.model import NowcastModel, rise_probabilities
from weather_nowcast.strategy import Quote, Range, Trade

LAX = CITIES[0]
DAY = date(2026, 7, 10)
START = LAX.day_start(DAY)


def markets() -> list[dict]:
    event = LAX.event_ticker(DAY)
    between = [
        {
            "ticker": f"{event}-B{low}.5",
            "strike_type": "between",
            "floor_strike": low,
            "cap_strike": low + 1,
        }
        for low in (70, 72, 74, 76)
    ]
    return [
        {"ticker": f"{event}-T70", "strike_type": "less", "cap_strike": 70},
        *between,
        {"ticker": f"{event}-T77", "strike_type": "greater", "floor_strike": 77},
    ]


def hourly_reports(hours: int, temp_f: float = 60.0) -> list[Report]:
    return [Report(time=START + h * 3600 + 3180, temp_f=temp_f + h) for h in range(hours)]


def test_day_uses_standard_time_in_summer():
    assert START == datetime(2026, 7, 10, 8, tzinfo=timezone.utc).timestamp()
    assert LAX.day_at(START) == DAY
    assert LAX.day_at(START - 1) == date(2026, 7, 9)
    assert LAX.event_ticker(DAY) == "KXHIGHLAX-26JUL10"


def test_parses_a_full_report():
    report = parse_report(
        0.0,
        "METAR KLAX 281753Z VRB05KT 10SM FEW015 BKN080 14/M04 A3005 "
        "RMK AO2 SLP173 T01441039 10161 20089=",
    )
    assert report.temp_f == pytest.approx(57.92)
    assert report.dewpoint_f == pytest.approx(24.98)
    assert report.six_hour_max_f == pytest.approx(60.98)
    assert report.wind_direction == 999
    assert report.wind_speed == pytest.approx(2.6)
    assert (report.cloud, report.low_cloud, report.rain) == (7, 2, 0)


def test_parses_a_report_without_remarks():
    report = parse_report(0.0, "SPECI KGYY 010145Z 32017KT 7SM -RA OVC015 M01/M02 A3004=")
    assert report.temp_f == pytest.approx(30.2)
    assert report.six_hour_max_f is None
    assert (report.cloud, report.low_cloud, report.rain) == (8, 8, 1)


def test_features_ignore_reports_that_have_not_arrived():
    now = START + 11 * 3600 + 300
    reports = hourly_reports(24)
    before = [report for report in reports if report.time <= now - 240]
    all_day = build_features(now=now, day_start=START, station=reports, neighbors=[reports])
    so_far = build_features(now=now, day_start=START, station=before, neighbors=[before])
    assert all_day == so_far
    assert all_day["reported_high"] == 70


def test_first_six_hour_maximum_of_the_day_is_ignored():
    reports = hourly_reports(11)
    early = Report(time=START + 3 * 3600, temp_f=None, six_hour_max_f=95.0)
    features = build_features(
        now=START + 11 * 3600, day_start=START, station=[early, *reports], neighbors=[[]]
    )
    assert features["reported_high"] == 70


def test_no_features_until_enough_reports():
    station = hourly_reports(5)
    assert (
        build_features(now=START + 11 * 3600, day_start=START, station=station, neighbors=[])
        is None
    )


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(10, 20, False), (10, 35, True), (12, 6, False), (15, 50, True), (15, 58, False)],
)
def test_decision_times(hour: int, minute: int, expected: bool):
    assert is_decision_time(START + hour * 3600 + minute * 60, START) is expected


def test_next_decision_time_crosses_the_hour():
    assert main.next_decision_time(START + 50 * 60) == START + 58 * 60
    assert main.next_decision_time(START + 58 * 60) == START + 65 * 60


def test_ranges_cover_every_high_once():
    ranges = [Range.from_market(market) for market in markets()]
    highs = {high: 1 / 21 for high in range(63, 84)}
    chances = strategy.range_probabilities(ranges, highs)
    assert sum(chances.values()) == pytest.approx(1)
    assert chances["KXHIGHLAX-26JUL10-T70"] == pytest.approx(7 / 21)
    assert chances["KXHIGHLAX-26JUL10-T77"] == pytest.approx(6 / 21)


def test_rise_probabilities_sum_to_one():
    chances = rise_probabilities(70, [0.5, 0.2])
    assert chances == pytest.approx({70: 0.5, 71: 0.4, 72: 0.1})


def test_shift_moves_the_average_the_right_way():
    ranges = [Range.from_market(market) for market in markets()]
    market = dict.fromkeys((r.ticker for r in ranges), 1 / 6)
    before = strategy.mean_high(ranges, market)
    warmer = strategy.shift_probabilities(ranges, market, 0.5)
    assert sum(warmer.values()) == pytest.approx(1)
    assert before < strategy.mean_high(ranges, warmer) < before + 0.6
    assert strategy.shift_probabilities(ranges, market, 0) == pytest.approx(market)


def test_picks_only_trades_that_beat_price_and_fee():
    quotes = {
        "cheap": Quote(0.28, 0.30),
        "expensive": Quote(0.50, 0.52),
        "fair": Quote(0.40, 0.42),
        "wide": Quote(0.10, 0.30),
        "unsellable": Quote(0.0, 0.05),
    }
    probabilities = {
        "cheap": 0.40,
        "expensive": 0.40,
        "fair": 0.41,
        "wide": 0.90,
        "unsellable": 0.01,
    }
    trades = {t.ticker: t for t in strategy.pick_trades(quotes, probabilities)}
    assert {ticker: (t.side, t.price) for ticker, t in trades.items()} == {
        "cheap": ("yes", 0.30),
        "expensive": ("no", 0.50),
    }


def test_fee_is_rounded_up():
    assert strategy.order_fee(0.5, 10) == 0.18
    assert strategy.order_fee(0.99, 1) == 0.01


def test_fill_uses_only_what_is_offered():
    asks = [(0.30, 4.0), (0.32, 100.0)]
    assert strategy.fill_from_asks(asks, 10) == (10, pytest.approx(0.312))
    assert strategy.fill_from_asks(asks[:1], 10) == (4, pytest.approx(0.30))
    assert strategy.fill_from_asks([], 10) == (0, 0.0)


def test_order_book_turns_bids_into_asks():
    book = OrderBook(
        {
            "yes_dollars": [["0.2000", "5.00"], ["0.2800", "7.00"]],
            "no_dollars": [["0.6900", "9.00"], ["0.7000", "3.00"]],
        }
    )
    assert book.quote() == Quote(0.28, 0.30)
    assert book.asks("yes") == [(0.30, 3.0), (0.31, 9.0)]
    assert book.asks("no") == [(0.72, 7.0), (0.80, 5.0)]
    assert OrderBook({"yes_dollars": None, "no_dollars": None}).quote() == Quote(0.0, 1.0)


def fake_api(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    if request.url.host == "aviationweather.gov":
        rows = [
            {
                "icaoId": station,
                "obsTime": START + hour * 3600 + 3180,
                "rawOb": f"METAR {station} AUTO 27008KT 10SM CLR {12 + hour}/10 A3000 RMK AO2",
            }
            for station in (LAX.station, *LAX.neighbors)
            for hour in range(12)
        ]
        return httpx.Response(200, json=rows)
    if request.url.path.endswith("/orderbooks"):
        books = [
            {
                "ticker": ticker,
                "orderbook_fp": {
                    "yes_dollars": [["0.1500", "50.00"]],
                    "no_dollars": [["0.8300", "50.00"]],
                },
            }
            for ticker in request.url.params.get_list("tickers")
        ]
        return httpx.Response(200, json={"orderbooks": books})
    return httpx.Response(200, json={"markets": markets()})


def test_decides_with_the_saved_models():
    feeds = Feeds(httpx.Client(transport=httpx.MockTransport(fake_api)))
    decision = main.decide(feeds, NowcastModel.load(), LAX, START + 12 * 3600 + 300)
    assert decision.event_ticker == "KXHIGHLAX-26JUL10"
    assert decision.features["reported_high"] == 73
    assert sum(decision.probabilities.values()) == pytest.approx(1)
    assert abs(decision.price_move) < 5
    json.dumps(decision.details(), allow_nan=False)


class FakeLedger:
    def __init__(self, unsettled: set[str]) -> None:
        self.unsettled_tickers = unsettled
        self.fills: list[tuple[str, int, float]] = []
        self.settled: list[tuple[str, Decimal]] = []

    def record_fill(self, trade: Trade, *, contracts: int, price: float, **_) -> None:
        self.fills.append((trade.ticker, contracts, price))

    def settle(self, ticker: str, yes_value: Decimal) -> None:
        self.settled.append((ticker, yes_value))


def test_buys_each_market_once():
    feeds = Feeds(httpx.Client(transport=httpx.MockTransport(fake_api)))
    trades = [Trade(name, "yes", 0.17, 0.4, 0.2) for name in ("held", "new")]
    decision = main.Decision("LAX", "", START, {}, {}, {}, 0.0, 0.0, 0.0, trades)
    ledger = FakeLedger({"held"})
    main.fill(feeds, ledger, decision)
    assert ledger.fills == [("new", 10, pytest.approx(0.17))]


def test_settles_only_finalized_markets():
    def api(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "markets": [
                    {"ticker": "A", "status": "finalized", "settlement_value_dollars": "1.0000"},
                    {"ticker": "B", "status": "determined", "settlement_value_dollars": "1.0000"},
                    {"ticker": "C", "status": "active"},
                ]
            },
        )

    ledger = FakeLedger({"A", "B", "C"})
    main.settle(Feeds(httpx.Client(transport=httpx.MockTransport(api))), ledger)
    assert ledger.settled == [("A", Decimal("1.0000"))]
