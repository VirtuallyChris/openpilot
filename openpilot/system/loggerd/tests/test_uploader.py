import os
import threading
import logging
import json
import requests
import zstandard as zstd
from pathlib import Path
from typing import Any
from openpilot.common.hardware.hw import Paths

from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd import uploader
from openpilot.system.loggerd.uploader import main, Status, UPLOAD_ATTR_NAME, UPLOAD_ATTR_VALUE

from openpilot.system.loggerd.tests.loggerd_tests_common import MockResponse, UploaderTestCase


class FakeLogHandler(logging.Handler):
  def __init__(self):
    logging.Handler.__init__(self)
    self.condition = threading.Condition()
    self.reset()

  def reset(self):
    with self.condition:
      self.upload_order = []
      self.upload_ignored = []

  def emit(self, record):
    try:
      j = json.loads(record.getMessage())
      with self.condition:
        if j["event"] == "upload_success":
          self.upload_order.append(j["key"])
        if j["event"] == "upload_ignored":
          self.upload_ignored.append(j["key"])
        self.condition.notify_all()
    except Exception:
      pass

  def wait_for_uploads(self, count: int, ignored: bool = False):
    uploads = self.upload_ignored if ignored else self.upload_order
    with self.condition:
      assert self.condition.wait_for(lambda: len(uploads) >= count, timeout=1), "Uploader did not process all files"

log_handler = FakeLogHandler()
cloudlog.addHandler(log_handler)


