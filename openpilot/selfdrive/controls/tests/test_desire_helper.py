from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.common.parameterized import parameterized
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.lib.desire_helper import LANE_CHANGE_SPEED_MIN, TURN_PULSE_PERIOD, DesireHelper

Desire = log.Desire
LEFT, RIGHT = {"leftBlinker": True}, {"rightBlinker": True}


def run(helper, frames=1, lateral_active=True, vEgo=5.0, **kw):
  desires = []
  for _ in range(frames):
    helper.update(car.CarState.new_message(vEgo=vEgo, **kw), lateral_active, 0.0)
    desires.append(helper.desire)
  return desires


class TestDesireHelper(OpenpilotTestCase):
  @parameterized.expand([(LEFT, Desire.turnLeft), (RIGHT, Desire.turnRight)])
  def test_blinker_asks_for_a_turn(self, blinker, desire):
    dh = DesireHelper(turn_desires=True)
    assert run(dh, **blinker) == [desire]
    assert run(dh) == [Desire.none]

  def test_no_turn(self):
    assert run(DesireHelper(), **LEFT) == [Desire.none]
    assert run(DesireHelper(turn_desires=True), **LEFT, **RIGHT) == [Desire.none]
    assert run(DesireHelper(turn_desires=True), lateral_active=False, **LEFT) == [Desire.none]
    assert run(DesireHelper(turn_desires=True), vEgo=LANE_CHANGE_SPEED_MIN + 0.1, **LEFT) == [Desire.none]

  def test_turn_is_repeated(self):
    # the model only takes the rising edge, so the desire has to drop for a frame
    desires = run(DesireHelper(turn_desires=True), frames=int(12 / DT_MDL), **LEFT)
    gaps = [i for i, d in enumerate(desires) if d == Desire.none]
    assert len(gaps) == 2
    self.assertAlmostEqual((gaps[1] - gaps[0]) * DT_MDL, TURN_PULSE_PERIOD, delta=0.1)
    assert all(d in (Desire.none, Desire.turnLeft) for d in desires)

  def test_slowing_down_with_the_blinker_on(self):
    # above 20 mph the blinker still waits for a lane change nudge, below it asks for the turn
    dh = DesireHelper(turn_desires=True)
    assert Desire.turnLeft not in run(dh, frames=20, vEgo=15.0, **LEFT)
    assert dh.lane_change_state == log.LaneChangeState.preLaneChange
    assert run(dh, frames=2, **LEFT)[-1] == Desire.turnLeft
