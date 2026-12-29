"""Airport weather reports (METAR and SPECI), parsed the same way for training and live use."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

KNOT_IN_METERS_PER_SECOND = 0.514444
VARIABLE_WIND_DIRECTION = 999.0
LOW_CLOUD_HUNDREDS_OF_FEET = 65
CLOUD_EIGHTHS = {"FEW": 2, "SCT": 4, "BKN": 7, "OVC": 8, "VV": 8}

_TENTHS = re.compile(r"\bT([01])(\d{3})([01])(\d{3})\b")
_WHOLE = re.compile(r"\s(M?\d{2})/(M?\d{2})?(?=\s|$)")
_SIX_HOUR_MAX = re.compile(r"\s1([01])(\d{3})(?=\s|$)")
_CLOUD = re.compile(r"\b(CLR|SKC|FEW|SCT|BKN|OVC|VV)(\d{3})?")
_WIND = re.compile(r"\b(\d{3}|VRB)(\d{2,3})(?:G\d{2,3})?KT\b")
_PRECIPITATION = re.compile(r"\b[-+]?(TS|SH)?RA\b|\bSN\b|DZ")


@dataclass(frozen=True)
class Report:
    time: float
    temp_f: float | None
    six_hour_max_f: float | None = None
    dewpoint_f: float | None = None
    wind_direction: float | None = None
    wind_speed: float | None = None
    cloud: int | None = None
    low_cloud: int | None = None
    rain: int = 0


def to_fahrenheit(celsius: float) -> float:
    return celsius * 1.8 + 32


def round_half_up(value: float) -> int:
    return math.floor(value + 0.5 + 1e-6)


def _signed_tenths(sign: str, digits: str) -> float:
    return (-1 if sign == "1" else 1) * int(digits) / 10


def _whole_degrees(text: str) -> float:
    return float(text.replace("M", "-"))


def parse_report(time: float, raw: str) -> Report:
    # Archived reports end with "=".
    body, _, remarks = raw.rstrip("= \r\n").partition("RMK")
    temp = dewpoint = None
    if tenths := _TENTHS.search(remarks):
        temp = _signed_tenths(tenths[1], tenths[2])
        dewpoint = _signed_tenths(tenths[3], tenths[4])
    elif whole := _WHOLE.search(body):
        temp = _whole_degrees(whole[1])
        dewpoint = _whole_degrees(whole[2]) if whole[2] else None

    six_hour_max = _SIX_HOUR_MAX.search(remarks)
    direction = speed = None
    if wind := _WIND.search(body):
        direction = VARIABLE_WIND_DIRECTION if wind[1] == "VRB" else float(wind[1])
        speed = round(int(wind[2]) * KNOT_IN_METERS_PER_SECOND, 1)

    layers = _CLOUD.findall(body)
    cloud = low_cloud = None
    if layers:
        cloud = max(CLOUD_EIGHTHS.get(amount, 0) for amount, _ in layers)
        low_cloud = max(
            (
                CLOUD_EIGHTHS.get(amount, 0)
                for amount, height in layers
                if height and int(height) <= LOW_CLOUD_HUNDREDS_OF_FEET
            ),
            default=0,
        )

    return Report(
        time=time,
        temp_f=None if temp is None else to_fahrenheit(temp),
        six_hour_max_f=(
            to_fahrenheit(_signed_tenths(six_hour_max[1], six_hour_max[2]))
            if six_hour_max
            else None
        ),
        dewpoint_f=None if dewpoint is None else to_fahrenheit(dewpoint),
        wind_direction=direction,
        wind_speed=speed,
        cloud=cloud,
        low_cloud=low_cloud,
        rain=int(bool(_PRECIPITATION.search(body))),
    )
