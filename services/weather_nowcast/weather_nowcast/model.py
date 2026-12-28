"""
"high" models, one per city, give the chance that the settled high ends 0, 1, 2... degrees
above the reported high. The "move" model, shared by all cities, predicts how far Kalshi's own
average high will move in the next three hours.
"""

from __future__ import annotations

import gzip
import json
from importlib.resources import files

import lightgbm as lgb
import numpy as np

MAX_RISE = 8


class NowcastModel:
    def __init__(self, high: dict[str, lgb.Booster], move: lgb.Booster, info: dict) -> None:
        self._high = high
        self._move = move
        self.info = info

    @classmethod
    def load(cls) -> NowcastModel:
        folder = files("weather_nowcast") / "trained"

        def booster(name: str) -> lgb.Booster:
            text = gzip.decompress((folder / f"{name}.txt.gz").read_bytes()).decode()
            return lgb.Booster(model_str=text)

        info = json.loads((folder / "info.json").read_text())
        return cls(
            high={city: booster(f"high_{city}") for city in info["cities"]},
            move=booster("move"),
            info=info,
        )

    @property
    def version(self) -> int:
        return self.info["version"]

    def high_probabilities(self, city: str, features: dict[str, float]) -> dict[int, float]:
        """Chance of each settled high. The last one stands for that high or anything above."""
        booster = self._high[city]
        rows = [_row(booster, features | {"k": rise}) for rise in range(MAX_RISE)]
        rises_further = booster.predict(np.array(rows, dtype=float))
        return rise_probabilities(int(features["reported_high"]), rises_further)

    def price_move(
        self,
        features: dict[str, float],
        *,
        model_mean: float,
        market_mean: float,
    ) -> float:
        inputs = features | {
            "mm": model_mean,
            "mk": market_mean,
            "mdiff": model_mean - market_mean,
        }
        return float(self._move.predict(np.array([_row(self._move, inputs)], dtype=float))[0])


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
