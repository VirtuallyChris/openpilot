"""A panda connected to a Civic's EPS that can be flashed, for tests. It has only what the flasher uses of the real Panda class.

It works on CAN frames, so everything above them is the real thing: eps-update.py, opendbc's UDS client and ISO-TP, and the
panda's own check of what may be sent. The EPS keeps its state in the folder EPS_STATE, because eps-update.py runs in a
process of its own: `written` is what it received, once it's complete, and `erased` exists while it has no firmware.

Its sessions are like the real EPS's, from the log of a flash on 2026-12-31: it leaves a session after SESSION_S without a request,
stays in the programming one until then whatever it's told, and after that makes everyone wait SEED_DELAY_S for a seed."""
import json
import os
import struct
import time
from pathlib import Path

from opendbc.car.structs import CarParams
from opendbc.safety.tests.libsafety import libsafety_py

TX, RX, BUS = 0x18DA30F1, 0x18DAF130, 1
SOFTWARE_ID = b"39990-TBA-A030\x00\x00"
SEED = 0x5AC3
SESSION_S, SEED_DELAY_S = 5., 10.
DEFAULT, PROGRAMMING, EXTENDED = 1, 2, 3


class Panda:
  def __init__(self, disable_checks=True):
    self.dir = Path(os.environ["EPS_STATE"])
    self.mode, self.out, self.request, self.size = None, [], b"", 0
    self.unlocked = False
    self.received, self.length, self.block = bytearray(), 0, 0

  def health(self):
    return {"ignition_line": True, "ignition_can": False, "voltage": 12400}

  def set_safety_mode(self, mode=0, param=0):
    self.mode = (mode, param)

  def close(self):
    pass

  def can_recv(self):
    out, self.out = self.out, []
    return out

  def can_send(self, addr, dat, bus, *, fd=False, timeout=0):
    assert self.mode == (CarParams.SafetyModel.elm327, 0)
    safety = libsafety_py.libsafety
    safety.set_safety_hooks(*self.mode)
    assert safety.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, bytes(dat)))
    if (addr, bus) != (TX, BUS):
      return
    kind = dat[0] >> 4
    if kind == 0:
      self.reply(self.answer(bytes(dat[1:1 + dat[0]])))
    elif kind == 1:
      self.size, self.request = struct.unpack("!H", dat[:2])[0] & 0xFFF, bytes(dat[2:])
      self.out.append((RX, b"\x30".ljust(8, b"\x00"), BUS))
    elif kind == 2:
      self.request += bytes(dat[1:])
      if len(self.request) >= self.size:
        self.reply(self.answer(self.request[:self.size]))
    elif kind == 3:
      self.out += [(RX, f, BUS) for f in self.rest]

  def reply(self, a: bytes):
    if len(a) < 8:
      self.out.append((RX, (bytes([len(a)]) + a).ljust(8, b"\x00"), BUS))
    else:
      self.out.append((RX, struct.pack("!H", 0x1000 | len(a)) + a[:6], BUS))
      self.rest = [(bytes([0x20 | (n + 1) % 16]) + a[i:i + 7]).ljust(8, b"\x00") for n, i in enumerate(range(6, len(a), 7))]

  def secret(self) -> bytes:
    return bytes.fromhex(os.environ["EPS_SECRET"])

  def answer(self, r: bytes) -> bytes:
    path, now = self.dir / "session", time.monotonic()
    self.session, last, self.seed_from = json.loads(path.read_text()) if path.exists() else (DEFAULT, now, 0.)
    if self.session != DEFAULT and now - last > SESSION_S:
      self.seed_from = now + SEED_DELAY_S if self.session == PROGRAMMING else self.seed_from
      self.session, self.unlocked = DEFAULT, False
    try:
      return self.answer_in_session(r, now)
    finally:
      path.write_text(json.dumps((self.session, now, self.seed_from)))

  def answer_in_session(self, r: bytes, now: float) -> bytes:
    service, erased = r[0], self.dir / "erased"
    ok = bytes([service + 0x40])
    programming = self.session == PROGRAMMING
    if service == 0x3E:
      return ok + r[1:2]
    if r == b"\x22\xf1\x81" and programming:
      return b"\x7f\x22\x31"
    if r == b"\x22\xf1\x81":
      return ok + r[1:] + SOFTWARE_ID
    if service == 0x10:
      if programming or (r[1] == PROGRAMMING and not self.unlocked):
        return b"\x7f\x10\x7e"
      self.session = r[1]
      return ok + r[1:2]
    if service == 0x27 and self.session != EXTENDED:
      return b"\x7f\x27\x7f"
    if r == b"\x27\x01" and now < self.seed_from:
      return b"\x7f\x27\x37"
    if r == b"\x27\x01":
      return ok + r[1:] + struct.pack("!H", SEED)
    if r[:2] == b"\x27\x02":
      k0, k1, k2 = struct.unpack("!HHH", self.secret())
      self.unlocked = r[2:] == struct.pack("!H", ((SEED + k0) ^ (SEED * k1) % (k2 or 0x10000)) & 0xFFFF)
      return ok + r[1:2] if self.unlocked else b"\x7f\x27\x35"
    if service == 0x31 and programming:
      if r[2:4] == b"\xff\x00":
        erased.touch()
        return ok + r[1:4]
      return ok + r[1:4] + b"\x00"
    if service == 0x2E and erased.exists():
      return ok + r[1:3]
    if service == 0x34 and erased.exists():
      self.length = int.from_bytes(r[-(r[2] >> 4):], "big")
      return ok + b"\x20\x02\x02"
    if service == 0x36 and self.length and r[1] == (self.block + 1) & 0xFF:
      self.block += 1
      self.received += r[2:]
      return ok + r[1:2]
    if service == 0x37 and len(self.received) == self.length:
      (self.dir / "written").write_bytes(self.received)
      erased.unlink()
      return ok
    if service == 0x11:
      self.session = DEFAULT
      return ok + r[1:2]
    return bytes([0x7F, service, 0x22])
