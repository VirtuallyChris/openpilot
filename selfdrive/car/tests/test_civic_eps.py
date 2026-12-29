import math
import sys

import pytest

import cereal.messaging as messaging
from opendbc.car import structs
from opendbc.car.honda import nidec_long
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, CarControllerParams
from opendbc.car.vehicle_model import VehicleModel
from openpilot.selfdrive.car import civic_angle, civic_tune, eps_flashd
from openpilot.selfdrive.car.eps_flashd import APP_ID, COMMAND, REQUEST, STATE
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle

IMAGE = "civic_steer0_v6_angle.rwd"


class FakeParams(dict):
  def put(self, key, value):
    self[key] = value

  put_bool = put_bool_nonblocking = put

  def remove(self, key):
    self.pop(key, None)

  def get_bool(self, key):
    return bool(self.get(key))


def test_longitudinal_gets_the_plan():
  # opendbc imports messaging only if it can: without it the plan lookahead and the release boost silently stay off
  assert nidec_long.messaging is messaging
  CP = CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)
  assert nidec_long.NidecLongController(CP, CarControllerParams(CP)).plan_sm is not None


@pytest.mark.parametrize("learned, locked", [(9.1234, 9.123), (6.3, 7.5), (5.3, 7.5), (5.2, None), (99.0, None)])
def test_lock_in(learned, locked):
  msg = messaging.new_message('liveTorqueParameters', valid=True)
  msg.liveTorqueParameters.liveValid = True
  msg.liveTorqueParameters.latAccelFactorFiltered = learned
  msg.liveTorqueParameters.frictionCoefficientFiltered = 0.04
  params = FakeParams({"LiveTorqueParameters": msg.to_bytes()})
  tune, _ = civic_tune.lock_in(params)
  assert (tune["latAccelFactor"] if tune else None) == locked


class TestAngleMode:
  @staticmethod
  def interface(params):
    return civic_angle.enable_angle_mode(CarInterface(CarInterface.get_non_essential_params(CAR.HONDA_CIVIC)), params)

  def test_only_when_turned_on(self):
    CI = self.interface(FakeParams())
    assert CI.CP.steerControlType == "torque" and not CI.CP.safetyConfigs[-1].safetyParam & 64 and CI.CC.angle_steer is None
    CI = self.interface(FakeParams({civic_angle.PARAM: True}))
    assert CI.CP.steerControlType == "angle" and CI.CP.safetyConfigs[-1].safetyParam & 64
    assert CI.CC.angle_steer is not None and CI.CS.angle_mode
    # keeps what torqued learned for when it's turned off again
    assert CI.CP.lateralTuning.which() == "torque"

  @pytest.mark.parametrize("confirms, speed, stays_on", [(True, 10., True), (False, 0., True), (False, 10., False)])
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

  def test_controlsd_steers_by_angle(self):
    CP = self.interface(FakeParams({civic_angle.PARAM: True})).CP
    # LatControlAngle has no torque params to update
    assert not hasattr(LatControlAngle, "update_live_torque_params")
    LaC = LatControlAngle(CP, None, 0.01)
    CS, VM = structs.CarState(), VehicleModel(CP)
    CS.vEgo = 10.
    lp = messaging.new_message("liveParameters").liveParameters
    _, angle, _ = LaC.update(True, CS, VM, lp, False, -0.02, False, 0.1)
    assert VM.calc_curvature(math.radians(angle), 10., 0.) == pytest.approx(0.02, rel=1e-3)


class TestEpsFlasher:
  @pytest.fixture(autouse=True)
  def setup(self, monkeypatch, tmp_path):
    monkeypatch.setattr(eps_flashd, "LOG_PATH", str(tmp_path / "eps_flash.log"))
    monkeypatch.setattr(eps_flashd, "PANDAD_EXIT_TIMEOUT_S", 0)
    monkeypatch.setattr(eps_flashd, "panda_in_use", lambda: False)
    monkeypatch.setattr(eps_flashd.time, "sleep", lambda s: None)
    self.params = FakeParams({REQUEST: IMAGE})

  def flasher(self, commands=()):
    """A flasher whose UI answers each prompt with the next command; steps records every step it shows."""
    f = eps_flashd.EpsFlasher(self.params)
    answers = iter(commands)
    f.wait_command = lambda allowed, poll=None: next(c for c in answers if c in allowed)
    f.reset_panda = lambda: None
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
    results = iter([(1, ""), (0, "")])
    f.run_eps_update = lambda danger: next(results)
    assert f.flash() == f.flash_failed
    assert self.params[STATE]["at_risk"]
    assert f.flash_failed() == f.flash
    assert f.flash() == f.done
    f.done()
    assert not self.params[STATE]["at_risk"]

  @pytest.mark.parametrize("image, stays_on", [(IMAGE, True), ("Civic Stock (eps-tools).rwd", False)])
  def test_angle_steering_needs_its_firmware(self, image, stays_on):
    self.params.update({REQUEST: image, civic_angle.PARAM: True})
    self.flasher(["exit"]).done()
    assert self.params[civic_angle.PARAM] == stays_on

  def test_crash_during_a_write_waits_for_it_then_offers_retry(self, monkeypatch, tmp_path):
    # the child prints far more than a pipe holds, then leaves a marker: it must reach the end although reading crashed
    marker = tmp_path / "finished"
    code = f"print('x' * 1000000)\nopen({str(marker)!r}, 'w').close()"
    monkeypatch.setattr(eps_flashd.eps_tools(), "run_eps_update", lambda *a, **kw: [sys.executable, "-c", code])
    f = self.flasher(["exit"])
    f.bus = 1

    def crash(proc):
      raise RuntimeError
    f.read_output = crash
    f.ignition = f.flash
    f.run()
    assert marker.exists()
    assert f.steps == ["stopping", "flashing", "flash_failed"]
    assert self.params[STATE]["at_risk"] and self.params[STATE]["step"] == "finished"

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
    f = eps_flashd.EpsFlasher(self.params)
    self.params[COMMAND] = "flash"
    polls = []

    def poll():
      polls.append(1)
      self.params[COMMAND] = "exit"
    assert f.wait_command({"continue", "exit"}, poll) == "exit"
    assert len(polls) == 1
