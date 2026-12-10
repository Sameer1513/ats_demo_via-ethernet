"""Motor live-state checks beyond MTR-05.

One run, about 2.5 s, with a short higher burst in the first 150 ms and a
lower hold after that. Both levels stay above the start and stop thresholds.
The board mode decides the stimulus: a 4–20 mA imtr is NI-9266 ao4, an AC
imtr is the motor CT sine on NI-9264 ao0.

MTR-06: Running becomes true within 1.5 s and the elapsed time climbs.
After the current is removed, Running returns to false and the run count
increases by 1.

MTR-07: that same run moves ``motor_run_starts_24h``. A following trip and
close, with imtr held at zero, must leave the motor count and the 24-hour
count alone, and both events must show up in ``operations.recent``.

MTR-09: last I²t is at most peak² × duration, and near the integral of the
two applied levels. The stored peak is the motor run peak.

MTR-10: inrush is the max |eng| in the first 300 ms, so it must see the
burst and not only the later hold.

MTR-08 is the open 4–20 mA loop. It is a separate script. Disconnect Imtr
before starting it.
"""

from __future__ import annotations

import time
from datetime import datetime

from nidaq_controller.mvbcm.breaker_ops import MvbcmStopped, _raise_if_stopped
from nidaq_controller.mvbcm.channel_map import GROUPS, MappedChannel
from nidaq_controller.mvbcm.live import (
    LiveError,
    b7_value,
    event_stamp,
    fetch_config,
    fetch_live,
    max_recent_ts,
    measure,
    operations_recent,
    wait_for_recent_row,
)

HOLD_S = 2.5
BURST_S = 0.15
RUNNING_BY_S = 1.5
STOP_WAIT_S = 5.0
POLL_S = 0.4
ENG_TOL_A = 1.0
MA_HOLD = 12.0
MA_BURST = 18.0
MA_LOW = 4.0
MA_SPAN = 16.0
MA_FULL_SCALE_A = 100.0
AC_FS_VRMS = 3.663
AC_BURST_FRACTION = 0.80
AC_HOLD_FRACTION = 0.40
RAIL_ABS_V = 4.9
MA_FLOOR_V = -4.752
OPEN_ENG_A = 0.05
OPEN_RECONNECT_S = 45.0
I2T_CAP_FRACTION = 1.01
I2T_NEAR_FRACTION = 0.25
INRUSH_WINDOW_S = 0.300
_AC_CHANNEL = MappedChannel("ao0", "imtr", "Motor", ("MTR-10",), "V")


def ma_to_amps(milliamps: float, full_scale_a: float = MA_FULL_SCALE_A) -> float:
    """4 mA = 0 A, 20 mA = ``full_scale_a``."""
    return (milliamps - MA_LOW) / MA_SPAN * full_scale_a


def ac_vrms_to_amps(vrms: float, full_scale_a: float = MA_FULL_SCALE_A) -> float:
    """CT RMS full scale is 100 A at ``AC_FS_VRMS``."""
    return vrms / AC_FS_VRMS * full_scale_a


def is_open_loop(rms_v: float) -> bool:
    """ADC rail, or a mA sample below the 4 mA clamp point."""
    return rms_v <= MA_FLOOR_V or abs(rms_v) >= RAIL_ABS_V


def score_open_loop(rms_v: float, rms_eng: float, running: bool, count_delta: int) -> tuple[bool, str]:
    """Open 4–20 mA loop: about −5 V, 0 A, not running, count unchanged."""
    rail = is_open_loop(rms_v)
    quiet = abs(rms_eng) <= OPEN_ENG_A
    note = (
        f"rms_v={rms_v:.3f} V rms_eng={rms_eng:.3f} A "
        f"running={running} count_delta={count_delta}"
    )
    ok = rail and quiet and not running and count_delta == 0
    if not rail:
        note = f"disconnect Imtr; adc is not at the rail; {note}"
    elif not quiet:
        note = f"rail must convert to 0 A, not {rms_eng:.3f} A; {note}"
    elif running or count_delta != 0:
        note = f"open loop must not start a run; {note}"
    return ok, note


