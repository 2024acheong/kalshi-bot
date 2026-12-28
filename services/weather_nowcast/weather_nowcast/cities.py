from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

DAY_SECONDS = 86400


@dataclass(frozen=True)
class City:
    code: str
    series: str
    station: str
    # The order matters: the models were trained with these as numbered inputs.
    neighbors: tuple[str, ...]
    # Kalshi's day runs midnight to midnight in standard time, also in summer.
    utc_offset_hours: int

    def day_at(self, timestamp: float) -> date:
        return self._local(timestamp).date()

    def day_start(self, day: date) -> float:
        midnight = datetime.combine(day, time(), tzinfo=timezone.utc)
        return midnight.timestamp() - self.utc_offset_hours * 3600

    def event_ticker(self, day: date) -> str:
        return f"{self.series}-{day:%y%b%d}".upper()

    def _local(self, timestamp: float) -> datetime:
        return datetime.fromtimestamp(timestamp, timezone.utc) + timedelta(
            hours=self.utc_offset_hours
        )


CITIES = (
    City("LAX", "KXHIGHLAX", "KLAX", ("KSMO", "KHHR", "KTOA", "KLGB", "KBUR", "KSNA"), -8),
    City("MDW", "KXHIGHCHI", "KMDW", ("KORD", "KPWK", "KLOT", "KGYY", "KDPA"), -6),
    City("MIA", "KXHIGHMIA", "KMIA", ("KOPF", "KFLL", "KTMB", "KHWO", "KFXE"), -5),
)
