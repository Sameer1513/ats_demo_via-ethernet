"""Ordered list of BCM scripts and one runner for a selected subset.

Run all is every entry with ``in_all`` set. EMC is opt-in. Calibration is
not a catalog script. Harmonics run only when an odd-harmonic percent is set.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Script:
    id: str
    label: str
    description: str
    in_all: bool


SCRIPTS: tuple[Script, ...] = (
    Script("analog", "Analog sweep", "tc1, tc2, cc, and imtr in 1 mA steps, plus iph.", True),
    Script("ct", "CT", "Motor CT peak and RMS on the 9264.", True),
    Script("harmonics", "Harmonics", "Odd harmonics as a percent of the live peak. Skipped when none are set.", True),
    Script("di", "DI check", "Wet digital inputs, repeated for the Times count.", True),
    Script("trip_close", "Trip/close", "Trip then close, repeated for the Cycles count.", True),
    Script("fault_trip_close", "Fault trip/close", "Fault trip then fault close, repeated for the Fault cycles count.", True),
    Script("fault_current", "Fault current", "2 A pre-fault, then 5, 10, 15, and 20 A crests with a wet trip.", True),
    Script(
        "fault_current_no_trip",
        "Fault current without trip",
        "Same four crests. Scores the stored fault peak. 52A does not fall.",
        True,
    ),
    Script("close_event", "Close event", "Close from open, then score the 30% iph sine.", True),
    Script("motor_run", "Motor run", "imtr held for 1, 3, 5, and 10 s. Scores motor_run_last_ms.", True),
    Script(
        "motor_state",
        "Motor state",
        "One imtr run. Scores Running, the 24-hour count, I2t, and inrush, then trip/close at zero current.",
        True,
    ),
    Script(
        "motor_open",
        "Motor open loop",
        "Disconnect Imtr first. Open 4-20 mA must read about -5 V and 0 A. Reconnect, then 12 mA must match the scale.",
        False,
    ),
    Script("emc", "EMC", "Holds the immunity stimuli and repeats trip/close until Stop.", False),
)

_ORDER = {script.id: index for index, script in enumerate(SCRIPTS)}
_BY_ID = {script.id: script for script in SCRIPTS}


def public_catalog() -> list[dict]:
    """Entries the page lists. EMC is separate from Run all."""
    return [
        {
            "id": script.id,
            "label": script.label,
            "description": script.description,
            "in_all": script.in_all,
        }
        for script in SCRIPTS
    ]


def all_ids() -> list[str]:
    return [script.id for script in SCRIPTS if script.in_all]


def resolve_ids(requested: list[str] | None) -> list[str]:
    """Catalog order. None means Run all. An unknown id is an error."""
    if requested is None:
        return all_ids()
    unknown = [item for item in requested if item not in _BY_ID]
    if unknown:
        known = ", ".join(script.id for script in SCRIPTS)
        raise ValueError(f"Unknown script {unknown[0]!r}. Known scripts: {known}")
    chosen = []
    seen = set()
    for item in requested:
        if item not in seen:
            chosen.append(item)
            seen.add(item)
    chosen.sort(key=lambda item: _ORDER[item])
    if not chosen:
        raise ValueError("Select at least one script")
    return chosen


class RunContext:
    """Hardware and callbacks shared by every script in one sequence."""

    def __init__(
        self,
        *,
        board: str,
        current_device: str | None = None,
        voltage_device: str | None = None,
        on_row=None,
        should_stop=None,
        timeout: float = 5.0,
        settle: float = 3.0,
        trip_close_cycles: int = 1,
        di_cycles: int = 1,
        fault_cycles: int = 1,
        harmonics: dict[int, float] | None = None,
        open_trip: Callable[[], tuple] | None = None,
        cleanup_digital: bool = True,
        console_echo: bool = False,
        group: str | None = None,
        selected: list[str] | None = None,
    ):
        self.board = board
        self.current_device = current_device
        self.voltage_device = voltage_device
        self.on_row = on_row
        self.should_stop = should_stop
        self.timeout = timeout
        self.settle = settle
        self.trip_close_cycles = trip_close_cycles
        self.di_cycles = di_cycles
        self.fault_cycles = fault_cycles
        self.harmonics = dict(harmonics or {})
        self.open_trip = open_trip
        self.cleanup_digital = cleanup_digital
        self.console_echo = console_echo
        self.group = group
        self.selected = list(selected or [])
        self._trip: tuple | None = None

    def trip(self) -> tuple:
        """``(module, controller_factory, channels, device_name)``."""
        if self._trip is None:
            if self.open_trip is None:
                self._trip = (None, None, None, None)
            else:
                self._trip = self.open_trip()
        return self._trip


def run_selected(ids: list[str] | None, ctx: RunContext) -> list[dict]:
    """Run the chosen scripts in catalog order. Stop raises ``MvbcmStopped``."""
    from nidaq_controller.mvbcm.breaker_ops import MvbcmStopped, _raise_if_stopped

    chosen = resolve_ids(ids)
    ctx.selected = chosen
    rows: list[dict] = []
    for script_id in chosen:
        _raise_if_stopped(ctx.should_stop)
        part = _RUNNERS[script_id](ctx) or []
        rows.extend(part)
        if ctx.should_stop is not None and ctx.should_stop():
            raise MvbcmStopped("stopped by user")
    return rows


def _run_analog(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.channel_map import enabled_groups
    from nidaq_controller.mvbcm.run_mvbcm import run_groups
    from nidaq_controller.mvbcm.sheet import load_steps

    return run_groups(
        enabled_groups(ctx.group),
        load_steps(),
        board=ctx.board,
        device=ctx.current_device,
        settle=ctx.settle,
        timeout=ctx.timeout,
        on_row=None if ctx.console_echo else ctx.on_row,
        should_stop=ctx.should_stop,
    )


def _run_ct(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.ct_ops import run_ct_peak_test
    from nidaq_controller.mvbcm.stimuli.voltage import find_9264

    return run_ct_peak_test(
        ctx.board,
        device=ctx.voltage_device or find_9264(),
        settle=ctx.settle,
        timeout=ctx.timeout,
        on_row=ctx.on_row,
        should_stop=ctx.should_stop,
        include_peak=True,
        include_rms=True,
    )


def _harmonic_targets(ctx: RunContext) -> tuple[str, ...]:
    selected = set(ctx.selected)
    targets = []
    if "analog" in selected or "ct" not in selected:
        targets.append("iph")
    if "ct" in selected or "analog" not in selected:
        targets.append("imtr")
    return tuple(targets)


def _run_harmonics(ctx: RunContext) -> list[dict]:
    if not ctx.harmonics:
        return []
    from nidaq_controller.mvbcm.harmonic_ops import run_harmonic_test
    from nidaq_controller.mvbcm.stimuli.voltage import find_9264

    return run_harmonic_test(
        ctx.board,
        targets=_harmonic_targets(ctx),
        device=ctx.voltage_device or find_9264(),
        settle=ctx.settle,
        timeout=ctx.timeout,
        harmonics=ctx.harmonics,
        on_row=ctx.on_row,
        should_stop=ctx.should_stop,
    )


def _run_di(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.di_ops import DI_SETTLE_S, run_di_check_test

    module, factory, channels, device = ctx.trip()
    return run_di_check_test(
        ctx.board,
        device=device,
        module=module,
        channels=channels,
        settle=DI_SETTLE_S,
        timeout=ctx.timeout,
        cycles=ctx.di_cycles,
        on_row=ctx.on_row,
        controller_factory=factory,
        cleanup=ctx.cleanup_digital,
        should_stop=ctx.should_stop,
    )


def _run_trip_close(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.breaker_ops import EVENT_SETTLE_S, run_trip_close_test

    module, factory, channels, device = ctx.trip()
    return run_trip_close_test(
        ctx.board,
        device=device,
        module=module,
        channels=channels,
        settle=max(ctx.settle, EVENT_SETTLE_S),
        timeout=ctx.timeout,
        cycles=ctx.trip_close_cycles,
        on_row=ctx.on_row,
        controller_factory=factory,
        cleanup=ctx.cleanup_digital,
        should_stop=ctx.should_stop,
    )


def _run_fault_trip_close(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.fault_ops import run_fault_trip_close_test

    module, factory, channels, device = ctx.trip()
    return run_fault_trip_close_test(
        ctx.board,
        device=device,
        module=module,
        channels=channels,
        timeout=30.0,
        cycles=ctx.fault_cycles,
        on_row=ctx.on_row,
        controller_factory=factory,
        cleanup=ctx.cleanup_digital,
        should_stop=ctx.should_stop,
    )


def _event_kwargs(ctx: RunContext, *, digital: bool, voltage: bool = True) -> dict[str, Any]:
    from nidaq_controller.mvbcm.stimuli.current import find_9266
    from nidaq_controller.mvbcm.stimuli.voltage import find_9264

    kwargs: dict[str, Any] = {
        "current_device": ctx.current_device or find_9266(),
        "timeout": ctx.timeout,
        "on_row": ctx.on_row,
        "should_stop": ctx.should_stop,
    }
    if voltage:
        kwargs["voltage_device"] = ctx.voltage_device or find_9264()
    if digital:
        module, factory, channels, _device = ctx.trip()
        kwargs["channels"] = channels
        kwargs["module"] = module
        kwargs["controller_factory"] = factory
    return kwargs


def _run_fault_current(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.fault_current import run_fault_current

    return run_fault_current(ctx.board, **_event_kwargs(ctx, digital=True))


def _run_fault_current_no_trip(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.fault_current import run_fault_current_without_trip
    from nidaq_controller.mvbcm.stimuli.voltage import find_9264

    return run_fault_current_without_trip(
        ctx.board,
        voltage_device=ctx.voltage_device or find_9264(),
        timeout=ctx.timeout,
        on_row=ctx.on_row,
        should_stop=ctx.should_stop,
    )


def _run_close(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.close_event import run_close_event

    return run_close_event(ctx.board, **_event_kwargs(ctx, digital=True))


def _run_motor(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.motor_run import run_motor_run

    return run_motor_run(ctx.board, **_event_kwargs(ctx, digital=False, voltage=False))


def _run_motor_state(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.motor_state import run_motor_state

    return run_motor_state(
        ctx.board,
        current_device=ctx.current_device,
        voltage_device=ctx.voltage_device,
        on_row=ctx.on_row,
        should_stop=ctx.should_stop,
        timeout=ctx.timeout,
        open_trip=ctx.trip,
        cleanup_digital=ctx.cleanup_digital,
    )


def _run_motor_open(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.motor_state import run_motor_open

    return run_motor_open(
        ctx.board,
        current_device=ctx.current_device,
        on_row=ctx.on_row,
        should_stop=ctx.should_stop,
        timeout=ctx.timeout,
    )


def _run_emc(ctx: RunContext) -> list[dict]:
    from nidaq_controller.mvbcm.emc import run_emc

    return run_emc(ctx.board, **_event_kwargs(ctx, digital=True))


_RUNNERS: dict[str, Callable[[RunContext], list[dict]]] = {
    "analog": _run_analog,
    "ct": _run_ct,
    "harmonics": _run_harmonics,
    "di": _run_di,
    "trip_close": _run_trip_close,
    "fault_trip_close": _run_fault_trip_close,
    "fault_current": _run_fault_current,
    "fault_current_no_trip": _run_fault_current_no_trip,
    "close_event": _run_close,
    "motor_run": _run_motor,
    "motor_state": _run_motor_state,
    "motor_open": _run_motor_open,
    "emc": _run_emc,
}
