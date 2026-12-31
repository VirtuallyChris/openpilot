"""Settings > Developer > Car Trouble Codes: reads the car's trouble codes and clears them.

Runs in place of the EPS flasher (eps_flashd.py), with its plumbing: the UI sets EpsFlashRequest to CODES while the car is
off, pandad lets go of the panda, and commands and state go through the same params. The engine computer doesn't answer on
the camera's connector of a Nidec Civic, only on the OBD-II port, so this needs a comma power that's plugged in at both ends.
"""
import time
from typing import Any

from opendbc.car.can_definitions import CanData
from opendbc.car.isotp_parallel_query import IsoTpParallelQuery
from opendbc.car.structs import CarParams
from opendbc.car.uds import FUNCTIONAL_ADDRS, get_dtc_num_as_str
from openpilot.selfdrive.car.eps_flashd import UNFINISHED_ALERT, EpsFlasher

OBD_BUS, CAR_BUS = 1, 0
TIMEOUT_S = 0.5
CLEAR_TIMEOUT_S = 3.
SETTLE_S = 2.

ENGINE = 0x10
ECUS = {ENGINE: "Engine", 0x1E: "Transmission", 0x28: "Brakes", 0x30: "Steering", 0x60: "Dash", 0xB0: "Radar", 0xEF: "Gateway"}
# asked for their own lists of codes. Not the airbags (0x53), those are for a workshop
OTHERS = [e for e in ECUS if e != ENGINE]

# OBD-II services: what they're asked with, and what kind of code comes back
STORED, PENDING, PERMANENT = "stored", "pending", "permanent"
OBD_LISTS = {0x03: STORED, 0x07: PENDING, 0x0A: PERMANENT}

TEXTS = {
  "P2122": "gas pedal signal 1 too low", "P2123": "gas pedal signal 1 too high",
  "P2127": "gas pedal signal 2 too low", "P2128": "gas pedal signal 2 too high",
  "P2138": "the two gas pedal signals don't match", "P2135": "the two throttle signals don't match",
}

NO_ENGINE = "The engine computer didn't answer. It can only be reached through the OBD-II port: plug comma power into the port " + \
            "and into the harness box (car off), turn the ignition ON, then tap Retry."


def parse_obd(data: bytes) -> list[str]:
  """Codes in the answer to an OBD-II service, after its first byte: how many, then two bytes each."""
  pairs = [data[i:i + 2] for i in range(1, len(data) - 1, 2)][:data[0] if data else 0]
  return [get_dtc_num_as_str(p).upper() for p in pairs if any(p)]


def parse_uds(data: bytes) -> list[str]:
  """Codes in the answer to UDS 0x19 0x02: which status bits there are, then three bytes of code and its status. Only the ones
  that failed: a test that hasn't run yet has a status too."""
  codes = []
  for i in range(1, len(data) - 3, 4):
    if data[i + 3] & 0x0D:  # failing now, pending or confirmed
      code = get_dtc_num_as_str(data[i:i + 3]).upper()
      codes.append(code[:5] + (f"-{code[5:]}" if code[5:] != "00" else ""))
  return codes


