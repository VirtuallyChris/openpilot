import inspect
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

import openpilot.cereal.messaging as messaging
from opendbc.can import CANPacker
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.honda import nidec_long
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, DBC, CarControllerParams
from opendbc.car.vehicle_model import VehicleModel
from opendbc.safety.tests.libsafety import libsafety_py
from openpilot.cereal import log
from openpilot.common.parameterized import parameterized
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.car import car_codes, civic_angle, civic_pedal, eps_flashd
from openpilot.selfdrive.car.car_events import CarEvents
from openpilot.selfdrive.car.cruise import VCruiseHelper
from openpilot.selfdrive.car.eps_flashd import APP_ID, CODES, COMMAND, REQUEST, STATE, UNFINISHED_ALERT, write_in_progress
from openpilot.selfdrive.car.tests import fake_eps
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
from panda import Panda

IMAGE = "civic_angle_control.rwd"
EventName = log.OnroadEvent.EventName


def tmp_path():
  with tempfile.TemporaryDirectory() as path:
    yield Path(path)


class FakeParams(dict):
  """Params in memory. Like the real ones, they know only the keys in params_keys.h, and only take values of the key's type."""
  real = Params()

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    for key, value in self.items():
      self.real._put_cast(key, value)

  def get(self, key, *args, **kwargs):
    self.real.check_key(key)
    return super().get(key, *args, **kwargs)

  def put(self, key, value, block=False):
    self.real._put_cast(key, value)
    self[key] = value

  def put_bool(self, key, value, block=False):
    self.put(key, bool(value))

  def remove(self, key):
    self.real.check_key(key)
    self.pop(key, None)

  def get_bool(self, key):
    return bool(self.get(key))


class TestCivicEps(OpenpilotTestCase):
  def test_longitudinal_gets_the_plan(self):
    # opendbc imports messaging only if it can: without it the plan lookahead and the release boost silently stay off
    assert nidec_long.messaging is messaging
    CP = CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)
    assert nidec_long.NidecLongController(CP, CarControllerParams(CP)).plan_sm is not None


class TestAngleMode(OpenpilotTestCase):
  @staticmethod
  def interface(params):
    return civic_angle.enable_angle_mode(CarInterface(CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)), params)

  def test_turned_off_is_upstream(self):
    CI = self.interface(FakeParams())
    assert CI.CP.steerControlType == "torque" and CI.CP.safetyConfigs[-1].safetyParam == 0 and CI.CC.angle_steer is None
    assert CI.CP.lateralTuning.which() == "pid" and CI.CC.params.STEER_MAX == 2560

  def test_turned_on(self):
    CI = self.interface(FakeParams({civic_angle.PARAM: True}))
    assert CI.CP.steerControlType == "angle" and CI.CP.safetyConfigs[-1].safetyParam & 64
    assert CI.CC.angle_steer is not None and CI.CS.angle_mode

  @parameterized.expand([(True, 10., True), (False, 0., True), (False, 10., False)], names=("confirms", "speed", "stays_on"))
  def test_turns_itself_off_without_an_answer(self, confirms, speed, stays_on):
    params = FakeParams({civic_angle.PARAM: True})
    CI = self.interface(params)
    check = civic_angle.AngleModeCheck(CI.CP, params)
    CS = structs.CarState()
    CS.canValid, CS.vEgo = True, speed
    CI.CS.eps_angle_active = confirms
    for _ in range(civic_angle.CONFIRM_FRAMES + 10):
      check.update(CI.CS, CS)
      CI.CS.angle_mode_requested_frames += 1
    assert params[civic_angle.PARAM] == stays_on
    assert (civic_angle.NO_ANGLE_MODE_ALERT in params) != stays_on

  def test_alert_goes_away_once_the_eps_confirms(self):
    params = FakeParams({civic_angle.PARAM: True, civic_angle.NO_ANGLE_MODE_ALERT: {"text": ""}})
    CI = self.interface(params)
    CI.CS.eps_angle_active = True
    civic_angle.AngleModeCheck(CI.CP, params).update(CI.CS, structs.CarState())
    assert civic_angle.NO_ANGLE_MODE_ALERT not in params

  def test_controlsd_steers_by_angle(self):
    CP = self.interface(FakeParams({civic_angle.PARAM: True})).CP
    # LatControlAngle has no torque params to update
    assert not hasattr(LatControlAngle, "update_live_torque_params")
    LaC = LatControlAngle(CP, None, 0.01)
    CS, VM = structs.CarState(), VehicleModel(CP)
    CS.vEgo = 10.
    lp = messaging.new_message("vehicleParameters").vehicleParameters
    _, angle, _ = LaC.update(True, CS, VM, lp, False, -0.02, False, 0.1)
    self.assertAlmostEqual(VM.calc_curvature(math.radians(angle), 10., 0.), 0.02, delta=2e-5)

  @parameterized.expand([False, True], names=("limited",))
  def test_turn_alert_only_at_the_limits(self, limited):
    # a wheel that's still on its way to the angle is no reason for "Turn Exceeds Steering Limit"
    CP = self.interface(FakeParams({civic_angle.PARAM: True})).CP
    LaC = LatControlAngle(CP, None, 0.01)
    CS, VM = structs.CarState(), VehicleModel(CP)
    CS.vEgo = 10.
    lp = messaging.new_message("vehicleParameters").vehicleParameters
    for _ in range(300):
      _, angle, lac_log = LaC.update(True, CS, VM, lp, limited, -0.02, False, 0.1)
    assert abs(angle - CS.steeringAngleDeg) > 10
    assert lac_log.saturated == limited


