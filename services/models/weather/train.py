from __future__ import annotations

import logging
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

import numpy as np

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.models.shared.artifact_store import save_artifact
from services.models.shared.model_registry import get_supabase_client, register_model
from services.models.shared.pagination import fetch_all_rows
from services.models.weather.estimator import (
    CITY_COORDINATES,
    exceedance_thresholds_f,
    fahrenheit_to_celsius,
)

LOGGER = logging.getLogger(__name__)
MODEL_NAME = "weather_bracket_model"
MIN_REAL_TRAINING_ROWS = 10


class InsufficientTrainingData(RuntimeError):
    """Raised while there are too few stored forecasts with a known outcome to train on."""


SYNTHETIC_WARNING = (
    "WARNING: training weather_bracket_model on SYNTHETIC placeholder data. "
    "This model is NOT suitable for real trading and must be retrained on "
    "resolved weather outcomes before production use."
)
# Limits how much archived forecast data each daily run downloads.
MAX_ARCHIVE_AGE = timedelta(days=60)
_CITY_ALIASES = {
    "NYC": "NY",
    "LAX": "LA",
}


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compute_ensemble_features(temperatures: list[float]) -> dict[str, float]:
    values = np.array(temperatures, dtype=float)
    return {
        "ensemble_mean": float(np.mean(values)),
        "ensemble_std": float(np.std(values)),
        "ensemble_min": float(np.min(values)),
        "ensemble_max": float(np.max(values)),
    }


def _parse_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(str(value))


def _canonical_city_code(city_code: Any) -> str:
    normalized = str(city_code).upper()
    return _CITY_ALIASES.get(normalized, normalized)


DailyExtremes = dict[tuple[date, datetime], dict[int, tuple[float, float]]]


def _daily_extremes(
    hourly: Iterable[tuple[datetime, datetime, int, float]],
) -> DailyExtremes:
    """
    Reduce hourly forecasts to each member's daily high and low in degrees C.

    Rows are (issued at, target time, member, temperature). The result is keyed
    by target date and issue time.
    """
    extremes: DailyExtremes = defaultdict(dict)
    for issued_at, target, member, temperature in hourly:
        members = extremes[(target.date(), issued_at)]
        high, low = members.get(member, (temperature, temperature))
        members[member] = (max(high, temperature), min(low, temperature))
    return extremes


def _load_forecasts(
    client: Any,
    latitude: float,
    longitude: float,
    first_date: date,
    last_date: date,
) -> DailyExtremes:
    """
    Load one city's forecasts for the given dates, recent and archived.

    The database moves forecasts older than a few days to weather_forecast_archive.
    """
    start = datetime.combine(first_date, datetime.min.time(), tzinfo=timezone.utc)
    end = datetime.combine(last_date, datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=1)
    archive_start = datetime.now(timezone.utc) - MAX_ARCHIVE_AGE

    recent = fetch_all_rows(
        lambda: client.table("weather_ensemble_snapshots")
        .select("forecast_issued_at,target_datetime,ensemble_member,temperature_c")
        .eq("location_lat", round(latitude, 3))
        .eq("location_lon", round(longitude, 3))
        .gte("target_datetime", start.isoformat())
        .lt("target_datetime", end.isoformat())
        .order("id")
    )
    archived = fetch_all_rows(
        lambda: client.table("weather_forecast_archive")
        .select("forecast_issued_at,ensemble_member,first_target_datetime,temperatures_centi_c")
        .eq("location_lat", round(latitude, 3))
        .eq("location_lon", round(longitude, 3))
        .gte("forecast_issued_at", archive_start.isoformat())
        .lt("forecast_issued_at", end.isoformat())
        .order("forecast_issued_at")
        .order("ensemble_member")
    )

    def hourly() -> Iterator[tuple[datetime, datetime, int, float]]:
        for row in recent:
            if row.get("temperature_c") is not None:
                yield (
                    _parse_datetime(row["forecast_issued_at"]),
                    _parse_datetime(row["target_datetime"]),
                    int(row["ensemble_member"]),
                    float(row["temperature_c"]),
                )
        for row in archived:
            issued_at = _parse_datetime(row["forecast_issued_at"])
            first_target = _parse_datetime(row["first_target_datetime"])
            for hour, centi_c in enumerate(row["temperatures_centi_c"]):
                target = first_target + timedelta(hours=hour)
                if centi_c is not None and start <= target < end:
                    yield issued_at, target, int(row["ensemble_member"]), centi_c / 100.0

    return _daily_extremes(hourly())


