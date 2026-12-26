from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from core.schemas.market import FeatureVector, MarketState, MarketStatus
from services.models.macro.backfill_markets import (
    backfill_macro_markets,
    catalog_row_from_kalshi_market,
    fetch_macro_markets,
)
from services.models.macro.estimator import MacroEstimator
from services.models.macro.features import (
    clean_observations,
    compute_trend_features,
    derive_metric_observations,
)
from services.models.macro.outcomes import build_outcome_row, collect_macro_market_outcomes
from services.models.macro.train import MIN_REAL_TRAINING_ROWS, _load_real_training_rows
from services.models.shared.pagination import fetch_all_rows


def make_market(ticker: str) -> MarketState:
    return MarketState(
        ticker=ticker,
        timestamp=datetime(2026, 7, 22, 12, tzinfo=timezone.utc),
        yes_bid=Decimal("0.40"),
        yes_ask=Decimal("0.45"),
        yes_bid_size=100,
        yes_ask_size=100,
        last_price=Decimal("0.42"),
        volume_24h=1000,
        open_interest=2000,
        close_time=datetime(2026, 8, 12, 12, 25, tzinfo=timezone.utc),
        status=MarketStatus.OPEN,
        source="test",
    )


def make_features() -> FeatureVector:
    return FeatureVector(
        ticker="KXCPI-26SEP-T0.6",
        timestamp=datetime(2026, 7, 22, 12, tzinfo=timezone.utc),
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


def test_estimator_returns_none_with_no_registered_model(monkeypatch) -> None:
    monkeypatch.setattr("services.models.macro.estimator.get_recent_models", lambda name: [])

    estimator = MacroEstimator()

    assert estimator.estimate(make_market("KXCPI-26SEP-T0.6"), make_features()) is None


def test_estimator_returns_none_for_unparseable_ticker(monkeypatch) -> None:
    monkeypatch.setattr("services.models.macro.estimator.get_recent_models", lambda name: [])
    estimator = MacroEstimator()

    assert estimator._parse_ticker("KXFEDDECISION-28JAN-H25") is None
    assert estimator._parse_ticker("KXJOBLESS-26NOV-T250000") is None
    assert estimator.estimate(make_market("KXFEDDECISION-28JAN-H25"), make_features()) is None


@pytest.mark.parametrize(
    ("ticker", "series", "metric_id", "fred_series_id", "threshold", "target_date"),
    [
        ("KXCPI-26SEP-T0.6", "KXCPI", "cpi_mom", "CPIAUCSL", 0.6, date(2026, 9, 1)),
        ("KXCPI-26SEP-T-0.4", "KXCPI", "cpi_mom", "CPIAUCSL", -0.4, date(2026, 9, 1)),
        (
            "KXCPIYOY-26AUG-T2.5",
            "KXCPIYOY",
            "cpi_yoy",
            "CPIAUCSL",
            2.5,
            date(2026, 8, 1),
        ),
        (
            "KXGDP-26JUL30-T3.0",
            "KXGDP",
            "gdp_annualized",
            "A191RL1Q225SBEA",
            3.0,
            date(2026, 7, 30),
        ),
        (
            "KXPAYROLLS-26NOV-T90000",
            "KXPAYROLLS",
            "payrolls_delta",
            "PAYEMS",
            90,
            date(2026, 11, 1),
        ),
        ("KXU3-26NOV-T4.5", "KXU3", "unemployment_rate", "UNRATE", 4.5, date(2026, 11, 1)),
        ("KXFED-27APR-T3.75", "KXFED", "fed_upper_bound", "DFEDTARU", 3.75, date(2027, 4, 1)),
    ],
)
def test_ticker_parsing_extracts_expected_fields(
    monkeypatch,
    ticker: str,
    series: str,
    metric_id: str,
    fred_series_id: str,
    threshold: float,
    target_date: date,
) -> None:
    monkeypatch.setattr("services.models.macro.estimator.get_recent_models", lambda name: [])
    estimator = MacroEstimator()

    parsed = estimator._parse_ticker(ticker)

    assert parsed is not None
    assert parsed["series"] == series
    assert parsed["metric_id"] == metric_id
    assert parsed["fred_series_id"] == fred_series_id
    assert parsed["threshold"] == pytest.approx(threshold)
    assert parsed["direction"] == "greater"
    assert parsed["target_date"] == target_date


def test_derived_macro_metric_computation() -> None:
    cpi_rows = [(date(2025, month, 1), 100 + month) for month in range(1, 13)]
    cpi_rows += [(date(2026, 1, 1), 114.0), (date(2026, 2, 1), 115.0)]
    payroll_rows = [(date(2026, 1, 1), 159000.0), (date(2026, 2, 1), 159125.0)]
    gdp_rows = [(date(2026, 4, 1), 2.4)]
    unrate_rows = [(date(2026, 6, 1), 4.5)]
    fed_rows = [(date(2026, 7, 22), 4.25)]

    assert derive_metric_observations(cpi_rows, "cpi_mom")[-1][1] == pytest.approx(
        (115 / 114 - 1) * 100
    )
    assert derive_metric_observations(cpi_rows, "cpi_yoy")[-1][1] == pytest.approx(
        (115 / 102 - 1) * 100
    )
    assert derive_metric_observations(payroll_rows, "payrolls_delta")[-1] == (
        date(2026, 2, 1),
        125.0,
    )
    assert derive_metric_observations(gdp_rows, "gdp_annualized") == gdp_rows
    assert derive_metric_observations(unrate_rows, "unemployment_rate") == unrate_rows
    assert derive_metric_observations(fed_rows, "fed_upper_bound") == fed_rows


def test_trend_feature_computation() -> None:
    observations = [
        (date(2026, 1, 1), 1.0),
        (date(2026, 2, 1), 2.0),
        (date(2026, 3, 1), 3.0),
        (date(2026, 4, 1), 4.0),
    ]

    features = compute_trend_features(observations, as_of=date(2026, 6, 1))

    assert features is not None
    assert features["latest_value"] == pytest.approx(4.0)
    assert features["value_3mo_ago"] == pytest.approx(1.0)
    assert features["trend_slope"] == pytest.approx(1.0)
    assert features["months_since_last_release"] == pytest.approx(2.0)
    assert features["series_volatility"] == pytest.approx(1.11803398875)


def test_estimator_returns_none_with_insufficient_history(monkeypatch) -> None:
    class FakeModel:
        def predict(self, values):
            return [0.5]

    monkeypatch.setattr("services.models.macro.estimator.get_recent_models", lambda name: [])
    estimator = MacroEstimator()
    estimator.model = FakeModel()
    monkeypatch.setattr(
        estimator,
        "_fetch_series_rows",
        lambda series_id: [{"observation_date": "2026-01-01", "value": 100.0}],
    )

    assert estimator.estimate(make_market("KXCPI-26SEP-T0.6"), make_features()) is None


def test_estimator_clips_output_to_valid_range(monkeypatch) -> None:
    class FakeModel:
        def predict(self, values):
            return [1.5]

    rows = [
        {"observation_date": f"2025-{month:02d}-01", "value": 100 + month}
        for month in range(1, 13)
    ]
    rows += [
        {"observation_date": "2026-01-01", "value": 114.0},
        {"observation_date": "2026-02-01", "value": 115.0},
        {"observation_date": "2026-03-01", "value": 116.0},
    ]
    monkeypatch.setattr("services.models.macro.estimator.get_recent_models", lambda name: [])
    estimator = MacroEstimator()
    estimator.model = FakeModel()
    monkeypatch.setattr(estimator, "_fetch_series_rows", lambda series_id: rows)

    assert estimator.estimate(make_market("KXCPIYOY-26AUG-T2.5"), make_features()) == 0.99


def test_clean_observations_sorts_and_skips_nulls() -> None:
    rows = [
        {"observation_date": "2026-02-01", "value": Decimal("2.0")},
        {"observation_date": "2026-01-01", "value": None},
        {"observation_date": "2026-01-15", "value": 1.5},
    ]

    assert clean_observations(rows) == [(date(2026, 1, 15), 1.5), (date(2026, 2, 1), 2.0)]


def test_build_outcome_row_labels_resolved_cpi_market() -> None:
    market = {
        "ticker": "KXCPI-26SEP-T0.6",
        "status": "finalized",
        "result": "yes",
        "close_time": "2026-10-14T12:25:00Z",
    }
    rows = [
        {"observation_date": f"2026-{month:02d}-01", "value": 100 + month}
        for month in range(1, 10)
    ]
    rows[-2]["value"] = 108.0
    rows[-1]["value"] = 109.0

    outcome = build_outcome_row(market, rows)

    assert outcome is not None
    assert outcome["ticker"] == "KXCPI-26SEP-T0.6"
    assert outcome["series"] == "KXCPI"
    assert outcome["metric_id"] == "cpi_mom"
    assert outcome["fred_series_id"] == "CPIAUCSL"
    assert outcome["target_date"] == "2026-09-01"
    assert outcome["actual_value"] == pytest.approx(0.9259)
    assert outcome["yes_resolved"] is True


def test_build_outcome_row_returns_none_when_actual_not_available() -> None:
    market = {"ticker": "KXU3-26NOV-T4.5", "status": "finalized", "result": "yes"}
    rows = [{"observation_date": "2026-10-01", "value": 4.4}]

    assert build_outcome_row(market, rows) is None


def test_build_outcome_row_normalizes_payroll_threshold_to_thousands() -> None:
    market = {"ticker": "KXPAYROLLS-26FEB-T90000", "status": "finalized", "result": "yes"}
    rows = [
        {"observation_date": "2026-01-01", "value": 159000.0},
        {"observation_date": "2026-02-01", "value": 159125.0},
    ]

    outcome = build_outcome_row(market, rows)

    assert outcome is not None
    assert outcome["threshold"] == pytest.approx(90.0)
    assert outcome["actual_value"] == pytest.approx(125.0)
    assert outcome["yes_resolved"] is True


def test_load_real_training_rows_uses_real_outcomes_when_sufficient(monkeypatch) -> None:
    class FakeExecute:
        def __init__(self, data):
            self.data = data

    class FakeQuery:
        def __init__(self, table_name: str):
            self.table_name = table_name
            self.filters = {}

        def select(self, columns):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def order(self, column, desc=False):
            return self

        def limit(self, count):
            return self

        def range(self, start, end):
            return self

        def execute(self):
            if self.table_name == "macro_market_outcomes":
                rows = []
                for index in range(MIN_REAL_TRAINING_ROWS):
                    threshold = 2.5 if index % 2 == 0 else 20.0
                    rows.append(
                        {
                            "ticker": f"KXCPIYOY-26JAN-T{threshold}",
                            "metric_id": "cpi_yoy",
                            "fred_series_id": "CPIAUCSL",
                            "target_date": "2026-01-01",
                            "threshold": threshold,
                            "yes_resolved": index % 2 == 0,
                        }
                    )
                return FakeExecute(rows)

            values = [
                {"observation_date": f"2024-{month:02d}-01", "value": 100 + month}
                for month in range(1, 13)
            ]
            values += [
                {"observation_date": f"2025-{month:02d}-01", "value": 112 + month}
                for month in range(1, 13)
            ]
            values += [{"observation_date": "2026-01-01", "value": 130.0}]
            return FakeExecute(values)

    class FakeClient:
        def table(self, table_name):
            return FakeQuery(table_name)

    monkeypatch.setattr("services.models.macro.train.get_supabase_client", lambda: FakeClient())

    rows = _load_real_training_rows()

    assert rows is not None
    x_values, y_values = rows
    assert len(x_values) == MIN_REAL_TRAINING_ROWS
    assert set(y_values.tolist()) == {0, 1}


def test_load_real_training_rows_falls_back_when_classes_missing(monkeypatch) -> None:
    class FakeExecute:
        def __init__(self, data):
            self.data = data

    class FakeQuery:
        def __init__(self, table_name: str):
            self.table_name = table_name

        def select(self, columns):
            return self

        def eq(self, key, value):
            return self

        def order(self, column, desc=False):
            return self

        def limit(self, count):
            return self

        def range(self, start, end):
            return self

        def execute(self):
            if self.table_name == "macro_market_outcomes":
                return FakeExecute(
                    [
                        {
                            "ticker": "KXU3-26NOV-T4.5",
                            "metric_id": "unemployment_rate",
                            "fred_series_id": "UNRATE",
                            "target_date": "2026-11-01",
                            "threshold": 4.5,
                            "yes_resolved": True,
                        }
                    ]
                )
            return FakeExecute(
                [
                    {"observation_date": "2026-08-01", "value": 4.4},
                    {"observation_date": "2026-09-01", "value": 4.5},
                    {"observation_date": "2026-10-01", "value": 4.6},
                ]
            )

    class FakeClient:
        def table(self, table_name):
            return FakeQuery(table_name)

    monkeypatch.setattr("services.models.macro.train.get_supabase_client", lambda: FakeClient())

    assert _load_real_training_rows() is None


def test_catalog_row_from_kalshi_market_maps_public_api_fields() -> None:
    row = catalog_row_from_kalshi_market(
        {
            "ticker": "KXCPI-26SEP-T0.6",
            "title": "Will CPI rise more than 0.6% in September 2026?",
            "status": "active",
            "close_time": "2026-10-14T12:25:00Z",
            "updated_time": "2026-07-20T18:00:00.403909Z",
        }
    )

    assert row == {
        "ticker": "KXCPI-26SEP-T0.6",
        "title": "Will CPI rise more than 0.6% in September 2026?",
        "category": "economics",
        "close_time": "2026-10-14T12:25:00+00:00",
        "status": "open",
        "synced_at": "2026-07-20T18:00:00.403909+00:00",
    }


def test_backfill_macro_markets_fetches_and_upserts_unique_rows(monkeypatch) -> None:
    fetched_calls = []

    def fake_fetch(series_ticker, status):
        fetched_calls.append((series_ticker, status))
        return [
            {
                "ticker": f"{series_ticker}-26SEP-T0.6",
                "title": f"{series_ticker} market",
                "status": "closed" if status == "closed" else "active",
                "close_time": "2026-10-14T12:25:00Z",
                "updated_time": "2026-07-20T18:00:00Z",
            }
        ]

    stored_rows = []

    def fake_upsert(rows):
        stored_rows.extend(rows)
        return len(rows)

    monkeypatch.setattr("services.models.macro.backfill_markets.fetch_kalshi_markets", fake_fetch)
    monkeypatch.setattr(
        "services.models.macro.backfill_markets.upsert_market_catalog_rows",
        fake_upsert,
    )

    stored = backfill_macro_markets(series_tickers=["KXCPI"], statuses=["open", "closed"])

    assert stored == 1
    assert fetched_calls == [("KXCPI", "open"), ("KXCPI", "closed")]
    assert stored_rows[0]["ticker"] == "KXCPI-26SEP-T0.6"
    assert stored_rows[0]["status"] == "closed"


def test_fetch_macro_markets_defaults_include_settled_and_archived(monkeypatch) -> None:
    requests = []

    def fake_pages(url, params, *, label):
        requests.append((url.rsplit("/v2", 1)[1], params.get("status")))
        status = "active" if params.get("status") == "open" else "finalized"
        return [{"ticker": "KXCPI-26SEP-T0.6", "status": status, "source": params.get("status")}]

    monkeypatch.setattr(
        "services.models.macro.backfill_markets._fetch_market_pages", fake_pages
    )

    markets = fetch_macro_markets(series_tickers=["KXCPI"])

    assert requests == [
        ("/historical/markets", None),
        ("/markets", "open"),
        ("/markets", "closed"),
        ("/markets", "settled"),
    ]
    assert [market["source"] for market in markets] == ["settled"]


def test_build_outcome_row_uses_kalshi_result_over_revised_fred_value() -> None:
    market = {"ticker": "KXU3-26SEP-T4.4", "status": "finalized", "result": "no"}
    rows = [{"observation_date": "2026-09-01", "value": 4.5}]

    outcome = build_outcome_row(market, rows)

    assert outcome is not None
    assert outcome["actual_value"] == 4.5
    assert outcome["yes_resolved"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "active", "result": ""},
        {"status": "determined"},
        {"result": "scalar"},
        {"strike_type": "less"},
    ],
)
def test_build_outcome_row_skips_markets_without_a_final_usable_result(overrides) -> None:
    market = {"ticker": "KXU3-26SEP-T4.4", "status": "finalized", "result": "yes", **overrides}
    rows = [{"observation_date": "2026-09-01", "value": 4.5}]

    assert build_outcome_row(market, rows) is None