class TestCommaPedal(OpenpilotTestCase):
  @staticmethod
  def interface(params, pedal=True, angle=False):
    fingerprint = gen_empty_fingerprint()
    if pedal:
      fingerprint[0][0x201] = 6
    CI = CarInterface(CarInterface.get_params(CAR.HONDA_CIVIC, fingerprint, [], False, False, False))
    CI = civic_pedal.apply_pedal_setting(CI, params)
    return civic_angle.enable_angle_mode(CI, FakeParams({civic_angle.PARAM: angle}))

  @parameterized.expand([(False,), (True,)], names=("angle",))
  def test_setting(self, angle):
    on, off = FakeParams({civic_pedal.PARAM: True}), FakeParams()
    CI = self.interface(on, angle=angle)
    assert not CI.CP.pcmCruise and CI.CP.safetyConfigs[-1].safetyParam == 128 + 64 * angle
    assert CI.CS.pedal and CI.CC.nidec_long.pedal is not None

    without = self.interface(on, pedal=False, angle=angle)
    for CI in (without, self.interface(off, angle=angle)):
      assert CI.CP.pcmCruise and CI.CP.safetyConfigs[-1].safetyParam == 64 * angle
      assert not CI.CS.pedal and CI.CC.nidec_long.pedal is None
      assert CI.CP.to_dict() == without.CP.to_dict()

  def test_engages_with_the_buttons_like_the_panda(self):
    CP = self.interface(FakeParams({civic_pedal.PARAM: True}), angle=True).CP
    CI, safety = CarInterface(CP), libsafety_py.libsafety
    safety.set_safety_hooks(structs.CarParams.SafetyModel.hondaNidec, CP.safetyConfigs[-1].safetyParam)
    safety.init_tests()
    packer = CANPacker(DBC[CAR.HONDA_CIVIC][Bus.pt])
    events, cruise = CarEvents(CP), VCruiseHelper(CP)
    self.frame, self.CS_prev = 0, structs.CarState()

    def press(button, speed_kph, frames=10, main=1, brake=0, cruise_on=0):
      """Names of the events while a button is down, whether the panda allows it and whether openpilot cancels the car's cruise control"""
      names = set()
      for _ in range(frames):
        self.frame += 1
        msgs = [packer.make_can_msg("ENGINE_DATA", 0, {"XMISSION_SPEED": speed_kph}),
                packer.make_can_msg("WHEEL_SPEEDS", 0, {f"WHEEL_SPEED_{w}": speed_kph for w in ("FL", "FR", "RL", "RR")}),
                packer.make_can_msg("SCM_FEEDBACK", 0, {"MAIN_ON": main}),
                packer.make_can_msg("SCM_BUTTONS", 0, {"CRUISE_BUTTONS": button}),
                packer.make_can_msg("GAS_SENSOR", 0, {"INTERCEPTOR_GAS": 299, "INTERCEPTOR_GAS2": 597, "COUNTER_PEDAL": self.frame % 16}),
                packer.make_can_msg("POWERTRAIN_DATA", 0, {"BRAKE_PRESSED": brake, "ACC_STATUS": cruise_on})]
        safety.set_timer(self.frame * 10_000)
        for addr, dat, bus in msgs:
          safety.safety_rx_hook(libsafety_py.make_CANPacket(addr, bus, dat))
        CS = CI.update([(self.frame * 10_000_000, msgs)])
        names |= set(events.update(CS, self.CS_prev, structs.CarControl()).names)
        cruise.update_v_cruise(CS, bool(safety.get_controls_allowed()), False)
        self.CS_prev = CS
      return names, bool(safety.get_controls_allowed()), CS

    NONE, CANCEL, SET, RESUME = 0, 2, 3, 4
    for speed in (0., 20., 100.):
      for button in (SET, RESUME):
        press(NONE, speed)
        names, allowed, _ = press(button, speed)
        assert EventName.buttonEnable not in names and not allowed
        names, allowed, CS = press(NONE, speed, cruise_on=1)  # above 25 mph the car's cruise control comes on with it
        assert EventName.buttonEnable in names and EventName.pcmEnable not in names and allowed
        assert CS.cruiseState.enabled and not CS.gasPressed  # controlsd cancels it, that's no reason to disengage
        names, allowed, _ = press(NONE, speed)
        assert allowed and EventName.cruiseDisabled not in names and EventName.speedTooLow not in names
        names, allowed, _ = press(CANCEL, speed)
        assert EventName.buttonCancel in names and not allowed

    # and never with the main switch off
    press(NONE, 50., main=0)
    press(SET, 50., main=0)
    names, allowed, _ = press(NONE, 50., main=0)
    assert not allowed and EventName.wrongCarMode in names


