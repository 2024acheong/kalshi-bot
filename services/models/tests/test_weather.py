from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from core.schemas.market import FeatureVector, MarketState, MarketStatus
from core.weather_markets import WEATHER_SERIES_TICKERS
from services.models.shared.artifact_store import save_artifact
from services.models.weather.backfill_markets import (
    backfill_weather_markets,
    catalog_row_from_kalshi_market,
)
from services.models.weather.estimator import (
    CITY_COORDINATES,
    WeatherEnsembleEstimator,
    compute_ensemble_features,
    fahrenheit_to_celsius,
)
from services.models.weather.market_outcomes import (
    build_weather_market_outcome_row,
    collect_weather_market_outcomes,
    store_weather_market_outcomes,
)
from services.models.weather.outcomes import (
    backfill_ncei_daily_summary_outcomes,
    chunk_date_range_by_year,
    parse_ncei_daily_summary_outcome,
    parse_nws_cli_outcome,
    store_temperature_outcome,
)
from services.models.weather.train import (
    InsufficientTrainingData,
    _canonical_city_code,
    _load_real_training_rows,
    train_weather_model,
)


def make_market(ticker: str) -> MarketState:
    return MarketState(
        ticker=ticker,
        timestamp=datetime(2026, 3, 24, 12, tzinfo=timezone.utc),
        yes_bid=Decimal("0.40"),
        yes_ask=Decimal("0.45"),
        yes_bid_size=100,
        yes_ask_size=100,
        last_price=Decimal("0.42"),
        volume_24h=1000,
        open_interest=2000,
        close_time=datetime(2026, 3, 25, 5, tzinfo=timezone.utc),
        status=MarketStatus.OPEN,
        source="test",
    )


def make_features() -> FeatureVector:
    return FeatureVector(
        ticker="KXHIGHMIA-26MAR24-B80.5",
        timestamp=datetime(2026, 3, 24, 12, tzinfo=timezone.utc),
        mid_price=0.425,
        spread_pct=0.05,
        spread_ticks=5,
        bid_ask_imbalance=0,
        time_to_close_hours=17,
        implied_probability=0.425,
        liquidity_score=1,
        price_momentum_1h=0,
        price_momentum_24h=0,
        volume_zscore=0,
        open_interest_delta=0,
    )


def test_artifact_store_roundtrip(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("services.models.shared.artifact_store.ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setenv("MODEL_ARTIFACT_STORAGE", "local")
    model = {"kind": "stand-in", "weights": [1, 2, 3]}

    path = save_artifact(model, "test_model", "v1")

    from services.models.shared.artifact_store import load_artifact

    assert load_artifact(path) == model


def test_estimator_returns_none_with_no_registered_model(monkeypatch) -> None:
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])

    estimator = WeatherEnsembleEstimator()

    assert estimator.estimate(make_market("KXHIGHMIA-26MAR24-B80.5"), make_features()) is None


def test_estimator_returns_none_for_unparseable_ticker(monkeypatch) -> None:
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])
    estimator = WeatherEnsembleEstimator()

    assert estimator._parse_ticker("FED-23DEC-T3.00") is None
    assert estimator.estimate(make_market("FED-23DEC-T3.00"), make_features()) is None


def test_ticker_parsing_extracts_expected_fields(monkeypatch) -> None:
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])
    estimator = WeatherEnsembleEstimator()

    parsed = estimator._parse_ticker("KXHIGHMIA-26MAR24-B80.5")

    assert parsed is not None
    assert parsed["kind"] == "HIGH"
    assert parsed["city_code"] == "MIA"
    assert parsed["target_date"].isoformat() == "2026-03-24"
    assert parsed["strike_type"] == "between"
    assert parsed["lower_f"] == 80
    assert parsed["upper_f"] == 81


def test_ticker_parsing_marks_threshold_direction_as_title_dependent(monkeypatch) -> None:
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])
    estimator = WeatherEnsembleEstimator()

    parsed = estimator._parse_ticker("KXHIGHNY-26MAY21-T68")

    assert parsed is not None
    assert parsed["strike_type"] == "threshold"
    assert parsed["threshold_f"] == 68


def test_ensemble_feature_computation() -> None:
    stats = compute_ensemble_features([10.0, 12.0, 14.0])

    assert stats is not None
    assert stats["ensemble_mean"] == pytest.approx(12.0)
    assert stats["ensemble_std"] == pytest.approx(1.632993, rel=1e-6)
    assert stats["ensemble_min"] == pytest.approx(10.0)
    assert stats["ensemble_max"] == pytest.approx(14.0)


