#!/usr/bin/env python3
import io
import json
import os
import random
import requests
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field

import zstandard as zstd

from cereal import log
import cereal.messaging as messaging
from openpilot.common.api import Api, get_key_pair
from openpilot.common.utils import LOG_COMPRESSION_LEVEL, get_upload_stream
from openpilot.common.params import Params
from openpilot.common.realtime import set_core_affinity
from openpilot.system.hardware.hw import Paths
from openpilot.system.loggerd.xattr_cache import getxattr, setxattr
from openpilot.common.swaglog import cloudlog

# Sends every drive to our own server (common/api.py has its address), all of it: the logs and the full size video.
# Only on Wi-Fi or ethernet that isn't metered. While driving, only the small files go.

NetworkType = log.DeviceState.NetworkType
Status = log.UploaderState.Status

UPLOAD_ATTR_NAME = 'user.upload.nas'  # not comma's 'user.upload': what comma already has still goes to our server
UPLOAD_ATTR_VALUE = b'1'

IMMEDIATE_FOLDERS = ("crash", "boot")
IMMEDIATE_PRIORITY = {"qlog": 0, "qlog.zst": 0, "qcamera.ts": 1}

ASIDE_TIME = 600.  # s: a file the server had trouble with waits this long, so the others get their turn
STATUS_INTERVAL = 5.  # s

# the system log comes in many small files, they're sent together
SWAGLOG_MIN_FILES = 30
SWAGLOG_MAX_FILES = 100

allow_sleep = bool(int(os.getenv("UPLOADER_SLEEP", "1")))
force_wifi = os.getenv("FORCEWIFI") is not None
fake_upload = os.getenv("FAKEUPLOAD") is not None


class FakeRequest:
  def __init__(self):
    self.headers = {"Content-Length": "0"}


class FakeResponse:
  def __init__(self):
    self.status_code = 200
    self.request = FakeRequest()


@dataclass
class UploadFile:
  name: str
  key: str
  fn: str
  size: int
  parts: list[str] = field(default_factory=list)  # more than one file on disk, sent as one

  @property
  def immediate(self) -> bool:
    return self.key.split("/")[0] in IMMEDIATE_FOLDERS or self.name in IMMEDIATE_PRIORITY


def get_directory_sort(d: str) -> list[str]:
  # ensure old format is sorted sooner
  o = ["0", ] if d.startswith("2024-") else ["1", ]
  return o + [s.rjust(10, '0') for s in d.rsplit('--', 1)]

def listdir_by_creation(d: str) -> list[str]:
  if not os.path.isdir(d):
    return []

  try:
    paths = [f for f in os.listdir(d) if os.path.isdir(os.path.join(d, f))]
    paths = sorted(paths, key=get_directory_sort)
    return paths
  except OSError:
    cloudlog.exception("listdir_by_creation failed")
    return []

def clear_locks(root: str) -> None:
  for logdir in os.listdir(root):
    path = os.path.join(root, logdir)
    try:
      for fname in os.listdir(path):
        if fname.endswith(".lock"):
          os.unlink(os.path.join(path, fname))
    except OSError:
      cloudlog.exception("clear_locks failed")

def is_unmetered(network_type, metered: bool) -> bool:
  return force_wifi or (network_type in (NetworkType.wifi, NetworkType.ethernet) and not metered)