class TestEpsFlasher(OpenpilotTestCase):
  params: Any

  def setUp(self):
    super().setUp()
    monkeypatch, tmp_path = self._fixture("monkeypatch"), self._fixture("tmp_path")
    monkeypatch.setattr(eps_flashd, "LOG_PATH", str(tmp_path / "eps_flash.log"))
    monkeypatch.setattr(eps_flashd, "OUTPUT_PATH", str(tmp_path / "eps_update.out"))
    monkeypatch.setattr(eps_flashd, "PANDAD_EXIT_TIMEOUT_S", 0)
    monkeypatch.setattr(eps_flashd, "UNFINISHED_WRITE_TIMEOUT_S", 0)
    monkeypatch.setattr(eps_flashd, "panda_in_use", lambda: False)
    monkeypatch.setattr(eps_flashd.time, "sleep", lambda s: None)
    self.params = FakeParams({REQUEST: IMAGE, "IsOffroad": True})

  def flasher(self, commands=()):
    """A flasher whose UI answers each prompt with the next command; steps records every step it shows."""
    f: Any = eps_flashd.EpsFlasher(self.params)
    answers = iter(commands)
    f.wait_command = lambda allowed, poll=None: next(c for c in answers if c in allowed)
    f.reset_panda = f.read_panda = lambda: None
    f.set_unfinished_alert = lambda show: self.params.put(UNFINISHED_ALERT, {"text": ""}) if show else self.params.remove(UNFINISHED_ALERT)
    f.steps = []
    set_state = f.set_state

    def record(step=None, detail=None, **kw):
      if step is not None:
        f.steps.append(step)
      set_state(step, detail, **kw)
    f.set_state = record
    return f

  def test_retry_repeats_the_checks_that_failed(self, monkeypatch):
    in_use = iter([True, False])
    monkeypatch.setattr(eps_flashd, "panda_in_use", lambda: next(in_use))
    f = self.flasher(["retry", "exit"])
    f.run()
    assert f.steps == ["stopping", "error", "stopping", "ignition"]
    assert f.path is not None and REQUEST not in self.params

  def test_missing_image_never_gets_past_start(self):
    self.params[REQUEST] = "gone.rwd"
    f = self.flasher(["retry", "retry", "exit"])
    f.run()
    assert f.steps == ["error"] * 3

  def test_failed_write_warns_until_a_write_succeeds(self):
    f = self.flasher(["retry", "exit"])
    f.path, f.bus = eps_flashd.image_path(IMAGE), 1
    results = iter([(1, eps_flashd.ERASE_MARKER), (1, "refused"), (0, "")])
    f.run_eps_update = lambda danger: next(results)
    assert f.flash() == f.flash_failed
    assert self.params[STATE]["at_risk"]
    assert f.flash_failed() == f.flash
    assert f.flash() == f.flash_failed  # it still has no firmware, whatever stopped this one
    assert f.flash() == f.done
    f.done()
    assert not self.params[STATE]["at_risk"]

  def test_write_refused_before_the_erase_is_no_failed_flash(self):
    f = self.flasher(["retry"])
    f.path, f.bus, f.run_eps_update = eps_flashd.image_path(IMAGE), 1, lambda danger: (1, "sub-function not supported in active session")
    assert f.flash() == f.error
    assert not self.params[STATE]["at_risk"] and UNFINISHED_ALERT not in self.params
    assert "Nothing was erased" in self.params[STATE]["detail"]
    assert f.error() == f.flash

  @parameterized.expand([(image, angle, before) for image, angle in ((IMAGE, True), ("Civic Stock (eps-tools).rwd", False)) for before in (True, False)],
                        names=("image", "angle", "before"))
  def test_angle_steering_follows_the_firmware(self, image, angle, before):
    self.params.update({REQUEST: image, civic_angle.PARAM: before, civic_angle.NO_ANGLE_MODE_ALERT: {"text": ""}, "CarParamsCache": b"old"})
    self.flasher(["exit"]).done()
    assert "CarParamsCache" not in self.params
    assert civic_angle.NO_ANGLE_MODE_ALERT not in self.params
    assert self.params[civic_angle.PARAM] == angle

  def test_crash_during_a_write_waits_for_it_then_offers_retry(self, monkeypatch, tmp_path):
    # the child prints a lot, then leaves a marker: it must reach the end although reading crashed
    marker = tmp_path / "finished"
    code = f"print('x' * 1000000)\nopen({str(marker)!r}, 'w').close()"
    monkeypatch.setattr(eps_flashd.eps_tools(), "run_eps_update", lambda *a, **kw: [sys.executable, "-c", code])
    f = self.flasher(["exit"])
    f.bus = 1

    def crash(proc, out):
      raise RuntimeError
    f.read_output = crash
    f.ignition = f.flash
    f.run()
    assert marker.exists()
    assert f.steps == ["stopping", "flashing", "flash_failed"]
    assert self.params[STATE]["at_risk"] and self.params[STATE]["step"] == "finished"
    assert self.params[UNFINISHED_ALERT]

  def test_write_goes_on_without_the_daemon(self, tmp_path):
    marker, ready = tmp_path / "finished", tmp_path / "started"
    child = f"import time\nopen({str(ready)!r}, 'w').close()\nfor _ in range(20):\n  print('x' * 10000, flush=True); time.sleep(0.05)\n" + \
            f"open({str(marker)!r}, 'w').close()"
    code = "import sys\nfrom openpilot.selfdrive.car import eps_flashd as e\nfrom openpilot.selfdrive.car.tests.test_civic_eps import FakeParams\n" + \
           f"e.LOG_PATH, e.OUTPUT_PATH = {str(tmp_path / 'log')!r}, {str(tmp_path / 'out')!r}\n" + \
           f"f = e.EpsFlasher(FakeParams({{e.REQUEST: {IMAGE!r}}}))\nf.path = e.image_path({IMAGE!r})\n" + \
           f"f.tools.run_eps_update = lambda *a, **kw: [sys.executable, '-c', {child!r}]\nf.run_eps_update(danger=True)"
    daemon = subprocess.Popen([sys.executable, "-c", code])
    deadline = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < deadline:
      assert daemon.poll() is None
    daemon.kill()
    daemon.wait()
    assert ready.exists() and not marker.exists()
    while not marker.exists():
      assert time.monotonic() < deadline

  def test_output_arrives_while_the_updater_runs(self, monkeypatch):
    bar = "import time\nfor i in range(0, 101, 20):\n  print(f'{i}%|##| {i}k/100k', end='\\r', flush=True); time.sleep(0.02)\nprint('last line')"
    monkeypatch.setattr(eps_flashd.eps_tools(), "run_eps_update", lambda *a, **kw: [sys.executable, "-c", bar])
    f = self.flasher()
    f.path = eps_flashd.image_path(IMAGE)
    progress, put = [], f.set_state
    f.set_state = lambda *a, **kw: (progress.append(kw.get("progress")), put(*a, **kw))
    rc, out = f.run_eps_update(danger=True)
    assert rc == 0 and out.endswith("last line")
    assert progress == [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]

  def test_flash_mode_ends_when_nobody_answers(self, monkeypatch):
    monkeypatch.setattr(eps_flashd, "IDLE_TIMEOUT_S", 0.05)
    f: Any = eps_flashd.EpsFlasher(self.params)
    f.reset_panda = f.poll_panda = lambda: None
    f.run()
    assert REQUEST not in self.params and self.params[STATE]["step"] == "finished"

  @parameterized.expand([(11.0, False, True), (10.9, False, False), (None, False, False), (10.9, True, True), (None, True, True)],
                        names=("volts", "at_risk", "goes_on"))
  def test_low_battery(self, volts, at_risk, goes_on):
    f = self.flasher(["continue", "exit"])
    f.state.update(voltage=volts, at_risk=at_risk)
    assert f.ignition() == (f.probe if goes_on else f.leave)
    detail = self.params[STATE]["detail"]
    assert ("too low" in detail or "can't be read" in detail) == (not goes_on)

  def test_low_battery_after_a_failed_write_and_a_reboot(self):
    self.params[UNFINISHED_ALERT] = {"text": ""}  # EpsFlashState and its at_risk are gone
    f = self.flasher(["continue"])
    assert not f.state["at_risk"]
    f.state.update(voltage=10.9)
    assert f.ignition() == f.probe

  @parameterized.expand([(12.1, False, True), (10.9, False, False), (None, False, False), (10.9, True, True), (None, True, True)],
                        names=("volts", "at_risk", "goes_on"))
  def test_battery_drained_before_the_write(self, volts, at_risk, goes_on):
    f = self.flasher(["flash", "exit"])
    f.state.update(voltage=12.4, at_risk=at_risk)
    f.read_panda = lambda: f.state.update(voltage=volts)
    step = f.ready()
    assert (step == f.flash) == goes_on
    if not goes_on:
      assert step() == f.leave
      assert f.steps == ["ready", "ignition"]
      assert ("can't be read" if volts is None else "too low") in self.params[STATE]["detail"]

  def test_standalone_flasher_clears_the_warning(self, monkeypatch, tmp_path):
    t, alert = eps_flashd.eps_tools(), tmp_path / "alert"
    monkeypatch.setattr(t, "UNFINISHED_ALERT_PATH", str(alert))
    for rc in (1, 0):
      alert.write_text("x")
      monkeypatch.setattr(t, "run_eps_update", lambda *a, rc=rc, **kw: [sys.executable, "-c", f"raise SystemExit({rc})"])
      assert t.run_real_flash("x.rwd", 1, None, "x") == rc
      assert alert.exists() == (rc != 0)

  def test_device_stays_on_during_a_write(self):
    f = self.flasher(["exit"])
    f.path, f.bus = eps_flashd.image_path(IMAGE), 1
    during = []

    def write(danger):
      during.append((write_in_progress(self.params), UNFINISHED_ALERT in self.params))
      return 0, ""
    f.run_eps_update = write
    assert not write_in_progress(self.params)
    f.flash()
    f.done()
    assert during == [(True, True)]
    assert not write_in_progress(self.params) and UNFINISHED_ALERT not in self.params

  @parameterized.expand([("SECURITY_ACCESS - service not supported in active session", "ACCESSORY"), ("timeout", "see the log")], names=("answer", "says"))
  def test_dry_run_in_accessory(self, monkeypatch, answer, says):
    t = eps_flashd.eps_tools()
    monkeypatch.setattr(t, "run_eps_update", lambda *a, **kw: [sys.executable, "-c", f"print({t.REAL_CLIENT_MARKER!r});raise SystemExit({answer!r})"])
    f = self.flasher(["retry"])
    f.path, f.bus, f.retry_step = eps_flashd.image_path(IMAGE), 0, f.ignition
    assert f.dry_run() == f.error
    assert says in self.params[STATE]["detail"]
    assert f.error() == f.ignition  # asks for the ignition again

  def test_software_id_is_kept_for_a_retry(self, monkeypatch):
    t = eps_flashd.eps_tools()
    outputs = iter([f"{t.REAL_CLIENT_MARKER}\n{t.UNLOCK_ID_MARKER}39990,TBA,A030\n{t.DRY_RUN_OK_MARKER}",
                    f"{t.WARNING_MARKER}the EPS didn't confirm the reset"])
    last_ids = []

    def cmd(*args, last_id=None, **kw):
      last_ids.append(last_id)
      return [sys.executable, "-c", f"print({next(outputs)!r})"]
    monkeypatch.setattr(t, "run_eps_update", cmd)
    monkeypatch.setattr(t, "last_app_id", lambda: "39990-TBA-A020")
    f = self.flasher(["flash", "exit"])
    f.path, f.bus = eps_flashd.image_path(IMAGE), 1
    assert f.dry_run() == f.ready
    assert self.params[APP_ID] == "39990,TBA,A030"
    assert f.flash() == f.done
    assert last_ids == ["39990-TBA-A020", "39990,TBA,A030"]
    f.done()
    assert "didn't confirm the reset" in self.params[STATE]["detail"]

  def test_images_stay_available_when_the_eps_reports_no_id(self, monkeypatch):
    t = eps_flashd.eps_tools()
    for car_fw, last_id, compatible in (("\xff" * 16, "39990-TBA-A030", True), (None, None, None), ("39990-TLA-A040", "39990-TBA-A030", False)):
      monkeypatch.setattr(t, "car_eps_fw", lambda fw=car_fw: fw)
      monkeypatch.setattr(t, "last_app_id", lambda i=last_id: i)
      _, images = eps_flashd.list_images()
      assert images and all(i["valid"] and i["compatible"] is compatible for i in images)

  def test_crash_outside_a_write_is_an_ordinary_error(self):
    f = self.flasher(["continue", "exit"])

    def crash():
      raise RuntimeError
    f.probe = crash
    f.state["voltage"] = 12.4
    f.run()
    assert f.steps == ["stopping", "ignition", "error"]

  def test_restarted_daemon_resumes_an_unfinished_write(self):
    self.params[STATE] = {"step": "flashing", "at_risk": True, "bus": 1, "app_id": "39990-TBA-A030"}
    f = self.flasher(["exit"])
    f.run()
    assert f.steps == ["stopping", "flash_failed"]
    # a finished run isn't resumed
    self.params[REQUEST] = IMAGE
    f = self.flasher(["exit"])
    f.run()
    assert f.steps == ["stopping", "ignition"]

  def test_wait_command_ignores_commands_from_other_steps(self):
    f: Any = eps_flashd.EpsFlasher(self.params)
    self.params[COMMAND] = "flash"
    polls = []

    def poll():
      polls.append(1)
      self.params[COMMAND] = "exit"
    assert f.wait_command({"continue", "exit"}, poll) == "exit"
    assert len(polls) == 1