def test_parse_nws_cli_outcome_extracts_date_and_temperatures() -> None:
    raw_text = """
CLINYC
...THE CENTRAL PARK NY CLIMATE SUMMARY FOR MAY 21 2026...

TEMPERATURE (F)
 YESTERDAY
  MAXIMUM         75   3:24 PM
  MINIMUM         68   5:11 AM
"""

    outcome = parse_nws_cli_outcome(raw_text, "NYC", "KNYC", "abc123")

    assert outcome is not None
    assert outcome.outcome_date.isoformat() == "2026-05-21"
    assert outcome.high_temp_f == pytest.approx(75)
    assert outcome.low_temp_f == pytest.approx(68)
    assert outcome.source_product_id == "abc123"


def test_parse_ncei_daily_summary_outcome_extracts_standard_unit_temperatures() -> None:
    row = {"DATE": "2026-05-21", "TMAX": "75", "TMIN": "68"}

    outcome = parse_ncei_daily_summary_outcome(row, "NYC", "USW00094728")

    assert outcome is not None
    assert outcome.city_code == "NYC"
    assert outcome.station_id == "USW00094728"
    assert outcome.outcome_date == date(2026, 5, 21)
    assert outcome.high_temp_f == pytest.approx(75)
    assert outcome.low_temp_f == pytest.approx(68)
    assert outcome.source == "ncei_daily_summaries"
    assert outcome.source_product_id == "ncei:daily-summaries:USW00094728"


def test_parse_ncei_daily_summary_outcome_allows_one_missing_temperature() -> None:
    row = {"DATE": "2026-05-21", "TMAX": "75"}

    outcome = parse_ncei_daily_summary_outcome(row, "NYC", "USW00094728")

    assert outcome is not None
    assert outcome.high_temp_f == pytest.approx(75)
    assert outcome.low_temp_f is None


def test_chunk_date_range_by_year_splits_multi_year_ranges() -> None:
    chunks = chunk_date_range_by_year(date(2024, 12, 30), date(2026, 1, 2))

    assert chunks == [
        (date(2024, 12, 30), date(2024, 12, 31)),
        (date(2025, 1, 1), date(2025, 12, 31)),
        (date(2026, 1, 1), date(2026, 1, 2)),
    ]


def test_chunk_date_range_by_year_rejects_invalid_ranges() -> None:
    with pytest.raises(ValueError, match="start_date"):
        chunk_date_range_by_year(date(2026, 1, 2), date(2026, 1, 1))


@pytest.mark.anyio
async def test_backfill_ncei_daily_summary_outcomes_skips_transient_http_error(
    monkeypatch,
) -> None:
    request = httpx.Request("GET", "https://www.ncei.noaa.gov/access/services/data/v1")
    response = httpx.Response(503, request=request)

    async def raise_503(city_code, start_date, end_date):
        raise httpx.HTTPStatusError(
            "Server error",
            request=request,
            response=response,
        )

    monkeypatch.setattr(
        "services.models.weather.outcomes.fetch_ncei_daily_summary_outcomes",
        raise_503,
    )
    monkeypatch.setattr(
        "services.models.weather.outcomes.store_temperature_outcome",
        lambda outcome: pytest.fail("should not store skipped outcomes"),
    )

    stored = await backfill_ncei_daily_summary_outcomes(
        "NYC",
        date(2025, 8, 15),
        date(2025, 12, 31),
    )

    assert stored == 0


def test_store_temperature_outcome_uses_outcome_source(monkeypatch) -> None:
    class FakeExecute:
        data = [{"id": 1}]

    class FakeTable:
        def __init__(self) -> None:
            self.payload = None
            self.conflict = None

        def upsert(self, payload, on_conflict):
            self.payload = payload
            self.conflict = on_conflict
            return self

        def execute(self):
            return FakeExecute()

    class FakeClient:
        def __init__(self) -> None:
            self.table_name = None
            self.table_obj = FakeTable()

        def table(self, name):
            self.table_name = name
            return self.table_obj

    fake = FakeClient()
    monkeypatch.setattr("services.models.weather.outcomes.get_supabase_client", lambda: fake)
    outcome = parse_ncei_daily_summary_outcome(
        {"DATE": "2026-05-21", "TMAX": "75", "TMIN": "68"},
        "NYC",
        "USW00094728",
    )
    assert outcome is not None

    assert store_temperature_outcome(outcome) == 1

    assert fake.table_name == "actual_temperature_outcomes"
    assert fake.table_obj.conflict == "city_code,outcome_date"
    assert fake.table_obj.payload["source"] == "ncei_daily_summaries"
    assert fake.table_obj.payload["station_id"] == "USW00094728"
    assert fake.table_obj.payload["source_product_id"] == "ncei:daily-summaries:USW00094728"


