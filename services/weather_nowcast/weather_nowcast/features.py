"""Model inputs at one moment, from the reports that had arrived by then."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from weather_nowcast.metar import Report, round_half_up

NAN = float("nan")
# Reports reach aviationweather.gov about 3.5 minutes after their timestamp.
STATION_DELAY_SECONDS = 240
NEIGHBOR_DELAY_SECONDS = 300
NEIGHBOR_MAX_AGE_SECONDS = 5400
MIN_REPORTS = 6

DECISION_MINUTES = (5, 20, 35, 50, 58)
FIRST_DECISION_HOUR = 10.5
LAST_DECISION_HOUR = 15.9


def is_decision_time(now: float, day_start: float) -> bool:
    seconds = now - day_start
    hour = seconds / 3600
    return (
        FIRST_DECISION_HOUR <= hour <= LAST_DECISION_HOUR
        and seconds % 60 == 0
        and seconds % 3600 / 60 in DECISION_MINUTES
    )


def build_features(
    *,
    now: float,
    day_start: float,
    station: Sequence[Report],
    neighbors: Sequence[Sequence[Report]],
) -> dict[str, float] | None:
    """
    Reports must be sorted by time. Returns None until enough of the day has been reported.

    "reported_high" is the highest whole-degree temperature reported so far.
    """
    seen = [r for r in station if day_start <= r.time <= now - STATION_DELAY_SECONDS]
    hourly = [r for r in seen if r.temp_f is not None]
    if len(hourly) < MIN_REPORTS:
        return None

    times = [r.time for r in hourly]
    temps = [r.temp_f for r in hourly]
    six_hour = [
        (r.time, r.six_hour_max_f)
        for r in seen
        # The first one of the day covers hours that belong to yesterday.
        if r.six_hour_max_f is not None and r.time - 6 * 3600 >= day_start - 900
    ]
    peak = temps.index(max(temps))
    highest = max([temps[peak], *(value for _, value in six_hour)])
    reported_high = max(round_half_up(v) for v in [*temps, *(value for _, value in six_hour)])
    last_six_hour = max((time for time, _ in six_hour), default=day_start)
    latest = hourly[-1]

    def temp_hours_ago(hours: int) -> float:
        index = bisect_right(times, times[-1] - hours * 3600 + 900) - 1
        return temps[index] if index >= 0 else NAN

    ago = [temps[-1], temp_hours_ago(1), temp_hours_ago(2), temp_hours_ago(3)]
    local_day = datetime.fromtimestamp(day_start, timezone.utc) + timedelta(hours=12)
    features = {
        "reported_high": reported_high,
        "h": (now - day_start) / 3600,
        "doy": local_day.timetuple().tm_yday,
        "T": temps[-1],
        "age": (now - times[-1]) / 60,
        "d": highest - temps[-1],
        "since": (now - times[peak]) / 3600,
        "l1": ago[0] - ago[1],
        "l2": ago[1] - ago[2],
        "l3": ago[2] - ago[3],
        "frac": highest - reported_high,
        "unseen": int(times[peak] > last_six_hour),
        "sixgap": (now - last_six_hour) / 3600,
        "dp": _or_nan(latest.dewpoint_f),
        "wd": _or_nan(latest.wind_direction),
        "ws": _or_nan(latest.wind_speed),
        "cc": _or_nan(latest.cloud),
        "lo": _or_nan(latest.low_cloud),
        "rain": latest.rain,
    }
    features.update(_neighbor_features(now, day_start, neighbors, temps[-1]))
    return features


def _neighbor_features(
    now: float,
    day_start: float,
    neighbors: Sequence[Sequence[Report]],
    station_temp: float,
) -> dict[str, float]:
    features: dict[str, float] = {}
    drops, changes, gaps = [], [], []
    for number, reports in enumerate(neighbors):
        seen = [
            r
            for r in reports
            if r.temp_f is not None and day_start <= r.time <= now - NEIGHBOR_DELAY_SECONDS
        ]
        drop = change = gap = NAN
        if seen and now - seen[-1].time < NEIGHBOR_MAX_AGE_SECONDS:
            temp = seen[-1].temp_f
            hour_ago = bisect_right([r.time for r in seen], seen[-1].time - 3300) - 1
            drop = max(r.temp_f for r in seen) - temp
            change = temp - seen[hour_ago].temp_f if hour_ago >= 0 else NAN
            gap = temp - station_temp
        features |= {f"n{number}_d": drop, f"n{number}_1": change, f"n{number}_t": gap}
        drops.append(drop)
        changes.append(change)
        gaps.append(gap)
    return features | {"navd": _mean(drops), "nav1": _mean(changes), "navt": _mean(gaps)}


def _or_nan(value: float | None) -> float:
    return NAN if value is None else value


def _mean(values: list[float]) -> float:
    known = [value for value in values if value == value]
    return sum(known) / len(known) if known else NAN
