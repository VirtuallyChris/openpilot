import struct
import sys

import numpy as np
import pytest

from cereal import car, log
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR
from opendbc.car.vehicle_model import VehicleModel
from openpilot.common.realtime import DT_CTRL
from openpilot.selfdrive.car import eps_flashd
from openpilot.selfdrive.controls.lib import civic_low_speed as cls
from openpilot.selfdrive.controls.lib.latcontrol_torque import CIVIC_LOW_SPEED_BLEND, LatControlTorque

CP = CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)


def steer(angle, rate=0.0, desired=0.0, feedforward=0.0, frames=100):
  c = cls.CivicLowSpeedSteer(CP, DT_CTRL)
  return [c.update(desired, angle, rate, feedforward) for _ in range(frames)]


def test_tables_match_the_shipped_image():
  eps_flashd.eps_tools()  # puts eps_tools on sys.path
  from rwd_format.x5a import x5a
  with open(eps_flashd.image_path("civic_steer0_v5_cap3500.rwd"), "rb") as f:
    image = x5a(f.read())
  start = image.firmware_blocks[0]["start"]
  fw = bytes(sys.modules["check_rwd"].DECRYPT_LOOKUP[b] for b in image.firmware_encrypted[0])

  def table(addr, n=9):
    return list(struct.unpack(f"!{n}H", fw[addr - start:addr - start + 2 * n]))
  assert table(0x1371c) == cls.EPS_TARGET_BP
  assert table(0x1379a) == cls.EPS_TARGET_V
  assert table(0x13a6a) == cls.EPS_GAIN_BP
  assert table(0x13ae8) == cls.EPS_GAIN_V
  assert table(0x13818, 1) == table(0x1381c, 1) == [cls.EPS_MAX_FORCE]
  assert table(0x2a6c0, 1)[0] * 256 / 0xd65 == pytest.approx(cls.EPS_SPEED_SCALE, abs=0.1)


def test_command_map_is_linear_in_eps_force():
  c = cls.CivicLowSpeedSteer(CP, DT_CTRL)
  for torque in np.linspace(0.05, 0.95, 19):
    assert c.torque_for(0.0, torque * cls.EPS_MAX_FORCE) == pytest.approx(torque, abs=0.03)


def test_moving_wheel_needs_more_torque():
  c = cls.CivicLowSpeedSteer(CP, DT_CTRL)
  torques = [c.torque_for(rate, 500.0) for rate in (0.0, 50.0, 100.0, 150.0, 200.0)]
  assert np.all(np.diff(torques) > 0) and torques[-1] < 1.0


def test_left_and_right_are_mirrored():
  for args in ((0.0, 0.0, 90.0, 0.2), (90.0, 40.0, 0.0, 0.1), (300.0, -100.0, 200.0, 0.4)):
    left, right = steer(*args), steer(*(-a for a in args))
    assert left == [-t for t in right]


def test_turns_toward_the_desired_angle():
  assert steer(0.0, desired=90.0)[-1] > 0.1
  assert steer(90.0, desired=0.0)[-1] < -0.1
  assert steer(0.0)[-1] == 0.0


def test_plan_is_smooth_and_does_not_overshoot():
  c = cls.CivicLowSpeedSteer(CP, DT_CTRL)
  angle, rates = 0.0, [0.0]
  c.update(0.0, 0.0, 0.0, 0.0)
  for _ in range(600):  # a wheel that follows the plan
    c.update(300.0, angle, c.rate, 0.0)
    angle += c.rate * DT_CTRL
    rates.append(c.rate)
    assert angle < 310.0
  assert angle == pytest.approx(300.0, abs=2.0)
  assert max(rates) <= 1.03 * cls.MAX_RATE
  assert np.abs(np.diff(rates)).max() <= cls.MAX_ACCEL * DT_CTRL + 1e-6


def test_held_wheel_limits_the_plan():
  c = cls.CivicLowSpeedSteer(CP, DT_CTRL)
  for _ in range(500):
    c.update(400.0, 0.0, 0.0, 0.0)
  assert c.rate <= cls.MAX_RATE_LEAD


class TestBlend:
  def setup_method(self):
    self.lac = LatControlTorque(CP.as_reader(), CarInterface(CP), DT_CTRL)
    self.VM = VehicleModel(CP)
    self.params = log.LiveParametersData.new_message()

  def update(self, v_ego, curvature, active=True, frames=50):
    CS = car.CarState.new_message(vEgo=v_ego)
    for _ in range(frames):
      torque, _, _ = self.lac.update(active, CS, self.VM, self.params, False, curvature, False, 0.2)
    return torque

  @pytest.mark.parametrize("v_ego", [4.0, 8.0, 10.5, 15.0])
  def test_same_direction_at_all_speeds(self, v_ego):
    # positive curvature is right here, and the returned torque is left positive
    assert self.update(v_ego, 0.01) < 0
    self.update(v_ego, 0.0, active=False)
    assert self.update(v_ego, -0.01) > 0

  def test_low_speed_controller_hands_over(self):
    self.update(5.0, 0.05)
    assert self.lac.low_speed.rate != 0
    self.update(CIVIC_LOW_SPEED_BLEND[1], 0.01, frames=1)
    assert self.lac.low_speed.rate == 0 and self.lac.low_speed.desired_angle_f is None

  def test_disengaging_resets(self):
    self.update(5.0, 0.05)
    assert self.update(5.0, 0.05, active=False, frames=1) == 0.0
    assert self.lac.low_speed.rate == 0 and self.lac.low_speed.desired_angle_f is None