def test_training_city_alias_matches_nyc_outcomes_to_ny_tickers() -> None:
    assert _canonical_city_code("NYC") == "NY"
    assert _canonical_city_code("NY") == "NY"


def settled_market(ticker: str, strike_type: str, result: str, temperature: str) -> dict:
    return {
        "ticker": ticker,
        "status": "finalized",
        "strike_type": strike_type,
        "result": result,
        "expiration_value": temperature,
        "close_time": "2026-12-25T04:59:00Z",
    }


@pytest.mark.parametrize(
    ("market", "expected"),
    [
        (
            settled_market("KXHIGHNY-26DEC24-T62", "less", "no", "65.00"),
            ("HIGH", "NY", "less", 62.0, None, None, 65.0, False),
        ),
        (
            settled_market("KXLOWTNYC-26DEC24-B43.5", "between", "yes", "43.00"),
            ("LOW", "NY", "between", 43.5, 43.0, 44.0, 43.0, True),
        ),
        (
            settled_market("KXHIGHTDAL-26DEC24-T44", "greater", "yes", "46.00"),
            ("HIGH", "DAL", "greater", 44.0, None, None, 46.0, True),
        ),
        (
            settled_market("KXHIGHLAX-26DEC24-T71", "greater", "no", "67.00"),
            ("HIGH", "LA", "greater", 71.0, None, None, 67.0, False),
        ),
    ],
)
def test_build_weather_market_outcome_row_uses_kalshi_settlement(market, expected) -> None:
    outcome = build_weather_market_outcome_row(market)

    assert outcome is not None
    assert (
        outcome["kind"],
        outcome["city_code"],
        outcome["strike_type"],
        outcome["threshold_f"],
        outcome["lower_f"],
        outcome["upper_f"],
        outcome["actual_value_f"],
        outcome["yes_resolved"],
    ) == expected
    assert outcome["target_date"] == "2026-12-24"


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "active", "result": ""},
        {"status": "determined"},
        {"expiration_value": ""},
        {"strike_type": "custom"},
    ],
)
def test_build_weather_market_outcome_row_skips_unusable_markets(overrides) -> None:
    market = settled_market("KXHIGHNY-26DEC24-T62", "less", "no", "65.00")

    assert build_weather_market_outcome_row({**market, **overrides}) is None


def test_store_weather_market_outcome_upserts_by_ticker(monkeypatch) -> None:
    class FakeExecute:
        data = [{"id": 1}]

    class FakeTable:
        def __init__(self) -> None:
            self.payload = None
            self.conflict = None

        def upsert(self, payload, on_conflict):
            self.payload = payload
            self.conflict = on_conflict
            return self

        def execute(self):
            return FakeExecute()

    class FakeClient:
        def __init__(self) -> None:
            self.table_name = None
            self.table_obj = FakeTable()

        def table(self, name):
            self.table_name = name
            return self.table_obj

    fake = FakeClient()
    monkeypatch.setattr(
        "services.models.weather.market_outcomes.get_supabase_client",
        lambda: fake,
    )
    row = {
        "ticker": "KXHIGHNY-26MAY21-T75",
        "series": "KXHIGHNY",
        "kind": "HIGH",
        "city_code": "NY",
        "target_date": "2026-05-21",
        "strike_type": "greater",
        "threshold_f": 75,
        "actual_value_f": 76,
        "yes_resolved": True,
    }

    assert store_weather_market_outcomes([row]) == 1

    assert fake.table_name == "weather_market_outcomes"
    assert fake.table_obj.conflict == "ticker"
    assert fake.table_obj.payload == [row]


def test_weather_catalog_row_maps_settled_market_to_resolved() -> None:
    row = catalog_row_from_kalshi_market(
        {
            "ticker": "KXHIGHNY-26MAY21-T75",
            "title": "Will the high temp in NYC be >75°?",
            "category": "weather",
            "close_time": "2026-05-22T03:59:00Z",
            "status": "settled",
            "updated_time": "2026-05-22T04:01:00Z",
        }
    )

    assert row["ticker"] == "KXHIGHNY-26MAY21-T75"
    assert row["status"] == "resolved"
    assert row["category"] == "weather"
    assert row["close_time"] == "2026-05-22T03:59:00+00:00"


