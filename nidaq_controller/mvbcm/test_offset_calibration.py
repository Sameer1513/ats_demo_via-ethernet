import io
import json
import unittest
import sys
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

_repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_repo / "nidaq_controller"))
sys.path.insert(0, str(_repo))

from nidaq_controller.daq_io.output import AnalogOutputController, OutputMode
from nidaq_controller.mvbcm.calibration import (
    build_calibration_payload,
    expected_vadc,
    fit_least_squares,
    process_point,
    read_live_adc,
    validate_measured_point,
)
from nidaq_controller.mvbcm.live import (
    IPH_CALIBRATION_CHANNELS,
    LiveError,
    OFFSET_CALIBRATION_CHANNELS,
    capture_iph_offset_value,
    capture_offset_values,
    fetch_live,
    plan_automatic_calibration,
    put_calibration,
    validate_offset_signals_selectable,
    validate_iph_config,
)
import nidaq_controller.web.app as app_module


class OffsetCaptureTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "channels": [
                {
                    "id": channel_id,
                    "signal": signal,
                    "secondary": {"unit": "mA"},
                }
                for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
            ]
        }
        channels = [
            {"id": channel_id, "signal": signal}
            for signal, channel_id in sorted(
                OFFSET_CALIBRATION_CHANNELS.items(), key=lambda item: item[1]
            )
        ]
        channels_by_id = {channel["id"]: channel for channel in channels}
        self.live = {
            "rms": {
                "channels": [channels_by_id.get(channel_id, {}) for channel_id in range(1, 7)],
                "rms_v": [-0.1, -0.2, -0.3, 0.0, -0.5, 0.0],
            }
        }

    def test_capture_offsets_uses_expected_hardware_channel_ids(self):
        offsets = capture_offset_values(self.config, self.live)

        self.assertEqual(
            offsets,
            [
                {"signal": "tc1", "channel_id": 1, "offset_v": -0.1},
                {"signal": "tc2", "channel_id": 2, "offset_v": -0.2},
                {"signal": "cc", "channel_id": 3, "offset_v": -0.3},
                {"signal": "imtr", "channel_id": 5, "offset_v": -0.5},
            ],
        )

    def test_completed_point_capture_updates_status(self):
        state = app_module._offset_calibration_state
        with app_module._offset_calibration_state_lock:
            previous_state = dict(state)
            state.update({
                "calibration_drafts": {
                    "tc1": {
                        "offset_v": 0.0,
                        "offset_set": True,
                        "points": [],
                        "gain": 0.0,
                        "intercept": 0.0,
                        "fit_ok": False,
                    },
                },
                "point_measurements": [],
            })
        try:
            measurement = {
                "signal": "tc1",
                "channel_id": 1,
                "measured_v": -4.7,
            }
            with (
                patch.object(app_module, "fetch_live", return_value=self.live),
                patch.object(
                    app_module,
                    "capture_point_measurements",
                    return_value=[measurement],
                ),
            ):
                app_module._capture_group_point(
                    "http://board:8080",
                    self.config,
                    ["tc1"],
                    "ma",
                    4.0,
                    "mA",
                    1,
                    reference_ma=4.0,
                )

            self.assertEqual(
                state["capture_status"],
                "Captured 4 mA measured point from GET /api/live",
            )
        finally:
            with app_module._offset_calibration_state_lock:
                state.clear()
                state.update(previous_state)

    def test_settle_status_changes_to_completed_after_wait(self):
        state = app_module._offset_calibration_state
        with app_module._offset_calibration_state_lock:
            previous_state = dict(state)
        try:
            with (
                patch.object(app_module.time, "monotonic", side_effect=[10.0, 12.1]),
                patch.object(app_module.time, "sleep") as sleep,
            ):
                app_module._wait_for_offset_settle(20.0)

            self.assertEqual(state["settling_status"], "Settled for 2 seconds")
            self.assertEqual(state["settling_remaining_s"], 0.0)
            sleep.assert_not_called()
        finally:
            with app_module._offset_calibration_state_lock:
                state.clear()
                state.update(previous_state)

    def test_live_calibration_algorithm_matches_page_least_squares_fit(self):
        config = {
            "channels": [
                {"id": 1, "signal": "tc1", "secondary": {"unit": "mA"}},
            ],
        }
        live = {
            "rms": {
                "channels": [{"id": 1, "signal": "tc1"}],
                "rms_v": [-4.7],
            },
        }
        self.assertEqual(read_live_adc(config, live, "tc1"), -4.7)
        self.assertEqual(expected_vadc("ma", 4), -4.752)
        validate_measured_point("ma", 4, -4.7)
        with self.assertRaisesRegex(ValueError, "outside"):
            validate_measured_point("ma", 4, -5.2)

        draft = {
            "offset_v": -0.1,
            "offset_set": True,
            "points": [],
            "gain": 0.0,
            "intercept": 0.0,
            "fit_ok": False,
        }
        for reference, measured_v in [(4.0, -4.7), (8.0, -2.35), (12.0, 0.0)]:
            process_point(
                {"tc1": draft},
                ["tc1"],
                reference,
                [{"signal": "tc1", "measured_v": measured_v}],
            )
        self.assertTrue(draft["fit_ok"])
        expected = fit_least_squares(draft["points"], -0.1, True)
        self.assertEqual(draft["gain"], expected["gain"])
        self.assertEqual(draft["intercept"], expected["intercept"])

    def test_calibration_payload_matches_page_merge_and_group_apply(self):
        existing = {
            "version": 7,
            "tc1": {
                "offset_v": -0.1,
                "offset_set": True,
                "gain": 2.0,
                "intercept": 1.0,
                "fit_ok": True,
                "valid": True,
                "points": [{"ref": 4.0, "meas_v": -4.7}],
            },
        }
        drafts = {
            "iph": {
                "offset_v": 0.0001,
                "offset_set": True,
                "gain": 100.0,
                "intercept": 0.0,
                "fit_ok": True,
                "points": [
                    {"ref": 0.0, "meas_v": 0.0001},
                    {"ref": 83.25, "meas_v": 0.8311},
                ],
            },
        }

        payload = build_calibration_payload(existing, ["iph"], drafts)

        self.assertEqual(payload["version"], 8)
        self.assertEqual(payload["tc1"], existing["tc1"])
        self.assertEqual(payload["iph"]["points"], drafts["iph"]["points"])
        self.assertTrue(payload["iph"]["fit_ok"])
        self.assertTrue(payload["iph"]["valid"])

    def test_put_calibration_requires_acknowledgement_and_matching_readback(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        responses = [
            b'{"ok":true,"reloaded":true}',
            b'{"version":1,"tc1":{"valid":true,"points":[{"ref":4,"meas_v":-4.7}]}}',
        ]

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[FakeResponse(responses[0]), FakeResponse(responses[1])],
        ) as urlopen:
            applied = put_calibration("http://board:8080", calibration)

        self.assertEqual(applied["version"], 1)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(urlopen.call_args_list[0].args[0].get_method(), "PUT")
        self.assertEqual(
            urlopen.call_args_list[0].args[0].full_url,
            "http://board:8080/api/calibration",
        )
        self.assertEqual(urlopen.call_args_list[1].args[0].get_method(), "GET")

    def test_put_calibration_serializes_concurrent_board_reads(self):
        calibration = {"version": 1}
        put_started = threading.Event()
        allow_put_response = threading.Event()
        live_call_started = threading.Event()
        live_request_started = threading.Event()
        requests = []
        requests_lock = threading.Lock()

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        def fake_urlopen(request, timeout):
            with requests_lock:
                requests.append(request.get_method())
            if request.get_method() == "PUT":
                put_started.set()
                if not allow_put_response.wait(2):
                    raise TimeoutError("test did not release the PUT")
                return FakeResponse(b'{"ok":true}')
            if request.full_url.endswith("/api/calibration"):
                return FakeResponse(b'{"version":1}')
            if request.full_url.endswith("/api/live"):
                live_request_started.set()
                return FakeResponse(b'{"ok":true}')
            raise AssertionError(f"Unexpected URL: {request.full_url}")

        errors = []

        def apply_calibration():
            try:
                put_calibration("http://board:8080", calibration)
            except Exception as exc:
                errors.append(exc)

        def read_live():
            live_call_started.set()
            try:
                fetch_live("http://board:8080")
            except Exception as exc:
                errors.append(exc)

        apply_thread = threading.Thread(target=apply_calibration)
        live_thread = threading.Thread(target=read_live)
        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            try:
                apply_thread.start()
                self.assertTrue(put_started.wait(1))
                live_thread.start()
                self.assertTrue(live_call_started.wait(1))
                self.assertFalse(live_request_started.wait(0.1))
            finally:
                allow_put_response.set()
                apply_thread.join(2)
                if live_thread.ident is not None:
                    live_thread.join(2)

        self.assertFalse(apply_thread.is_alive())
        self.assertFalse(live_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(live_request_started.is_set())
        self.assertEqual(requests, ["PUT", "GET", "GET"])

    def test_put_calibration_recovers_if_error_body_disconnects_after_save(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        class BrokenBody:
            def read(self, *_args):
                raise ConnectionResetError(10054, "connection reset")

            def close(self):
                pass

        http_error = urllib.error.HTTPError(
            "http://board:8080/api/calibration",
            500,
            "Internal Server Error",
            None,
            BrokenBody(),
        )
        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                http_error,
                FakeResponse(json.dumps(calibration).encode("utf-8")),
            ],
        ) as urlopen:
            applied = put_calibration("http://board:8080", calibration)

        self.assertEqual(applied, calibration)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(urlopen.call_args_list[1].args[0].get_method(), "GET")

    def test_put_calibration_keeps_failure_when_interrupted_error_is_not_saved(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        unchanged = {"version": 0}

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        class BrokenBody:
            def read(self, *_args):
                raise ConnectionResetError(10054, "connection reset")

            def close(self):
                pass

        http_error = urllib.error.HTTPError(
            "http://board:8080/api/calibration",
            500,
            "Internal Server Error",
            None,
            BrokenBody(),
        )
        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                http_error,
                FakeResponse(json.dumps(unchanged).encode("utf-8")),
            ],
        ):
            with self.assertRaisesRegex(
                LiveError, "HTTP 500.*saved-state readback mismatch at calibration.version"
            ):
                put_calibration("http://board:8080", calibration)

    def test_put_calibration_retries_after_repeated_transport_failures(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        unchanged = {"version": 0}

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        length_required = urllib.error.HTTPError(
            "http://board:8080/api/calibration",
            411,
            "Length Required",
            None,
            io.BytesIO(b"length required"),
        )

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                ConnectionAbortedError(10053, "connection aborted"),
                FakeResponse(json.dumps(unchanged).encode("utf-8")),
                length_required,
                FakeResponse(json.dumps(unchanged).encode("utf-8")),
                FakeResponse(b'{"ok":true,"reloaded":true}'),
                FakeResponse(json.dumps(calibration).encode("utf-8")),
            ],
        ) as urlopen:
            with patch("nidaq_controller.mvbcm.live.time.sleep") as sleep:
                applied = put_calibration("http://board:8080", calibration)

        self.assertEqual(applied, calibration)
        self.assertEqual(urlopen.call_count, 6)
        self.assertEqual(
            [call.args[0].get_method() for call in urlopen.call_args_list],
            ["PUT", "GET", "PUT", "GET", "PUT", "GET"],
        )
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.5, 1.0],
        )

    def test_put_calibration_reports_failure_after_bounded_retries_abort(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        unchanged = {"version": 0}

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        responses = []
        for message in ("first abort", "second abort", "third abort", "fourth abort"):
            responses.extend(
                [
                    ConnectionAbortedError(10053, message),
                    FakeResponse(json.dumps(unchanged).encode("utf-8")),
                ]
            )

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            with patch("nidaq_controller.mvbcm.live.time.sleep") as sleep:
                with self.assertRaisesRegex(
                    LiveError, "retries failed.*saved-state readback mismatch at calibration.version"
                ):
                    put_calibration("http://board:8080", calibration)

        self.assertEqual(urlopen.call_count, 8)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.5, 1.0, 2.0],
        )

    def test_put_calibration_retries_411_only_after_readback_mismatch(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        unchanged = {"version": 0}

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        error = urllib.error.HTTPError(
            "http://board:8080/api/calibration",
            411,
            "Length Required",
            None,
            io.BytesIO(b"length required"),
        )
        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                error,
                FakeResponse(json.dumps(unchanged).encode("utf-8")),
                FakeResponse(b'{"ok":true,"reloaded":true}'),
                FakeResponse(json.dumps(calibration).encode("utf-8")),
            ],
        ) as urlopen:
            applied = put_calibration("http://board:8080", calibration)

        self.assertEqual(applied, calibration)
        self.assertEqual(
            [call.args[0].get_method() for call in urlopen.call_args_list],
            ["PUT", "GET", "PUT", "GET"],
        )
        first_put = urlopen.call_args_list[0].args[0]
        self.assertEqual(
            first_put.get_header("Content-length"),
            str(len(json.dumps(calibration, allow_nan=False).encode("utf-8"))),
        )

    def test_put_calibration_reports_repeated_411_when_not_saved(self):
        calibration = {
            "version": 1,
            "tc1": {"valid": True, "points": [{"ref": 4.0, "meas_v": -4.7}]},
        }
        unchanged = {"version": 0}

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        def length_required():
            return urllib.error.HTTPError(
                "http://board:8080/api/calibration",
                411,
                "Length Required",
                None,
                io.BytesIO(b"length required"),
            )

        responses = []
        for _ in range(4):
            responses.extend(
                [
                    length_required(),
                    FakeResponse(json.dumps(unchanged).encode("utf-8")),
                ]
            )

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            with patch("nidaq_controller.mvbcm.live.time.sleep") as sleep:
                with self.assertRaisesRegex(
                    LiveError, "HTTP 411.*retries failed.*readback mismatch at calibration.version"
                ):
                    put_calibration("http://board:8080", calibration)

        self.assertEqual(urlopen.call_count, 8)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.5, 1.0, 2.0],
        )

    def test_put_calibration_accepts_board_recalculated_coefficients(self):
        calibration = {
            "version": 2,
            "applied_at": "2026-12-07T09:00:00Z",
            "tc1": {
                "offset_v": -0.02,
                "offset_set": True,
                "gain": 1.692,
                "intercept": 12.0,
                "fit_ok": True,
                "valid": True,
                "points": [{"ref": 4.0, "meas_v": -4.7}, {"ref": 8.0, "meas_v": -2.35}],
            },
            "tc2": {
                "offset_v": -0.03,
                "offset_set": True,
                "gain": 1.693,
                "intercept": 12.01,
                "fit_ok": True,
                "valid": True,
                "points": [{"ref": 4.0, "meas_v": -4.71}, {"ref": 8.0, "meas_v": -2.36}],
            },
        }
        applied = json.loads(json.dumps(calibration))
        applied["applied_at"] = "2026-12-07T09:28:25Z"
        applied["tc1"]["gain"] = 1.6919
        applied["tc1"]["intercept"] = 11.999
        applied["tc2"]["gain"] = 1.6929
        applied["tc2"]["intercept"] = 12.009

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                FakeResponse(b'{"ok":true,"reloaded":true}'),
                FakeResponse(json.dumps(applied).encode("utf-8")),
            ],
        ):
            result = put_calibration(
                "http://board:8080",
                calibration,
            )

        self.assertEqual(result["tc1"]["gain"], 1.6919)
        self.assertEqual(result["tc1"]["intercept"], 11.999)
        self.assertEqual(result["tc2"]["gain"], 1.6929)
        self.assertEqual(result["tc2"]["intercept"], 12.009)

    def test_put_calibration_still_rejects_point_readback_mismatch(self):
        calibration = {
            "version": 2,
            "tc1": {
                "offset_v": -0.02,
                "offset_set": True,
                "gain": 1.692,
                "intercept": 12.0,
                "fit_ok": True,
                "valid": True,
                "points": [{"ref": 4.0, "meas_v": -4.7}],
            },
        }
        applied = json.loads(json.dumps(calibration))
        applied["tc1"]["points"][0]["meas_v"] = -4.6

        class FakeResponse:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        with patch(
            "nidaq_controller.mvbcm.live.urllib.request.urlopen",
            side_effect=[
                FakeResponse(b'{"ok":true,"reloaded":true}'),
                FakeResponse(json.dumps(applied).encode("utf-8")),
            ],
        ):
            with self.assertRaisesRegex(
                LiveError, "readback mismatch at calibration.tc1.points"
            ):
                put_calibration(
                    "http://board:8080",
                    calibration,
                )

    def test_capture_offsets_rejects_changed_board_mapping(self):
        self.config["channels"][-1]["id"] = 4

        with self.assertRaisesRegex(LiveError, "expected CH5"):
            capture_offset_values(self.config, self.live)

    def test_selectability_rejects_corrupt_or_already_calibrated_signals(self):
        with self.assertRaisesRegex(LiveError, "corrupt"):
            validate_offset_signals_selectable({"corrupt": True})

        with self.assertRaisesRegex(LiveError, "tc1 is already calibrated"):
            validate_offset_signals_selectable({
                "tc1": {"valid": True, "points": [{}, {}]},
            })

    def test_automatic_plan_skips_a_completed_current_loop_group(self):
        points = [
            {"ref": reference, "meas_v": expected_vadc("ma", reference)}
            for reference in (4.0, 8.0, 12.0, 16.0, 20.0)
        ]
        fit = fit_least_squares(points, 0.0, True)
        applied = {
            signal: {
                "valid": True,
                "fit_ok": True,
                "offset_v": 0.0,
                "offset_set": True,
                "gain": fit["gain"],
                "intercept": fit["intercept"],
                "points": points,
            }
            for signal in OFFSET_CALIBRATION_CHANNELS
        }

        self.assertEqual(plan_automatic_calibration({}), "current_then_iph")
        self.assertEqual(plan_automatic_calibration(applied), "iph_only")
        with self.assertRaisesRegex(LiveError, "partially calibrated"):
            plan_automatic_calibration({
                "tc1": {"valid": True, "points": [{}, {}]},
            })
        with self.assertRaisesRegex(LiveError, "iph is already calibrated"):
            plan_automatic_calibration({
                "iph": {"valid": True, "points": [{}, {}]},
            })
        with self.assertRaisesRegex(LiveError, "corrupt"):
            plan_automatic_calibration({"corrupt": True})

    def test_iph_config_and_zero_offset_use_only_channel_four(self):
        config = {
            "channels": [{
                "id": 4,
                "signal": "iph",
                "secondary": {"unit": "mV"},
            }]
        }
        live = {
            "rms": {
                "channels": [
                    {"id": 1, "signal": "tc1"},
                    {"id": 2, "signal": "tc2"},
                    {"id": 3, "signal": "cc"},
                    {"id": 4, "signal": "iph"},
                ],
                "rms_v": [0.0, 0.0, 0.0, 0.00008],
            }
        }

        self.assertEqual(validate_iph_config(config), IPH_CALIBRATION_CHANNELS["iph"])
        self.assertEqual(
            capture_iph_offset_value(config, live),
            {"signal": "iph", "channel_id": 4, "offset_v": 0.00008},
        )
        config["channels"][0]["id"] = 5
        with self.assertRaisesRegex(LiveError, "expected CH4"):
            validate_iph_config(config)


