"""
Downloads what train.py needs into a folder: airport reports and Kalshi quotes.

    python training/download.py data --quotes-from 2025-01-02 --quotes-to 2026-12-22

Files that already exist are kept, so an interrupted download can be continued.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from weather_nowcast.cities import CITIES, City

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
ARCHIVE = "https://noaa-ghcnh-pds.s3.amazonaws.com/hourly"
FIRST_YEAR = 2023
# Before late 2024 the same markets had tickers without "KX".
OLD_SERIES_PREFIX = "KX"
QUOTES_START_HOUR = 9
# Kalshi allows far fewer than this if several downloads run at once.
QUOTE_WORKERS = 6


def get(client: httpx.Client, url: str, **params) -> httpx.Response:
    for attempt in range(60):
        try:
            response = client.get(url, params=params or None)
        except httpx.TransportError:
            time.sleep(2)
            continue
        if response.status_code == 429 or response.status_code >= 500:
            time.sleep(min(0.5 + attempt * 0.3, 5))
            continue
        return response
    raise RuntimeError(f"No answer from {url}")


def station_ids(client: httpx.Client) -> dict[str, str]:
    text = get(client, f"{ARCHIVE}/doc/ghcnh-station-list.csv").text
    ids = {
        row["ICAO"]: row["GHCN_ID"]
        for row in csv.DictReader(io.StringIO(text))
        if row["GHCN_ID"].startswith("USW") and row["ICAO"]
    }
    return ids


def download_reports(
    client: httpx.Client, station: str, ghcn_id: str, year: int, out: Path
) -> None:
    """Saves one JSON line per METAR or SPECI: timestamp and raw text."""
    if out.exists() and year < date.today().year:
        return
    url = f"{ARCHIVE}/access/by-year/{year}/psv/GHCNh_{ghcn_id}_{year}.psv"
    response = get(client, url)
    if response.status_code == 404:
        print(f"No archive for {station} in {year}")
        return
    response.raise_for_status()
    # Not splitlines(), which also splits at control characters inside a few remarks.
    lines = response.text.rstrip("\n").split("\n")
    header = lines[0].split("|")
    column = {name: index for index, name in enumerate(header)}
    kept = {}
    for line in lines[1:]:
        fields = line.split("|")
        if fields[column["REM_Report_Type"]] not in ("FM15", "FM16"):
            continue
        observed = datetime.fromisoformat(fields[column["DATE"]]).replace(tzinfo=timezone.utc)
        kept[observed.timestamp()] = fields[column["REM"]]
    temporary = out.with_suffix(".tmp")
    temporary.write_text("".join(json.dumps(row) + "\n" for row in sorted(kept.items())))
    temporary.rename(out)
    print(f"{station} {year}: {len(kept)} reports")


def settled_markets(client: httpx.Client, series: str) -> dict[str, dict]:
    markets = {}
    for path, extra in (("/historical/markets", {}), ("/markets", {"status": "settled"})):
        cursor = ""
        while True:
            params = {"series_ticker": series, "limit": 1000, **extra}
            page = get(client, KALSHI + path, **params, **({"cursor": cursor} if cursor else {}))
            page.raise_for_status()
            body = page.json()
            # Markets around the archive cutoff are listed in both places.
            markets.update(
                {market["ticker"]: market | {"path": path} for market in body["markets"]}
            )
            cursor = body.get("cursor")
            if not cursor:
                break
    return markets


def settled_high(market: dict) -> float | None:
    """A few old markets have an explanation or "No" here instead of a temperature."""
    try:
        return float(market.get("expiration_value") or "")
    except ValueError:
        return None


def download_settled_highs(client: httpx.Client, city: City, out: Path) -> None:
    highs = {}
    for series in (city.series.removeprefix(OLD_SERIES_PREFIX), city.series):
        for market in settled_markets(client, series).values():
            high = settled_high(market)
            if high is not None:
                highs[market["event_ticker"].split("-")[1]] = high
    out.write_text(json.dumps(highs))
    print(f"{city.code}: {len(highs)} settled highs")


def minute_quotes(client: httpx.Client, market: dict, day_start: float) -> list[list[float]]:
    """[minute end, YES bid, YES ask], only when a quote changed."""
    params = {
        "start_ts": int(day_start + QUOTES_START_HOUR * 3600),
        "end_ts": int(day_start + 86400),
        "period_interval": 1,
    }
    ticker = market["ticker"]
    if market["path"] == "/historical/markets":
        response = get(client, f"{KALSHI}/historical/markets/{ticker}/candlesticks", **params)
        response.raise_for_status()
        candles = response.json()["candlesticks"]
    else:
        response = get(client, f"{KALSHI}/markets/candlesticks", market_tickers=ticker, **params)
        response.raise_for_status()
        found = response.json()["markets"]
        candles = found[0]["candlesticks"] if found else []

    quotes: list[list[float]] = []
    for candle in candles:
        bid, ask = (
            candle[side].get("close_dollars", candle[side].get("close"))
            for side in ("yes_bid", "yes_ask")
        )
        if bid is None or ask is None:
            continue
        if not quotes or quotes[-1][1:] != [float(bid), float(ask)]:
            quotes.append([candle["end_period_ts"], float(bid), float(ask)])
    return quotes


def download_quotes(client: httpx.Client, city: City, days: list[date], out: Path) -> None:
    done = set()
    if out.exists():
        done = {json.loads(line)["ticker"] for line in out.open()}
    day_of_event = {city.event_ticker(day): day for day in days}
    todo = [
        market
        for market in settled_markets(client, city.series).values()
        if market["event_ticker"] in day_of_event
        and market["ticker"] not in done
        and market.get("strike_type")
        and market["result"] in ("yes", "no")
    ]
    print(f"{city.code}: {len(todo)} markets to download")

    def fetch(market: dict) -> dict:
        day = day_of_event[market["event_ticker"]]
        return {
            "ticker": market["ticker"],
            "day": day.isoformat(),
            "strike_type": market["strike_type"],
            "floor_strike": market.get("floor_strike"),
            "cap_strike": market.get("cap_strike"),
            "result": market["result"],
            "quotes": minute_quotes(client, market, city.day_start(day)),
        }

    with ThreadPoolExecutor(QUOTE_WORKERS) as pool, out.open("a") as file:
        for row in pool.map(fetch, todo):
            file.write(json.dumps(row) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--quotes-from", type=date.fromisoformat, required=True)
    parser.add_argument("--quotes-to", type=date.fromisoformat, required=True)
    parser.add_argument(
        "--every", type=int, default=1, metavar="N", help="only every Nth day, to save time"
    )
    args = parser.parse_args()
    days = [
        date.fromordinal(number)
        for number in range(args.quotes_from.toordinal(), args.quotes_to.toordinal() + 1)
        if number % args.every == 0
    ]
    args.folder.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=120) as client:
        ids = station_ids(client)
        for city in CITIES:
            for station in (city.station, *city.neighbors):
                for year in range(FIRST_YEAR, args.quotes_to.year + 1):
                    out = args.folder / f"reports_{station}_{year}.jsonl"
                    download_reports(client, station, ids[station], year, out)
            download_settled_highs(client, city, args.folder / f"highs_{city.code}.json")
            quotes = args.folder / f"quotes_{city.code}.jsonl"
            download_quotes(client, city, days, quotes)


if __name__ == "__main__":
    main()