def test_backfill_weather_markets_fetches_and_upserts_unique_rows(monkeypatch) -> None:
    fetched = {
        ("KXHIGHNY", "closed"): [
            {
                "ticker": "KXHIGHNY-26MAY21-T75",
                "title": "Will the high temp in NYC be >75°?",
                "status": "closed",
            }
        ],
        ("KXHIGHNY", "settled"): [
            {
                "ticker": "KXHIGHNY-26MAY21-T75",
                "title": "Will the high temp in NYC be >75°?",
                "status": "settled",
                "result": "yes",
            }
        ],
    }
    upserted_rows = []

    monkeypatch.setattr(
        "services.models.weather.backfill_markets.fetch_kalshi_markets",
        lambda series, status: fetched.get((series, status), []),
    )
    monkeypatch.setattr(
        "services.models.weather.backfill_markets.upsert_market_catalog_rows",
        lambda rows: upserted_rows.extend(rows) or len(rows),
    )

    stored = backfill_weather_markets(
        series_tickers=["KXHIGHNY"],
        statuses=["closed", "settled"],
    )

    assert stored == 1
    assert len(upserted_rows) == 1
    assert upserted_rows[0]["ticker"] == "KXHIGHNY-26MAY21-T75"
    assert upserted_rows[0]["status"] == "resolved"


def test_every_weather_series_ticker_can_be_parsed() -> None:
    parser = WeatherEnsembleEstimator.__new__(WeatherEnsembleEstimator)
    parsed = [parser._parse_ticker(f"{series}-26DEC24-T50") for series in WEATHER_SERIES_TICKERS]

    assert None not in parsed
    cities = {_canonical_city_code(city) for city in CITY_COORDINATES}
    assert {(row["kind"], _canonical_city_code(row["city_code"])) for row in parsed} == {
        (kind, city) for kind in ("HIGH", "LOW") for city in cities
    }


def test_collect_weather_market_outcomes_stores_only_settled_markets(monkeypatch) -> None:
    stored_rows = []
    monkeypatch.setattr(
        "services.models.weather.market_outcomes.store_weather_market_outcomes",
        lambda rows: stored_rows.extend(rows) or len(rows),
    )

    stored = collect_weather_market_outcomes(
        [
            settled_market("KXHIGHNY-26DEC24-T62", "less", "no", "65.00"),
            {"ticker": "KXHIGHNY-26DEC26-T62", "status": "active", "result": ""},
        ]
    )

    assert stored == 1
    assert [row["ticker"] for row in stored_rows] == ["KXHIGHNY-26DEC24-T62"]


def test_training_labels_every_market_type_as_temperature_above_threshold(monkeypatch) -> None:
    def outcome(ticker, strike_type, threshold, lower=None, upper=None):
        return {
            "ticker": ticker,
            "kind": "HIGH",
            "city_code": "NY",
            "target_date": "2026-12-24",
            "strike_type": strike_type,
            "threshold_f": threshold,
            "lower_f": lower,
            "upper_f": upper,
            "actual_value_f": 65.0,
        }

    tables = {
        "weather_market_outcomes": [
            outcome("less", "less", 62),
            outcome("low", "between", 62.5, 62, 63),
            outcome("mid", "between", 64.5, 64, 65),
            outcome("high", "between", 66.5, 66, 67),
            outcome("greater", "greater", 67),
        ],
        "weather_ensemble_snapshots": [
            {
                "forecast_issued_at": issued_at,
                "target_datetime": f"2026-12-24T{hour}:00:00+00:00",
                "ensemble_member": member,
                "temperature_c": 10.0 + member + int(hour) / 10,
            }
            # The second forecast is from the day itself, so training must ignore it.
            for issued_at in ("2026-12-23T06:00:00+00:00", "2026-12-24T06:00:00+00:00")
            for member in (1, 2)
            for hour in ("06", "18")
        ],
        "weather_forecast_archive": [
            {
                "forecast_issued_at": "2026-12-22T06:00:00+00:00",
                "ensemble_member": member,
                "first_target_datetime": "2026-12-23T23:00:00+00:00",
                "temperatures_centi_c": [9900, 1500 + member * 100, None, 1200],
            }
            for member in (1, 2)
        ],
    }

    class FakeQuery:
        def __init__(self, rows):
            self.data = rows

        def select(self, columns):
            return self

        def eq(self, column, value):
            return self

        gte = lt = eq

        def order(self, column):
            return self

        def range(self, start, end):
            return self

        def execute(self):
            return self

    class FakeClient:
        def table(self, name):
            return FakeQuery(tables[name])

    monkeypatch.setattr("services.models.weather.train.get_supabase_client", lambda: FakeClient())
    monkeypatch.setattr("services.models.weather.train.MIN_REAL_TRAINING_ROWS", 8)

    rows = _load_real_training_rows()

    assert rows is not None
    x_values, y_values = rows
    # Edges are 61.5, 63.5, 65.5 and 67.5; the actual high of 65 is above two of them.
    assert y_values.tolist() == [1, 1, 0, 0] * 2
    assert x_values[:, 4].tolist() == [42.0] * 4 + [18.0] * 4
    # Archived daily highs are 16 and 17 C. The 99 C reading belongs to the day before.
    assert x_values[0, 0] == pytest.approx(16.5 - fahrenheit_to_celsius(61.5))
    assert x_values[4, 0] == pytest.approx(13.3 - fahrenheit_to_celsius(61.5))


