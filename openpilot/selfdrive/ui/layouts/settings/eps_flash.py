import os
import time

import raylib_nb as rl
from openpilot.common.params import Params
from openpilot.selfdrive.car.eps_flashd import CODES, COMMAND, LOG_PATH, REQUEST, STATE, LOW_VOLTAGE, list_images, write_in_progress
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.system.ui.lib.application import FontWeight, TextAlignment, gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import DialogResult, Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog
from openpilot.system.ui.widgets.label import gui_label

REFRESH_S = 0.25
START_TIMEOUT_S = 15.0
AWAKE_S = 600  # renewed on every refresh, so it only has to outlast a confirm dialog
MARGIN = 20
ROW_HEIGHT = 200
BUTTON_HEIGHT = 130
BUTTON_WIDTH = 400
TITLE_SIZE = 70
TEXT_SIZE = 42
SMALL_SIZE = 36
LOG_SIZE = 30
LOG_LINE = 38

GRAY = rl.Color(150, 150, 150, 255)
WHITE = rl.Color(228, 228, 228, 255)
GREEN = rl.Color(51, 171, 76, 255)
RED = rl.Color(226, 44, 44, 255)
AMBER = rl.Color(218, 165, 32, 255)
BLUE = rl.Color(70, 91, 234, 255)
ROW_BG = rl.Color(57, 57, 57, 255)
LOG_BG = rl.Color(20, 20, 20, 255)

STEPS = ["ignition", "probing", "dry_run", "flashing", "done"]
STEP_LABELS = ["Ignition", "Find EPS", "Dry run", "Flash", "Done"]
STEP_INDEX = {"starting": 0, "stopping": 0, "ignition": 0, "probing": 1, "dry_run": 2, "ready": 3, "flashing": 3,
              "flash_failed": 3, "done": 4}
TITLES = {
  "starting": "Preparing", "stopping": "Preparing", "ignition": "Turn the ignition ON", "probing": "Finding the EPS",
  "dry_run": "Dry run", "ready": "Ready to flash", "flashing": "Flashing", "done": "Flash complete",
  "flash_failed": "Flash failed", "error": "Stopped",
}
BUSY = {"starting", "stopping", "probing", "dry_run", "flashing"}


def blocked_by_flash() -> bool:
  """For everything that turns the device off: not while the EPS firmware is being written."""
  if not write_in_progress(ui_state.params):
    return False
  gui_app.push_widget(alert_dialog(tr("The EPS firmware is being written. Wait until Settings > EPS Firmware says it's done.")))
  return True


def firmware_label(name: str) -> tuple[str, str]:
  """Friendly title and one-line description for an image file name."""
  if "stock" in name.lower():
    return tr("Stock firmware"), tr("Honda's original EPS firmware. Use this to go back to stock.")
  if "angle" in name:
    return tr("Civic Angle Control"), tr("Honda's firmware plus 0 mph steering and an angle mode for this openpilot.")
  return tr("Modified firmware"), tr("Custom EPS firmware.")