def score_reconnect(rms_eng: float, expect_a: float) -> tuple[bool, str]:
    """12 mA is mid-scale on the 4–20 map, not the old −5 V formula (~3.58 A)."""
    ok = abs(rms_eng - expect_a) <= ENG_TOL_A and abs(rms_eng - 3.583) > 1.0
    note = f"rms_eng={rms_eng:.3f} A expected {expect_a:.3f} A ± {ENG_TOL_A:.0f}"
    if abs(rms_eng - 3.583) <= 1.0:
        note = f"still the open-loop formula; {note}"
    elif not ok:
        note = f"does not match the config scale; {note}"
    return ok, note


def score_i2t(
    i2t: float,
    peak: float,
    duration_ms: float,
    hold_a: float,
    burst_a: float,
    burst_s: float = BURST_S,
) -> tuple[bool, str]:
    """I²t cannot exceed peak² × duration, and a steady run stays near I² × t."""
    duration_s = duration_ms / 1000.0
    cap = (peak ** 2) * duration_s
    expected = (burst_a ** 2) * min(burst_s, max(duration_s, 0.0)) + (hold_a ** 2) * max(0.0, duration_s - burst_s)
    within_cap = duration_s > 0 and i2t >= 0 and i2t <= cap * I2T_CAP_FRACTION + 0.05
    near = expected > 0 and abs(i2t - expected) <= max(I2T_NEAR_FRACTION * expected, 1.0)
    note = (
        f"i2t={i2t:.3f} cap={cap:.3f} expected={expected:.3f} "
        f"peak={peak:.3f} duration_s={duration_s:.3f}"
    )
    if not within_cap:
        note = f"I2t is above peak^2 x duration; {note}"
    elif not near:
        note = f"I2t is not the integral of this run; {note}"
    return within_cap and near, note


def score_peak_is_motor(peak: float, burst_a: float, iph_peak: float | None) -> tuple[bool, str]:
    """The stored run peak follows the motor burst, not a trip Iph peak."""
    matches_burst = abs(peak - burst_a) <= ENG_TOL_A
    stolen = (
        iph_peak is not None
        and abs(peak - iph_peak) <= 0.2
        and abs(burst_a - iph_peak) > ENG_TOL_A
    )
    note = f"motor_peak_last={peak:.3f} burst={burst_a:.3f} A"
    if iph_peak is not None:
        note += f" trip_iph_peak={iph_peak:.3f}"
    if stolen:
        note = f"peak matches the trip Iph peak; {note}"
    elif not matches_burst:
        note = f"peak is not the motor burst; {note}"
    return matches_burst and not stolen, note


def score_inrush(inrush: float, peak: float, burst_a: float, hold_a: float) -> tuple[bool, str]:
    """Inrush window must include the opening burst, and it cannot exceed the run peak."""
    above_hold = inrush >= hold_a + (burst_a - hold_a) * 0.5
    sees_burst = inrush >= burst_a - ENG_TOL_A
    within_run = inrush <= peak * 1.02 + 0.05
    note = (
        f"inrush={inrush:.3f} peak={peak:.3f} burst={burst_a:.3f} hold={hold_a:.3f} "
        f"window={INRUSH_WINDOW_S * 1000:.0f} ms"
    )
    if not within_run:
        note = f"inrush is above the whole-run peak; {note}"
    elif not sees_burst or not above_hold:
        note = f"inrush missed the opening burst; {note}"
    return above_hold and sees_burst and within_run, note


