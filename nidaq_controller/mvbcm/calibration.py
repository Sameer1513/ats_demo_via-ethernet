"""MV BCM Group Calibration calculations mirrored from calibration.js."""

from __future__ import annotations

import math
from typing import Any

from .live import IPH_CALIBRATION_CHANNELS, OFFSET_CALIBRATION_CHANNELS


CAL_MEAS_TOLERANCE_PCT = 5.0
LOOP_V_FS = 4.752
MV_SEC_GAIN = 10.0
VCTRL_PRI_FS = 150.0
VCTRL_ADC_FS = 3.32464146

MA_REFS = (4.0, 8.0, 12.0, 16.0, 20.0)
MV_REFS = (0.0, 83.25, 166.5, 249.75, 333.0)
V_REFS = (0.0, 37.5, 75.0, 112.5, 150.0)

_SIGNAL_IDS = {**OFFSET_CALIBRATION_CHANNELS, **IPH_CALIBRATION_CHANNELS}
_EMPTY_SIGNAL = {
    "offset_v": 0.0,
    "offset_set": False,
    "gain": 0.0,
    "intercept": 0.0,
    "fit_ok": False,
    "valid": False,
    "points": [],
}


def expected_vadc(kind: str, reference: float) -> float:
    """Return the nominal ADC voltage used by the calibration page."""
    if kind == "ma":
        return (reference - 12.0) * (LOOP_V_FS / 8.0)
    if kind == "mv":
        return (reference / 1000.0) * MV_SEC_GAIN
    if kind == "v":
        return reference * (VCTRL_ADC_FS / VCTRL_PRI_FS)
    raise ValueError(f"Unsupported calibration group kind: {kind!r}")


def measurement_tolerance(kind: str, expected: float) -> float:
    """Return the calibration page's absolute five-percent tolerance."""
    base = abs(expected)
    if base < 1e-6:
        if kind == "ma":
            base = LOOP_V_FS
        elif kind == "mv":
            base = (333.0 / 1000.0) * MV_SEC_GAIN
        elif kind == "v":
            base = VCTRL_ADC_FS
        else:
            base = 1.0
    return base * (CAL_MEAS_TOLERANCE_PCT / 100.0)