@pytest.mark.parametrize(
    ("ticker", "expected_date", "expected_value"),
    [
        ("KXGDP-26JUL30-T3.0", "2026-04-01", 2.0),
        ("KXGDP-26JAN30-T3.0", "2025-10-01", 4.0),
    ],
)
def test_gdp_release_maps_to_previous_quarter(ticker, expected_date, expected_value) -> None:
    rows = [
        {"observation_date": "2025-10-01", "value": 4.0},
        {"observation_date": "2026-01-01", "value": 1.0},
        {"observation_date": "2026-04-01", "value": 2.0},
        {"observation_date": "2026-07-01", "value": 3.0},
    ]

    outcome = build_outcome_row({"ticker": ticker, "status": "finalized", "result": "no"}, rows)

    assert outcome is not None
    assert (outcome["target_date"], outcome["actual_value"]) == (expected_date, expected_value)


def test_fed_market_uses_rate_effective_after_the_meeting() -> None:
    market = {
        "ticker": "KXFED-26SEP-T3.75",
        "status": "finalized",
        "result": "no",
        "close_time": "2026-09-16T17:55:00Z",
    }
    rows = [{"observation_date": "2026-09-16", "value": 4.0}]
    assert build_outcome_row(market, rows) is None

    rows.append({"observation_date": "2026-09-17", "value": 3.75})
    outcome = build_outcome_row(market, rows)

    assert outcome is not None
    assert (outcome["target_date"], outcome["actual_value"]) == ("2026-09-17", 3.75)