def score_live_run(running_at_s: float | None, elapsed_rose: bool, stopped: bool, count_delta: int) -> tuple[bool, str]:
    """Running within 1.5 s, elapsed climbs, then the run closes and the count moves."""
    saw = running_at_s is not None and running_at_s <= RUNNING_BY_S
    closed = stopped and count_delta >= 1
    when = "never" if running_at_s is None else f"{running_at_s:.2f} s"
    note = f"running_at={when} elapsed_rose={elapsed_rose} stopped={stopped} count_delta={count_delta}"
    if not saw:
        note = f"Running did not become true within {RUNNING_BY_S:.1f} s; {note}"
    elif not elapsed_rose:
        note = f"elapsed time did not climb; {note}"
    elif not closed:
        note = f"run did not close; {note}"
    return saw and elapsed_rose and closed, note


def score_motor_counters(count_delta: int, starts_delta: int) -> tuple[bool, str]:
    """A finished run adds one lifetime count and one 24-hour start."""
    ok = count_delta >= 1 and starts_delta >= 1
    note = f"motor_run_count {count_delta:+d} motor_run_starts_24h {starts_delta:+d}"
    if not ok:
        note = f"finished run did not move both counters; {note}"
    return ok, note


def score_trip_leaves_motor(count_delta: int, starts_delta: int, saw_trip: bool, saw_close: bool) -> tuple[bool, str]:
    """Trip and close at zero motor current do not move the motor counters."""
    ok = count_delta == 0 and starts_delta == 0 and saw_trip and saw_close
    note = (
        f"count {count_delta:+d} starts_24h {starts_delta:+d} "
        f"trip_row={saw_trip} close_row={saw_close}"
    )
    if count_delta != 0 or starts_delta != 0:
        note = f"trip/close moved the motor counters; {note}"
    elif not saw_trip or not saw_close:
        note = f"event table missed the new trip or close; {note}"
    return ok, note


def run_motor_state(
    board: str,
    *,
    voltage_device: str | None = None,
    current_device: str | None = None,
    channels=None,
    module=None,
    controller_factory=None,
    fetch=None,
    on_row=None,
    should_stop=None,
    timeout: float = 5.0,
    open_trip=None,
    cleanup_digital: bool = True,
) -> list[dict]:
    """One shaped motor run, then trip and close at zero current."""
    del channels, module, controller_factory
    fetch = _fetch(fetch, timeout)
    rows: list[dict] = []
    stimulus = None
    try:
        config = fetch_config(board, timeout=timeout)
        channel = _imtr_channel(config)
        kind = _imtr_kind(channel)
        full_scale = _full_scale_a(channel)
        burst_a, hold_a, drive = _levels(kind, full_scale)
        thresholds = _motor_thresholds(config)
        limit = max(thresholds.values()) if thresholds else None
        _emit(rows, on_row, _log_mode(kind, burst_a, hold_a, thresholds))
        if limit is not None and hold_a <= limit:
            raise LiveError(
                f"hold {hold_a:.2f} A is not above the motor threshold {limit:.2f} A"
            )
        before = fetch(board)
        before_count = int(b7_value(before, "motor_run_count"))
        before_24h = int(b7_value(before, "motor_run_starts_24h"))
        iph_peak = _latest_iph_peak(before)
        stimulus = _open_stimulus(kind, current_device, voltage_device)
        observed = _pulse(stimulus, drive, fetch, board, should_stop)
        done = _wait_stopped(fetch, board, before_count, should_stop, time.perf_counter() + STOP_WAIT_S)
        _score_run(rows, on_row, observed, done, before_count, before_24h, burst_a, hold_a, iph_peak)
        _zero(stimulus, drive)
        _score_trip(rows, on_row, board, fetch, open_trip, cleanup_digital, should_stop, timeout)
        return rows
    except MvbcmStopped:
        raise
    except Exception as exc:
        rows.append(_row("MTR-06", "run", "imtr", "", "", "", "FAIL", str(exc)))
        if on_row is not None and rows:
            on_row(rows[-1])
        return rows
    finally:
        if stimulus is not None:
            try:
                stimulus.close()
            except Exception:
                pass


