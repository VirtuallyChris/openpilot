"""
Gas through a comma pedal on the Honda Civic (Settings > Toggles > Comma Pedal, on by default).

opendbc finds the pedal by its CAN message. Then openpilot presses the gas pedal itself, and the car's own cruise control, which
answers late, stays off. Turned off, or without a pedal, the gas goes through the cruise control like in upstream openpilot.
"""
from opendbc.car.honda.values import HondaFlags
from openpilot.common.swaglog import cloudlog

CAR = "HONDA_CIVIC"
PARAM = "CommaPedal"


def apply_pedal_setting(CI, params):
  """The interface for this drive: rebuilt to leave a pedal alone if that's turned off."""
  if CI.CP.carFingerprint != CAR or not CI.CP.flags & HondaFlags.NIDEC_PEDAL:
    return CI
  if params.get_bool(PARAM):
    cloudlog.warning("comma pedal found, openpilot presses the gas with it")
    return CI
  from opendbc.car.car_helpers import interfaces
  CarInterface = interfaces[CAR]
  CarInterface.disable_nidec_pedal(CI.CP)
  cloudlog.warning("comma pedal found, but turned off")
  return CarInterface(CI.CP)
