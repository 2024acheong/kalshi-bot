"""
Two LightGBM models per city.

"high" gives the chance that the settled high ends 0, 1, 2... degrees above the reported
high. "move" predicts how far Kalshi's own average high will move in the next hour.
"""

from __future__ import annotations

import gzip
import json
from importlib.resources import files

import lightgbm as lgb
import numpy as np

MAX_RISE = 8
MODEL_NAMES = ("high", "move")


class NowcastModel:
    def __init__(self, boosters: dict[str, dict[str, lgb.Booster]], info: dict) -> None:
        self._boosters = boosters
        self.info = info

    @classmethod
    def load(cls) -> NowcastModel:
        folder = files("weather_nowcast") / "trained"
        info = json.loads((folder / "info.json").read_text())
        return cls(
            {
                city: {
                    name: lgb.Booster(
                        model_str=gzip.decompress(
                            (folder / f"{city}_{name}.txt.gz").read_bytes()
                        ).decode()
                    )
                    for name in MODEL_NAMES
                }
                for city in info["cities"]
            },
            info,
        )

    @property
    def version(self) -> int:
        return self.info["version"]

    def high_probabilities(self, city: str, features: dict[str, float]) -> dict[int, float]:
        """Chance of each settled high. The last one stands for that high or anything above."""
        booster = self._boosters[city]["high"]
        rows = [_row(booster, features | {"k": rise}) for rise in range(MAX_RISE)]
        rises_further = booster.predict(np.array(rows, dtype=float))
        return rise_probabilities(int(features["reported_high"]), rises_further)

    def price_move(
        self,
        city: str,
        features: dict[str, float],
        *,
        model_mean: float,
        market_mean: float,
    ) -> float:
        booster = self._boosters[city]["move"]
        inputs = features | {
            "mm": model_mean,
            "mk": market_mean,
            "mdiff": model_mean - market_mean,
        }
        return float(booster.predict(np.array([_row(booster, inputs)], dtype=float))[0])


def rise_probabilities(reported_high: int, rises_further: np.ndarray) -> dict[int, float]:
    probabilities = {}
    remaining = 1.0
    for rise, chance in enumerate(rises_further):
        probabilities[reported_high + rise] = remaining * (1 - chance)
        remaining *= chance
    probabilities[reported_high + len(rises_further)] = remaining
    return probabilities


def _row(booster: lgb.Booster, inputs: dict[str, float]) -> list[float]:
    return [inputs[name] for name in booster.feature_name()]
