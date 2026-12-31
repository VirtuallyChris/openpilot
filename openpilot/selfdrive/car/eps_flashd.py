#!/usr/bin/env python3
"""On-device EPS flasher behind Settings > EPS Firmware (Civic modified-EPS fork).

The UI picks an image in eps_tools/rwd/ by setting EpsFlashRequest. While that is set and the car is off, the
manager stops pandad and runs this daemon instead, so it owns the panda while the UI keeps running. It follows
eps_tools/flash.py: wait for ignition ON, find the EPS bus, run eps-update.py's dry run, flash on the UI's
confirmation, and write every line of output to LOG_PATH for the screen. Commands come back through
EpsFlashCommand. Only this daemon clears EpsFlashRequest, and never while eps-update.py runs, so the manager can't
hand the panda back to pandad mid-flash. If the daemon dies, eps-update.py carries on without it and the manager
restarts it: EpsFlashState's at_risk says a write had started, and it resumes at the failed-flash step. An offroad
alert says so too until a write succeeds, also after a reboot.
"""
import contextlib
import importlib.util
import os
import re
import subprocess
import time
from typing import Any

from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.car.civic_angle import NO_ANGLE_MODE_ALERT, PARAM as ANGLE_PARAM

EPS_TOOLS = os.path.join(BASEDIR, "eps_tools")
LOG_PATH = "/data/eps_flash.log" if os.path.isdir("/data") else "/tmp/eps_flash.log"
REQUEST, COMMAND, STATE = "EpsFlashRequest", "EpsFlashCommand", "EpsFlashState"
CODES = "car_codes"  # as the request: Settings > Developer > Car Trouble Codes, see car_codes.py
# The software ID from the last successful dry run. An interrupted write can leave the EPS without one, and the retry
# (after a reboot too, or with the other image) needs it to pick the unlock secret.
APP_ID = "EpsFlashAppId"
UNFINISHED_ALERT = "Offroad_EpsFlashUnfinished"
# eps-update.py writes its output here and not into a pipe, which would break and stop it mid-write if the daemon died.
# In memory, so a full disk can't stop it either.
OUTPUT_PATH = "/dev/shm/eps_update.out" if os.path.isdir("/dev/shm") else "/tmp/eps_update.out"

# eps-update.py keeps re-requesting the security-access seed while the EPS delay timer runs (common right after a
# dry run or power-up). flash.py asks to extend 120 s at a time; here the screen shows each attempt instead.
SEED_TIMEOUT_S = 600
PANDAD_EXIT_TIMEOUT_S = 30
UNFINISHED_WRITE_TIMEOUT_S = SEED_TIMEOUT_S + 300  # an eps-update.py that outlived its daemon
IDLE_TIMEOUT_S = 1800  # flash mode keeps the device on and pandad off, so don't stay in it forever
LOW_VOLTAGE = 12.0  # the screen shows it in amber
MIN_VOLTAGE = 11.0  # the EPS itself takes the ignition for off below 9 V
NO_IGNITION_MARKER = "not supported in active session"  # without the ignition, also in ACCESSORY, the EPS leaves the diagnostic session
POLL_S = 0.2
ERASE_MARKER = "Erasing flash"  # printed by eps-update.py right before the first thing that changes the EPS
PROGRESS_RE = re.compile(r"(\d+)%\|")

_tools: Any = None


def eps_tools():
  """eps_tools/flash.py, loaded by path (its folder isn't a package; it puts itself on sys.path for check_rwd)."""
  global _tools
  if _tools is None:
    spec = importlib.util.spec_from_file_location("eps_tools_flash", os.path.join(EPS_TOOLS, "flash.py"))
    assert spec is not None and spec.loader is not None
    _tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(_tools)
  return _tools


def list_images() -> tuple[str | None, list[dict]]:
  """The car's EPS version from the last fingerprint, and each image's name, checksum validity and compatibility."""
  t = eps_tools()
  car_fw, last_id = t.car_eps_fw(), t.last_app_id()
  images = []
  for path in t.find_images():
    images.append({
      "name": os.path.basename(path),
      "valid": t.validate(path),
      "compatible": t.is_compatible(car_fw, last_id, t.rwd_supported_versions(path)),
    })
  return car_fw if t.is_part_number(car_fw) else last_id, images


