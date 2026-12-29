import time

from openpilot.common.params import Params
from openpilot.selfdrive.car.civic_angle import PARAM as ANGLE_PARAM
from openpilot.selfdrive.car.civic_tune import CAR, lock_in, read_learned, read_locked, reset
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.widgets import DialogResult, Widget
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog
from openpilot.system.ui.widgets.list_view import button_item, text_item, toggle_item
from openpilot.system.ui.widgets.scroller_tici import Scroller

REFRESH_S = 2.0

DESCRIPTIONS = {
  'baseline': tr_noop("Torque params the controller starts from this drive: the firmware estimate, or your last lock-in. " +
                      "Shown as lat accel factor / friction."),
  'learned': tr_noop("What openpilot has learned on recent drives. It can only drift +/-30% from the baseline; " +
                     "locking in moves the baseline so learning can continue from there."),
  'lock': tr_noop("Save the learned values as the new baseline. Applies on the next drive, and learning restarts around them. " +
                  "Only available once learning is valid."),
  'angle': tr_noop("Send the EPS a steering angle instead of a torque and let it turn the wheel there itself. " +
                   "Needs the v6 firmware from Settings > EPS Firmware. Applies on the next drive. " +
                   "Not driven yet: try it in an empty lot first. If the EPS doesn't answer, this turns itself off."),
  'reset': tr_noop("Forget the locked-in values and start again from the firmware estimate on the next drive."),
}


def _fmt(lat_accel_factor: float, friction: float) -> str:
  return f"{lat_accel_factor:.2f} / {friction:.3f}"


class SteeringTuneLayout(Widget):
  """Civic modified-EPS torque tune: shows torqued learning and locks it in as the new baseline."""
  def __init__(self):
    super().__init__()
    self._params = Params()
    self._state = {"baseline": "-", "locked": "-", "learned": "-", "calibration": "-", "status": ""}
    self._learned = None
    self._last_refresh = 0.0

    self._lock_btn = button_item(lambda: tr("Lock In Learned Values"), lambda: tr("LOCK IN"),
                                 lambda: tr(DESCRIPTIONS['lock']), callback=self._lock_prompt,
                                 enabled=lambda: ui_state.is_offroad() and self._can_lock())
    self._angle_toggle = toggle_item(lambda: tr("Angle Steering"), lambda: tr(DESCRIPTIONS['angle']),
                                     self._params.get_bool(ANGLE_PARAM), callback=self._angle_callback, enabled=ui_state.is_offroad)
    self._scroller = Scroller([
      self._angle_toggle,
      text_item(lambda: tr("Active Baseline"), lambda: self._state["baseline"], lambda: tr(DESCRIPTIONS['baseline'])),
      text_item(lambda: tr("Locked In"), lambda: self._state["locked"]),
      text_item(lambda: tr("Learned"), lambda: self._state["learned"], lambda: tr(DESCRIPTIONS['learned'])),
      text_item(lambda: tr("Learning"), lambda: self._state["calibration"]),
      self._lock_btn,
      button_item(lambda: tr("Reset to Firmware Estimate"), lambda: tr("RESET"), lambda: tr(DESCRIPTIONS['reset']),
                  callback=self._reset_prompt, enabled=ui_state.is_offroad),
      text_item(lambda: tr("Status"), lambda: self._state["status"]),
    ], line_separator=True, spacing=0)

  def _can_lock(self) -> bool:
    return self._learned is not None and self._learned["liveValid"]

  def _angle_callback(self, state: bool):
    if not state:
      self._params.put_bool(ANGLE_PARAM, False)
      return

    def confirm_callback(result: int):
      self._params.put_bool(ANGLE_PARAM, result == DialogResult.CONFIRM)
      self._refresh()

    text = (tr("<h2>Steer by angle on the next drive?</h2>") +
            tr("<p>Only with the v6 EPS firmware. This has only run in a simulator: start in an empty lot at walking speed, " +
               "hands on the wheel.</p><p>Holding the wheel firmly makes openpilot let go of it.</p>"))
    gui_app.set_modal_overlay(ConfirmDialog(text, tr("Turn On"), rich=True), callback=confirm_callback)

  def _refresh(self):
    self._last_refresh = time.monotonic()
    # card turns it off if the EPS has no angle mode, the flasher when it writes firmware without one
    self._angle_toggle.action_item.set_state(self._params.get_bool(ANGLE_PARAM))
    CP = ui_state.CP
    if CP is not None and CP.carFingerprint == CAR and CP.lateralTuning.which() == 'torque':
      self._state["baseline"] = _fmt(CP.lateralTuning.torque.latAccelFactor, CP.lateralTuning.torque.friction)
    else:
      self._state["baseline"] = tr("not a Civic on torque control")

    locked = read_locked(self._params)
    self._state["locked"] = _fmt(locked["latAccelFactor"], locked["friction"]) if locked else tr("none")

    self._learned = read_learned(self._params)
    if self._learned is None:
      self._state["learned"] = tr("none yet")
      self._state["calibration"] = tr("drive with openpilot engaged")
    else:
      self._state["learned"] = _fmt(self._learned["latAccelFactor"], self._learned["friction"])
      self._state["calibration"] = f"{self._learned['calPerc']}% " + (tr("valid") if self._learned["liveValid"] else tr("learning"))

  def _render(self, rect):
    if time.monotonic() - self._last_refresh > REFRESH_S:
      self._refresh()
    self._scroller.render(rect)

  def show_event(self):
    ui_state.update_params()
    self._refresh()
    self._scroller.show_event()

  def _lock_prompt(self):
    if not ui_state.is_offroad():
      gui_app.set_modal_overlay(alert_dialog(tr("Turn the car off to lock in")))
      return

    def confirm_callback(result: int):
      if result == DialogResult.CONFIRM:
        tune, msg = lock_in(self._params)
        self._state["status"] = msg if tune is None else f"{msg}: {_fmt(tune['latAccelFactor'], tune['friction'])}"
        self._refresh()

    text = tr("Lock in {} as the new steering baseline?").format(self._state["learned"])
    gui_app.set_modal_overlay(ConfirmDialog(text, tr("Lock In")), callback=confirm_callback)

  def _reset_prompt(self):
    if not ui_state.is_offroad():
      gui_app.set_modal_overlay(alert_dialog(tr("Turn the car off to reset")))
      return

    def confirm_callback(result: int):
      if result == DialogResult.CONFIRM:
        reset(self._params)
        self._state["status"] = tr("reset, the firmware estimate applies on the next drive")
        self._refresh()

    gui_app.set_modal_overlay(ConfirmDialog(tr("Reset steering tune to the firmware estimate?"), tr("Reset")),
                              callback=confirm_callback)