@pytest.mark.parametrize(
    ("ticker", "direction", "expected"),
    [
        ("KXHIGHMIA-26MAR24-T80", "greater", 0.3),
        ("KXHIGHMIA-26MAR24-T80", "less", 0.4),
        ("KXHIGHMIA-26MAR24-B80.5", None, 0.6 - 0.2),
    ],
)
def test_estimator_reads_thresholds_the_way_training_labels_them(
    monkeypatch, ticker, direction, expected
) -> None:
    above = {79.5: 0.6, 80.5: 0.3, 81.5: 0.2}
    rows = [
        {
            "forecast_issued_at": "2026-03-23T00:00:00+00:00",
            "ensemble_member": 1,
            "temperature_c": 28.0,
        }
    ]
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])
    estimator = WeatherEnsembleEstimator()
    estimator.model = object()
    monkeypatch.setattr(estimator, "_fetch_latest_ensemble_rows", lambda parsed, as_of: rows)
    monkeypatch.setattr(estimator, "_resolve_threshold_strike_type", lambda ticker: direction)
    monkeypatch.setattr(
        estimator, "_predict_greater_than", lambda stats, hours, threshold: above[threshold]
    )

    assert estimator.estimate(make_market(ticker), make_features()) == pytest.approx(expected)


def test_estimator_clips_output_to_valid_range(monkeypatch) -> None:
    class FakeModel:
        def predict(self, values):
            return [1.5]

    rows = [
        {
            "forecast_issued_at": "2026-03-24T00:00:00+00:00",
            "target_datetime": "2026-03-24T12:00:00+00:00",
            "ensemble_member": 1,
            "temperature_c": 28.0,
        },
        {
            "forecast_issued_at": "2026-03-24T00:00:00+00:00",
            "target_datetime": "2026-03-24T12:00:00+00:00",
            "ensemble_member": 2,
            "temperature_c": 29.0,
        },
    ]
    monkeypatch.setattr("services.models.weather.estimator.get_recent_models", lambda name: [])
    estimator = WeatherEnsembleEstimator()
    estimator.model = FakeModel()
    monkeypatch.setattr(estimator, "_fetch_latest_ensemble_rows", lambda parsed, as_of: rows)
    monkeypatch.setattr(estimator, "_resolve_threshold_strike_type", lambda ticker: "greater")

    assert estimator.estimate(make_market("KXHIGHMIA-26MAR24-T80"), make_features()) == 0.99


def test_training_waits_when_no_forecast_has_a_settled_market(monkeypatch) -> None:
    monkeypatch.delenv("ALLOW_SYNTHETIC_MODEL_TRAINING", raising=False)
    monkeypatch.setattr("services.models.weather.train._load_real_training_rows", lambda: None)
    monkeypatch.setattr("services.models.weather.train._latest_forecast_issued_at", lambda: None)

    with pytest.raises(InsufficientTrainingData, match="Latest stored forecast: none"):
        train_weather_model()


def test_training_reports_a_failed_query_as_an_error(monkeypatch) -> None:
    def fail():
        raise ConnectionError("database unavailable")

    monkeypatch.delenv("ALLOW_SYNTHETIC_MODEL_TRAINING", raising=False)
    monkeypatch.setattr("services.models.weather.train._load_real_training_rows", fail)

    with pytest.raises(ConnectionError):
        train_weather_model()