class ImageRow(Widget):
  """Selectable firmware option: radio dot, friendly title, description and file name with its check result."""
  def __init__(self, image: dict, is_selected, on_select):
    super().__init__()
    self._image = image
    self._is_selected = is_selected
    self.set_click_callback(lambda: on_select(image["name"]))

  def _status(self) -> tuple[str, rl.Color]:
    if not self._image["valid"]:
      return tr("bad checksum, can't be flashed"), RED
    if self._image["compatible"] is False:
      return tr("not for this EPS"), RED
    if self._image["compatible"] is None:
      return tr("EPS not read yet"), AMBER
    return tr("matches this EPS"), GREEN

  def _render(self, rect: rl.Rectangle):
    selected = self._is_selected()
    bg = rl.Color(70, 70, 70, 255) if self.is_pressed else ROW_BG
    rl.draw_rectangle_rounded(rect, 0.12, 10, bg)
    if selected:
      rl.draw_rectangle_rounded_lines_ex(rect, 0.12, 10, 4, BLUE)
    cx, cy = rect.x + 60, rect.y + rect.height / 2
    rl.draw_ring(rl.Vector2(cx, cy), 24, 26, 0, 360, 48, WHITE)
    if selected:
      rl.draw_circle(int(cx), int(cy), 16, BLUE)

    title, desc = firmware_label(self._image["name"])
    tx, tw = rect.x + 120, rect.width - 150
    gui_label(rl.Rectangle(tx, rect.y + 18, tw, 56), title, 50, WHITE, FontWeight.MEDIUM)
    gui_label(rl.Rectangle(tx, rect.y + 78, tw, 44), desc, SMALL_SIZE, GRAY)
    status, color = self._status()
    name_w = min(measure_text_cached(gui_app.font(), self._image["name"], 30).x, tw * 0.6)
    gui_label(rl.Rectangle(tx, rect.y + 126, name_w, 40), self._image["name"], 30, rl.Color(110, 110, 110, 255))
    gui_label(rl.Rectangle(tx + name_w + 24, rect.y + 126, tw - name_w - 24, 40), status, 30, color)


def wrap(text: str, font: rl.Font, size: int, width: float) -> list[str]:
  lines: list[str] = []
  for paragraph in text.split("\n"):
    line = ""
    for word in paragraph.split(" "):
      test = f"{line} {word}" if line else word
      if line and measure_text_cached(font, test, size).x > width:
        lines.append(line)
        line = word
      else:
        line = test
    lines.append(line)
  return lines


