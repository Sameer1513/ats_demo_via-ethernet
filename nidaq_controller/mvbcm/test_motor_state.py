"""Acceptance checks for the motor live-state cases. No hardware."""

import unittest

from nidaq_controller.mvbcm.motor_state import (
    ac_vrms_to_amps,
    is_open_loop,
    ma_to_amps,
    score_i2t,
    score_inrush,
    score_live_run,
    score_motor_counters,
    score_open_loop,
    score_peak_is_motor,
    score_reconnect,
    score_trip_leaves_motor,
)


class MotorStateScoreTests(unittest.TestCase):
    def test_open_loop_rail_is_zero_amps_and_not_running(self):
        ok, _note = score_open_loop(-5.0, 0.0, False, 0)
        self.assertTrue(ok)
        self.assertTrue(is_open_loop(-5.0))
        self.assertTrue(is_open_loop(-4.8))

    def test_old_open_loop_formula_is_not_a_motor_current(self):
        ok, note = score_open_loop(-5.0, 3.582, False, 0)
        self.assertFalse(ok)
        self.assertIn("0 A", note)

    def test_reconnect_12_ma_is_mid_scale(self):
        self.assertAlmostEqual(ma_to_amps(12.0), 50.0)
        ok, _note = score_reconnect(50.0, 50.0)
        self.assertTrue(ok)
        bad, note = score_reconnect(3.582, 50.0)
        self.assertFalse(bad)
        self.assertIn("open-loop", note)

    def test_reported_i2t_cannot_belong_to_that_peak_and_duration(self):
        ok, note = score_i2t(177.94, 3.902, 1250.0, 3.902, 3.902, burst_s=0.0)
        self.assertFalse(ok)
        self.assertIn("above peak^2", note)
        self.assertAlmostEqual(3.902 ** 2 * 1.250, 19.032005, places=3)

    def test_i2t_of_one_run_stays_under_the_peak_and_near_the_integral(self):
        burst_a = ma_to_amps(18.0)
        hold_a = ma_to_amps(12.0)
        duration_s = 2.5
        i2t = burst_a ** 2 * 0.15 + hold_a ** 2 * (duration_s - 0.15)
        ok, _note = score_i2t(i2t, burst_a, duration_s * 1000.0, hold_a, burst_a)
        self.assertTrue(ok)

    def test_peak_is_the_motor_burst_not_the_trip_iph_peak(self):
        ok, _note = score_peak_is_motor(87.5, 87.5, 6.0)
        self.assertTrue(ok)
        stolen, note = score_peak_is_motor(6.0, 87.5, 6.0)
        self.assertFalse(stolen)
        self.assertIn("trip Iph", note)

    def test_inrush_must_include_the_opening_burst(self):
        burst_a = ac_vrms_to_amps(3.663 * 0.80)
        hold_a = ac_vrms_to_amps(3.663 * 0.40)
        ok, _note = score_inrush(burst_a, burst_a, burst_a, hold_a)
        self.assertTrue(ok)
        late, note = score_inrush(hold_a, burst_a, burst_a, hold_a)
        self.assertFalse(late)
        self.assertIn("missed", note)

    def test_running_flag_climbs_then_the_count_moves(self):
        ok, _note = score_live_run(0.8, True, True, 1)
        self.assertTrue(ok)
        late, _note = score_live_run(2.0, True, True, 1)
        self.assertFalse(late)
        stuck, _note = score_live_run(0.8, True, False, 0)
        self.assertFalse(stuck)

    def test_trip_does_not_move_motor_counters(self):
        ok, _note = score_motor_counters(1, 1)
        self.assertTrue(ok)
        quiet, _note = score_trip_leaves_motor(0, 0, True, True)
        self.assertTrue(quiet)
        moved, note = score_trip_leaves_motor(1, 0, True, True)
        self.assertFalse(moved)
        self.assertIn("motor counters", note)
        missing, _note = score_trip_leaves_motor(0, 0, True, False)
        self.assertFalse(missing)


if __name__ == "__main__":
    unittest.main()