class TestWholeFlash(OpenpilotTestCase):
  """The daemon from request to finish as on the device, with the real Params and the real eps-update.py. Only the panda and the
  EPS behind it are pretend."""
  def setUp(self):
    super().setUp()
    monkeypatch, self.tmp = self._fixture("monkeypatch"), self._fixture("tmp_path")
    for name, path in (("LOG_PATH", "eps_flash.log"), ("OUTPUT_PATH", "eps_update.out")):
      monkeypatch.setattr(eps_flashd, name, str(self.tmp / path))
    monkeypatch.setattr(eps_flashd, "panda_in_use", lambda: False)
    monkeypatch.setattr(eps_flashd, "POLL_S", 0.01)
    monkeypatch.setattr(eps_flashd, "IDLE_TIMEOUT_S", 20)
    tools = eps_flashd.eps_tools()
    self.image = tools.read_rwd(eps_flashd.image_path(IMAGE))
    ids, secrets = self.image.file_headers[3].values, self.image.file_headers[4].values
    secret = next(s.value for i, s in zip(ids, secrets, strict=True) if tools.norm_id(bytes(i.value)) == tools.norm_id(fake_eps.SOFTWARE_ID))
    (self.tmp / "panda.py").write_text("from openpilot.selfdrive.car.tests.fake_eps import Panda\n")
    for where, values in ((sys.modules, {"panda": fake_eps}), (os.environ, {"EPS_SECRET": bytes(secret).hex(), "EPS_STATE": str(self.tmp)})):
      patcher = mock.patch.dict(where, values)
      patcher.start()
      self.addCleanup(patcher.stop)
    env = tools.subprocess_env
    monkeypatch.setattr(tools, "subprocess_env", lambda: {**env(), "PYTHONPATH": f"{self.tmp}:{env()['PYTHONPATH']}"})
    self.params = Params()
    self.params.put_bool("IsOffroad", True, block=True)
    self.params.put(REQUEST, IMAGE, block=True)

  def run_with(self, answers):
    """Runs the daemon with a UI that answers each step; gives the steps it showed."""
    steps, done = [], threading.Event()

    def ui():
      while not done.is_set():
        state = self.params.get(STATE) or {}
        if state.get("step") not in (None, *steps[-1:]) and (state["step"] != "ignition" or state["voltage"]):
          steps.append(state["step"])
          if state["step"] in answers:
            self.params.put(COMMAND, answers[state["step"]], block=True)
        time.sleep(0.002)
    thread = threading.Thread(target=ui)
    thread.start()
    try:
      eps_flashd.main()
    finally:
      done.set()
      thread.join()
    return steps, Path(eps_flashd.LOG_PATH).read_text()

  def test_flash(self):
    steps, log_text = self.run_with({"ignition": "continue", "ready": "flash", "done": "exit", "error": "exit", "flash_failed": "exit"})
    assert steps[-4:-1] == ["ready", "flashing", "done"], log_text
    assert "error" not in steps and "crashed" not in log_text
    assert (self.tmp / "written").read_bytes() == self.image.firmware_encrypted[0]
    assert self.params.get(REQUEST) is None and self.params.get(UNFINISHED_ALERT) is None
    assert self.params.get_bool(civic_angle.PARAM)
    assert self.params.get(APP_ID)

  def test_dry_run_writes_nothing(self):
    steps, log_text = self.run_with({"ignition": "continue", "ready": "exit", "error": "exit"})
    assert steps[-2:] == ["ready", "finished"] or steps[-1:] == ["ready"], log_text
    assert not (self.tmp / "written").exists() and not (self.tmp / "erased").exists()

  def test_not_while_driving(self):
    self.params.put_bool("IsOffroad", False, block=True)
    _, log_text = self.run_with({"ignition": "exit"})
    assert "The car was on" in log_text and self.params.get(REQUEST) is None

  def test_panda_is_like_the_real_one(self):
    for name in ("__init__", "health", "set_safety_mode", "close", "can_recv", "can_send"):
      real, fake = (inspect.signature(getattr(p, name)).parameters for p in (Panda, fake_eps.Panda))
      assert set(fake) <= set(real), name