class EpsFlashLayout(Widget):
  """Settings > EPS Firmware: pick an image in eps_tools/rwd and flash it, every step on screen (openpilot/selfdrive/car/eps_flashd.py)."""
  def __init__(self):
    super().__init__()
    self._params = Params()
    self._car_fw: str | None = None
    self._images: list[dict] = []
    self._selected: str | None = None
    self._request: str | None = None
    self._state: dict | None = None
    self._requested_at = 0.0
    self._last_refresh = 0.0
    self._awake = False
    self._log: list[str] = []
    self._log_mtime = 0.0

    self._image_rows: list[ImageRow] = []
    self._start_btn = Button(lambda: tr("Start Flash"), self._start_prompt, button_style=ButtonStyle.PRIMARY)
    self._start_btn.set_enabled(lambda: self._can_start())
    self._continue_btn = Button(lambda: tr("Continue"), lambda: self._send("continue"), button_style=ButtonStyle.PRIMARY)
    self._flash_btn = Button(lambda: tr("Flash"), self._flash_prompt, button_style=ButtonStyle.DANGER)
    self._retry_btn = Button(lambda: tr("Retry"), lambda: self._send("retry"), button_style=ButtonStyle.PRIMARY)
    self._finish_btn = Button(lambda: tr("Finish"), lambda: self._send("exit"), button_style=ButtonStyle.PRIMARY)
    self._exit_btn = Button(lambda: tr("Exit"), self._exit_prompt)
    self._cancel_btn = Button(lambda: tr("Cancel"), self._cancel_start)

  # --- state ---

  def show_event(self):
    super().show_event()
    self._load_images()
    self._refresh()

  def hide_event(self):
    super().hide_event()
    self._keep_awake(False)

  def _keep_awake(self, awake: bool):
    """The interactive timeout leaves settings and turns the display off, which would hide a running flash."""
    if awake or self._awake:
      device.set_override_interactive_timeout(AWAKE_S if awake else None)
    self._awake = awake

  def _load_images(self):
    try:
      self._car_fw, images = list_images()
      # modified firmware first, the stock recovery image last
      self._images = sorted(images, key=lambda i: ("stock" in i["name"].lower(), i["name"]))
    except Exception as e:
      self._car_fw, self._images = None, []
      self._log = [f"couldn't read eps_tools/rwd: {e}"]
    names = [i["name"] for i in self._images]
    if self._selected not in names:
      usable = [i["name"] for i in self._images if i["valid"] and i["compatible"] is not False]
      # default to the newest modified image, else whatever is usable
      mods = [n for n in usable if "stock" not in n.lower()]
      self._selected = (sorted(mods) or usable or [None])[-1]
    self._image_rows = [ImageRow(i, lambda n=i["name"]: self._selected == n, self._select) for i in self._images]

  def _refresh(self):
    self._last_refresh = time.monotonic()
    self._request = self._params.get(REQUEST)
    self._state = self._params.get(STATE)
    try:
      mtime = os.path.getmtime(LOG_PATH)
      if mtime != self._log_mtime:
        self._log_mtime = mtime
        with open(LOG_PATH, errors="replace") as f:
          self._log = f.read().splitlines()[-200:]
    except OSError:
      pass

  def _flash_mode(self) -> bool:
    return bool(self._request) and self._request != CODES

  def _step(self) -> str:
    if self._state is None or self._state.get("step") == "finished":
      return "starting"
    return str(self._state.get("step", "starting"))

  def _send(self, cmd: str):
    self._params.put(COMMAND, cmd, block=True)

  def _select(self, name: str):
    self._selected = name

  def _image_info(self) -> dict | None:
    return next((i for i in self._images if i["name"] == self._selected), None)

  def _can_start(self) -> bool:
    info = self._image_info()
    return ui_state.is_offroad() and not self._request and info is not None and info["valid"] and info["compatible"] is not False

  # --- actions ---

  def _start_prompt(self):
    if not ui_state.is_offroad():
      gui_app.push_widget(alert_dialog(tr("Turn the car off before flashing.")))
      return

    def confirm(result: DialogResult):
      if result == DialogResult.CONFIRM:
        self._params.remove(COMMAND)
        self._params.remove(STATE)
        self._params.put(REQUEST, self._selected, block=True)
        self._requested_at = time.monotonic()
        self._refresh()

    text = (tr("<h2>Flash {}?</h2>").format(firmware_label(self._selected or "")[0]) +
            tr("<p>openpilot stops talking to the car until you tap Finish. The screen walks you through ignition, " +
               "a dry run, and the flash itself.</p><p>Keep the engine off the whole time. A battery charger is a good idea.</p>"))
    gui_app.push_widget(ConfirmDialog(text, tr("Start"), rich=True, callback=confirm))

  def _flash_prompt(self):
    def confirm(result: DialogResult):
      if result == DialogResult.CONFIRM:
        self._send("flash")

    app_id = (self._state or {}).get("app_id") or "?"
    text = (tr("<h2>Write {} to the EPS?</h2>").format(firmware_label(self._request or "")[0]) +
            tr("<p>EPS reports {}. The flash takes about a minute.</p>" +
               "<p>Don't turn the car off or touch the device until it says complete.</p>").format(app_id))
    gui_app.push_widget(ConfirmDialog(text, tr("Flash"), rich=True, callback=confirm))

  def _exit_prompt(self):
    if not (self._state or {}).get("at_risk"):
      self._send("exit")
      return

    def confirm(result: DialogResult):
      if result == DialogResult.CONFIRM:
        self._send("exit")

    text = tr("<h2>Leave without a working flash?</h2><p>The EPS may have no power assist until it's flashed. " +
              "Steering will be heavy. Flash the stock recovery image as soon as you can.</p>")
    gui_app.push_widget(ConfirmDialog(text, tr("Exit Anyway"), rich=True, callback=confirm))

  def _cancel_start(self):
    # only offered before the daemon reports anything, so nothing has touched the EPS
    self._params.remove(REQUEST)
    self._refresh()

  # --- drawing ---

  def _render(self, rect: rl.Rectangle):
    if time.monotonic() - self._last_refresh > REFRESH_S:
      self._refresh()
      self._keep_awake(self._flash_mode())
    if self._flash_mode():
      self._render_flash(rect)
    else:
      self._render_idle(rect)

  def _text(self, rect, text, size=TEXT_SIZE, color=WHITE, weight=FontWeight.NORMAL, align=TextAlignment.LEFT):
    gui_label(rect, text, size, color, weight, alignment=align)

  def _paragraph(self, x, y, width, text, size=TEXT_SIZE, color=WHITE, line=None) -> float:
    font = gui_app.font(FontWeight.NORMAL)
    line = line or int(size * 1.3)
    y_end = float(y)
    for i, ln in enumerate(wrap(text, font, size, width)):
      rl.draw_text_ex(font, ln, rl.Vector2(x, y + i * line), size, 0, color)
      y_end = y + (i + 1) * line
    return y_end

  def _render_idle(self, rect: rl.Rectangle):
    x, w = rect.x + MARGIN, rect.width - 2 * MARGIN
    y = rect.y + MARGIN
    self._text(rl.Rectangle(x, y, w, 70), tr("EPS Firmware"), TITLE_SIZE, weight=FontWeight.BOLD)
    y += 90
    eps = self._car_fw or tr("unknown until the car has been on with openpilot running")
    self._text(rl.Rectangle(x, y, w, 50), tr("EPS on this car: {}").format(eps), TEXT_SIZE, GRAY)
    y += 80

    if not self._images:
      self._text(rl.Rectangle(x, y, w, 60), tr("No .rwd images in eps_tools/rwd/"), TEXT_SIZE, RED)
    for row in self._image_rows:
      row.render(rl.Rectangle(x, y, w, ROW_HEIGHT - 20))
      y += ROW_HEIGHT

    y += 10
    self._paragraph(x, y, w - BUTTON_WIDTH - 40,
                    tr("Start with the car off. The screen then asks for ignition ON (engine off), checks the EPS " +
                       "with a dry run that erases nothing, and only flashes after you confirm. " +
                       "Total about 3 minutes."), SMALL_SIZE, GRAY)

    last = self._state if (self._state or {}).get("step") == "finished" else None
    if last is not None and last.get("detail") and last.get("image") != CODES:
      self._text(rl.Rectangle(x, rect.y + rect.height - BUTTON_HEIGHT - 70, w, 50),
                 tr("Last run: {}, {}").format(firmware_label(last.get("image", ""))[0], last["detail"]), SMALL_SIZE, GRAY)
    self._start_btn.render(rl.Rectangle(rect.x + rect.width - MARGIN - BUTTON_WIDTH,
                                        rect.y + rect.height - MARGIN - BUTTON_HEIGHT, BUTTON_WIDTH, BUTTON_HEIGHT))

  def _render_stepper(self, x, y, w, step):
    idx = STEP_INDEX.get(step, -1)
    seg = w / len(STEPS)
    for i, label in enumerate(STEP_LABELS):
      cx = x + i * seg
      done = i < idx or step == "done"
      current = i == idx and step != "done"
      failed = current and step in ("flash_failed", "error")
      color = RED if failed else GREEN if done else BLUE if current else rl.Color(80, 80, 80, 255)
      rl.draw_rectangle_rounded(rl.Rectangle(cx, y, seg - 16, 12), 1.0, 4, color)
      self._text(rl.Rectangle(cx, y + 22, seg - 16, 44), f"{i + 1}  {tr(label)}", SMALL_SIZE,
                 WHITE if (current or done) else GRAY, FontWeight.MEDIUM)

  def _render_flash(self, rect: rl.Rectangle):
    step = self._step()
    st = self._state or {}
    x, w = rect.x + MARGIN, rect.width - 2 * MARGIN
    y = rect.y + MARGIN

    self._render_stepper(x, y, w, step)
    y += 100

    title = tr(TITLES.get(step, step))
    color = RED if step in ("flash_failed", "error") else GREEN if step == "done" else WHITE
    self._text(rl.Rectangle(x, y, w, 80), title, TITLE_SIZE, color, FontWeight.BOLD)
    if step in BUSY:
      dots = "." * (int(time.monotonic() * 2) % 4)
      tw = measure_text_cached(gui_app.font(FontWeight.BOLD), title, TITLE_SIZE).x
      self._text(rl.Rectangle(x + tw + 6, y, 120, 80), dots, TITLE_SIZE, color, FontWeight.BOLD)
    y += 95

    detail = st.get("detail") or tr("Waiting for the flasher to start ...")
    y = self._paragraph(x, y, w, detail, TEXT_SIZE) + 12

    chips = [firmware_label(self._request or "")[0]]
    if step == "ignition":
      if st.get("ignition") is not None:
        chips.append(tr("Ignition: {}").format(tr("ON") if st["ignition"] else tr("OFF")))
      if st.get("voltage") is not None:
        chips.append(tr("Battery: {} V").format(st["voltage"]))
    if st.get("bus") is not None:
      chips.append(tr("Bus: {}").format(st["bus"]))
    if st.get("app_id"):
      chips.append(tr("EPS: {}").format(st["app_id"]))
    low_v = step == "ignition" and st.get("voltage") is not None and st["voltage"] < LOW_VOLTAGE
    self._text(rl.Rectangle(x, y, w, 46), "   •   ".join(chips), SMALL_SIZE, AMBER if low_v else GRAY)
    y += 60

    progress = st.get("progress")
    if step in ("flashing", "done") and progress is not None:
      bar = rl.Rectangle(x, y, w - 160, 36)
      rl.draw_rectangle_rounded(bar, 1.0, 8, rl.Color(70, 70, 70, 255))
      fill = rl.Rectangle(bar.x, bar.y, max(bar.height, bar.width * progress), bar.height)
      rl.draw_rectangle_rounded(fill, 1.0, 8, GREEN if step == "done" else BLUE)
      self._text(rl.Rectangle(bar.x + bar.width + 20, y - 4, 140, 44), f"{progress * 100:.0f}%", TEXT_SIZE, WHITE,
                 FontWeight.BOLD)
      y += 60

    buttons = self._buttons(step)
    bottom = rect.y + rect.height - MARGIN
    log_rect = rl.Rectangle(x, y, w, bottom - y - (BUTTON_HEIGHT + 30 if buttons else 0))
    self._render_log(log_rect)

    bx = rect.x + rect.width - MARGIN
    for btn in reversed(buttons):
      bx -= BUTTON_WIDTH
      btn.render(rl.Rectangle(bx, bottom - BUTTON_HEIGHT, BUTTON_WIDTH, BUTTON_HEIGHT))
      bx -= 30

  def _buttons(self, step: str) -> list[Button]:
    if self._state is None or self._state.get("step") == "finished":
      return [self._cancel_btn] if time.monotonic() - self._requested_at > START_TIMEOUT_S else []
    return {
      "ignition": [self._exit_btn, self._continue_btn],
      "ready": [self._exit_btn, self._flash_btn],
      "done": [self._finish_btn],
      "flash_failed": [self._exit_btn, self._retry_btn],
      "error": [self._exit_btn, self._retry_btn],
    }.get(step, [])

  def _render_log(self, rect: rl.Rectangle):
    if rect.height < LOG_LINE * 2:
      return
    rl.draw_rectangle_rounded(rect, 0.03, 8, LOG_BG)
    pad = 16
    n = int((rect.height - 2 * pad) // LOG_LINE)
    lines = self._log[-n:] if n > 0 else []
    rl.begin_scissor_mode(int(rect.x), int(rect.y), int(rect.width), int(rect.height))
    for i, line in enumerate(lines):
      color = GRAY
      if line.startswith("=="):
        color = WHITE
      elif "Traceback" in line or "Error" in line or "FAILED" in line or "failed" in line:
        color = RED
      elif line.startswith("> "):
        color = BLUE
      self._text(rl.Rectangle(rect.x + pad, rect.y + pad + i * LOG_LINE, rect.width - 2 * pad, LOG_LINE),
                 line.replace("\t", "  "), LOG_SIZE, color)
    rl.end_scissor_mode()
