#!/usr/bin/env python3
"""
On-device torque tune lock-in for the Honda Civic with modified EPS firmware (civic-nidec-eps).

torqued learns latAccelFactor and friction live, but only within +/-30% / +/-50% of the CarParams
values. Locking in copies the learned values into the CivicTorqueTune param. card.py applies them to
CarParams at startup, which recenters torqued's window: it starts a fresh learning round around them.

Usage (on device): python -m openpilot.selfdrive.car.civic_tune [status|lock|reset]
"""
import sys

from cereal import log
from openpilot.common.params import Params

CAR = "HONDA_CIVIC"
PARAM = "CivicTorqueTune"
# command map the tune was learned on (opendbc honda/interface.py). Tunes locked in on the old linear 0-3840 map
# are ~2x off on the linearized one, so they are ignored.
COMMAND_MAP = "v3-linearized"
# sanity bounds for a locked-in tune. The floor matches latcontrol_torque's CIVIC_MIN_LAT_ACCEL_FACTOR: lower is
# more torque per lat accel, and the sim of the v3 servo needs margin there.
LAT_ACCEL_FACTOR_RANGE = (6.5, 30.0)
FRICTION_RANGE = (0.0, 0.3)
LEARNED_LAT_ACCEL_FACTOR_MIN = 0.7 * LAT_ACCEL_FACTOR_RANGE[0]  # torqued's window around a tune locked in at the floor


def _in_range(value, bounds) -> bool:
  return bool(bounds[0] <= value <= bounds[1])


def is_valid_tune(lat_accel_factor: float, friction: float) -> bool:
  return _in_range(lat_accel_factor, LAT_ACCEL_FACTOR_RANGE) and _in_range(friction, FRICTION_RANGE)


def read_learned(params) -> dict | None:
  """Latest torqued estimate cached in params (written every 60 s while onroad), or None."""
  raw = params.get("LiveTorqueParameters")
  if raw is None:
    return None
  try:
    with log.Event.from_bytes(raw) as evt:
      ltp = evt.liveTorqueParameters
      return {
        "liveValid": bool(ltp.liveValid),
        "calPerc": int(ltp.calPerc),
        "latAccelFactor": float(ltp.latAccelFactorFiltered),
        "friction": float(ltp.frictionCoefficientFiltered),
      }
  except Exception:
    return None


def read_locked(params) -> dict | None:
  tune = params.get(PARAM)
  if not isinstance(tune, dict) or tune.get("map") != COMMAND_MAP:
    return None
  try:
    lat_accel_factor, friction = float(tune["latAccelFactor"]), float(tune["friction"])
  except (KeyError, TypeError, ValueError):
    return None
  if not is_valid_tune(lat_accel_factor, friction):
    return None
  return {"latAccelFactor": lat_accel_factor, "friction": friction}


def lock_in(params) -> tuple[dict | None, str]:
  """Lock in the learned values. Returns (tune, message)."""
  learned = read_learned(params)
  if learned is None:
    return None, "no learned values yet, drive with openpilot engaged first"
  if not learned["liveValid"]:
    return None, f"learning not valid yet ({learned['calPerc']}% calibrated), keep driving"
  # torqued may learn below the floor (9.0 - 30% = 6.3), but the controller never uses less: lock in the floor
  lat_accel_factor = learned["latAccelFactor"]
  if LEARNED_LAT_ACCEL_FACTOR_MIN <= lat_accel_factor < LAT_ACCEL_FACTOR_RANGE[0]:
    lat_accel_factor = LAT_ACCEL_FACTOR_RANGE[0]
  if not is_valid_tune(lat_accel_factor, learned["friction"]):
    return None, "learned values are outside the sanity range, not locking in"
  tune = {"latAccelFactor": round(lat_accel_factor, 3), "friction": round(learned["friction"], 4), "map": COMMAND_MAP}
  params.put(PARAM, tune)
  return tune, "locked in, applies on the next drive"


def reset(params) -> None:
  params.remove(PARAM)


def apply_to_car_params(CP, params) -> bool:
  """Apply a locked-in tune to the Civic's CarParams. Returns True if applied."""
  if CP.carFingerprint != CAR or CP.lateralTuning.which() != 'torque':
    return False
  tune = read_locked(params)
  if tune is None:
    return False
  CP.lateralTuning.torque.latAccelFactor = tune["latAccelFactor"]
  CP.lateralTuning.torque.friction = tune["friction"]
  return True


def main() -> int:
  params = Params()
  cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
  if cmd == "lock":
    tune, msg = lock_in(params)
    print(msg if tune is None else f"{msg}: {tune}")
    return 0 if tune is not None else 1
  if cmd == "reset":
    reset(params)
    print("reset to the firmware estimate, applies on the next drive")
    return 0
  print("locked in:", read_locked(params) or "none (using the firmware estimate)")
  print("learned:  ", read_learned(params) or "none yet")
  return 0


if __name__ == "__main__":
  sys.exit(main())