def _load_real_training_rows() -> tuple[np.ndarray, np.ndarray] | None:
    """
    Build training rows from stored forecasts and settled market temperatures.

    Every label answers "was the temperature above this threshold?", because that
    is how the estimator reads the model for all three market types. Features use
    forecasts issued strictly before the target date so the model cannot see
    same-day actual weather.
    """
    client = get_supabase_client()
    outcomes = fetch_all_rows(
        lambda: client.table("weather_market_outcomes")
        .select(
            "ticker,kind,city_code,target_date,strike_type,threshold_f,"
            "lower_f,upper_f,actual_value_f"
        )
        .order("ticker")
    )
    if not outcomes:
        LOGGER.warning("No weather_market_outcomes rows available for real training.")
        return None

    # Neighbouring brackets share an edge, so thresholds are collected in a set.
    thresholds: dict[tuple[str, date, str], set[float]] = defaultdict(set)
    actuals: dict[tuple[str, date, str], float] = {}
    for outcome in outcomes:
        key = (
            _canonical_city_code(outcome["city_code"]),
            _parse_date(outcome["target_date"]),
            str(outcome["kind"]).upper(),
        )
        if key[0] not in CITY_COORDINATES:
            continue
        lower_f, upper_f = outcome.get("lower_f"), outcome.get("upper_f")
        thresholds[key].update(
            exceedance_thresholds_f(
                str(outcome["strike_type"]),
                float(outcome["threshold_f"]),
                float(lower_f) if lower_f is not None else None,
                float(upper_f) if upper_f is not None else None,
            )
        )
        actuals[key] = float(outcome["actual_value_f"])

    x_rows: list[list[float]] = []
    y_rows: list[int] = []
    for city_code in sorted({city for city, _date, _kind in thresholds}):
        city_keys = [key for key in thresholds if key[0] == city_code]
        dates = [target_date for _city, target_date, _kind in city_keys]
        forecasts = _load_forecasts(
            client, *CITY_COORDINATES[city_code], min(dates), max(dates)
        )
        for (target_date, issued_at), members in sorted(forecasts.items()):
            target_start = datetime.combine(target_date, datetime.min.time(), tzinfo=timezone.utc)
            if issued_at >= target_start or len(members) < 2:
                continue
            hours_to_target = (target_start - issued_at).total_seconds() / 3600.0
            for kind in ("HIGH", "LOW"):
                key = (city_code, target_date, kind)
                if key not in thresholds:
                    continue
                stats = _compute_ensemble_features(
                    [high if kind == "HIGH" else low for high, low in members.values()]
                )
                for threshold_f in sorted(thresholds[key]):
                    threshold_c = fahrenheit_to_celsius(threshold_f)
                    x_rows.append(
                        [
                            stats["ensemble_mean"] - threshold_c,
                            stats["ensemble_std"],
                            stats["ensemble_min"] - threshold_c,
                            stats["ensemble_max"] - threshold_c,
                            hours_to_target,
                        ]
                    )
                    y_rows.append(int(actuals[key] > threshold_f))

    if len(set(y_rows)) < 2 or len(y_rows) < MIN_REAL_TRAINING_ROWS:
        LOGGER.warning(
            "Real outcome training data is present but insufficient "
            "(settled_markets=%s, rows=%s, classes=%s). Training needs forecasts "
            "stored before the day of a market that has since settled.",
            len(outcomes),
            len(y_rows),
            sorted(set(y_rows)),
        )
        return None

    return np.array(x_rows, dtype=float), np.array(y_rows, dtype=int)


def _latest_forecast_issued_at() -> str | None:
    rows = (
        get_supabase_client()
        .table("weather_ensemble_snapshots")
        .select("forecast_issued_at")
        .order("forecast_issued_at", desc=True)
        .limit(1)
        .execute()
    ).data
    return str(rows[0]["forecast_issued_at"]) if rows else None


def _load_snapshot_features() -> list[dict[str, float]]:
    response = (
        get_supabase_client()
        .table("weather_ensemble_snapshots")
        .select("forecast_issued_at,target_datetime,ensemble_member,temperature_c")
        .limit(10000)
        .execute()
    )
    rows = getattr(response, "data", None) or []
    grouped: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in rows:
        temperature = row.get("temperature_c")
        if temperature is None:
            continue
        grouped[(str(row["forecast_issued_at"]), str(row["target_datetime"]))].append(
            float(temperature)
        )

    features: list[dict[str, float]] = []
    for (issued_at_raw, target_raw), temperatures in grouped.items():
        if len(temperatures) < 2:
            continue
        issued_at = _parse_datetime(issued_at_raw)
        target = _parse_datetime(target_raw)
        row_features = _compute_ensemble_features(temperatures)
        row_features["hours_to_target"] = max(
            (target - issued_at).total_seconds() / 3600.0,
            0.0,
        )
        features.append(row_features)
    return features


