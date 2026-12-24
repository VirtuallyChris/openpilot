"""
Steering below ~25 mph for the Honda Civic with modified EPS firmware (civic-nidec-eps v5).

The EPS runs its own steering speed loop: a 0xE4 command picks a target speed and a gain, and the motor pushes with
gain * (target - speed). Tight turns need the wheel to move fast, and the torque controller falls short there: a command
that holds the wheel is far too small to move it. This controller plans a smooth wheel motion to the desired angle, then
inverts the EPS loop to find the command that still pushes hard enough at that speed.
Smooth matters: hands off, a jerked wheel twists the torsion bar like a driver would, and the EPS backs off.

On a car with heavy steering the wheel can stop short of the angle. An integrator fixes that, but in the sim it also makes
the wheel shake in some turns, whichever way it's limited. So there is none.

All gains come from a closed-loop sim of the decompiled firmware, none were measured on a car.
"""
import math

import numpy as np

# v5 servo tables (civic-nidec-eps tools/build_v2.py) over the EPS's internal command
EPS_TARGET_BP = [0, 222, 333, 495, 656, 887, 1108, 1552, 1774]
EPS_TARGET_V = [0, 720, 1920, 4160, 7360, 10560, 13760, 17920, 17920]
EPS_GAIN_BP = [3, 173, 441, 665, 887, 1104, 1317, 1610, 1774]
EPS_GAIN_V = [92, 196, 299, 213, 196, 191, 199, 215, 215]
EPS_SPEED_SCALE = 64.0  # feedback counts per deg/s of steering wheel speed
EPS_MAX_FORCE = 3500.0  # output cap in EPS units, the torque controller's 1.0
CAN_TO_EPS = 56756 / 32768 / 4

ANGLE_GAIN = 2.0            # deg/s per deg of angle error
MAX_RATE = 200.0            # deg/s
MAX_ACCEL = 300.0           # deg/s^2, 400 shakes in the sim if the steering is light
FF_TIME_CONSTANT = 0.3      # s, for the desired angle's rate
RATE_TIME_CONSTANT = 0.05   # s
ACCEL_TIME_CONSTANT = 0.04  # s
FRICTION_FORCE = 250.0      # EPS units
FRICTION_RATE = 15.0        # deg/s, where the friction force is fully in
MAX_RATE_LEAD = 80.0        # deg/s, how far the plan may run ahead of the wheel
INERTIA_FORCE = 0.6         # EPS units per deg/s^2


class CivicLowSpeedSteer:
  """Signs are left positive throughout."""
  def __init__(self, CP, dt):
    self.dt = dt
    cmd = np.linspace(-CP.lateralParams.torqueV[-1], CP.lateralParams.torqueV[-1], 481)
    # the car controller maps torque to 0xE4 with these, this goes back
    torque = np.interp(np.abs(cmd), list(CP.lateralParams.torqueV), list(CP.lateralParams.torqueBP)) / CP.lateralParams.torqueBP[-1]
    self.torque = np.copysign(torque, cmd)
    key = np.abs(cmd) * CAN_TO_EPS
    self.target_rate = np.copysign(np.interp(key, EPS_TARGET_BP, EPS_TARGET_V), cmd) / EPS_SPEED_SCALE
    self.gain = np.interp(key, EPS_GAIN_BP, EPS_GAIN_V) * EPS_SPEED_SCALE / 1024
    self.reset()

  def reset(self):
    self.desired_angle_f = None
    self.rate = 0.0
    self.accel = 0.0

  def torque_for(self, rate, force):
    """The smallest torque that has the EPS push with this force while the wheel turns at this rate."""
    direction = math.copysign(1.0, rate if rate != 0 else force)
    # searching along the direction of motion; with it mirrored, left and right are identical
    short = np.flatnonzero(self.gain * (self.target_rate - direction * rate) < direction * force)
    i = min(short[-1] + 1, len(self.torque) - 1) if len(short) else 0
    return direction * float(self.torque[i])

  def update(self, desired_angle, angle, rate, feedforward):
    """Angles in deg, feedforward and the returned torque as a fraction of full torque."""
    if self.desired_angle_f is None:
      self.desired_angle_f = desired_angle
    self.desired_angle_f += (desired_angle - self.desired_angle_f) * self.dt / (FF_TIME_CONSTANT + self.dt)
    desired_rate = (desired_angle - self.desired_angle_f) / FF_TIME_CONSTANT

    # approach no faster than what still allows a smooth stop
    error = desired_angle - angle
    rate_target = desired_rate + math.copysign(min(ANGLE_GAIN * abs(error), math.sqrt(1.4 * MAX_ACCEL * abs(error))), error)
    rate_target = float(np.clip(rate_target, -MAX_RATE, MAX_RATE))

    accel_target = float(np.clip((rate_target - self.rate) / RATE_TIME_CONSTANT, -MAX_ACCEL, MAX_ACCEL))
    self.accel += (accel_target - self.accel) * self.dt / (ACCEL_TIME_CONSTANT + self.dt)
    self.rate += self.accel * self.dt
    # when something holds the wheel back, plan from the speed it has instead of running away
    self.rate = float(np.clip(self.rate, rate - MAX_RATE_LEAD, rate + MAX_RATE_LEAD))

    force = EPS_MAX_FORCE * feedforward + FRICTION_FORCE * float(np.clip(self.rate / FRICTION_RATE, -1, 1)) + INERTIA_FORCE * self.accel
    return self.torque_for(self.rate, force)
