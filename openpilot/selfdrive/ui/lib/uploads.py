from dataclasses import dataclass

from openpilot.cereal import log
from openpilot.common.api import API_HOST
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr_noop

Status = log.UploaderState.Status

DRIVES_URL = API_HOST
DRIVES_ADDRESS = API_HOST.split("://")[-1]


@dataclass(frozen=True)
class UploadInfo:
  short: str  # fits the sidebar
  text: str
  ok: bool = True


CHECKING = UploadInfo(tr_noop("CHECKING"), tr_noop("Checking your drives"))
INFO = {
  Status.allSent: UploadInfo(tr_noop("ALL SENT"), tr_noop("Every drive is on your NAS")),
  Status.uploading: UploadInfo(tr_noop("SENDING"), tr_noop("Sending to your NAS")),
  Status.noWifi: UploadInfo(tr_noop("NO WI-FI"), tr_noop("Waiting for Wi-Fi")),
  Status.waiting: UploadInfo(tr_noop("WAITING"), tr_noop("The full video goes once you park")),
  Status.serverOffline: UploadInfo(tr_noop("OFFLINE"), tr_noop("Your NAS isn't answering, trying again"), False),
  Status.notAllowed: UploadInfo(tr_noop("BLOCKED"), tr_noop("Tap Allow in the Drives app's settings"), False),
  Status.serverFull: UploadInfo(tr_noop("NAS FULL"), tr_noop("Your NAS is nearly full, make some room"), False),
}


def upload_info() -> UploadInfo:
  sm = ui_state.sm
  if sm.recv_frame["uploaderState"] == 0:
    return CHECKING
  return INFO.get(sm["uploaderState"].status.raw, CHECKING)


def format_size(mb: int) -> str:
  if mb < 1000:
    return f"{max(mb, 1)} MB"
  return f"{mb / 1000:.1f} GB" if mb < 100_000 else f"{mb / 1000:.0f} GB"


def left_to_send() -> str:
  """What isn't on the NAS yet, like "3.2 GB". Empty when it's all there."""
  us = ui_state.sm["uploaderState"]
  if us.immediateQueueCount + us.rawQueueCount == 0:
    return ""
  return format_size(us.immediateQueueSize + us.rawQueueSize)