class CarCodes(EpsFlasher):
  def __init__(self, params):
    super().__init__(params)
    self.panda: Any = None
    self.obd_bus = OBD_BUS  # where the engine computer answered
    self.uds: dict[int, int] = {}  # computers that have a list of codes of their own, and their bus
    self.result = "nothing was cleared"
    self.state.update(codes=[], engine=False)

  # --- the car ---

  def connect(self):
    if self.panda is None:
      from panda import Panda
      self.panda = Panda(disable_checks=True)
    self.diag_mode = True
    self.panda.set_safety_mode(CarParams.SafetyModel.elm327)  # and bus 1 is the OBD-II port

  def ask(self, bus: int, request: bytes, response: bytes, ecus: list[int] | None = None, timeout: float | None = None) -> dict[int, bytes]:
    """{computer: its answer}. Without `ecus` the question goes to all that know OBD-II."""
    def recv(wait_for_one=False):
      return [[CanData(addr, bytes(dat), src) for addr, dat, src in self.panda.can_recv()]]

    def send(msgs):
      for m in msgs:
        self.panda.can_send(m.address, m.dat, m.src)

    addrs = [0x18DA00F1 | e << 8 for e in (range(0x100) if ecus is None else ecus)]
    query = IsoTpParallelQuery(send, recv, bus, addrs, [request], [response], functional_addrs=FUNCTIONAL_ADDRS if ecus is None else None)
    return {(addr >> 8) & 0xFF: data for (addr, _), data in query.get_data(timeout or TIMEOUT_S).items()}

  def read_codes(self) -> tuple[bool, list[dict]]:
    """(whether the engine computer answered, codes)"""
    codes: list[dict] = []
    seen = set()

    def add(ecu, code, kind):
      if (ecu, code, kind == PERMANENT) not in seen:
        seen.add((ecu, code, kind == PERMANENT))
        codes.append({"ecu": ecu, "code": code, "kind": kind, "name": ECUS.get(ecu, f"0x{ecu:02X}"), "text": TEXTS.get(code, "")})

    engine = False
    for bus in (OBD_BUS, CAR_BUS):
      for service, kind in OBD_LISTS.items():
        for ecu, data in self.ask(bus, bytes([service]), bytes([service + 0x40])).items():
          if ecu == ENGINE:
            engine, self.obd_bus = True, bus
          for code in parse_obd(data):
            add(ecu, code, kind)
      if engine:
        break

    self.uds = {}
    for bus in (OBD_BUS, CAR_BUS):
      todo = [e for e in OTHERS if e not in self.uds]
      for ecu, data in self.ask(bus, b"\x19\x02\xff", b"\x59\x02", todo).items():
        self.uds[ecu] = bus
        for code in parse_uds(data):
          if not any(c["ecu"] == ecu and c["code"] == code[:5] and c["kind"] != PERMANENT for c in codes):
            add(ecu, code, STORED)

    self.log(f"answered: {', '.join(ECUS.get(e, hex(e)) for e in ([ENGINE] if engine else []) + sorted(self.uds)) or 'nobody'}")
    for c in codes:
      self.log(f"  {c['code']}  {c['name']}  {c['kind']}  {c['text']}")
    if not codes:
      self.log("  no codes")
    return engine, codes

  def engine_running(self) -> bool:
    data = self.ask(self.obd_bus, b"\x01\x0c", b"\x41\x0c").get(ENGINE, b"")
    return len(data) >= 2 and int.from_bytes(data[:2], "big") / 4 > 100

  # --- steps ---

  def start(self):
    self.log(f"Car trouble codes  ({time.strftime('%Y-%m-%d %H:%M:%S')})")
    if not self.params.get_bool("IsOffroad"):
      self.set_state("error", "The car was on when this started. Turn it off and start again.")
      return self.leave
    if self.params.get(UNFINISHED_ALERT):
      self.set_state("error", "An EPS flash didn't finish. Do that first, in Settings > EPS Firmware.")
      return self.error
    return self.stop_pandad

  def ignition(self, message=None):
    self.retry_step = self.ignition
    self.set_state("ignition", message or "Turn the ignition ON with the engine OFF (all the dash lights come on), then tap Continue.")
    if self.wait_command({"continue", "exit"}, poll=self.poll_panda) == "exit":
      return self.leave
    return self.read

  def read(self):
    self.set_state("reading", "Asking the car's computers for their codes ...")
    self.connect()
    engine, codes = self.read_codes()
    self.set_state(codes=codes, engine=engine)
    if not engine:
      self.set_state("error", NO_ENGINE)
      return self.error
    return self.show

  def show(self):
    detail = "These are the codes the car has stored. Clearing them turns their lights off. If the cause is still there, they come back."
    if not self.state["codes"]:
      detail = "The car has no codes stored. If a light is still on, you can clear anyway."
    self.set_state("codes", detail)
    return self.clear if self.wait_command({"clear", "exit"}) == "clear" else self.leave

  def clear(self):
    self.retry_step = self.read
    self.set_state("clearing", "Clearing the codes. Keep the ignition ON ...")
    self.connect()
    if self.engine_running():
      self.set_state("error", "The engine is running. Turn it off, turn the ignition ON without starting, then tap Retry.")
      return self.error
    refused = []
    for ecu, bus in self.uds.items():
      if any(c["ecu"] == ecu for c in self.state["codes"]):
        ok = ecu in self.ask(bus, b"\x14\xff\xff\xff", b"\x54", [ecu], CLEAR_TIMEOUT_S)
        self.log(f"{ECUS[ecu]}: {'cleared' if ok else 'did not confirm'}")
        if not ok:
          refused.append(ECUS[ecu])
    if ENGINE not in self.ask(self.obd_bus, b"\x04", b"\x44", timeout=CLEAR_TIMEOUT_S):
      self.set_state("error", "The engine computer didn't confirm. Turn the ignition OFF for 10 seconds, then ON (engine off) and tap Retry.")
      return self.error
    self.result = f"codes cleared at {time.strftime('%H:%M')}"

    time.sleep(SETTLE_S)
    engine, codes = self.read_codes()
    left = [c for c in codes if c["kind"] != PERMANENT]
    if not engine:
      detail = "The car took the command, but didn't answer afterwards."
    elif refused:
      detail = f"Cleared, except: {', '.join(refused)}. That computer didn't take the command."
    elif left:
      detail = "Cleared, but these are back already, so their cause is still there."
    elif codes:
      detail = "Cleared. Permanent codes only go away by driving, once the car has seen for itself that all is well."
    else:
      detail = "Cleared. No codes left."
    self.set_state("cleared", detail + "\nTurn the ignition OFF, wait 10 seconds, then tap Finish.", codes=codes)
    self.wait_command({"exit"})
    return self.leave

  def crashed(self):
    self.log("car_codes crashed (see cloudlog)")
    self.close_panda()
    self.retry_step = self.ignition
    self.set_state("error", "Something went wrong while talking to the car. Tap Retry or Exit.")
    return self.error
