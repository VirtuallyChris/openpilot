"""
Angle steering for the Honda Civic with the Civic Angle Control EPS firmware (Settings > Toggles > Angle Steering, on by default).

openpilot sends a steering angle instead of a torque and the EPS turns the wheel there itself. The EPS confirms the mode on CAN,
and without that neither the car controller nor the panda lets a steering command through. Turned off, the Civic steers by
torque like in upstream openpilot, and the EPS answers like Honda's own firmware.
"""
from openpilot.common.swaglog import cloudlog

CAR = "HONDA_CIVIC"
PARAM = "CivicAngleSteering"
NO_ANGLE_MODE_ALERT = "Offroad_EpsNoAngleMode"  # stays until the EPS has been flashed or confirms the mode
CONFIRM_FRAMES = 1000  # 10 s of asking, the EPS answers within 20 ms
MIN_SPEED = 5.  # m/s, the EPS is up and running by then


def enable_angle_mode(CI, params):
  """The interface for this drive: rebuilt to steer by angle unless that's turned off."""
  if CI.CP.carFingerprint != CAR or not params.get_bool(PARAM):
    return CI
  from opendbc.car.car_helpers import interfaces  # slow, and the UI and the flasher import this file
  CarInterface = interfaces[CAR]
  CarInterface.enable_nidec_angle(CI.CP)
  cloudlog.warning("Civic angle steering enabled")
  return CarInterface(CI.CP)


class AngleModeCheck:
  """Turns the setting off for the next drive, with an alert, if this EPS firmware has no angle mode."""
  def __init__(self, CP, params):
    self.params = params
    self.waiting = CP.carFingerprint == CAR and not CP.passive and \
                   CP.steerControlType == "angle"
    if self.waiting:
      from openpilot.selfdrive.selfdrived.alertmanager import OFFROAD_ALERTS  # slow, and update() runs at 100 Hz
      self.alert = OFFROAD_ALERTS[NO_ANGLE_MODE_ALERT] | {"extra": ""}

  def update(self, car_state, CS):
    if not self.waiting:
      return
    if car_state.eps_angle_active:
      self.waiting = False
      if self.params.get(NO_ANGLE_MODE_ALERT):
        self.params.remove(NO_ANGLE_MODE_ALERT)
    elif car_state.angle_mode_requested_frames > CONFIRM_FRAMES and CS.canValid and CS.vEgo > MIN_SPEED:
      self.waiting = False
      self.params.put_bool_nonblocking(PARAM, False)
      self.params.put_nonblocking(NO_ANGLE_MODE_ALERT, self.alert)
      cloudlog.error("the EPS never confirmed angle mode, back to torque steering on the next drive")