class SimultaneousDcOutputTests(unittest.TestCase):
    def test_bcm_page_contains_offset_calibration_control(self):
        response = app_module.app.test_client().get("/bcm")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Start calibration", response.data)
        self.assertIn(b"Not part of Run all", response.data)

    def test_start_route_validates_both_required_modules_without_output(self):
        device = SimpleNamespace(name="cDAQ1")
        current_module = SimpleNamespace(
            name="cDAQ1Mod3",
            product_type="NI 9266",
        )
        iph_module = SimpleNamespace(
            name="cDAQ1Mod1",
            product_type="NI 9264",
        )
        ao_controller = Mock()
        ao_controller._resolve_channel.side_effect = lambda channel: (
            f"cDAQ1Mod3/{channel}"
        )
        worker = Mock()
        with app_module._offset_calibration_state_lock:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "running": False,
                "done": False,
                "run_id": "",
            })
        try:
            with (
                patch.object(app_module, "get_controller", return_value=(device, current_module, None)),
                patch.object(app_module, "get_ao_controller", return_value=ao_controller),
                patch.object(
                    app_module,
                    "_find_iph_output_module",
                    return_value=(0, 1, device, iph_module),
                ),
                patch.object(app_module, "_board_url", return_value="http://board:8080"),
                patch.object(app_module, "_mvbcm_state", {"running": False}),
                patch.object(app_module.threading, "Thread", return_value=worker),
                patch.object(app_module, "add_log"),
            ):
                response = app_module.app.test_client().post(
                    "/api/mvbcm/offset-calibration",
                    json={"device_idx": 0, "module_idx": 0, "board": "board"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.get_json()["started"])
            worker.start.assert_called_once()
        finally:
            with app_module._offset_calibration_state_lock:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_iph_ac_output_converts_vrms_to_sine_peak_on_ao0(self):
        task_manager = Mock()
        module = SimpleNamespace(
            name="Dev1Mod1",
            product_type="NI 9264",
            ao_channels=["Dev1/ao0", "Dev1/ao1", "Dev1/ao2", "Dev1/ao3"],
        )
        controller = Mock()
        controller._resolve_channel.return_value = "Dev1/ao0"
        controller.start_ac_output.return_value = "iph-task"

        with (
            patch.object(app_module, "task_manager", task_manager),
            patch.object(app_module, "_active_ao_tasks", {}),
            patch.object(app_module, "_clear_ao_channel_tasks"),
        ):
            result = app_module._start_iph_ac_output(
                controller, module, 0, 1, 0.91575
            )

        self.assertEqual(result, "iph-task")
        controller.start_ac_output.assert_called_once()
        call = controller.start_ac_output.call_args
        args = call.kwargs
        self.assertEqual(call.args[0], "Dev1/ao0")
        self.assertAlmostEqual(args["amplitude"], 0.91575 * np.sqrt(2))
        self.assertEqual(args["frequency"], 50.0)
        self.assertEqual(args["output_mode"].value, OutputMode.VOLTAGE.value)

    def test_dc_current_outputs_use_one_task_and_never_ao3(self):
        channels = ["Dev1/ao0", "Dev1/ao1", "Dev1/ao2", "Dev1/ao4"]
        task_manager = Mock()
        task_manager.create_ao_task.return_value = "task-1"
        task_manager.write_analog.return_value = True
        module = SimpleNamespace(name="Dev1", ao_channels=channels)
        controller = AnalogOutputController(task_manager, module)

        task_name = controller.start_dc_output_multi(
            ["ao0", "ao1", "ao2", "ao4"],
            [0.012, 0.012, 0.012, 0.012],
            output_mode=OutputMode.CURRENT,
        )

        self.assertEqual(task_name, "task-1")
        task_manager.create_ao_task.assert_called_once()
        self.assertEqual(
            task_manager.create_ao_task.call_args.kwargs["channels"],
            channels,
        )
        written = task_manager.write_analog.call_args.args[1]
        self.assertIsInstance(written, np.ndarray)
        np.testing.assert_allclose(written[:, 0], [0.012] * 4)
        self.assertNotIn("Dev1/ao3", task_manager.create_ao_task.call_args.kwargs["channels"])

    def test_browser_selection_acknowledgement_is_run_scoped(self):
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "current-run",
                "running": True,
                "stage": "awaiting_browser_selection",
                "calibration_phase": "current",
                "browser_selection_status": "waiting",
            })
        try:
            client = app_module.app.test_client()
            stale = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={"run_id": "old-run", "event": "signals_selected"},
            )
            accepted = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={
                    "run_id": "current-run",
                    "event": "signals_selected",
                    "bridge_protocol": app_module._OFFSET_BROWSER_PROTOCOL,
                    "signals": list(OFFSET_CALIBRATION_CHANNELS),
                },
            )

            self.assertEqual(stale.status_code, 409)
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(
                app_module._offset_calibration_state["browser_selection_status"],
                "selected",
            )
        finally:
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_outdated_browser_bridge_is_rejected_before_outputs(self):
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "old-bridge-run",
                "running": True,
                "stage": "awaiting_browser_selection",
                "browser_selection_status": "waiting",
            })
        try:
            response = app_module.app.test_client().post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={"run_id": "old-bridge-run", "event": "signals_selected"},
            )

            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                app_module._offset_calibration_state["browser_selection_status"],
                "failed",
            )
            self.assertIn(
                "outdated",
                app_module._offset_calibration_state["browser_page_error"],
            )
        finally:
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_browser_point_report_requires_all_expected_signal_values(self):
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "point-run",
                "running": True,
                "stage": "capturing_point",
                "calibration_phase": "current",
                "point_number": 1,
                "current_reference_ma": 4.0,
                "browser_point_status": "waiting",
                "point_measurements": [],
            })
        try:
            client = app_module.app.test_client()
            measurements = [
                {"signal": signal, "channel_id": channel_id, "measured_v": -4.7}
                for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
            ]
            invalid = [dict(item) for item in measurements]
            invalid[-1]["channel_id"] = 4
            out_of_tolerance = [dict(item) for item in measurements]
            out_of_tolerance[0]["measured_v"] = -10.0
            rejected = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={
                    "run_id": "point-run",
                    "event": "point_captured",
                    "point_number": 1,
                    "reference_ma": 4,
                    "measurements": invalid,
                },
            )
            tolerance_rejected = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={
                    "run_id": "point-run",
                    "event": "point_captured",
                    "point_number": 1,
                    "reference_ma": 4,
                    "measurements": out_of_tolerance,
                },
            )
            accepted = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json={
                    "run_id": "point-run",
                    "event": "point_captured",
                    "point_number": 1,
                    "reference_ma": 4,
                    "measurements": measurements,
                },
            )

            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(tolerance_rejected.status_code, 400)
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(
                app_module._offset_calibration_state["point_measurements"][0]["reference_ma"],
                4,
            )
            self.assertEqual(
                app_module._offset_calibration_state["browser_point_status"],
                "captured",
            )
        finally:
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_browser_iph_point_report_validates_reference_and_adc_value(self):
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "iph-point-run",
                "running": True,
                "stage": "capturing_iph_point",
                "calibration_phase": "iph",
                "point_number": 2,
                "current_reference_mv": 83.25,
                "current_output_vrms": 0.91575,
                "browser_point_status": "waiting",
                "point_measurements": [],
            })
        try:
            client = app_module.app.test_client()
            payload = {
                "run_id": "iph-point-run",
                "event": "point_captured",
                "point_number": 2,
                "reference_mv": 83.25,
                "output_vrms": 0.91575,
                "measurements": [{
                    "signal": "iph",
                    "channel_id": 4,
                    "measured_v": 0.831,
                }],
            }
            wrong_reference = dict(payload, output_vrms=1.0)
            bad_measurement = dict(payload, measurements=[{
                "signal": "iph",
                "channel_id": 4,
                "measured_v": 1.5,
            }])

            rejected_reference = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json=wrong_reference,
            )
            rejected_measurement = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json=bad_measurement,
            )
            accepted = client.post(
                "/api/mvbcm/offset-calibration/browser-event",
                json=payload,
            )

            self.assertEqual(rejected_reference.status_code, 409)
            self.assertEqual(rejected_measurement.status_code, 400)
            self.assertEqual(accepted.status_code, 200)
            point = app_module._offset_calibration_state["point_measurements"][0]
            self.assertEqual(point["reference_mv"], 83.25)
            self.assertEqual(point["output_vrms"], 0.91575)
        finally:
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_iph_phase_waits_two_seconds_for_offset_and_each_nominal(self):
        device = SimpleNamespace(name="cDAQ1")
        module = SimpleNamespace(
            name="cDAQ1Mod1",
            product_type="NI 9264",
            ao_channels=["cDAQ1Mod1/ao0"],
        )
        controller = Mock()
        controller._resolve_channel.return_value = "cDAQ1Mod1/ao0"
        controller.is_output_active.return_value = True
        events = []
        offset = {"signal": "iph", "channel_id": 4, "offset_v": 0.00008}
        config = {
            "channels": [{
                "id": 4,
                "signal": "iph",
                "secondary": {"unit": "mV"},
            }]
        }
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "iph-sequence",
                "running": True,
                "done": False,
                "stage": "selecting_signals",
                "calibration_phase": "current",
                "signals": list(OFFSET_CALIBRATION_CHANNELS),
                "offsets": [],
                "point_measurements": [],
                "calibration_drafts": {},
            })
        def restore_state():
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)
        self.addCleanup(restore_state)

        with (
            patch.object(app_module, "get_ao_controller", return_value=controller),
            patch.object(app_module, "_ao_module_lock", return_value=threading.Lock()),
            patch.object(app_module, "_active_ao_tasks", {}),
            patch.object(app_module, "task_manager", Mock()),
            patch.object(app_module, "_clear_ao_channel_tasks"),
            patch.object(
                app_module,
                "_start_iph_ac_output",
                side_effect=lambda *args: events.append(("AO0 Vrms", args[-1])) or "iph-task",
            ),
            patch.object(
                app_module,
                "_wait_for_offset_settle",
                side_effect=lambda reference, unit="mA": events.append(
                    ("settle", reference, unit, app_module._OFFSET_SETTLE_S)
                ),
            ),
            patch.object(app_module, "fetch_live", side_effect=lambda *args, **kwargs: events.append("live") or {}),
            patch.object(app_module, "capture_iph_offset_value", side_effect=lambda *args: events.append("offset") or offset),
            patch.object(
                app_module,
                "_capture_group_point",
                side_effect=lambda *args, **kwargs: events.append(
                    ("point", args[4], args[5])
                ) or [],
            ),
            patch.object(
                app_module,
                "_apply_calibration_group",
                side_effect=lambda *args: events.append(("apply", args[1])) or {},
            ),
        ):
            app_module._run_iph_calibration_phase(
                "http://board:8080",
                config,
                0,
                1,
                device,
                module,
            )

        settles = [event for event in events if event[0] == "settle"]
        self.assertEqual(app_module._OFFSET_SETTLE_S, 2.0)
        self.assertEqual(len(settles), 6)
        self.assertEqual(
            [(event[1], event[2]) for event in settles],
            [
                (0.0, "Vrms"),
                (0.0, "mV nominal"),
                (83.25, "mV nominal"),
                (166.5, "mV nominal"),
                (249.75, "mV nominal"),
                (333.0, "mV nominal"),
            ],
        )
        self.assertEqual(
            [event[1] for event in events if event[0] == "AO0 Vrms"],
            [0.0, 0.0, 0.91575, 1.8315, 2.74725, 3.663],
        )
        self.assertEqual(
            [event[1] for event in events if event[0] == "point"],
            [0.0, 83.25, 166.5, 249.75, 333.0],
        )
        self.assertIn(("apply", ["iph"]), events)
        self.assertEqual(
            app_module._offset_calibration_state["offsets"],
            [offset],
        )

    def test_current_loop_direct_api_preserves_outputs_settling_and_points(self):
        config = {
            "channels": [
                {
                    "id": channel_id,
                    "signal": signal,
                    "secondary": {"unit": "mA"},
                }
                for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
            ],
        }
        module = SimpleNamespace(name="Dev1Mod3", product_type="NI 9266")
        controller = Mock()
        controller._resolve_channel.side_effect = lambda channel: f"Dev1/{channel}"
        controller.is_output_active.return_value = True
        events = []
        offsets = [
            {"signal": signal, "channel_id": channel_id, "offset_v": 0.0}
            for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
        ]
        controller.start_dc_output_multi.side_effect = (
            lambda output_channels, values, **kwargs: events.append(
                ("outputs", tuple(output_channels), values[0] * 1000)
            ) or "current-task"
        )

        with app_module._offset_calibration_state_lock:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "calibration_phase": "current",
                "signals": list(OFFSET_CALIBRATION_CHANNELS),
                "offsets": [],
                "point_measurements": [],
                "calibration_drafts": {},
            })
        def restore_state():
            with app_module._offset_calibration_state_lock:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)
        self.addCleanup(restore_state)

        with (
            patch.object(app_module, "get_ao_controller", return_value=controller),
            patch.object(app_module, "_ao_module_lock", return_value=threading.Lock()),
            patch.object(app_module, "_active_ao_tasks", {}),
            patch.object(app_module, "_clear_ao_channel_tasks"),
            patch.object(app_module, "_remove_ao_task_refs"),
            patch.object(app_module, "task_manager", Mock()),
            patch.object(
                app_module,
                "_start_offset_current_output",
                side_effect=lambda _ctrl, _mod, _chs, _di, _mi, value: events.append(
                    ("outputs", tuple(app_module._OFFSET_AO_CHANNELS), value)
                ) or "current-task",
            ),
            patch.object(
                app_module,
                "_wait_for_offset_settle",
                side_effect=lambda value, unit="mA": events.append(
                    ("settle", value, unit, app_module._OFFSET_SETTLE_S)
                ),
            ),
            patch.object(app_module, "fetch_live", return_value={}),
            patch.object(app_module, "capture_offset_values", return_value=offsets),
            patch.object(
                app_module,
                "_capture_group_point",
                side_effect=lambda *args, **kwargs: events.append(
                    ("point", args[4], args[5])
                ) or [],
            ),
            patch.object(
                app_module,
                "_apply_calibration_group",
                side_effect=lambda *args: events.append(("apply", args[1])) or {},
            ),
        ):
            app_module._run_current_loop_calibration_phase(
                "http://board:8080", config, 0, 0, module
            )

        self.assertEqual(app_module._OFFSET_SETTLE_S, 2.0)
        self.assertEqual(
            [event[2] for event in events if event[0] == "outputs"],
            [12.0, 4.0, 8.0, 12.0, 16.0, 20.0],
        )
        self.assertTrue(all(
            event[1] == ("ao0", "ao1", "ao2", "ao4")
            for event in events if event[0] == "outputs"
        ))
        self.assertEqual(
            [event[1] for event in events if event[0] == "settle"],
            [12.0, 4.0, 8.0, 12.0, 16.0, 20.0],
        )
        self.assertEqual(
            [event[1] for event in events if event[0] == "point"],
            [4.0, 8.0, 12.0, 16.0, 20.0],
        )
        self.assertIn(("apply", list(OFFSET_CALIBRATION_CHANNELS)), events)
        self.assertNotIn(
            "ao3",
            [
                channel
                for event in events if event[0] == "outputs"
                for channel in event[1]
            ],
        )

    def test_completed_current_loop_group_skips_to_iph(self):
        config = {
            "channels": [
                {
                    "id": channel_id,
                    "signal": signal,
                    "secondary": {"unit": "mA"},
                }
                for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
            ] + [{
                "id": 4,
                "signal": "iph",
                "secondary": {"unit": "mV"},
            }]
        }
        points = [
            {"ref": reference, "meas_v": expected_vadc("ma", reference)}
            for reference in (4.0, 8.0, 12.0, 16.0, 20.0)
        ]
        fit = fit_least_squares(points, 0.0, True)
        applied = {
            signal: {
                "valid": True,
                "fit_ok": True,
                "offset_v": 0.0,
                "offset_set": True,
                "gain": fit["gain"],
                "intercept": fit["intercept"],
                "points": points,
            }
            for signal in OFFSET_CALIBRATION_CHANNELS
        }
        applied["tc1"]["gain"] += 0.001
        applied["tc1"]["intercept"] += 0.01
        device = SimpleNamespace(name="cDAQ1")
        module = SimpleNamespace(product_type="NI 9266", name="cDAQ1Mod3")
        iph_module = SimpleNamespace(product_type="NI 9264", name="cDAQ1Mod1")
        with app_module._offset_calibration_state_changed:
            previous_state = dict(app_module._offset_calibration_state)
            app_module._offset_calibration_state.update({
                "run_id": "iph-only-run",
                "running": True,
                "done": False,
                "stage": "selecting_signals",
                "point_measurements": [],
                "offsets": [],
            })
        try:
            with (
                patch.object(app_module, "fetch_config", return_value=config),
                patch.object(app_module, "fetch_calibration", return_value=applied),
                patch.object(app_module, "get_controller", return_value=(device, module, None)),
                patch.object(
                    app_module,
                    "_find_iph_output_module",
                    return_value=(0, 1, device, iph_module),
                ),
                patch.object(app_module, "get_ao_controller") as get_ao_controller,
                patch.object(app_module, "_run_iph_calibration_phase") as run_iph,
                patch.object(app_module, "add_log"),
            ):
                app_module._run_offset_calibration(
                    "http://board:8080", 0, 0, "iph-only-run"
                )

            get_ao_controller.assert_not_called()
            run_iph.assert_called_once()
            self.assertEqual(app_module._offset_calibration_state["stage"], "complete")
            self.assertEqual(
                app_module._offset_calibration_state["calibration_phase"],
                "iph",
            )
        finally:
            with app_module._offset_calibration_state_changed:
                app_module._offset_calibration_state.clear()
                app_module._offset_calibration_state.update(previous_state)

    def test_failed_output_prevents_offset_capture(self):
        config = {
            "channels": [
                {
                    "id": channel_id,
                    "signal": signal,
                    "secondary": {"unit": "mA"},
                }
                for signal, channel_id in OFFSET_CALIBRATION_CHANNELS.items()
            ] + [{
                "id": 4,
                "signal": "iph",
                "secondary": {"unit": "mV"},
            }]
        }
        channels = [f"Dev1/{channel}" for channel in ("ao0", "ao1", "ao2", "ao4")]
        device = SimpleNamespace(name="Dev1")
        module = SimpleNamespace(
            name="Dev1Mod3",
            product_type="NI 9266",
            ao_channels=channels,
        )
        controller = Mock()
        controller._resolve_channel.side_effect = lambda channel: (
            f"Dev1/{channel.split('/')[-1]}"
        )
        controller.start_dc_output_multi.return_value = None
        iph_module = SimpleNamespace(
            name="Dev1Mod1",
            product_type="NI 9264",
            ao_channels=["Dev1/ao0"],
        )
        task_manager = Mock()
        task_manager.get_last_error.return_value = "DAQ write failed"

        with app_module._offset_calibration_state_lock:
            app_module._offset_calibration_state.update({
                "running": True,
                "done": False,
                "stage": "selecting_signals",
                "error": "",
                "run_id": "failure-test",
            })
        with (
            patch.object(app_module, "fetch_config", return_value=config),
            patch.object(app_module, "fetch_calibration", return_value={}),
            patch.object(app_module, "get_controller", return_value=(device, module, None)),
            patch.object(app_module, "get_ao_controller", return_value=controller),
            patch.object(
                app_module,
                "_find_iph_output_module",
                return_value=(0, 1, device, iph_module),
            ),
            patch.object(app_module, "_ao_module_lock", return_value=threading.Lock()),
            patch.object(app_module, "_clear_ao_channel_tasks"),
            patch.object(app_module, "task_manager", task_manager),
            patch.object(app_module, "fetch_live") as fetch_live,
            patch.object(app_module, "capture_offset_values") as capture_offsets,
            patch.object(app_module.log, "exception"),
            patch.object(app_module, "add_log"),
        ):
            app_module._run_offset_calibration("http://board:8080", 0, 0)

        fetch_live.assert_not_called()
        capture_offsets.assert_not_called()
        self.assertEqual(app_module._offset_calibration_state["stage"], "failed")
        self.assertIn("DAQ write failed", app_module._offset_calibration_state["error"])
        self.assertTrue(app_module._offset_calibration_state["done"])

    def test_calibration_put_failure_message_stays_failed_without_raw_socket_text(self):
        message = app_module._offset_calibration_failure_message(
            LiveError(
                "PUT http://192.168.7.2:8080/api/calibration connection failed: "
                "[WinError 10054] connection reset; saved-state readback mismatch"
            )
        )

        self.assertIn("save was not confirmed", message)
        self.assertIn("technical details are recorded", message)
        self.assertNotIn("WinError", message)
        self.assertNotIn("192.168.7.2", message)


if __name__ == "__main__":
    unittest.main()
