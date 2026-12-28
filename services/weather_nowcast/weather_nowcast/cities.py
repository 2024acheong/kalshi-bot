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
    City("AUS", "KXHIGHAUS", "KAUS", ("KATT", "KEDC", "KHYI", "KRYW"), -6),
    City("PHL", "KXHIGHPHIL", "KPHL", ("KLOM", "KPNE", "KVAY", "KILG"), -5),
    City("DEN", "KXHIGHDEN", "KDEN", ("KCFO", "KBKF", "KAPA", "KEIK", "KBJC"), -7),
    City("ATL", "KXHIGHTATL", "KATL", ("KFTY", "KPDK", "KFFC", "KMGE", "KRYY", "KCCO"), -5),
    City("BOS", "KXHIGHTBOS", "KBOS", ("KOWD", "KBVY", "KBED", "KLWM"), -5),
    City("DAL", "KXHIGHTDAL", "KDFW", ("KDAL", "KADS", "KGPM", "KGKY", "KRBD", "KAFW"), -6),
    City("DC", "KXHIGHTDC", "KDCA", ("KADW", "KCGS", "KDAA", "KIAD", "KGAI", "KHEF"), -5),
    City("HOU", "KXHIGHTHOU", "KHOU", ("KEFD", "KMCJ", "KLVJ", "KAXH", "KSGR", "KIAH"), -6),
    City("LV", "KXHIGHTLV", "KLAS", ("KHND", "KVGT", "KLSV", "KBVU"), -8),
    City("MIN", "KXHIGHTMIN", "KMSP", ("KSTP", "KSGS", "KFCM", "KMIC", "KLVN", "KANE"), -6),
    City("NOLA", "KXHIGHTNOLA", "KMSY", ("KNEW", "KNBG"), -6),
    City("OKC", "KXHIGHTOKC", "KOKC", ("KPWA", "KOUN", "KTIK", "KRCE", "KRQO"), -6),
    City("PHX", "KXHIGHTPHX", "KPHX", ("KSDL", "KCHD", "KFFZ", "KGEU", "KDVT", "KIWA"), -7),
    City("SATX", "KXHIGHTSATX", "KSAT", ("KSKF", "KRND", "KSSF", "KBAZ"), -6),
    City("SEA", "KXHIGHTSEA", "KSEA", ("KRNT", "KBFI", "KTIW", "KPWT", "KTCM", "KPLU"), -8),
    City("SFO", "KXHIGHTSFO", "KSFO", ("KSQL", "KOAK", "KHAF", "KHWD", "KPAO", "KNUQ"), -8),
)