class FakeCar:
  """A panda on a car whose computers answer {(bus, computer): {request: answer}}, over ISO-TP like the real ones. Answers
  longer than one frame wait for the flow control. A clear empties the lists that aren't permanent, if the computer takes it."""
  def __init__(self, ecus, refuses=()):
    self.ecus, self.refuses, self.out, self.rest, self.sent, self.mode = ecus, refuses, [], {}, [], None

  def set_safety_mode(self, mode, param=0):
    self.mode = (mode, param)

  def close(self):
    pass

  def can_recv(self):
    out, self.out = self.out, []
    return out

  def can_send(self, addr, dat, bus):
    assert self.mode == (structs.CarParams.SafetyModel.elm327, 0)
    safety = libsafety_py.libsafety
    safety.set_safety_hooks(*self.mode)
    assert safety.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, bytes(dat)))
    for (b, ecu), answers in self.ecus.items():
      if b != bus or addr not in (0x18DB33F1, 0x18DA00F1 | ecu << 8):
        continue
      if dat[0] >> 4 == 3:
        self.out += [(0x18DAF100 | ecu, f, bus) for f in self.rest.pop((bus, ecu), [])]
        continue
      request = bytes(dat[1:1 + dat[0]])
      self.sent.append((ecu, request))
      if request not in answers:
        continue
      if request in (b"\x04", b"\x14\xff\xff\xff"):
        if ecu in self.refuses:
          self.out.append((0x18DAF100 | ecu, bytes([3, 0x7F, request[0], 0x22, 0, 0, 0, 0]), bus))
          continue
        for r, empty in ((b"\x03", b"\x43\x00"), (b"\x07", b"\x47\x00"), (b"\x19\x02\xff", b"\x59\x02\xff")):
          if r in answers:
            answers[r] = empty
      a = answers[request]
      if len(a) < 8:
        self.out.append((0x18DAF100 | ecu, bytes([len(a)]) + a.ljust(7, b"\0"), bus))
      else:
        self.out.append((0x18DAF100 | ecu, bytes([0x10, len(a)]) + a[:6], bus))
        self.rest[(bus, ecu)] = [bytes([0x20 | (n + 1) % 16]) + a[i:i + 7].ljust(7, b"\0") for n, i in enumerate(range(6, len(a), 7))]


