"""Lyra's BTC perps model (lyra-perps-math-1), ported line for line from lyra-core.

The model is a shared ridge/Huber regression on twelve hourly features that
forecasts the BTC return over four hours, entered one hour after the decision.
The coefficients are the preserved artifact in ``artifacts/model.json``. Nothing
here fits or changes them. ``tests/test_perps.py`` checks this port against the
original TypeScript on the same candles.

Lyra's own historical screen failed this model (see ``assessment-summary.json``).
The desk therefore treats every forecast as paper evidence, never as an edge.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

HOUR = 3_600_000
ARTIFACTS = Path(__file__).with_name("artifacts")
MODEL_SHA256 = "7c0bb440bee3c5a643792878acfd7aed26c6baad7d053cd855f50740b91555f8"
ASSESSMENT_SHA256 = "af5af5515b7b8e85f341f70afa9a0c70521885f820b72568387261d9c2c8e206"

LOOKBACK_BARS = 72
ENTRY_DELAY_BARS = 1
HOLDING_BARS = 4
CADENCE_MS = (ENTRY_DELAY_BARS + HOLDING_BARS) * HOUR
UNCERTAINTY_MULTIPLIER = 1.645
SUPPORT_STANDARD_DEVIATIONS = 6

FEATURE_NAMES = (
    "momentum_1h", "momentum_4h", "momentum_24h", "momentum_72h",
    "deviation_24h", "trend_efficiency_24h", "volatility_ratio",
    "return_autocorrelation", "downside_variance_share", "range_to_volatility",
    "relative_volume", "btc_relative_momentum_4h",
)


class ModelError(ValueError):
    pass


def need(condition, message: str):
    if not condition:
        raise ModelError(message)


# The helpers keep JavaScript's left-to-right summation so results match exactly.
def total(values) -> float:
    result = 0.0
    for value in values:
        result += value
    return result


def mean(values) -> float:
    values = list(values)
    need(values, "empty mean")
    return total(values) / len(values)


def variance(values) -> float:
    values = list(values)
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return total((x - m) ** 2 for x in values) / (len(values) - 1)


def dot(a, b) -> float:
    a, b = list(a), list(b)
    need(len(a) == len(b), "vector dimension mismatch")
    value = total(x * y for x, y in zip(a, b))
    need(math.isfinite(value), "dot product: non-finite number")
    return value


def quadratic(x, matrix) -> float:
    return dot(x, [dot(row, x) for row in matrix])


def ewma_variance(returns, half_life: float = 12) -> float:
    need(len(returns) >= 2, "insufficient volatility observations")
    decay = math.exp(math.log(0.5) / half_life)
    value = returns[0] ** 2
    for r in returns[1:]:
        value = decay * value + (1 - decay) * r * r
    return max(value, 1e-10)


def point_at(candles: list[dict]) -> dict:
    """Features at the close of the last of 73 consecutive completed hourly BTC candles.

    Each candle is ``{"t": open_ms, "o", "h", "l", "c", "v"}`` with numeric strings
    or numbers. BTC is its own reference asset, as in Lyra's BTC agent.
    """
    need(len(candles) == LOOKBACK_BARS + 1, "COMPLETE_BTC_PREFIX_REQUIRED")
    for previous, current in zip(candles, candles[1:]):
        need(current["t"] - previous["t"] == HOUR, "GAPPED_HOURLY_PREFIX")
    prices = [float(c["c"]) for c in candles]
    need(all(p > 0 for p in prices), "INVALID_CANDLE_AMOUNT")
    logs = [math.log(p) for p in prices]
    returns = [logs[i + 1] - logs[i] for i in range(len(logs) - 1)]
    v = ewma_variance(returns)
    sigma = math.sqrt(v)

    def momentum(n: int) -> float:
        return (logs[-1] - logs[len(logs) - 1 - n]) / (sigma * math.sqrt(n))

    last24 = returns[-24:]
    slow_var = max(variance(returns), 1e-10)
    last = candles[-1]
    btc_now, btc_before = candles[-1], candles[-5]
    lagged, following = returns[:-1], returns[1:]
    a, b = mean(lagged), mean(following)
    denominator = math.sqrt(total((r - a) ** 2 for r in lagged)
                            * total((r - b) ** 2 for r in following))
    volume_baseline = mean(math.log1p(float(c["v"])) for c in candles[-25:-1])
    features = [
        momentum(1), momentum(4), momentum(24), momentum(72),
        (logs[-1] - mean(logs[-24:])) / (sigma * math.sqrt(24)),
        total(last24) / max(total(abs(r) for r in last24), 1e-10),
        math.log(v / slow_var),
        dot([r - a for r in lagged], [r - b for r in following]) / denominator
        if denominator > 0 else 0.0,
        total(r * r if r < 0 else 0.0 for r in last24)
        / max(total(r * r for r in last24), 1e-10) - 0.5,
        math.log(float(last["h"]) / float(last["l"])) / sigma,
        math.log1p(float(last["v"])) - volume_baseline,
        (logs[-1] - logs[len(logs) - 5]
         - math.log(float(btc_now["c"]) / float(btc_before["c"]))) / (sigma * 2),
    ]
    need(all(math.isfinite(x) for x in features), "BTC: non-finite feature")
    return {"asset": "BTC", "at": last["t"] + HOUR, "price": prices[-1],
            "scale": sigma * math.sqrt(HOLDING_BARS), "features": features,
            "returns": returns}


def _design(features, centers, scales) -> list[float]:
    need(len(features) == len(centers) == len(scales), "feature dimension mismatch")
    return [1.0] + [(x - c) / s if s > 0 else 0.0
                    for x, c, s in zip(features, centers, scales)]


def _supported(point: dict, model: dict) -> bool:
    centers, scales = model["centers"], model["scales"]
    if len(point["features"]) != len(centers):
        return False
    for x, c, s in zip(point["features"], centers, scales):
        if not math.isfinite(x):
            return False
        if s > 0:
            if abs((x - c) / s) > SUPPORT_STANDARD_DEVIATIONS:
                return False
        elif abs(x - c) >= 1e-10:
            return False
    return True


def predict(model: dict, point: dict) -> dict:
    need(point["at"] >= model["calibratedThrough"], "forecast before model's calibration cutoff")
    need(point["scale"] > 0 and math.isfinite(point["scale"]), "invalid forecast volatility scale")
    x = _design(point["features"], model["centers"], model["scales"])
    location = dot(x, model["coefficients"]) + model["calibrationBias"]
    se = math.sqrt(max(0.0, quadratic(x, model["coefficientCovariance"]))
                   + model["calibrationBiasVariance"])
    supported = _supported(point, model)
    residuals = model["residuals"]
    return {
        "asset": point["asset"], "at": point["at"],
        "expectedReturn": location * point["scale"],
        "meanStandardError": se * point["scale"],
        "predictiveSigma": model["residualSigma"] * point["scale"],
        "empiricalPositiveFraction":
            (1 + sum(1 for r in residuals if r + location > 0)) / (len(residuals) + 2),
        "supported": supported,
        "refusal": None if supported else "OUTSIDE_TRAINING_SUPPORT",
    }


def _artifact(name: str, expected: str) -> dict:
    raw = (ARTIFACTS / name).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    need(digest == expected, f"{name}: preserved artifact changed")
    return json.loads(raw)


def load_model() -> dict:
    model = _artifact("model.json", MODEL_SHA256)
    need(model.get("schema") == "lyra-perps-model-v1"
         and list(model.get("featureNames") or []) == list(FEATURE_NAMES), "unexpected model")
    return model


def load_assessment() -> dict:
    summary = _artifact("assessment-summary.json", ASSESSMENT_SHA256)
    failed = [name for name, passed in (summary.get("gates") or {}).items() if passed is False]
    score = summary.get("forecastScore") or {}
    return {"status": summary.get("status"), "failed_gates": failed,
            "direction_accuracy": score.get("directionAccuracy"),
            "relative_mse_improvement": score.get("relativeMseImprovement"),
            "holdout_scored": score.get("scored"),
            "qualified": summary.get("status") == "HISTORICAL_SCREEN_PASSED_PAPER_CANDIDATE_ONLY"}