class Uploader:
  def __init__(self, dongle_id: str, root: str, pm: messaging.PubMaster | None = None):
    self.dongle_id = dongle_id
    self.api = Api(dongle_id)
    self.session = requests.Session()
    self.root = root
    self.pm = pm

    self.aside: dict[str, float] = {}  # key: when to try it again
    self.status = Status.unknown
    self.queue: list[UploadFile] = []

    # stats for last successfully uploaded file
    self.last_filename = ""
    self.last_time = 0.
    self.last_speed = 0.

  def list_upload_files(self) -> list[UploadFile]:
    """Everything that's not on the server yet, in the order it goes: boot and crash logs, the small files of every
    drive, then the rest. Oldest first, the deleter starts there too."""
    files = []
    for logdir in listdir_by_creation(self.root):
      path = os.path.join(self.root, logdir)
      try:
        names = os.listdir(path)
      except OSError:
        continue

      if any(name.endswith(".lock") for name in names):
        continue

      for name in sorted(names, key=lambda n: (IMMEDIATE_PRIORITY.get(n, 1000), n)):
        key = os.path.join(logdir, name)
        fn = os.path.join(path, name)
        try:
          if getxattr(fn, UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE or not os.path.isfile(fn):
            continue
          files.append(UploadFile(name, key, fn, os.path.getsize(fn)))
        except OSError:
          # deleter could have deleted, so skip
          cloudlog.event("uploader_getxattr_failed", key=key, fn=fn)

    return sorted(files, key=lambda f: 0 if f.key.split("/")[0] in IMMEDIATE_FOLDERS else 1 if f.immediate else 2)

  def swaglog_batch(self) -> UploadFile | None:
    """The oldest part of the system log that's not on the server yet, once there's enough of it."""
    root = Paths.swaglog_root()
    try:
      names = sorted(n for n in os.listdir(root) if n.startswith("swaglog.") and n.rsplit(".", 1)[-1].isdigit())
    except OSError:
      return None

    parts, size, mtime = [], 0, 0.
    for name in names[:-1]:  # the last one is still being written
      fn = os.path.join(root, name)
      try:
        if getxattr(fn, UPLOAD_ATTR_NAME) != UPLOAD_ATTR_VALUE:
          st = os.stat(fn)
          parts.append(fn)
          size += st.st_size
          mtime = st.st_mtime
      except OSError:
        continue
      if len(parts) == SWAGLOG_MAX_FILES:
        break

    if len(parts) < SWAGLOG_MIN_FILES:
      return None
    key = f"swaglog/{parts[0].rsplit('.', 1)[-1]}--{int(mtime)}.zst"
    return UploadFile("swaglog", key, parts[0], size, parts)

  def next_file_to_upload(self, offroad: bool) -> UploadFile | None:
    self.queue = self.list_upload_files()

    now = time.monotonic()
    self.aside = {k: t for k, t in self.aside.items() if t > now}
    ready = [f for f in self.queue if f.key not in self.aside]
    if ready and ready[0].immediate:
      return ready[0]
    if not offroad:
      return None

    swaglog = self.swaglog_batch()
    if swaglog is not None and swaglog.key not in self.aside:
      return swaglog
    return ready[0] if ready else None

  def publish(self) -> None:
    if self.pm is None:
      return
    immediate = [f.size for f in self.queue if f.immediate]
    raw = [f.size for f in self.queue if not f.immediate]

    msg = messaging.new_message('uploaderState', valid=True)
    us = msg.uploaderState
    us.immediateQueueCount = len(immediate)
    us.immediateQueueSize = min(sum(immediate) // 10**6, 2**32 - 1)  # MB
    us.rawQueueCount = len(raw)
    us.rawQueueSize = min(sum(raw) // 10**6, 2**32 - 1)  # MB
    us.lastTime = self.last_time
    us.lastSpeed = self.last_speed
    us.lastFilename = self.last_filename
    us.status = self.status
    self.pm.send('uploaderState', msg)

  def set_status(self, status) -> None:
    self.status = status
    self.publish()

  def get_stream(self, f: UploadFile, key: str) -> io.BufferedIOBase:
    if not f.parts:
      stream, _ = get_upload_stream(f.fn, key.endswith('.zst') and not f.fn.endswith('.zst'))
      return stream

    out = io.BytesIO()
    with zstd.ZstdCompressor(level=LOG_COMPRESSION_LEVEL).stream_writer(out, closefd=False) as w:
      for part in f.parts:
        try:
          with open(part, "rb") as p:
            w.write(p.read())
        except FileNotFoundError:  # logmessaged keeps a limited number of them
          continue
    out.seek(0)
    return out

  def enroll(self) -> bool:
    """Introduce this device to the server. True once it's let in."""
    _, _, public_key = get_key_pair()
    resp = self.api.post("v1/enroll", timeout=10, session=self.session,
                         json={"dongle_id": self.dongle_id, "public_key": public_key, "token": self.api.get_token()})
    approved = resp.status_code == 200 and bool(json.loads(resp.text).get("approved"))
    cloudlog.event("upload_enroll", status_code=resp.status_code, approved=approved)
    return approved

  def get_url(self, key: str, headers: dict[str, str]):
    return self.api.get("v1.4/" + self.dongle_id + "/upload_url/", timeout=10, session=self.session, path=key,
                        headers=headers, access_token=self.api.get_token())

  def do_upload(self, f: UploadFile, key: str) -> tuple:
    """(response, whether the file itself was sent)"""
    # what's left after this one, for the app
    others = [q.size for q in self.queue if q.key != f.key]
    left = {"X-Files-Left": str(len(others)), "X-Bytes-Left": str(sum(others))}

    url_resp = self.get_url(key, left)
    if url_resp.status_code in (401, 403) and self.enroll():
      url_resp = self.get_url(key, left)
    if url_resp.status_code != 200:
      return url_resp, False

    url_resp_json = json.loads(url_resp.text)
    url = url_resp_json['url']
    headers = url_resp_json['headers']
    cloudlog.debug("upload_url v1.4 %s %s", url, str(headers))

    if fake_upload:
      return FakeResponse(), True

    with self.get_stream(f, key) as stream:
      try:
        return self.session.put(url, data=stream, headers=headers, timeout=(30, 60)), True
      except requests.RequestException:
        self.aside[f.key] = time.monotonic() + ASIDE_TIME
        raise

  def upload(self, f: UploadFile, key: str, network_type: int) -> bool:
    fn, sz = f.fn, f.size
    cloudlog.event("upload_start", key=key, fn=fn, sz=sz, network_type=network_type)

    status = Status.uploading
    stat, sent = None, False
    last_exc = None
    if sz == 0:
      # tag files of 0 size as uploaded
      success = True
    else:
      start_time = time.monotonic()
      try:
        stat, sent = self.do_upload(f, key)
      except FileNotFoundError:
        # the deleter was here first
        return True
      except Exception as e:
        last_exc = (e, traceback.format_exc())
      dt = time.monotonic() - start_time

      code = stat.status_code if stat is not None else None
      success = code in (200, 201, 412, 413) or (code == 400 and not sent)
      if stat is not None and code in (200, 201):
        content_length = int(stat.request.headers.get("Content-Length", 0))
        self.last_filename, self.last_time, self.last_speed = key, dt, (content_length / 1e6) / dt
        cloudlog.event("upload_success", key=key, fn=fn, sz=sz, content_length=content_length,
                       network_type=network_type, speed=self.last_speed)
      elif success:
        # already there, or nothing the server will ever take
        cloudlog.event("upload_ignored", key=key, fn=fn, sz=sz, network_type=network_type, status_code=code)
      else:
        cloudlog.event("upload_failed", status_code=code, exc=last_exc, key=key, fn=fn, sz=sz, network_type=network_type)
        if code in (401, 403):
          status = Status.notAllowed
        elif code == 507:
          status = Status.serverFull
        elif code in (None, 502, 503, 504):
          status = Status.serverOffline
        else:
          self.aside[f.key] = time.monotonic() + ASIDE_TIME

    if success:
      # tag file as uploaded
      for part in f.parts or [fn]:
        try:
          setxattr(part, UPLOAD_ATTR_NAME, UPLOAD_ATTR_VALUE)
        except FileNotFoundError:
          pass
        except OSError:
          cloudlog.event("uploader_setxattr_failed", key=key, fn=part, sz=sz)

    self.set_status(status)
    return success

  def step(self, network_type: int, offroad: bool) -> bool | None:
    f = self.next_file_to_upload(offroad)
    if f is None:
      if not self.queue:
        self.set_status(Status.allSent)
      elif not offroad:
        self.set_status(Status.waiting)
      else:
        self.set_status(Status.serverOffline)  # only files it had trouble with are left
      return None

    if self.status in (Status.unknown, Status.allSent, Status.noWifi, Status.waiting):
      self.status = Status.uploading
    self.publish()

    # qlogs and bootlogs need to be compressed before uploading
    key = f.key
    if key.endswith(('qlog', 'rlog')) or (key.startswith('boot/') and not key.endswith('.zst')):
      key += ".zst"

    return self.upload(f, key, network_type)


def wait(sm: messaging.SubMaster, seconds: float, exit_event: threading.Event,
         was: tuple[bool, bool], state: Callable[[], tuple[bool, bool]], publish: Callable[[], None]) -> None:
  """Until the time is up, or parking, driving off or another network changes what there is to do."""
  start = last_publish = time.monotonic()
  while not exit_event.is_set() and (now := time.monotonic()) - start < seconds:
    if now - last_publish > STATUS_INTERVAL:
      publish()
      last_publish = now
    sm.update(int(1000 * min(1., seconds)))
    if state() != was:
      break


def main(exit_event: threading.Event = None) -> None:
  if exit_event is None:
    exit_event = threading.Event()

  try:
    set_core_affinity([0, 1, 2, 3])
  except Exception:
    cloudlog.exception("failed to set core affinity")

  clear_locks(Paths.log_root())

  params = Params()
  dongle_id = params.get("DongleId")

  if dongle_id is None:
    cloudlog.info("uploader missing dongle_id")
    raise Exception("uploader can't start without dongle id")

  sm = messaging.SubMaster(['deviceState'])
  pm = messaging.PubMaster(['uploaderState'])
  uploader = Uploader(dongle_id, Paths.log_root(), pm)

  def state() -> tuple[bool, bool]:
    return params.get_bool("IsOffroad"), is_unmetered(sm['deviceState'].networkType, sm['deviceState'].networkMetered)

  backoff = 0.1
  while not exit_event.is_set():
    sm.update(0)
    offroad, online = now = state()

    if online:
      success = uploader.step(sm['deviceState'].networkType.raw, offroad)
    else:
      success = None
      uploader.queue = uploader.list_upload_files()
      uploader.set_status(Status.noWifi if uploader.queue else Status.allSent)

    if success is None:
      backoff = 60 if offroad else 5
    elif success:
      backoff = 0.1
    else:
      cloudlog.info("upload backoff %r", backoff)
      backoff = min(backoff*2, 120)
    if allow_sleep:
      if success:
        time.sleep(0.01)
      else:
        wait(sm, backoff + random.uniform(0, backoff), exit_event, now, state, uploader.publish)


if __name__ == "__main__":
  main()