def run_motor_open(
    board: str,
    *,
    voltage_device: str | None = None,
    current_device: str | None = None,
    channels=None,
    module=None,
    controller_factory=None,
    fetch=None,
    on_row=None,
    should_stop=None,
    timeout: float = 5.0,
    open_trip=None,
    cleanup_digital: bool = True,
) -> list[dict]:
    """Score an open Imtr loop, then 12 mA after the loop is reconnected."""
    del voltage_device, channels, module, controller_factory, open_trip, cleanup_digital
    fetch = _fetch(fetch, timeout)
    rows: list[dict] = []
    stimulus = None
    try:
        config = fetch_config(board, timeout=timeout)
        channel = _imtr_channel(config)
        if _imtr_kind(channel) != "ma":
            raise LiveError("MTR-08 needs imtr secondary unit mA")
        expect = ma_to_amps(MA_HOLD, _full_scale_a(channel))
        first = fetch(board)
        count = int(b7_value(first, "motor_run_count"))
        later = _wait_open(fetch, board, should_stop)
        rms_v = measure(later, "imtr", "rms_v")
        rms_eng = measure(later, "imtr", "rms_eng")
        running = _is_running(b7_value(later, "motor_running"))
        delta = int(b7_value(later, "motor_run_count")) - count
        ok, note = score_open_loop(rms_v, rms_eng, running, delta)
        _emit(rows, on_row, _row("MTR-08", "open", "imtr", "disconnect", f"{rms_eng:.3f}", "0", "PASS" if ok else "FAIL", note, unit="A", field="rms_eng"))
        if not ok:
            return rows
        _emit(rows, on_row, _row("MTR-08", "reconnect", "imtr", "12 mA", "", "", "LOG", "Reconnect Imtr. The script applies 12 mA once the loop leaves the rail."))
        closed = _wait_closed(fetch, board, should_stop)
        if closed is None:
            raise LiveError("Imtr stayed at the rail; reconnect the loop")
        stimulus = _open_stimulus("ma", current_device, None)
        stimulus.write(_ma_levels(MA_HOLD))
        time.sleep(2.0)
        live = fetch(board)
        eng = measure(live, "imtr", "rms_eng")
        ok, note = score_reconnect(eng, expect)
        _emit(rows, on_row, _row("MTR-08", "12mA", "imtr", "12", f"{eng:.3f}", f"{expect:.3f}", "PASS" if ok else "FAIL", note, unit="A", field="rms_eng"))
        return rows
    except MvbcmStopped:
        raise
    except Exception as exc:
        rows.append(_row("MTR-08", "open", "imtr", "", "", "", "FAIL", str(exc)))
        if on_row is not None:
            on_row(rows[-1])
        return rows
    finally:
        if stimulus is not None:
            try:
                stimulus.close()
            except Exception:
                pass