class TestUploader(UploaderTestCase):
  def setup_method(self):
    super().openpilot_setup_method()
    log_handler.reset()

  def start_thread(self):
    self.end_event = threading.Event()
    self.up_thread = threading.Thread(target=main, args=[self.end_event])
    self.up_thread.daemon = True
    self.up_thread.start()

  def join_thread(self):
    self.end_event.set()
    self.up_thread.join()

  def gen_files(self, lock=False, xattr: bytes | None = None, boot=True) -> list[Path]:
    f_paths = []
    for t in ["qlog", "rlog", "dcamera.hevc", "fcamera.hevc"]:
      f_paths.append(self.make_file_with_data(self.seg_dir, t, 1, lock=lock, upload_xattr=xattr))

    if boot:
      f_paths.append(self.make_file_with_data("boot", f"{self.seg_dir}", 1, lock=lock, upload_xattr=xattr))
    return f_paths

  def gen_order(self, seg1: list[int], seg2: list[int], boot=True) -> list[str]:
    keys = []
    if boot:
      keys += [f"boot/{self.seg_format.format(i)}.zst" for i in seg1]
      keys += [f"boot/{self.seg_format2.format(i)}.zst" for i in seg2]
    keys += [f"{self.seg_format.format(i)}/qlog.zst" for i in seg1]
    keys += [f"{self.seg_format2.format(i)}/qlog.zst" for i in seg2]
    # the big files of every drive go after the small ones
    for seg in [self.seg_format.format(i) for i in seg1] + [self.seg_format2.format(i) for i in seg2]:
      keys += [f"{seg}/{name}" for name in ("dcamera.hevc", "fcamera.hevc", "rlog.zst")]
    return keys

  def uploaded(self, key: str) -> bool:
    fn = Path(Paths.log_root()) / key.removesuffix(".zst")
    return os.getxattr(fn, UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE

  def test_upload(self):
    self.gen_files(lock=False)
    exp_order = self.gen_order([self.seg_num], [])

    self.start_thread()
    log_handler.wait_for_uploads(len(exp_order))
    self.join_thread()

    assert len(log_handler.upload_ignored) == 0, "Some files were ignored"
    assert not len(log_handler.upload_order) < len(exp_order), "Some files failed to upload"
    assert not len(log_handler.upload_order) > len(exp_order), "Some files were uploaded twice"
    for f_path in exp_order:
      assert self.uploaded(f_path), "All files not uploaded"

    assert log_handler.upload_order == exp_order, "Files uploaded in wrong order"

  def test_upload_with_wrong_xattr(self):
    self.gen_files(lock=False, xattr=b'0')
    exp_order = self.gen_order([self.seg_num], [])

    self.start_thread()
    log_handler.wait_for_uploads(len(exp_order))
    self.join_thread()

    assert len(log_handler.upload_ignored) == 0, "Some files were ignored"
    assert not len(log_handler.upload_order) < len(exp_order), "Some files failed to upload"
    assert not len(log_handler.upload_order) > len(exp_order), "Some files were uploaded twice"
    for f_path in exp_order:
      assert self.uploaded(f_path), "All files not uploaded"

    assert log_handler.upload_order == exp_order, "Files uploaded in wrong order"

  def test_upload_ignored(self):
    self.set_ignore()
    self.gen_files(lock=False)
    exp_order = self.gen_order([self.seg_num], [])

    self.start_thread()
    log_handler.wait_for_uploads(len(exp_order), ignored=True)
    self.join_thread()

    assert len(log_handler.upload_order) == 0, "Some files were not ignored"
    assert not len(log_handler.upload_ignored) < len(exp_order), "Some files failed to ignore"
    assert not len(log_handler.upload_ignored) > len(exp_order), "Some files were ignored twice"
    for f_path in exp_order:
      assert self.uploaded(f_path), "All files not ignored"

    assert log_handler.upload_ignored == exp_order, "Files ignored in wrong order"

  def test_upload_files_in_create_order(self):
    seg1_nums = [0, 1, 2, 10, 20]
    for i in seg1_nums:
      self.seg_dir = self.seg_format.format(i)
      self.gen_files(boot=False)
    seg2_nums = [5, 50, 51]
    for i in seg2_nums:
      self.seg_dir = self.seg_format2.format(i)
      self.gen_files(boot=False)

    exp_order = self.gen_order(seg1_nums, seg2_nums, boot=False)

    self.start_thread()
    log_handler.wait_for_uploads(len(exp_order))
    self.join_thread()

    assert len(log_handler.upload_ignored) == 0, "Some files were ignored"
    assert not len(log_handler.upload_order) < len(exp_order), "Some files failed to upload"
    assert not len(log_handler.upload_order) > len(exp_order), "Some files were uploaded twice"
    for f_path in exp_order:
      assert self.uploaded(f_path), "All files not uploaded"

    assert log_handler.upload_order == exp_order, "Files uploaded in wrong order"

  def test_no_upload_with_lock_file(self):
    f_paths = self.gen_files(lock=True, boot=False)
    up = uploader.Uploader("0000000000000000", str(Paths.log_root()))

    for f_path in f_paths:
      fn = f_path.with_suffix(f_path.suffix.replace(".zst", ""))
      assert all(candidate.fn != str(fn) for candidate in up.list_upload_files()), "Locked file selected for upload"

  def test_no_upload_with_xattr(self):
    f_paths = self.gen_files(lock=False, xattr=UPLOAD_ATTR_VALUE)
    up = uploader.Uploader("0000000000000000", str(Paths.log_root()))
    upload_candidates = {candidate.fn for candidate in up.list_upload_files()}
    assert upload_candidates.isdisjoint(map(str, f_paths)), "Uploaded file selected again"

  def test_clear_locks_on_startup(self, mocker):
    f_paths = self.gen_files(lock=True, boot=False)
    locks_cleared = threading.Event()
    clear_locks = uploader.clear_locks

    def clear_locks_and_signal(root):
      clear_locks(root)
      locks_cleared.set()

    mocker.patch("openpilot.system.loggerd.uploader.clear_locks", side_effect=clear_locks_and_signal)
    self.start_thread()
    assert locks_cleared.wait(timeout=1), "Uploader did not clear locks on startup"
    self.join_thread()

    for f_path in f_paths:
      lock_path = f_path.with_suffix(f_path.suffix + ".lock")
      assert not lock_path.is_file(), "File lock not cleared on startup"


class FakeServer:
  """Answers like our server. Set `url`, `put` or `approve` to what it should say."""
  def __init__(self):
    self.url: int | Exception = 200
    self.put_status: int | Exception = 200
    self.approve = False
    self.paths: list[str] = []
    self.received: dict[str, bytes] = {}
    self.enrolled: list[dict] = []
    self.headers: list[dict] = []

  # Api
  def __call__(self, dongle_id):
    return self

  def get_token(self):
    return "fake-token"

  def get(self, endpoint, path, headers, **kwargs):
    self.paths.append(path)
    self.headers.append(headers)
    if isinstance(self.url, Exception):
      raise self.url
    return MockResponse(json.dumps({"url": path, "headers": {}}), self.url)

  def post(self, endpoint, json, **kwargs):
    self.enrolled.append(json)
    if self.approve:
      self.url = 200
    return MockResponse(f'{{"approved": {str(self.approve).lower()}}}', 200)

  # requests.Session
  def put(self, url, data, headers, timeout):
    if isinstance(self.put_status, Exception):
      raise self.put_status
    body = data.read()
    if self.put_status == 200:
      self.received[url] = body
    resp: Any = MockResponse("", self.put_status)
    resp.request = requests.Request(headers={"Content-Length": str(len(body))})
    return resp


class TestOwnServer(UploaderTestCase):
  def setup_method(self):
    super().openpilot_setup_method()
    uploader.fake_upload = False
    uploader.force_wifi = False
    self.server: Any = FakeServer()
    self._fixture("monkeypatch").setattr(uploader, "Api", self.server)
    self.up = uploader.Uploader("0000000000000000", str(Paths.log_root()))
    self.up.session = self.server

  def next_name(self):
    f = self.up.next_file_to_upload(True)
    return f and f.name

  def step(self, offroad=True):
    return self.up.step(uploader.NetworkType.wifi, offroad)

  def drive(self, *names):
    return [self.make_file_with_data(self.seg_dir, n) for n in names or ("qlog.zst", "qcamera.ts", "rlog.zst", "fcamera.hevc")]

  def test_all_of_it_is_sent(self):
    files = self.drive()
    assert self.next_name() == "qlog.zst"
    while self.step():
      pass
    assert self.up.status == Status.allSent
    assert self.server.received == {f"{self.seg_dir}/{f.name}": f.read_bytes() for f in files}
    assert [h["X-Files-Left"] for h in self.server.headers] == ["3", "2", "1", "0"]

  def test_only_small_files_onroad(self):
    self.drive()
    while self.step(offroad=False):
      pass
    assert self.up.status == Status.waiting
    assert [p.split("/")[1] for p in self.server.paths] == ["qlog.zst", "qcamera.ts"]

  def test_unmetered(self):
    net = uploader.NetworkType
    assert uploader.is_unmetered(net.wifi, False)
    assert uploader.is_unmetered(net.ethernet, False)
    assert not uploader.is_unmetered(net.wifi, True)
    assert not uploader.is_unmetered(net.cell4G, False)
    assert not uploader.is_unmetered(net.none, False)

  def test_enroll(self, mocker):
    mocker.patch("openpilot.system.loggerd.uploader.get_key_pair", return_value=("RS256", "private", "public"))
    self.drive("qlog.zst")
    self.server.url = 401
    assert self.step() is False
    assert self.up.status == Status.notAllowed
    assert self.server.enrolled == [{"dongle_id": "0000000000000000", "public_key": "public", "token": "fake-token"}]

    # let in: the same file goes right after
    self.server.approve = True
    assert self.step()
    assert len(self.server.received) == 1

  def test_server_states(self):
    self.drive("qlog.zst")
    for answer, status in ((requests.ConnectionError(), Status.serverOffline), (502, Status.serverOffline), (507, Status.serverFull)):
      self.server.url = answer
      assert self.step() is False
      assert self.up.status == status
    self.server.url = 200
    assert self.step()

  def test_refused_file_is_skipped(self):
    # a name the server will never take must not hold up the rest
    self.drive("qlog.zst", "rlog.zst")
    self.server.url = 400
    assert self.step() and self.step()
    assert self.step() is None
    assert not self.server.received

  def test_cut_off_file_waits(self):
    # not marked as sent, but the others go first
    self.drive("fcamera.hevc", "rlog.zst")
    for answer in (400, 500, requests.ConnectionError()):
      self.up.aside.clear()
      self.server.put_status = answer
      assert self.step() is False
      assert list(self.up.aside) == [f"{self.seg_dir}/fcamera.hevc"]
      assert self.next_name() == "rlog.zst"

    self.server.put_status = 200
    assert self.step()
    assert self.step() is None
    assert self.up.status == Status.serverOffline
    self.up.aside.clear()
    assert self.step()
    assert set(self.server.received) == {f"{self.seg_dir}/fcamera.hevc", f"{self.seg_dir}/rlog.zst"}

  def test_what_comma_has_is_still_sent(self):
    f = self.drive("qlog.zst")[0]
    os.setxattr(f, "user.upload", b"1")
    assert self.step()

  def test_swaglog(self):
    root = Path(Paths.swaglog_root())
    root.mkdir(parents=True, exist_ok=True)
    for old in root.glob("swaglog.*"):
      old.unlink()
    n = uploader.SWAGLOG_MIN_FILES
    for i in range(n):
      (root / f"swaglog.{i:010}").write_text(f"line {i}\n")
    assert self.up.swaglog_batch() is None  # the last one is still being written

    (root / f"swaglog.{n:010}").write_text("not yet\n")
    assert self.up.next_file_to_upload(offroad=False) is None
    assert self.step()
    (path, body), = self.server.received.items()
    assert path.startswith("swaglog/0000000000--") and path.endswith(".zst")
    text = zstd.ZstdDecompressor().decompressobj().decompress(body).decode()
    assert text.splitlines() == [f"line {i}" for i in range(n)]
    assert self.up.swaglog_batch() is None