def read_live_adc(config: dict, payload: dict, signal: str) -> float:
    """Read one signal using the page's config channel-id indexing."""
    signal = signal.lower()
    expected_id = _SIGNAL_IDS.get(signal)
    if expected_id is None:
        raise ValueError(f"Unsupported calibration signal: {signal}")

    config_channels = config.get("channels")
    if not isinstance(config_channels, list):
        raise ValueError("Board config has no channels list")
    matches = [
        channel for channel in config_channels
        if isinstance(channel, dict)
        and str(channel.get("signal", "")).lower() == signal
    ]
    if len(matches) != 1:
        raise ValueError(f"Board config must contain exactly one {signal} channel")
    try:
        channel_id = int(matches[0]["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Board config has invalid channel id for {signal}") from exc
    if channel_id != expected_id:
        raise ValueError(
            f"Board config maps {signal} to CH{channel_id}; expected CH{expected_id}"
        )

    rms = payload.get("rms")
    if not isinstance(rms, dict):
        raise ValueError("Live payload has no rms object")
    values = rms.get("rms_v")
    channels = rms.get("channels")
    index = channel_id - 1
    if (
        not isinstance(values, list)
        or not isinstance(channels, list)
        or index >= len(values)
        or index >= len(channels)
    ):
        raise ValueError(f"Live ADC is missing {signal} on CH{channel_id}")

    live_channel = channels[index]
    try:
        live_id = int(live_channel.get("id", -1)) if isinstance(live_channel, dict) else -1
    except (TypeError, ValueError):
        live_id = -1
    if (
        not isinstance(live_channel, dict)
        or live_id != channel_id
        or str(live_channel.get("signal", "")).lower() != signal
    ):
        raise ValueError(
            f"Live channel mapping does not match {signal} on CH{channel_id}"
        )
    try:
        value = float(values[index])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Live ADC value for {signal} is not numeric") from exc
    if not math.isfinite(value):
        raise ValueError(f"Live ADC value for {signal} is not finite")
    return value


def capture_point_measurements(
    config: dict, payload: dict, signals: list[str], kind: str, reference: float
) -> list[dict[str, float | int | str]]:
    measurements = []
    for signal in signals:
        measured_v = read_live_adc(config, payload, signal)
        validate_measured_point(kind, reference, measured_v)
        measurements.append({
            "signal": signal,
            "channel_id": _SIGNAL_IDS[signal],
            "measured_v": measured_v,
        })
    return measurements


def new_draft(offset_v: float) -> dict[str, Any]:
    return {
        "offset_v": offset_v,
        "offset_set": True,
        "points": [],
        "gain": 0.0,
        "intercept": 0.0,
        "fit_ok": False,
    }


def validate_measured_point(kind: str, reference: float, measured_v: float) -> None:
    expected = expected_vadc(kind, reference)
    if not math.isfinite(measured_v) or abs(measured_v - expected) > measurement_tolerance(
        kind, expected
    ):
        raise ValueError(
            f"{reference:g} {kind} measurement is outside the MV BCM page's "
            f"±{CAL_MEAS_TOLERANCE_PCT:g}% tolerance"
        )


def upsert_point(
    points: list[dict[str, float]], reference: float, measured_v: float
) -> list[dict[str, float]]:
    """Match calibration.js: replace equal nominals and sort by reference."""
    updated = [dict(point) for point in points]
    for point in updated:
        if point["ref"] == reference:
            point["meas_v"] = measured_v
            return updated
    updated.append({"ref": reference, "meas_v": measured_v})
    updated.sort(key=lambda point: point["ref"])
    return updated


def fit_least_squares(
    points: list[dict[str, float]], offset_v: float, offset_set: bool
) -> dict[str, Any]:
    """Mirror calibration.js fitLeastSquares with its summation order."""
    count = len(points)
    offset = offset_v if offset_set else 0.0
    if count < 2:
        return {"ok": False, "gain": 0.0, "intercept": 0.0}

    sum_x = sum_y = sum_xx = sum_xy = 0.0
    for point in points:
        x = point["meas_v"] - offset
        y = point["ref"]
        if not math.isfinite(x) or not math.isfinite(y):
            return {"ok": False, "gain": 0.0, "intercept": 0.0}
        sum_x += x
        sum_y += y
        sum_xx += x * x
        sum_xy += x * y

    mean_x = sum_x / count
    mean_y = sum_y / count
    variance_x = sum_xx - count * mean_x * mean_x
    covariance_xy = sum_xy - count * mean_x * mean_y
    if abs(variance_x) < 1e-18:
        return {"ok": False, "gain": 0.0, "intercept": 0.0}
    gain = covariance_xy / variance_x
    intercept = mean_y - gain * mean_x
    if (
        not math.isfinite(gain)
        or not math.isfinite(intercept)
        or abs(gain) < 1e-18
    ):
        return {"ok": False, "gain": 0.0, "intercept": 0.0}
    return {"ok": True, "gain": gain, "intercept": intercept}


def process_point(
    drafts: dict[str, dict[str, Any]],
    signals: list[str],
    reference: float,
    measurements: list[dict[str, float | int | str]],
) -> None:
    """Store one validated group point and recompute each signal's fit."""
    by_signal = {str(item["signal"]).lower(): float(item["measured_v"]) for item in measurements}
    if set(by_signal) != set(signals):
        raise ValueError("Point measurements do not match the selected calibration signals")
    for signal in signals:
        draft = drafts[signal]
        draft["points"] = upsert_point(draft["points"], reference, by_signal[signal])
        fit = fit_least_squares(
            draft["points"], draft["offset_v"], draft["offset_set"]
        )
        draft["gain"] = fit["gain"] if fit["ok"] else 0.0
        draft["intercept"] = fit["intercept"] if fit["ok"] else 0.0
        draft["fit_ok"] = fit["ok"]


def empty_calibration() -> dict[str, Any]:
    return {
        "version": 0,
        **{
            signal: {
                **_EMPTY_SIGNAL,
                "points": [],
            }
            for signal in ("tc1", "tc2", "cc", "imtr", "iph", "vctrl")
        },
    }


def build_calibration_payload(
    current_calibration: dict,
    signals: list[str],
    drafts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Mirror calibration.js doApply and preserve all other signal entries."""
    if isinstance(current_calibration.get("calibration"), dict):
        current_calibration = current_calibration["calibration"]
    calibration = empty_calibration()
    calibration.update(current_calibration)
    for signal in ("tc1", "tc2", "cc", "imtr", "iph", "vctrl"):
        if not calibration.get(signal):
            calibration[signal] = empty_calibration()[signal]

    try:
        version = float(calibration.get("version") or 0)
    except (TypeError, ValueError):
        version = 0.0
    if not math.isfinite(version):
        version = 0.0
    version += 1
    calibration["version"] = int(version) if version.is_integer() else version

    for signal in signals:
        draft = drafts[signal]
        if not draft.get("fit_ok"):
            raise ValueError(f"{signal} does not have a valid calibration fit")
        calibration[signal] = {
            "offset_v": float(draft["offset_v"]),
            "offset_set": bool(draft["offset_set"]),
            "gain": float(draft["gain"]),
            "intercept": float(draft["intercept"]),
            "fit_ok": True,
            "valid": True,
            "points": [
                {"ref": float(point["ref"]), "meas_v": float(point["meas_v"])}
                for point in draft["points"]
            ],
        }
    return calibration