def _score_run(rows, on_row, observed, done, before_count, before_24h, burst_a, hold_a, iph_peak) -> None:
    if done is None:
        _emit(rows, on_row, _row("MTR-06", "close", "imtr", "", "", "", "FAIL", "no live payload after the run"))
        return
    try:
        running = _is_running(b7_value(done, "motor_running"))
        count = int(b7_value(done, "motor_run_count"))
        starts = int(b7_value(done, "motor_run_starts_24h"))
        last_ms = float(b7_value(done, "motor_run_last_ms"))
        peak = float(b7_value(done, "motor_peak_last"))
        i2t = float(b7_value(done, "motor_i2t_last"))
        inrush = float(b7_value(done, "motor_inrush_last_peak"))
    except (LiveError, TypeError, ValueError) as exc:
        _emit(rows, on_row, _row("MTR-06", "close", "imtr", "", "", "", "FAIL", str(exc)))
        return
    ok, note = score_live_run(observed["running_at_s"], observed["elapsed_rose"], not running, count - before_count)
    _emit(rows, on_row, _row("MTR-06", "live", "imtr", f"{HOLD_S:.1f}", f"{last_ms / 1000.0:.3f}", "1", "PASS" if ok else "FAIL", note, unit="s", field="motor_running"))
    ok, note = score_motor_counters(count - before_count, starts - before_24h)
    _emit(rows, on_row, _row("MTR-07", "run", "imtr", "1", str(starts), str(before_24h + 1), "PASS" if ok else "FAIL", note, field="motor_run_starts_24h"))
    ok, note = score_i2t(i2t, peak, last_ms, hold_a, burst_a)
    _emit(rows, on_row, _row("MTR-09", "i2t", "imtr", f"{burst_a:.1f}/{hold_a:.1f}", f"{i2t:.3f}", "", "PASS" if ok else "FAIL", note, unit="A2s", field="motor_i2t_last"))
    ok, note = score_peak_is_motor(peak, burst_a, iph_peak)
    _emit(rows, on_row, _row("MTR-09", "peak", "imtr", f"{burst_a:.3f}", f"{peak:.3f}", f"{burst_a:.3f}", "PASS" if ok else "FAIL", note, unit="A", field="motor_peak_last"))
    ok, note = score_inrush(inrush, peak, burst_a, hold_a)
    _emit(rows, on_row, _row("MTR-10", "inrush", "imtr", f"{burst_a:.3f}", f"{inrush:.3f}", f"{burst_a:.3f}", "PASS" if ok else "FAIL", note, unit="A", field="motor_inrush_last_peak"))


def _score_trip(rows, on_row, board, fetch, open_trip, cleanup_digital, should_stop, timeout) -> None:
    if open_trip is None:
        _emit(rows, on_row, _row("MTR-07", "trip", "imtr", "0", "", "0", "FAIL", "trip hardware was not opened"))
        return
    controller = None
    try:
        module, factory, channels, _device = open_trip()
        from nidaq_controller.mvbcm.breaker_ops import (
            apply_operation,
            device_name_from_channels,
            find_digital_module,
            open_breaker_controller,
            resolve_channels,
        )
        from nidaq_controller.mvbcm.fault_current import _prime_breaker_closed

        resolved = channels or {}
        if module is None:
            module = find_digital_module(device_name_from_channels(resolved))
        resolved = resolve_channels(module, resolved)
        controller = (factory or open_breaker_controller)(module)
        _prime_breaker_closed(controller, resolved)
        baseline = fetch(board)
        count = int(b7_value(baseline, "motor_run_count"))
        starts = int(b7_value(baseline, "motor_run_starts_24h"))
        before_ts = max_recent_ts(baseline)
        apply_operation(controller, resolved, "trip")
        wait_s = max(20.0, timeout)
        trip_payload, _trip_row = wait_for_recent_row(
            fetch, board, before_ts, ("trip",), timeout_s=wait_s, poll_s=0.5,
            should_stop=should_stop, stop_error=MvbcmStopped,
        )
        trip_ts = max_recent_ts(trip_payload)
        apply_operation(controller, resolved, "close")
        close_payload, _close_row = wait_for_recent_row(
            fetch, board, trip_ts, ("close",), timeout_s=wait_s, poll_s=0.5,
            should_stop=should_stop, stop_error=MvbcmStopped,
        )
        after_count = int(b7_value(close_payload, "motor_run_count"))
        after_starts = int(b7_value(close_payload, "motor_run_starts_24h"))
        ok, note = score_trip_leaves_motor(after_count - count, after_starts - starts, True, True)
        _emit(rows, on_row, _row("MTR-07", "trip-close", "imtr", "0", "0", "0", "PASS" if ok else "FAIL", note, field="motor_run_count"))
    except MvbcmStopped:
        raise
    except Exception as exc:
        _emit(rows, on_row, _row("MTR-07", "trip-close", "imtr", "0", "", "0", "FAIL", str(exc), field="motor_run_count"))
    finally:
        if cleanup_digital and controller is not None:
            try:
                controller.cleanup()
            except Exception:
                pass