def _synthetic_training_rows(
    base_features: list[dict[str, float]],
) -> tuple[np.ndarray, np.ndarray]:
    LOGGER.warning(SYNTHETIC_WARNING)
    if not base_features:
        rng = np.random.default_rng(42)
        base_features = [
            {
                "ensemble_mean": float(rng.normal(20.0, 9.0)),
                "ensemble_std": float(rng.uniform(0.5, 4.5)),
                "ensemble_min": 0.0,
                "ensemble_max": 0.0,
                "hours_to_target": float(rng.uniform(1.0, 96.0)),
            }
            for _ in range(240)
        ]
        for row in base_features:
            row["ensemble_min"] = row["ensemble_mean"] - row["ensemble_std"] * 1.8
            row["ensemble_max"] = row["ensemble_mean"] + row["ensemble_std"] * 1.8

    rng = np.random.default_rng(7)
    x_rows: list[list[float]] = []
    y_rows: list[int] = []
    for row in base_features:
        for threshold_offset in (-4.0, 0.0, 4.0):
            noisy_actual = row["ensemble_mean"] + float(
                rng.normal(0.0, max(row["ensemble_std"], 1.0))
            )
            threshold = row["ensemble_mean"] + threshold_offset
            # Features are expressed relative to the bracket threshold so the
            # binary model can be reused for arbitrary Kalshi strikes.
            x_rows.append(
                [
                    row["ensemble_mean"] - threshold,
                    row["ensemble_std"],
                    row["ensemble_min"] - threshold,
                    row["ensemble_max"] - threshold,
                    row["hours_to_target"],
                ]
            )
            y_rows.append(int(noisy_actual > threshold))
    return np.array(x_rows, dtype=float), np.array(y_rows, dtype=int)


def train_weather_model() -> dict[str, Any]:
    """
    Train and register a LightGBM weather bracket model.

    Raises InsufficientTrainingData until enough forecasts have settled markets.
    ALLOW_SYNTHETIC_MODEL_TRAINING falls back to made-up labels instead, which is
    only for development.
    """
    try:
        from lightgbm import LGBMClassifier
        from sklearn.metrics import accuracy_score, log_loss
        from sklearn.model_selection import train_test_split
    except ImportError as exc:  # pragma: no cover - dependency installation issue
        raise RuntimeError(
            "lightgbm and scikit-learn are required to train weather models"
        ) from exc

    allow_synthetic = os.getenv("ALLOW_SYNTHETIC_MODEL_TRAINING", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    real_training_rows = None
    try:
        real_training_rows = _load_real_training_rows()
    except Exception as exc:
        # A failed query must not look like a database that is still filling up.
        if not allow_synthetic:
            raise
        LOGGER.warning("Could not build real outcome training rows: %s", exc)

    synthetic_placeholder = real_training_rows is None
    if real_training_rows is None:
        if not allow_synthetic:
            raise InsufficientTrainingData(
                "Not enough stored forecasts have a settled market yet. "
                f"Latest stored forecast: {_latest_forecast_issued_at() or 'none'}."
            )
        try:
            base_features = _load_snapshot_features()
        except Exception as exc:
            LOGGER.warning(
                "Could not load weather_ensemble_snapshots; using synthetic base data: %s",
                exc,
            )
            base_features = []
        x_values, y_values = _synthetic_training_rows(base_features)
    else:
        x_values, y_values = real_training_rows
        LOGGER.info("Training weather model on %s real outcome rows", len(x_values))
    x_train, x_test, y_train, y_test = train_test_split(
        x_values,
        y_values,
        test_size=0.25,
        random_state=42,
        stratify=y_values,
    )

    model = LGBMClassifier(n_estimators=80, random_state=42, verbose=-1)
    model.fit(x_train, y_train)
    probabilities = model.predict_proba(x_test)[:, 1]
    metrics = {
        "accuracy": float(accuracy_score(y_test, probabilities >= 0.5)),
        "log_loss": float(log_loss(y_test, probabilities)),
        "synthetic_placeholder": synthetic_placeholder,
        "warning": SYNTHETIC_WARNING if synthetic_placeholder else None,
        "training_rows": int(len(x_values)),
    }

    version = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    artifact_path = save_artifact(model, MODEL_NAME, version)
    model_id = register_model(MODEL_NAME, version, artifact_path, metrics)
    return {
        "model_id": model_id,
        "version": version,
        "artifact_path": artifact_path,
        "metrics": metrics,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(train_weather_model())
