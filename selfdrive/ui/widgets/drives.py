import numpy as np
import pyray as rl
import qrcode

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.lib.uploads import DRIVES_ADDRESS, DRIVES_URL, left_to_send, upload_info
from openpilot.system.ui.lib.application import gui_app, FontWeight, FONT_SCALE
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.lib.wrap_text import wrap_text
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import gui_label

BG_COLOR = rl.Color(51, 51, 51, 255)
DIM_COLOR = rl.Color(255, 255, 255, 170)
CHECK_COLOR = rl.Color(70, 91, 234, 255)
OK_COLOR = rl.Color(134, 255, 78, 255)
WARNING_COLOR = rl.Color(218, 202, 37, 255)


def draw_wrapped(font: rl.Font, text: str, x: float, y: float, w: float, size: int, color: rl.Color = rl.WHITE) -> float:
  """Returns where the next thing below goes."""
  for line in wrap_text(font, text, size, int(w)):
    rl.draw_text_ex(font, line, rl.Vector2(x, y), size, 0, color)
    y += size * FONT_SCALE
  return y


class DrivesStatusWidget(Widget):
  """Where the drives go, and how far along that is."""

  def _render(self, rect: rl.Rectangle):
    rl.draw_rectangle_rounded(rect, 0.025, 10, BG_COLOR)

    x, y = rect.x + 80, rect.y + 70
    w = rect.width - 160
    bold, normal = gui_app.font(FontWeight.BOLD), gui_app.font(FontWeight.NORMAL)

    y = draw_wrapped(bold, tr("Your drives"), x, y, w, 75) + 20
    y = draw_wrapped(normal, tr("Video and logs go to your own NAS after every drive, over Wi-Fi."), x, y, w, 50) + 45

    info, left = upload_info(), left_to_send()
    rl.draw_circle(int(x + 14), int(y + 30), 14, OK_COLOR if info.ok else WARNING_COLOR)
    y = draw_wrapped(bold, tr(info.text), x + 50, y, w - 50, 50)
    if left:
      y = draw_wrapped(normal, tr("{} left to send").format(left), x + 50, y + 4, w - 50, 45, DIM_COLOR)
    y += 45

    for line in (tr("Nothing goes to comma"), tr("Sent drives make room for new ones")):
      gui_label(rl.Rectangle(x, y, 60, 60), "✓", 45, color=CHECK_COLOR)
      y = max(draw_wrapped(normal, line, x + 60, y + 5, w - 60, 42), y + 60) + 5


class DrivesLinkWidget(Widget):
  """The Drives app's address, to scan with a phone."""

  def __init__(self):
    super().__init__()
    self._qr_texture: rl.Texture | None = None
    self._qr_tried = False

  def _generate_qr_code(self) -> None:
    self._qr_tried = True
    try:
      qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=10, border=3)
      qr.add_data(DRIVES_URL)
      qr.make(fit=True)

      pil_img = qr.make_image(fill_color="black", back_color="white").convert('RGBA')
      img_array = np.array(pil_img, dtype=np.uint8)

      rl_image = rl.Image()
      rl_image.data = rl.ffi.cast("void *", img_array.ctypes.data)
      rl_image.width = pil_img.width
      rl_image.height = pil_img.height
      rl_image.mipmaps = 1
      rl_image.format = rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8

      self._qr_texture = rl.load_texture_from_image(rl_image)
    except Exception:
      cloudlog.exception("QR code generation failed")

  def _render(self, rect: rl.Rectangle):
    if not self._qr_tried:
      self._generate_qr_code()

    rl.draw_rectangle_rounded(rect, 0.03, 20, BG_COLOR)

    x, y = rect.x + 56, rect.y + 48
    w = rect.width - 112
    y = draw_wrapped(gui_app.font(FontWeight.BOLD), tr("Watch your drives"), x, y, w, 64) + 8
    y = draw_wrapped(gui_app.font(FontWeight.NORMAL), tr("Scan this with your phone"), x, y, w, 42, DIM_COLOR) + 30

    font = gui_app.font(FontWeight.MEDIUM)
    address_size = 38
    text_size = measure_text_cached(font, DRIVES_ADDRESS, address_size)
    if text_size.x > w:
      address_size = int(address_size * w / text_size.x)
      text_size = measure_text_cached(font, DRIVES_ADDRESS, address_size)
    address_y = rect.y + rect.height - 48 - text_size.y

    if self._qr_texture:
      size = min(w, address_y - 30 - y)
      source = rl.Rectangle(0, 0, self._qr_texture.width, self._qr_texture.height)
      dest = rl.Rectangle(rect.x + (rect.width - size) / 2, y, size, size)
      rl.draw_texture_pro(self._qr_texture, source, dest, rl.Vector2(0, 0), 0, rl.WHITE)

    rl.draw_text_ex(font, DRIVES_ADDRESS, rl.Vector2(rect.x + (rect.width - text_size.x) / 2, address_y), address_size, 0, rl.WHITE)

  def __del__(self):
    if self._qr_texture and self._qr_texture.id != 0:
      rl.unload_texture(self._qr_texture)