def _pulse(stimulus, drive, fetch, board, should_stop) -> dict:
    """Burst, then hold. Watch Running and the elapsed counter while the current is on."""
    started = time.perf_counter()
    stimulus.write(drive["burst"])
    burst_done = False
    running_at = None
    elapsed_first = None
    elapsed_rose = False
    while True:
        _raise_if_stopped(should_stop)
        now = time.perf_counter()
        if not burst_done and now - started >= BURST_S:
            stimulus.write(drive["hold"])
            burst_done = True
        if now - started >= HOLD_S:
            break
        try:
            payload = fetch(board)
            running = _is_running(b7_value(payload, "motor_running"))
            elapsed = float(b7_value(payload, "motor_run_elapsed_ms"))
        except (LiveError, TypeError, ValueError):
            running = False
            elapsed = 0.0
        if running:
            if running_at is None:
                running_at = now - started
            if elapsed_first is None:
                elapsed_first = elapsed
            elif elapsed > elapsed_first:
                elapsed_rose = True
        time.sleep(POLL_S)
    stimulus.write(drive["zero"])
    return {"running_at_s": running_at, "elapsed_rose": elapsed_rose}


def _wait_stopped(fetch, board, before_count, should_stop, deadline):
    last = None
    while True:
        _raise_if_stopped(should_stop)
        try:
            payload = fetch(board)
        except LiveError:
            payload = None
        if payload is not None:
            last = payload
            try:
                running = _is_running(b7_value(payload, "motor_running"))
                count = int(b7_value(payload, "motor_run_count"))
            except (LiveError, TypeError, ValueError):
                running = True
                count = before_count
            if count >= before_count + 1 and not running:
                return payload
        if time.perf_counter() >= deadline:
            return last
        time.sleep(POLL_S)


def _wait_open(fetch, board, should_stop):
    """The wire is already open when this script starts. One read is the sample."""
    _raise_if_stopped(should_stop)
    first = fetch(board)
    time.sleep(1.0)
    _raise_if_stopped(should_stop)
    return fetch(board) or first


def _wait_closed(fetch, board, should_stop):
    deadline = time.perf_counter() + OPEN_RECONNECT_S
    while True:
        _raise_if_stopped(should_stop)
        try:
            payload = fetch(board)
            if not is_open_loop(measure(payload, "imtr", "rms_v")):
                return payload
        except LiveError:
            payload = None
        if time.perf_counter() >= deadline:
            return None
        time.sleep(POLL_S)


def _levels(kind: str, full_scale_a: float) -> tuple[float, float, dict]:
    if kind == "ma":
        burst_a = ma_to_amps(MA_BURST, full_scale_a)
        hold_a = ma_to_amps(MA_HOLD, full_scale_a)
        drive = {
            "burst": _ma_levels(MA_BURST),
            "hold": _ma_levels(MA_HOLD),
            "zero": _ma_levels(0.0),
        }
        return burst_a, hold_a, drive
    burst_v = AC_FS_VRMS * AC_BURST_FRACTION
    hold_v = AC_FS_VRMS * AC_HOLD_FRACTION
    burst_a = ac_vrms_to_amps(burst_v, full_scale_a)
    hold_a = ac_vrms_to_amps(hold_v, full_scale_a)
    drive = {
        "burst": {"imtr": burst_v * 1000.0},
        "hold": {"imtr": hold_v * 1000.0},
        "zero": {"imtr": 0.0},
    }
    return burst_a, hold_a, drive


def _open_stimulus(kind: str, current_device: str | None, voltage_device: str | None):
    if kind == "ma":
        from nidaq_controller.mvbcm.stimuli.current import CurrentStimulus, find_9266

        return CurrentStimulus(current_device or find_9266(), _current_channels())
    from nidaq_controller.mvbcm.stimuli.voltage import VoltageStimulus, find_9264

    return VoltageStimulus(voltage_device or find_9264(), [_AC_CHANNEL])