def has_angle_mode(name: str) -> bool:
  return "angle" in name.lower()


def image_path(name: str) -> str | None:
  return next((p for p in eps_tools().find_images() if os.path.basename(p) == name), None)


def panda_in_use() -> bool:
  """pandad, or an eps-update.py left over from a daemon that died."""
  for args in (["pgrep", "-x", "pandad"], ["pgrep", "-f", "selfdrive.pandad.pandad"], ["pgrep", "-f", "eps-update.py"]):
    if subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
      return True
  return False


def write_in_progress(params) -> bool:
  """Turning the device off now would leave the EPS without firmware."""
  state = params.get(STATE) or {}
  return bool(params.get(REQUEST)) and bool(state.get("at_risk")) and state.get("step") in ("starting", "stopping", "flashing")


class LogWriter:
  """File-like sink so flash.py's prints (bus probe) land in the log."""
  def __init__(self, log):
    self._log, self._buf = log, ""

  def write(self, s):
    self._buf += s
    while "\n" in self._buf:
      line, self._buf = self._buf.split("\n", 1)
      self._log(line)

  def flush(self):
    pass


class EpsFlasher:
  def __init__(self, params: Params):
    self.params = params
    self.tools = eps_tools()
    self.name = params.get(REQUEST) or ""
    self.path: str | None = None
    self.bus = None
    self.app_id: str | None = None
    self.warnings: list[str] = []  # from the last eps-update.py run, shown on the done screen
    self.panda = None
    self.diag_mode = False  # the bus probe and eps-update.py switch the panda to ELM327
    self.result = "exited before flashing; nothing was written to the EPS"
    self.retry_step = self.start
    self.state: dict[str, Any] = {"step": "starting", "image": self.name, "detail": "", "app_id": None, "bus": None,
                                  "ignition": None, "voltage": None, "progress": None, "at_risk": False}
    # the UI clears EpsFlashState before each request, so a write in it is one a dead daemon left unfinished
    last = params.get(STATE) or {}
    if last.get("at_risk") and last.get("step") != "finished":
      self.diag_mode = True
      self.bus = last.get("bus")
      self.state.update(at_risk=True, app_id=last.get("app_id"), bus=self.bus)
    if not self.state["at_risk"]:
      with contextlib.suppress(OSError), open(LOG_PATH, "w"):
        pass

  # --- plumbing ---

  def log(self, line: str):
    with contextlib.suppress(OSError), open(LOG_PATH, "a") as f:  # a full disk must not stop a flash
      f.write(line.rstrip() + "\n")
    cloudlog.info(f"eps_flashd: {line.rstrip()}")

  def set_state(self, step: str | None = None, detail: str | None = None, **kw):
    if step is not None:
      self.state["step"] = step
      self.log(f"\n== {step.upper()} ==")
    if detail is not None:
      self.state["detail"] = detail
      self.log(detail)
    self.state.update(kw)
    self.params.put(STATE, dict(self.state), block=True)

  def wait_command(self, allowed: set[str], poll=None) -> str:
    """Block until the UI sends one of `allowed`; runs poll() between checks. Leaves when nobody answers."""
    deadline = time.monotonic() + IDLE_TIMEOUT_S
    while time.monotonic() < deadline:
      cmd = self.params.get(COMMAND)
      if cmd:
        self.params.remove(COMMAND)
        if cmd in allowed:
          self.log(f"> {cmd}")
          return str(cmd)
      if poll is not None:
        poll()
      time.sleep(POLL_S)
    self.log(f"no answer for {IDLE_TIMEOUT_S // 60} minutes")
    return "exit"

  def run_eps_update(self, danger: bool) -> tuple[int, str]:
    assert self.path is not None
    rel = os.path.relpath(self.path, EPS_TOOLS)
    self.warnings = []
    last_id = self.params.get(APP_ID) or self.tools.last_app_id()
    cmd = self.tools.run_eps_update(rel, self.bus, danger=danger, seed_timeout=SEED_TIMEOUT_S, last_id=last_id)
    env = self.tools.subprocess_env()
    env["PYTHONUNBUFFERED"] = "1"
    self.log("$ " + " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd)))
    with open(OUTPUT_PATH, "wb") as output:
      proc = subprocess.Popen(cmd, cwd=EPS_TOOLS, env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    try:
      with open(OUTPUT_PATH, "rb") as f:
        out = self.read_output(proc, f)
    finally:
      rc = proc.wait()  # also after an exception: a retry must not share the panda with it
    self.log(f"(exit code {rc})")
    return rc, out

  def read_output(self, proc, f) -> str:
    lines, buf, last_pct, state_pct = [], b"", -5, -1
    while True:
      exited = proc.poll() is not None
      chunk = f.read()
      if not chunk:
        if exited:
          break
        time.sleep(POLL_S)
        continue
      buf += chunk
      # tqdm redraws its bar with \r, so split on both
      *parts, buf = re.split(rb"[\r\n]", buf)
      for part in parts:
        line = part.decode("utf-8", "replace").rstrip()
        if not line:
          continue
        lines.append(line)
        m = PROGRESS_RE.search(line)
        if m:
          pct = int(m.group(1))
          if pct != state_pct:
            state_pct = pct
            self.set_state(progress=pct / 100)
          if pct >= last_pct + 5 or (pct == 100 and last_pct != 100):
            # the bar itself is block glyphs the UI font lacks; keep the numbers
            self.log(f"  writing firmware: {pct:3d}%  {line.split('|')[-1].strip()}")
            last_pct = pct
          continue
        if (app_id := self.tools.unlock_id(line)) is not None:
          self.app_id = app_id
          self.set_state(app_id=self.app_id)
        if line.startswith(self.tools.WARNING_MARKER):
          self.warnings.append(line.removeprefix(self.tools.WARNING_MARKER))
        self.log(line)
    if buf.strip():
      lines.append(buf.decode("utf-8", "replace"))
      self.log(lines[-1])
    return "\n".join(lines)

  def close_panda(self):
    if self.panda is not None:
      with contextlib.suppress(Exception):
        self.panda.close()
      self.panda = None

  def poll_panda(self):
    """Ignition and battery voltage for the ignition step, read straight from the panda."""
    if time.monotonic() - getattr(self, "_last_poll", 0) < 1.0:
      return
    self._last_poll = time.monotonic()
    self.read_panda()

  def read_panda(self):
    try:
      if self.panda is None:
        from panda import Panda
        self.panda = Panda(disable_checks=True)
      health = self.panda.health()
      self.set_state(ignition=bool(health["ignition_line"] or health["ignition_can"]),
                     voltage=round(health["voltage"] / 1000, 1))
    except Exception:
      self.close_panda()
      self.set_state(ignition=None, voltage=None)

  # --- steps; each returns the next step, or None to leave flash mode ---

  def start(self):
    self.log(f"EPS flash: {self.name}  ({time.strftime('%Y-%m-%d %H:%M:%S')})")
    if not self.params.get_bool("IsOffroad"):
      self.set_state("error", "The car was on when flashing started. Turn it off and start again.")
      return self.leave
    self.path = image_path(self.name)
    if self.path is None:
      self.set_state("error", f"{self.name} isn't in eps_tools/rwd/.")
      return self.error
    if not self.tools.validate(self.path):
      self.set_state("error", f"{self.name} failed check_rwd (malformed or bad checksum). Not flashing it.")
      return self.error
    self.log(f"{self.name}: checksums valid")
    return self.stop_pandad

  def stop_pandad(self):
    self.set_state("stopping", "Waiting for openpilot to release the panda ...")
    deadline = time.monotonic() + (UNFINISHED_WRITE_TIMEOUT_S if self.state["at_risk"] else PANDAD_EXIT_TIMEOUT_S)
    while panda_in_use():
      if time.monotonic() > deadline:
        self.set_state("error", "The panda is still in use. " + ("The last write may still be running: wait, then tap Retry."
                                if self.state["at_risk"] else "Tap Retry, or reboot the device if that doesn't help."))
        return self.error
      time.sleep(0.5)
    self.log("panda released")
    if self.state["at_risk"] and self.bus is not None:
      return self.flash_failed
    return self.ignition

  def ignition(self, message=None):
    self.retry_step = self.ignition
    self.set_state("ignition", message or "Turn the ignition ON, not just to ACCESSORY, with the engine OFF (A/C off, charger on if you have one), " +
                               "then tap Continue.", progress=None)
    while True:
      cmd = self.wait_command({"continue", "exit"}, poll=self.poll_panda)
      problem = self.battery_problem()
      if cmd == "exit" or problem is None:
        break
      self.set_state(detail=problem)
    self.close_panda()
    if cmd == "exit":
      return self.leave
    if self.state["voltage"] is not None:
      self.log(f"ignition {'ON' if self.state['ignition'] else 'not detected'}, battery {self.state['voltage']} V")
    return self.probe

  def battery_problem(self) -> str | None:
    """Why it isn't safe to flash on this battery, or None."""
    volts = self.state["voltage"]
    if self.state["at_risk"] or self.params.get(UNFINISHED_ALERT):
      return None  # an EPS without firmware can't wait for a better battery, also after a reboot
    if volts is None:
      return "The battery voltage can't be read from the panda yet. Wait until the screen shows it, then tap Continue."
    if volts < MIN_VOLTAGE:
      return f"The battery is at {volts} V, too low to flash safely (at least {MIN_VOLTAGE} V). Charge it, " + \
             "or drive for a while and start again. Then tap Continue."
    return None

  def probe(self):
    self.set_state("probing", "Looking for the EPS on CAN buses 0 and 1 ...")
    addr = self.tools.rwd_can_address(self.path) or self.tools.EPS_ADDR
    self.diag_mode = True
    with contextlib.redirect_stdout(LogWriter(self.log)):
      alive = self.tools.probe_eps_buses(addr)
    if not alive:
      self.set_state("error", f"The EPS didn't answer at 0x{addr:08X} on bus 0 or 1. Is the ignition ON?")
      return self.error
    self.bus = self.tools.DEFAULT_BUS if self.tools.DEFAULT_BUS in alive else alive[0]
    self.set_state(bus=self.bus)
    self.log(f"using bus {self.bus}")
    return self.dry_run

  def dry_run(self):
    self.set_state("dry_run", "Dry run: reads the EPS version and unlocks it, then stops before erasing anything. " +
                              "If the EPS asks to wait, it retries for up to 10 minutes.")
    rc, out = self.run_eps_update(danger=False)
    if self.tools.REAL_CLIENT_MARKER not in out:
      self.set_state("error", "The dry run didn't reach a real panda. Not flashing.")
      return self.error
    if rc != 0 or self.tools.DRY_RUN_OK_MARKER not in out:
      if self.tools.SEED_LOCKOUT_MARKER in out:
        detail = "The EPS kept its security delay for 10 minutes. Leave the ignition ON and tap Retry."
      elif NO_IGNITION_MARKER in out.lower():
        detail = "The EPS says the ignition is off, so the car is probably in ACCESSORY. Nothing was erased. Switch it to ON " + \
                 "(all the dash lights come on, engine OFF), then tap Retry."
      else:
        detail = "The dry run failed (see the log). Nothing was erased."
      self.set_state("error", detail)
      return self.error
    if self.app_id:
      self.params.put(APP_ID, self.app_id, block=True)
    return self.ready

  def ready(self):
    self.set_state("ready", f"Dry run passed, the EPS unlocks as {self.app_id}. Nothing has been written yet. " +
                            "Tap Flash to write the firmware.")
    if self.wait_command({"flash", "exit"}) != "flash":
      return self.leave
    # the ignition may have been on for a long time by now
    for _ in range(3):
      self.read_panda()
      if self.state["voltage"] is not None:
        break
      time.sleep(POLL_S)
    self.close_panda()
    if (problem := self.battery_problem()) is not None:
      self.log(problem)
      return lambda: self.ignition(problem)
    return self.flash

  def set_unfinished_alert(self, show: bool):
    from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert
    set_offroad_alert(UNFINISHED_ALERT, show)

  def flash(self):
    unfinished = self.state["at_risk"] or bool(self.params.get(UNFINISHED_ALERT))
    self.set_unfinished_alert(True)  # before anything is erased, and it outlives a power cut
    self.set_state("flashing", "Writing the firmware. Don't turn the car off or touch the device.", progress=0.0,
                   at_risk=True)
    rc, out = self.run_eps_update(danger=True)
    if rc == 0:
      return self.done
    if unfinished or ERASE_MARKER in out:
      return self.flash_failed
    self.set_unfinished_alert(False)
    self.retry_step = self.flash
    self.set_state("error", "The EPS didn't let the write start. Nothing was erased, it still has its old firmware. " +
                            "Keep the ignition ON and tap Retry.", progress=None, at_risk=False)
    return self.error

  def done(self):
    self.result = f"flashed successfully at {time.strftime('%H:%M')}"
    detail = "Turn the ignition OFF, wait 10 seconds, then tap Finish. Check for an EPS light on the next start."
    if self.warnings:
      detail += "\nWarning: " + ". ".join(self.warnings) + ". If the EPS light stays on or there's no assist, flash it again."
    self.params.put_bool(ANGLE_PARAM, has_angle_mode(self.name), block=True)
    self.params.remove(NO_ANGLE_MODE_ALERT)
    self.params.remove("CarParamsCache")  # has the old EPS version, and a modified one (with a comma) means dashcam mode
    self.set_unfinished_alert(False)
    self.set_state("done", detail, progress=1.0, at_risk=False)
    self.wait_command({"exit"})
    return self.leave

  def flash_failed(self):
    self.set_state("flash_failed", "The flash failed or didn't finish, so the EPS may have no assist until it's " +
                                   "flashed. Keep the ignition ON and tap Retry. If retries keep failing, flash the " +
                                   "stock recovery image instead.")
    self.result = "the flash failed; the EPS may have no assist until it's flashed again"
    return self.flash if self.wait_command({"retry", "exit"}) == "retry" else self.leave

  def error(self):
    return self.retry_step if self.wait_command({"retry", "exit"}) == "retry" else self.leave

  def reset_panda(self):
    """eps-update.py leaves the panda in ELM327 (diagnostics) mode; put it in silent before pandad takes over."""
    try:
      from panda import Panda
      from opendbc.car.structs import CarParams
      panda = Panda(disable_checks=True)
      panda.set_safety_mode(CarParams.SafetyModel.silent)
      panda.close()
      self.log("panda set back to silent mode")
    except Exception as e:
      self.log(f"couldn't reset the panda's mode ({e}); pandad sets it when it reconnects")

  def leave(self):
    self.close_panda()
    if self.diag_mode:
      self.reset_panda()
    self.log(f"leaving flash mode ({self.result}), openpilot takes the panda back")
    self.state.update(step="finished", detail=self.result)
    self.params.put(STATE, dict(self.state), block=True)
    self.params.remove(REQUEST)
    return None

  def crashed(self):
    self.log("eps_flashd crashed (see cloudlog)")
    if self.state["at_risk"]:
      return self.flash_failed
    self.set_state("error", "The flasher crashed. Tap Retry or Exit.")
    return self.error

  def run(self):
    step = self.start
    while step is not None:
      try:
        step = step()
      except Exception:
        cloudlog.exception("eps_flashd.failed")
        time.sleep(1)
        step = self.crashed


def main():
  params = Params()
  request = params.get(REQUEST)
  if not request:
    return
  if request == CODES:
    from openpilot.selfdrive.car.car_codes import CarCodes
    CarCodes(params).run()
  else:
    EpsFlasher(params).run()


if __name__ == "__main__":
  main()
