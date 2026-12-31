import time

import raylib_nb as rl
from openpilot.common.params import Params
from openpilot.selfdrive.car.eps_flashd import CODES, COMMAND, REQUEST, STATE
from openpilot.selfdrive.ui.layouts.settings.eps_flash import (AMBER, AWAKE_S, BLUE, BUTTON_HEIGHT, BUTTON_WIDTH, GRAY, GREEN, RED, REFRESH_S,
                                                                ROW_BG, SMALL_SIZE, START_TIMEOUT_S, TEXT_SIZE, TITLE_SIZE, WHITE, wrap)
from openpilot.selfdrive.ui.ui_state import device
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.scroll_panel import GuiScrollPanel
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.label import gui_label

MARGIN = 80
ROW_HEIGHT = 88
TITLES = {
  "starting": "Preparing", "stopping": "Preparing", "ignition": "Turn the ignition ON", "reading": "Reading the codes",
  "codes": "Car trouble codes", "clearing": "Clearing the codes", "cleared": "Cleared", "error": "Stopped", "finished": "Done",
}
BUSY = {"starting", "stopping", "reading", "clearing"}


class CarCodesScreen(Widget):
  """Settings > Developer > Car Trouble Codes, over the whole screen. The work is in openpilot/selfdrive/car/car_codes.py."""
  def __init__(self):
    super().__init__()
    self._params = Params()
    self._state: dict = {}
    self._requested_at = time.monotonic()
    self._last_refresh = 0.0
    self._scroll = GuiScrollPanel()
    self._continue_btn = Button(lambda: tr("Continue"), lambda: self._send("continue"), button_style=ButtonStyle.PRIMARY)
    self._clear_btn = Button(lambda: tr("Clear All"), lambda: self._send("clear"), button_style=ButtonStyle.PRIMARY)
    self._retry_btn = Button(lambda: tr("Retry"), lambda: self._send("retry"), button_style=ButtonStyle.PRIMARY)
    self._finish_btn = Button(lambda: tr("Finish"), lambda: self._send("exit"), button_style=ButtonStyle.PRIMARY)
    self._exit_btn = Button(lambda: tr("Exit"), lambda: self._send("exit"))
    self._cancel_btn = Button(lambda: tr("Cancel"), self._cancel)

  def show_event(self):
    super().show_event()
    if not self._params.get(REQUEST):  # never over a flash
      self._params.remove(COMMAND)
      self._params.remove(STATE)
      self._params.put(REQUEST, CODES, block=True)
    self._refresh()

  def hide_event(self):
    super().hide_event()
    device.set_override_interactive_timeout(None)

  def _send(self, cmd: str):
    self._params.put(COMMAND, cmd, block=True)

  def _cancel(self):
    # only offered before the daemon reports anything
    self._params.remove(REQUEST)

  def _refresh(self):
    self._last_refresh = time.monotonic()
    device.set_override_interactive_timeout(AWAKE_S)
    self._state = self._params.get(STATE) or {}

  def _step(self) -> str:
    return str(self._state.get("step", "starting"))

  def _buttons(self) -> list[Button]:
    if not self._state:
      return [self._cancel_btn] if time.monotonic() - self._requested_at > START_TIMEOUT_S else []
    return {
      "ignition": [self._exit_btn, self._continue_btn],
      "codes": [self._exit_btn, self._clear_btn],
      "cleared": [self._finish_btn],
      "error": [self._exit_btn, self._retry_btn],
    }.get(self._step(), [])

  def _render(self, rect: rl.Rectangle):
    if time.monotonic() - self._last_refresh > REFRESH_S:
      self._refresh()
      if self._params.get(REQUEST) != CODES:  # done, or canceled
        gui_app.pop_widget()
        return

    rl.draw_rectangle_rec(rect, rl.BLACK)
    step = self._step()
    x, w = rect.x + MARGIN, rect.width - 2 * MARGIN
    y = rect.y + MARGIN
    codes = self._state.get("codes") or []
    title = tr(TITLES.get(step, step))
    if step == "codes" and codes:
      title += f" ({len(codes)})"
    elif step in BUSY:
      title += "." * (int(time.monotonic() * 2) % 4)
    gui_label(rl.Rectangle(x, y, w, 80), title, TITLE_SIZE, RED if step == "error" else GREEN if step == "cleared" else WHITE, FontWeight.BOLD)
    y += 105

    for line in wrap(tr(self._state.get("detail") or "Waiting for openpilot to let go of the car ..."), gui_app.font(), TEXT_SIZE, w):
      rl.draw_text_ex(gui_app.font(), line, rl.Vector2(x, y), TEXT_SIZE, 0, WHITE)
      y += 55
    y += 15
    if step == "ignition" and self._state.get("ignition") is not None:
      on = self._state["ignition"]
      volts = f"   {self._state['voltage']} V" if self._state.get("voltage") is not None else ""
      gui_label(rl.Rectangle(x, y, w, 46), (tr("Ignition: ON") if on else tr("Ignition: OFF")) + volts, SMALL_SIZE, GREEN if on else AMBER)

    bottom = rect.y + rect.height - MARGIN
    if step in ("codes", "cleared", "error") and codes:
      area = rl.Rectangle(x, y, w, bottom - BUTTON_HEIGHT - 30 - y)
      y += self._scroll.update(area, rl.Rectangle(x, y, w, len(codes) * ROW_HEIGHT))
      rl.begin_scissor_mode(int(area.x), int(area.y), int(area.width), int(area.height))
      for i, c in enumerate(codes):
        self._render_code(rl.Rectangle(x, y + i * ROW_HEIGHT, w, ROW_HEIGHT - 12), c)
      rl.end_scissor_mode()

    bx = rect.x + rect.width - MARGIN
    for btn in reversed(self._buttons()):
      bx -= BUTTON_WIDTH
      btn.render(rl.Rectangle(bx, bottom - BUTTON_HEIGHT, BUTTON_WIDTH, BUTTON_HEIGHT))
      bx -= 30

  def _render_code(self, rect: rl.Rectangle, c: dict):
    rl.draw_rectangle_rounded(rect, 0.2, 10, ROW_BG)
    rl.draw_circle(int(rect.x + 34), int(rect.y + rect.height / 2), 9, {"stored": RED, "pending": AMBER}.get(c["kind"], BLUE))
    gui_label(rl.Rectangle(rect.x + 64, rect.y, 250, rect.height), c["code"], TEXT_SIZE, WHITE, FontWeight.BOLD)
    gui_label(rl.Rectangle(rect.x + 320, rect.y, 300, rect.height), tr(c["name"]), SMALL_SIZE, GRAY)
    gui_label(rl.Rectangle(rect.x + 630, rect.y, 230, rect.height), tr(c["kind"]), SMALL_SIZE, GRAY)
    gui_label(rl.Rectangle(rect.x + 870, rect.y, rect.width - 900, rect.height), tr(c["text"]), SMALL_SIZE, WHITE)
