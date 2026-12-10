"""Read the board live API and pick the engineering field for a DUT unit."""

from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

_BOARD_API_LOCK = threading.RLock()
_CALIBRATION_PUT_RETRY_DELAYS = (0.5, 1.0, 2.0)

# DUT unit text from the sheet, compared after collapsing whitespace
# and upper-casing. More units are more entries, not a new reader.
DUT_FIELD = {
    "A": "rms_eng",
    "A RMS": "rms_eng",
    "A PEAK": "peak_eng",
}

OFFSET_CALIBRATION_CHANNELS = {
    "tc1": 1,
    "tc2": 2,
    "cc": 3,
    "imtr": 5,
}
IPH_CALIBRATION_CHANNELS = {"iph": 4}


class LiveError(Exception):
    """The live payload cannot be scored."""


def fetch_config(board: str, timeout: float = 5.0) -> dict:
    """GET ``{board}/api/config`` and require a channel configuration."""
    url = board.rstrip("/") + "/api/config"
    request = urllib.request.Request(url, method="GET")
    try:
        with _BOARD_API_LOCK:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise LiveError(f"GET {url} failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LiveError(f"GET {url} returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("channels"), list):
        raise LiveError(f"GET {url} did not return configured channels")
    return payload


def fetch_calibration(board: str, timeout: float = 5.0) -> dict:
    """GET ``{board}/api/calibration`` without changing board calibration."""
    url = board.rstrip("/") + "/api/calibration"
    request = urllib.request.Request(url, method="GET")
    try:
        with _BOARD_API_LOCK:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise LiveError(f"GET {url} failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LiveError(f"GET {url} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise LiveError(f"GET {url} did not return an object")
    calibration = payload.get("calibration")
    return calibration if isinstance(calibration, dict) else payload


def _calibration_value_matches(
    expected,
    actual,
    path: str,
    recalculated_coefficient_paths: frozenset[str] = frozenset(),
) -> str | None:
    if path == "calibration.applied_at":
        if not isinstance(actual, str):
            return path
        try:
            datetime.fromisoformat(actual.replace("Z", "+00:00"))
        except ValueError:
            return path
        return None
    if path in recalculated_coefficient_paths:
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return path
        try:
            return None if math.isfinite(float(actual)) else path
        except OverflowError:
            return path
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return path
        for key, value in expected.items():
            if key not in actual:
                return f"{path}.{key}"
            mismatch = _calibration_value_matches(
                value,
                actual[key],
                f"{path}.{key}",
                recalculated_coefficient_paths,
            )
            if mismatch:
                return mismatch
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return path
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
            mismatch = _calibration_value_matches(
                expected_item,
                actual_item,
                f"{path}[{index}]",
                recalculated_coefficient_paths,
            )
            if mismatch:
                return mismatch
        return None
    if isinstance(expected, bool):
        return None if actual is expected else path
    if isinstance(expected, (int, float)):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return path
        return (
            None
            if math.isclose(float(expected), float(actual), rel_tol=1e-12, abs_tol=1e-12)
            else path
        )
    return None if expected == actual else path


def _calibration_readback_mismatch(calibration: dict, applied: dict) -> str | None:
    recalculated_paths = frozenset(
        f"calibration.{signal}.{field}"
        for signal in ("tc1", "tc2", "cc", "imtr", "iph", "vctrl")
        if isinstance(calibration.get(signal), dict)
        and calibration[signal].get("valid") is True
        and calibration[signal].get("fit_ok") is True
        for field in ("gain", "intercept")
    )
    return _calibration_value_matches(
        calibration, applied, "calibration", recalculated_paths
    )


def _recover_ambiguous_calibration_put(
    board: str,
    calibration: dict,
    timeout: float,
    failure: str,
) -> dict:
    try:
        applied = fetch_calibration(board, timeout=timeout)
    except LiveError as exc:
        raise LiveError(f"{failure}; saved-state GET verification failed: {exc}") from exc
    mismatch = _calibration_readback_mismatch(calibration, applied)
    if mismatch:
        raise LiveError(f"{failure}; saved-state readback mismatch at {mismatch}")
    return applied


def put_calibration(
    board: str,
    calibration: dict,
    timeout: float = 10.0,
) -> dict:
    """PUT a complete calibration document and verify its persisted readback."""
    with _BOARD_API_LOCK:
        return _put_calibration_locked(board, calibration, timeout)


def _put_calibration_locked(
    board: str,
    calibration: dict,
    timeout: float,
) -> dict:
    url = board.rstrip("/") + "/api/calibration"
    try:
        body = json.dumps(calibration, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise LiveError(f"Calibration payload is not valid JSON: {exc}") from exc

    first_transport_failure = None
    for attempt in range(len(_CALIBRATION_PUT_RETRY_DELAYS) + 1):
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
            method="PUT",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response_body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except OSError as body_error:
                if exc.code != 411:
                    return _recover_ambiguous_calibration_put(
                        board,
                        calibration,
                        timeout,
                        f"PUT {url} returned HTTP {exc.code}, but its response body "
                        f"connection was interrupted: {body_error}",
                    )
                detail = f"response body connection was interrupted: {body_error}"
            if exc.code == 411:
                failure = f"PUT {url} failed with HTTP 411: {detail}"
                try:
                    applied = fetch_calibration(board, timeout=timeout)
                except LiveError as readback_error:
                    raise LiveError(
                        f"{failure}; saved-state GET verification failed: {readback_error}"
                    ) from exc
                mismatch = _calibration_readback_mismatch(calibration, applied)
                if not mismatch:
                    return applied
                failure = f"{failure}; saved-state readback mismatch at {mismatch}"
                if attempt < len(_CALIBRATION_PUT_RETRY_DELAYS):
                    if first_transport_failure is None:
                        first_transport_failure = failure
                    time.sleep(_CALIBRATION_PUT_RETRY_DELAYS[attempt])
                    continue
                previous_failure = first_transport_failure or "The initial PUT was rejected"
                raise LiveError(
                    f"{previous_failure}; retries failed: {failure}"
                ) from exc
            raise LiveError(f"PUT {url} failed with HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            failure = f"PUT {url} connection failed: {exc}"
            try:
                applied = fetch_calibration(board, timeout=timeout)
            except LiveError as readback_error:
                raise LiveError(
                    f"{failure}; saved-state GET verification failed: {readback_error}"
                ) from exc
            mismatch = _calibration_readback_mismatch(calibration, applied)
            if not mismatch:
                return applied

            failure = f"{failure}; saved-state readback mismatch at {mismatch}"
            if attempt < len(_CALIBRATION_PUT_RETRY_DELAYS):
                if first_transport_failure is None:
                    first_transport_failure = failure
                time.sleep(_CALIBRATION_PUT_RETRY_DELAYS[attempt])
                continue
            raise LiveError(
                f"{first_transport_failure}; retries failed: {failure}"
            ) from exc

        try:
            result = json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise LiveError(f"PUT {url} returned invalid JSON") from exc
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise LiveError(f"PUT {url} was not acknowledged: {result!r}")

        applied = fetch_calibration(board, timeout=timeout)
        mismatch = _calibration_readback_mismatch(calibration, applied)
        if mismatch:
            raise LiveError(
                f"GET {board.rstrip('/')}/api/calibration readback mismatch at {mismatch}"
            )
        return applied
    raise LiveError(f"PUT {url} exhausted its retry limit")


def fetch_live(board: str, timeout: float = 5.0) -> dict:
    """GET ``{board}/api/live`` and require ``ok`` true."""
    url = board.rstrip("/") + "/api/live"
    request = urllib.request.Request(url, method="GET")
    try:
        with _BOARD_API_LOCK:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise LiveError(f"GET {url} failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LiveError(f"GET {url} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise LiveError(f"GET {url} did not return an object")
    if payload.get("ok") is not True:
        raise LiveError(f"live ok is not true: {payload.get('ok')!r}")
    return payload


def validate_offset_signals_selectable(calibration: dict) -> None:
    """Match the calibration page's corrupt/applied-signal selection guards."""
    if calibration.get("corrupt"):
        raise LiveError("board calibration is corrupt; clear it before offset capture")
    for signal in OFFSET_CALIBRATION_CHANNELS:
        entry = calibration.get(signal)
        if not isinstance(entry, dict):
            continue
        points = entry.get("points")
        if entry.get("valid") and isinstance(points, list) and len(points) >= 2:
            raise LiveError(
                f"{signal} is already calibrated and cannot be selected on the board"
            )


def plan_automatic_calibration(calibration: dict) -> str:
    """Choose whether to run the current-loop group before the remaining IPH group."""
    if calibration.get("corrupt"):
        raise LiveError("board calibration is corrupt; clear it before calibration")

    def is_applied(signal: str) -> bool:
        entry = calibration.get(signal)
        return (
            isinstance(entry, dict)
            and bool(entry.get("valid"))
            and isinstance(entry.get("points"), list)
            and len(entry["points"]) >= 2
        )

    current_applied = [is_applied(signal) for signal in OFFSET_CALIBRATION_CHANNELS]
    if any(current_applied) and not all(current_applied):
        raise LiveError(
            "TC1, TC2, CC, and IMTR are only partially calibrated; "
            "complete or clear that group before starting automatic calibration"
        )
    if is_applied("iph"):
        raise LiveError("iph is already calibrated and cannot be selected on the board")
    return "iph_only" if all(current_applied) else "current_then_iph"


def validate_offset_config(config: dict) -> dict[str, int]:
    """Validate the four 4-20 mA channels selected by Group Calibration."""
    config_channels = config.get("channels")
    if not isinstance(config_channels, list):
        raise LiveError("board config has no channels list")

    channel_ids = {}
    for signal, expected_id in OFFSET_CALIBRATION_CHANNELS.items():
        matches = [
            channel for channel in config_channels
            if isinstance(channel, dict)
            and str(channel.get("signal", "")).lower() == signal
        ]
        if len(matches) != 1:
            raise LiveError(f"board config must contain exactly one {signal} channel")

        channel = matches[0]
        try:
            channel_id = int(channel["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise LiveError(f"board config has invalid channel id for {signal}") from exc
        if channel_id != expected_id:
            raise LiveError(
                f"board config maps {signal} to CH{channel_id}; expected CH{expected_id}"
            )
        secondary = channel.get("secondary")
        if not isinstance(secondary, dict) or str(secondary.get("unit", "")).lower() != "ma":
            raise LiveError(f"board config does not map {signal} to a 4-20 mA input")
        channel_ids[signal] = channel_id
    return channel_ids


def validate_iph_config(config: dict) -> int:
    """Require IPH on CH4 with the board's mV engineering secondary."""
    config_channels = config.get("channels")
    if not isinstance(config_channels, list):
        raise LiveError("board config has no channels list")
    matches = [
        channel for channel in config_channels
        if isinstance(channel, dict)
        and str(channel.get("signal", "")).lower() == "iph"
    ]
    if len(matches) != 1:
        raise LiveError("board config must contain exactly one iph channel")
    channel = matches[0]
    try:
        channel_id = int(channel["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LiveError("board config has invalid channel id for iph") from exc
    if channel_id != IPH_CALIBRATION_CHANNELS["iph"]:
        raise LiveError(f"board config maps iph to CH{channel_id}; expected CH4")
    secondary = channel.get("secondary")
    if not isinstance(secondary, dict) or str(secondary.get("unit", "")).strip().lower() != "mv":
        raise LiveError("board config does not map iph to an mV input")
    return channel_id


def capture_offset_values(
    config: dict, payload: dict
) -> list[dict[str, float | int | str]]:
    """Read the selected calibration signals using the page's config-ID indexing."""
    channel_ids = validate_offset_config(config)
    rms = payload.get("rms")
    if not isinstance(rms, dict):
        raise LiveError("live payload has no rms object")
    values = rms.get("rms_v")
    live_channels = rms.get("channels")
    if not isinstance(values, list) or not isinstance(live_channels, list):
        raise LiveError("live payload has no rms_v or rms.channels")

    offsets = []
    for signal, channel_id in channel_ids.items():
        index = channel_id - 1
        if index >= len(values) or index >= len(live_channels):
            raise LiveError(f"live ADC is missing {signal} on CH{channel_id}")
        live_channel = live_channels[index]
        try:
            live_id = int(live_channel.get("id", -1))
        except (AttributeError, TypeError, ValueError) as exc:
            raise LiveError(f"live channel mapping is invalid for {signal}") from exc
        if (
            not isinstance(live_channel, dict)
            or live_id != channel_id
            or str(live_channel.get("signal", "")).lower() != signal
        ):
            raise LiveError(f"live channel mapping does not match {signal} on CH{channel_id}")
        try:
            value = float(values[index])
        except (TypeError, ValueError) as exc:
            raise LiveError(f"live ADC value for {signal} is not numeric") from exc
        if not math.isfinite(value):
            raise LiveError(f"live ADC value for {signal} is not finite")

        offsets.append({
            "signal": signal,
            "channel_id": channel_id,
            "offset_v": value,
        })
    return offsets


def capture_iph_offset_value(config: dict, payload: dict) -> dict[str, float | int | str]:
    """Read the IPH zero-offset ADC value using the validated CH4 mapping."""
    channel_id = validate_iph_config(config)
    rms = payload.get("rms")
    if not isinstance(rms, dict):
        raise LiveError("live payload has no rms object")
    values = rms.get("rms_v")
    channels = rms.get("channels")
    index = channel_id - 1
    if (
        not isinstance(values, list)
        or not isinstance(channels, list)
        or index >= len(values)
        or index >= len(channels)
    ):
        raise LiveError("live ADC is missing iph on CH4")
    live_channel = channels[index]
    try:
        live_id = int(live_channel.get("id", -1)) if isinstance(live_channel, dict) else -1
    except (TypeError, ValueError) as exc:
        raise LiveError("live channel mapping is invalid for iph") from exc
    if (
        not isinstance(live_channel, dict)
        or live_id != channel_id
        or str(live_channel.get("signal", "")).lower() != "iph"
    ):
        raise LiveError("live channel mapping does not match iph on CH4")
    try:
        value = float(values[index])
    except (TypeError, ValueError) as exc:
        raise LiveError("live ADC value for iph is not numeric") from exc
    if not math.isfinite(value):
        raise LiveError("live ADC value for iph is not finite")
    return {"signal": "iph", "channel_id": channel_id, "offset_v": value}


def field_for_unit(dut_unit: str) -> str:
    """Map a sheet DUT unit onto a key under ``rms``."""
    key = " ".join((dut_unit or "").strip().upper().split())
    try:
        return DUT_FIELD[key]
    except KeyError as exc:
        raise LiveError(f"no live field mapped for DUT unit {dut_unit!r}") from exc


def measure(payload: dict, signal: str, field: str) -> float:
    """Return ``rms[field]`` for the channel whose ``signal`` matches."""
    rms = payload.get("rms")
    if not isinstance(rms, dict):
        raise LiveError("live payload has no rms object")
    channels = rms.get("channels")
    if not isinstance(channels, list):
        raise LiveError("live payload has no rms.channels")
    index = None
    for i, channel in enumerate(channels):
        if not isinstance(channel, dict):
            continue
        if str(channel.get("signal", "")).lower() == signal.lower():
            index = i
            break
    if index is None:
        raise LiveError(f"signal {signal!r} not in live channels")
    values = rms.get(field)
    if not isinstance(values, list) or index >= len(values):
        raise LiveError(f"field {field} missing at index {index}")
    try:
        return float(values[index])
    except (TypeError, ValueError) as exc:
        raise LiveError(f"field {field}[{index}] is not a number") from exc


def in_limits(measured: float, low: float, high: float) -> bool:
    """Inclusive window."""
    return low <= measured <= high


def operations_recent(payload: dict) -> list[dict]:
    """Rows under ``operations.recent``, newest-last as published."""
    ops = payload.get("operations")
    if not isinstance(ops, dict):
        return []
    recent = ops.get("recent")
    if not isinstance(recent, list):
        return []
    return [row for row in recent if isinstance(row, dict)]


def event_stamp(row: dict) -> int:
    """Database trigger time to 1 µs: ``ts_ms`` plus ``ts_us``.

    Older rows omit ``ts_us`` and are treated as 0 µs.
    """
    try:
        millis = int(row.get("ts_ms") or 0)
    except (TypeError, ValueError):
        millis = 0
    try:
        micros = int(row.get("ts_us") or 0)
    except (TypeError, ValueError):
        micros = 0
    if micros < 0:
        micros = 0
    if micros > 999:
        micros = 999
    return millis * 1000 + micros


def max_recent_ts(payload: dict) -> int:
    """Highest ``event_stamp`` in ``operations.recent``, or 0 when empty."""
    best = 0
    for row in operations_recent(payload):
        best = max(best, event_stamp(row))
    return best


def pick_recent_row(payload: dict, before_ts: int | None, slots: tuple[str, ...]) -> dict | None:
    """Newest row with a trigger stamp after ``before_ts``. Earlier slots win.

    ``before_ts`` None means the pre-command snapshot failed, so no row
    is treated as new.
    """
    if before_ts is None:
        return None
    chosen = None
    chosen_rank = len(slots)
    chosen_ts = -1
    wanted = {slot.lower(): index for index, slot in enumerate(slots)}
    for row in operations_recent(payload):
        slot = str(row.get("rec_slot") or "").lower()
        if slot not in wanted:
            continue
        ts = event_stamp(row)
        if ts <= before_ts:
            continue
        rank = wanted[slot]
        if rank < chosen_rank or (rank == chosen_rank and ts >= chosen_ts):
            chosen = row
            chosen_rank = rank
            chosen_ts = ts
    return chosen


def wait_for_recent_row(
    fetch,
    board: str,
    before_ts: int | None,
    slots: tuple[str, ...],
    timeout_s: float = 30.0,
    poll_s: float = 1.0,
    should_stop=None,
    stop_error: type[Exception] | None = None,
    fallback_slots: tuple[str, ...] = (),
) -> tuple[dict, dict]:
    """Poll until a new ``operations.recent`` row matches ``slots``.

    ``fallback_slots`` are used only when the wait ends with no primary
    row. A fault row must not hide a trip row that is saved a moment later.
    Returns ``(payload, row)``. Raises ``stop_error`` when ``should_stop``
    is set, or ``LiveError`` when the wait ends with no matching row.
    """
    import time

    if before_ts is None:
        raise LiveError("operations.recent was not read before the command")
    deadline = time.monotonic() + timeout_s
    last_error: Exception | None = None
    fallback: tuple[dict, dict] | None = None
    while time.monotonic() < deadline:
        if should_stop is not None and should_stop():
            if stop_error is not None:
                raise stop_error("stopped by user")
            raise LiveError("stopped by user")
        try:
            payload = fetch(board)
        except LiveError as exc:
            last_error = exc
            time.sleep(poll_s)
            continue
        row = pick_recent_row(payload, before_ts, slots)
        if row is not None:
            return payload, row
        if fallback_slots:
            alt = pick_recent_row(payload, before_ts, fallback_slots)
            if alt is not None:
                fallback = (payload, alt)
        time.sleep(poll_s)
    if fallback is not None:
        return fallback
    if last_error is not None:
        raise last_error
    names = ", ".join(slots)
    raise LiveError(f"no new operations.recent row for {names}")


def recent_number(row: dict, key: str) -> float:
    """One numeric field on an ``operations.recent`` row."""
    try:
        return float(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise LiveError(f"operations.recent.{key} missing") from exc


def b7_value(payload: dict, key: str):
    """One field from ``b7``."""
    b7 = payload.get("b7")
    if not isinstance(b7, dict):
        raise LiveError("live payload has no b7 object")
    if key not in b7:
        raise LiveError(f"b7.{key} missing")
    return b7[key]


def digital_active(payload: dict, signal: str) -> bool:
    """``digital[].active`` for ``signal`` (case-insensitive, punctuation ignored)."""
    digital = payload.get("digital")
    if not isinstance(digital, list):
        raise LiveError("live payload has no digital list")
    wanted = _norm_signal(signal)
    for entry in digital:
        if not isinstance(entry, dict):
            continue
        if _norm_signal(str(entry.get("signal") or "")) != wanted:
            continue
        return _is_active(entry.get("active"))
    raise LiveError(f"signal {signal!r} not in live digital")


def _norm_signal(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _is_active(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "active")
    return False