class TestCarCodes(OpenpilotTestCase):
  params: Any

  def setUp(self):
    super().setUp()
    monkeypatch, tmp_path = self._fixture("monkeypatch"), self._fixture("tmp_path")
    monkeypatch.setattr(eps_flashd, "LOG_PATH", str(tmp_path / "eps_flash.log"))
    monkeypatch.setattr(eps_flashd, "panda_in_use", lambda: False)
    monkeypatch.setattr(eps_flashd.time, "sleep", lambda s: None)
    monkeypatch.setattr(car_codes, "TIMEOUT_S", 0.03)
    monkeypatch.setattr(car_codes, "CLEAR_TIMEOUT_S", 0.03)
    self.params = FakeParams({REQUEST: CODES, "IsOffroad": True})

  @staticmethod
  def car(rpm=0, engine_bus=1, permanent=b"\x4a\x00", refuses=()):
    return FakeCar({
      (engine_bus, 0x10): {b"\x03": b"\x43\x04\x21\x22\x21\x27\x21\x38\xc1\x00", b"\x07": b"\x47\x01\x21\x27", b"\x0a": permanent,
                           b"\x04": b"\x44", b"\x01\x0c": b"\x41\x0c" + (rpm * 4).to_bytes(2, "big")},
      (0, 0x30): {b"\x19\x02\xff": b"\x59\x02\xff" + b"\xc4\x01\x00\x08" + b"\x51\x23\x11\x50", b"\x14\xff\xff\xff": b"\x54"},
      (0, 0x53): {b"\x19\x02\xff": b"\x59\x02\xff\x90\x01\x00\x08", b"\x14\xff\xff\xff": b"\x54"},
      (0, 0xB0): {b"\x19\x02\xff": b"\x59\x02\xff"},
    }, refuses)

  def run_codes(self, car, commands):
    f: Any = car_codes.CarCodes(self.params)
    answers = iter(commands)
    f.wait_command = lambda allowed, poll=None: next(c for c in answers if c in allowed)
    f.panda, f.reset_panda, f.close_panda = car, lambda: None, lambda: None
    f.steps = []
    set_state = f.set_state

    def record(step=None, detail=None, **kw):
      set_state(step, detail, **kw)
      if step is not None:
        f.steps.append(step)
        f.last = dict(f.state)
    f.set_state = record
    f.run()
    assert REQUEST not in self.params and self.params[STATE]["step"] == "finished"
    return f

  @staticmethod
  def codes(f):
    return [(c["ecu"], c["code"], c["kind"]) for c in f.last["codes"]]

  def test_reads_without_changing_anything(self):
    car = self.car()
    f = self.run_codes(car, ["continue", "exit"])
    assert f.steps == ["stopping", "ignition", "reading", "codes"]
    # one that is both stored and pending is listed once, and a test that never failed isn't a code
    assert self.codes(f) == [(0x10, "P2122", "stored"), (0x10, "P2127", "stored"), (0x10, "P2138", "stored"), (0x10, "U0100", "stored"),
                             (0x30, "U0401", "stored")]
    assert not any(r[0] in (0x04, 0x14) for _, r in car.sent)

  def test_clears(self):
    car = self.car()
    f = self.run_codes(car, ["continue", "clear", "exit"])
    assert f.steps[-2:] == ["clearing", "cleared"] and self.codes(f) == [] and "No codes left" in f.last["detail"]
    # only computers that have codes, and never the airbags' own list
    assert [e for e, r in car.sent if r[0] == 0x14] == [0x30]
    assert not any(e == 0x53 and r[0] in (0x14, 0x19) for e, r in car.sent)

  def test_permanent_codes_stay(self):
    f = self.run_codes(self.car(permanent=b"\x4a\x01\x21\x38"), ["continue", "clear", "exit"])
    assert self.codes(f) == [(0x10, "P2138", "permanent")] and "driving" in f.last["detail"]

  def test_a_computer_that_refuses_is_named(self):
    f = self.run_codes(self.car(refuses=(0x30,)), ["continue", "clear", "exit"])
    assert self.codes(f) == [(0x30, "U0401", "stored")] and "Steering" in f.last["detail"]

  def test_engine_that_refuses_is_an_error(self):
    f = self.run_codes(self.car(refuses=(0x10,)), ["continue", "clear", "exit"])
    assert f.steps[-1] == "error" and "didn't confirm" in f.last["detail"]

  def test_not_with_the_engine_running(self):
    car = self.car(rpm=750)
    f = self.run_codes(car, ["continue", "clear", "exit"])
    assert f.steps[-1] == "error" and "engine is running" in f.last["detail"]
    assert not any(r[0] in (0x04, 0x14) for _, r in car.sent)

  def test_without_comma_power(self):
    car = self.car()
    del car.ecus[(1, 0x10)]
    f = self.run_codes(car, ["continue", "retry", "exit"])
    assert f.steps == ["stopping", "ignition", "reading", "error", "ignition"] and "comma power" in car_codes.NO_ENGINE
    assert not any(r[0] in (0x04, 0x14) for _, r in car.sent)

  def test_never_during_an_unfinished_flash(self):
    self.params[UNFINISHED_ALERT] = {"text": ""}
    car = self.car()
    f = self.run_codes(car, ["exit"])
    assert f.steps == ["error"] and not car.sent and car.mode is None

  def test_daemon_picks_the_tool(self, monkeypatch):
    ran = []
    monkeypatch.setattr(eps_flashd, "Params", lambda: self.params)
    monkeypatch.setattr(eps_flashd.EpsFlasher, "run", lambda f: ran.append(type(f).__name__))
    eps_flashd.main()
    self.params[REQUEST] = IMAGE
    eps_flashd.main()
    assert ran == ["CarCodes", "EpsFlasher"]