def test_collect_outcomes_stores_only_settled_supported_markets(monkeypatch) -> None:
    stored = []

    def fake_store(outcomes):
        stored.extend(outcomes)
        return len(outcomes)

    monkeypatch.setattr(
        "services.models.macro.outcomes._fetch_indicator_rows",
        lambda series_id: [{"observation_date": "2026-09-01", "value": 4.5}],
    )
    monkeypatch.setattr(
        "services.models.macro.outcomes.store_macro_market_outcomes", fake_store
    )

    count = collect_macro_market_outcomes(
        [
            {"ticker": "KXU3-26SEP-T4.4", "status": "finalized", "result": "yes"},
            {"ticker": "KXU3-26DEC-T4.4", "status": "active", "result": ""},
            {"ticker": "KXU3-UNKNOWN", "status": "finalized", "result": "yes"},
        ]
    )

    assert count == 1
    assert [row["ticker"] for row in stored] == ["KXU3-26SEP-T4.4"]


def test_fetch_all_rows_reads_past_the_supabase_page_limit() -> None:
    table = [{"id": index} for index in range(2500)]

    class FakeQuery:
        def range(self, start, end):
            self.data = table[start : end + 1]
            return self

        def execute(self):
            return self

    assert fetch_all_rows(FakeQuery) == table