def _zero(stimulus, drive) -> None:
    try:
        stimulus.write(drive["zero"])
    except Exception:
        pass


def _log_mode(kind: str, burst_a: float, hold_a: float, thresholds: dict[str, float]) -> dict:
    text = f"imtr {kind}; burst {burst_a:.2f} A for {BURST_S * 1000:.0f} ms, then {hold_a:.2f} A"
    if thresholds:
        shown = ", ".join(f"{key}={value:.2f}" for key, value in sorted(thresholds.items()))
        text += f"; thresholds {shown}"
    else:
        text += "; no motor threshold in config, hold is the 12 mA / 40% CT level"
    text += ". Run again after switching imtr between mA and AC."
    return _row("MTR-06", "mode", "imtr", kind, "", "", "LOG", text)


def _imtr_channel(config: dict) -> dict:
    matches = [
        channel for channel in config.get("channels") or []
        if isinstance(channel, dict) and str(channel.get("signal", "")).lower() == "imtr"
    ]
    if len(matches) != 1:
        raise LiveError("board config must contain exactly one imtr channel")
    return matches[0]


def _imtr_kind(channel: dict) -> str:
    secondary = channel.get("secondary") if isinstance(channel.get("secondary"), dict) else {}
    unit = str(secondary.get("unit") or "").strip().lower()
    mode = str(channel.get("mode") or "").strip().lower()
    if unit == "ma":
        return "ma"
    if mode == "ac":
        return "ac"
    if mode == "dc":
        return "ma"
    raise LiveError(f"imtr mode {mode!r} unit {unit!r} is not mA or AC")


def _full_scale_a(channel: dict) -> float:
    secondary = channel.get("secondary") if isinstance(channel.get("secondary"), dict) else {}
    for key in ("full_scale_a", "full_scale", "eng_max", "max", "span"):
        if key not in secondary:
            continue
        try:
            value = float(secondary[key])
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return MA_FULL_SCALE_A


def _motor_thresholds(config: dict) -> dict[str, float]:
    found: dict[str, float] = {}

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{path}.{str(key).lower()}")
        elif isinstance(node, list):
            for item in node:
                walk(item, path)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            leaf = path.rsplit(".", 1)[-1]
            if any(token in path for token in ("motor", "imtr")) and "threshold" in leaf:
                found[path.strip(".")] = float(node)

    walk(config, "")
    return found


def _latest_iph_peak(payload: dict) -> float | None:
    best = None
    best_ts = -1
    for row in operations_recent(payload):
        slot = str(row.get("rec_slot") or "").lower()
        if slot not in {"trip", "fault", "backup_trip"}:
            continue
        try:
            peak = float(row.get("iph_peak"))
        except (TypeError, ValueError):
            continue
        stamp = event_stamp(row)
        if stamp >= best_ts:
            best_ts = stamp
            best = peak
    return best


def _current_channels() -> list[MappedChannel]:
    for group in GROUPS:
        if group.id == "tc_current":
            return list(group.channels)
    raise RuntimeError("tc_current group is not configured")


def _ma_levels(imtr_ma: float) -> dict[str, float]:
    levels = {channel.signal: 0.0 for channel in _current_channels()}
    levels["imtr"] = imtr_ma
    return levels


def _fetch(fetch, timeout: float):
    if fetch is not None:
        return fetch

    def _live(url, _timeout=timeout):
        return fetch_live(url, timeout=_timeout)

    return _live


def _is_running(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def _emit(rows: list[dict], on_row, row: dict) -> None:
    rows.append(row)
    if on_row is not None:
        on_row(row)


def _row(test_id, step, signal, stimulus, measured, expect, result, note, unit="", field="") -> dict:
    return {
        "group": "motor_state",
        "test_id": test_id,
        "step": step,
        "signal": signal,
        "phase": field or step,
        "stimulus_value": stimulus,
        "unit": unit,
        "measured": measured,
        "field": field or step,
        "min": "",
        "max": expect,
        "result": result,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "note": note,
    }
