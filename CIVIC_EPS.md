# 2016 Civic with modified EPS firmware

This fork runs a 2016-18 Honda Civic (Nidec, EPS 39990-TBA) on torque control with modified EPS
firmware. The reverse engineering lives in the private `civic-nidec-eps` repo. The two firmware images this fork
flashes (v6 and the stock recovery image) are in `eps_tools/rwd/`.

What's different from upstream:
- `launch_env.sh` forces `FINGERPRINT=HONDA_CIVIC`, and the Civic always uses the modified-EPS tune.
- opendbc (`VirtuallyChris/opendbc`): panda safety limits for the modified EPS (safety param 32:
  max 3840, 2560 above 20 m/s, rate 140/frame, driver-torque limited), torque control with a command map
  shaped to v5's response, and starting torque params for the v5 and v6 firmware (`torque_data/override.toml`).
  The panda firmware is built from this safety code and reflashed automatically on first start.
- Tight turns: a separate steering controller below about 25 mph, and the blinker asks the model for a turn
  below 20 mph (see below).
- Angle Steering, off by default: the EPS steers to an angle by itself, with Tesla-style panda limits (safety param
  64, see below).
- Steering stability (`latcontrol_torque.py`): latAccelFactor never below 7.5, and a lower proportional gain
  below 15 m/s (see below).
- Settings > Steering Tune: shows what openpilot learned and locks it in (see below).
- `eps_tools/`: EPS flasher (MIT, RiskyBiscuit-arc/eps-tools), with the v6 and stock images in `eps_tools/rwd/`.
- Settings > EPS Firmware: flash v6 or stock from the device screen.
- Gas and brake: mvl-boston's Nidec longitudinal (see below).

## Install

On the comma 3X: Settings > Software > uninstall, then at setup choose custom software and enter
`installer.comma.ai/VirtuallyChris/master`. Or over SSH:

```sh
cd /data && rm -rf openpilot && git clone --recurse-submodules https://github.com/VirtuallyChris/openpilot.git openpilot && sudo reboot
```

The first boot builds from source, which takes a while.

## Check before flashing the EPS

With the car on and openpilot running:

```sh
# safety: expect hondaNidec and a safetyParam that includes 32
python3 -c "import cereal.messaging as m; sm=m.SubMaster(['pandaStates']); [sm.update(1000) for _ in range(5)]; p=sm['pandaStates'][0]; print(p.safetyModel, p.safetyParam)"
# driver torque sign: turn the wheel RIGHT by hand, expect a NEGATIVE value (openpilot is left-positive)
python3 -c "import cereal.messaging as m; sm=m.SubMaster(['carState']); [(sm.update(100), print(sm['carState'].steeringTorque)) for _ in range(50)]"
```

Then engage and confirm openpilot releases the wheel when you hold it.

## Flash the EPS

Both firmware images ship in `eps_tools/rwd/`, so they're on the device after install:
- `civic_steer0_v6_angle.rwd`: the modified firmware (v6). With Angle Steering off it steers exactly like v5.
- `Civic Stock (eps-tools).rwd`: Honda's stock firmware, to go back. Don't use the original
  `Civic Stock.rwd`: its header addresses the wrong CAN ID (0x18DA03F1), so eps-tools can't reach the EPS with it.

On the device: **Settings > EPS Firmware**. Pick Modified or Stock, tap Start Flash with the car off, and follow
the screen. It shows every step and the flasher's full output:
1. openpilot hands the panda to the flasher (`selfdrive/car/eps_flashd.py`; pandad stops until you finish).
2. Ignition ON, engine OFF. The screen shows ignition and battery voltage from the panda. Below 11.8 V, or if it can't read the voltage, it won't flash.
3. Finds the EPS on bus 0/1, then a dry run: reads the EPS version and unlocks it, erases nothing. The EPS
   must report 39990-TBA-A000/A010/A020/A030, or the dry run fails. That ID picks the unlock key, so it's saved
   for a retry (`EpsFlashAppId` param).
4. Tap Flash and confirm. A progress bar runs while the firmware is written. Don't turn the car off, and don't unplug or
   hold the power button of the device. Reboot, Power Off and Install Update don't work until it's done.
5. Ignition OFF, wait 10 seconds, tap Finish. The panda goes back to silent mode and openpilot takes it back. If nobody
   answers a question on the screen for 30 minutes, it finishes by itself.

If the flash fails, keep the ignition ON and tap Retry, or flash Stock. The home screen shows a red alert until a write
has succeeded, also after a reboot. An EPS that was interrupted mid-write may
report a blank ID or none; the retry then unlocks it with the saved one. If the EPS rejects the key, don't keep
retrying: wrong keys count toward its security lockout.

The done screen repeats any warnings, such as the EPS not confirming its reset or returning a nonzero status from its
final check. They don't mean the write failed: do the ignition cycle, then check for an EPS warning light before
driving. The log of the last run is in `/data/eps_flash.log`.

Over SSH instead: `cd /data/openpilot/eps_tools && python3 flash.py` (stops openpilot, type FLASH to confirm).

The steering code assumes v5 or v6. If you have an older modified firmware (v2 to v4), flash v6 before driving with this
version: all of them report the same ID, so openpilot can't tell which one is on the EPS. On older or stock firmware
steering is weak in turns.

## Angle Steering (v6 only, off by default)

Normally openpilot sends a torque and corrects it as the wheel moves. With Angle Steering on, it sends the angle it wants
and the EPS turns the wheel there itself, 500 times a second. The peak force is the same as before, so it can't turn
harder, only more precisely. **It has only run in a simulator and an emulator, never in a car.**

1. Update openpilot, then flash v6 (Settings > EPS Firmware). If you flashed an earlier v6 on 2026-12-29, flash this one
   over it: the earlier ones overshoot, can shake, or let go of the wheel with a jolt. After the ignition cycle there must be no EPS warning light.
2. Leave Angle Steering off for the first drives. The steering should feel exactly like v5, and the logs show how strong
   the motor really is and how much friction the steering has. The angle numbers come from other Civics' logs.
3. Parked, turn on Settings > Steering Tune > Angle Steering. It takes effect on the next drive.
4. Dry empty lot, walking speed, hands near the wheel. Engage, let it make gentle turns, then hold the wheel: openpilot must
   let go. Then build up to 10 mph corners, then a quiet road.
   Not on ice, snow or loose gravel: with little self-centering the wheel can overshoot, by about 20 degrees in the sim.
5. A wobble, a tug the wrong way, or not letting go: take over, turn the setting off and keep the log.

How it's kept safe (`opendbc/safety/modes/honda.h`, modelled on `tesla.h`):
- The panda only allows an angle after the EPS confirms the mode on CAN (0x18F), so an angle can't be taken for a torque.
- Angle and angle change are limited by speed with the same vehicle-model checks as Tesla's (lateral acceleration and
  jerk), with a hard limit of 384 degrees and 4 degrees per message. openpilot itself stays at 3 degrees per message.
- Steering has to start from where the wheel is, and the command is zero whenever openpilot isn't steering.
- The EPS gives way bit by bit as you pull: from about 1.25 Nm, down to nothing at about 2.25 Nm. After that only
  some drag is left while the wheel moves.
- Holding the wheel firmly makes openpilot let go of it, and the panda enforces that too. It takes over again after the
  wheel has been free for 0.3 s. Tesla's own EPS does this part; here Honda's watchdog would otherwise shut off steering.
- If the EPS doesn't confirm the mode, openpilot shows a steering fault and turns the setting off for the next drive.
  Flashing firmware without angle mode turns it off as well.

While it's on, nothing is learned for Steering Tune, and what was learned stays. The simulator's weak spots: a car with a
weaker motor than assumed cuts or runs wide in tight corners, by meters in a very tight one at 10 mph.

## Steering Tune (lock in the learned params)

openpilot learns the steering response live, but only within +/-30% of its starting estimate.
1. Drive with openpilot engaged until Settings > Steering Tune shows Learning: valid.
2. With the car off, tap Lock In. The learned values become the new baseline on the next drive,
   and learning restarts around them.
3. Repeat over a few drives until Learned stays close to Active Baseline.

Reset to Firmware Estimate goes back to the built-in starting values. Over SSH:
`python3 -m openpilot.selfdrive.car.civic_tune [status|lock|reset]`.

## Lost steering messages

The panda blocks a steering command that changes too fast, and then expects the next one to start over from zero. So a
single message lost on its way to the panda used to leave every later one blocked, without an alert. openpilot now sees
the blocked messages, starts over within a few hundredths of a second, and shows a steering fault if they keep coming back.

## Tight turns

A right-angle street turn needs about a full turn of the steering wheel within 2 to 3 seconds. v4 was strong enough for
that but not fast enough: under full command the wheel tops out near 79 deg/s. Its stiff servo also let the steering
wheel ring on the torsion bar, and Honda's firmware takes that for a driver and backs off.

- v5 firmware: a softer servo with room to turn the wheel at up to 280 deg/s. The peak force is the same as v4.
- Below 9 m/s (20 mph), `civic_low_speed.py` plans a smooth wheel motion to the angle openpilot wants, at up to 200
  deg/s, and computes the command that makes the servo follow it. It blends into the torque controller by 12 m/s.
- Below 20 mph, one blinker on asks the driving model for a turn to that side for as long as it's on. Upstream only uses
  the blinker for lane changes, above 20 mph. After the blinker goes off the model may still want the turn for up to 5
  seconds. How well the model plans turns this way hasn't been checked. Signal when you're at the turn: too early and it
  may pick a driveway, and it does the same when you signal to pull over.

What still limits a turn: openpilot allows no curvature above 0.2 (5 m radius) and no more than 3 m/s^2 of lateral
acceleration, and it doesn't slow down for a street corner by itself. Go in at 7 to 12 mph. Holding the wheel makes the
EPS back off as before, but hands off the wheel now turns in much faster, and in the sim it spins back at over 300
deg/s for a moment as the car straightens out: keep your thumbs out of the spokes.

If your steering is heavier than assumed, the wheel can stop short of the angle and the car runs wide, up to 3 m in the
sim: help it round. The low-speed controller has no integrator to push harder, because every version tried shook the
wheel in the sim.

## Why the steering map and gains are shaped

The EPS doesn't apply the commanded torque directly. Its LKAS servo reads the command as a target steering speed and
pushes in proportion to how far the wheel is from that speed. So the fork:
- maps openpilot's torque through the inverse of v5's curve (`honda/interface.py`), so torque is about linear in
  EPS output while the wheel is still,
- starts latAccelFactor at 9 and keeps it at or above 7.5, live or locked in,
- halves the torque controller's proportional gain at 10 m/s, blending back to full by 15 m/s.

This comes from a closed-loop sim of the decompiled servo with openpilot's own code, over a range of motor strengths,
steering weights and EPS delays, because none of those were measured. Nothing here is tested on the road yet: make the
first drive slow, in an empty lot, and treat a wobble as real: take over and report it.

Above 20 m/s the panda safety limit (2560) is below the top of the map, so full output isn't available at highway
speed. Tunes locked in on an earlier firmware's map are ignored, so lock in again after a few drives.

## Gas and brake (Nidec longitudinal)

The Civic's PCM isn't commanded an acceleration. openpilot sends a target speed and a gas cap, and the PCM's
own cruise servo decides the throttle, which is why stock openpilot feels delayed and doesn't follow the
plan. This fork uses mvl-boston's Nidec longitudinal work (ported from his `mdx-pedaltest` branch into
`opendbc/car/honda/nidec_long.py`): the target-speed lead and gas cap are learned per speed band from how the
car answers, launches from a stop use a stock-shaped command, the gas restarts quickly after braking or a
gas-pedal override, and the brake gain and coast decel are learned per speed band.

It learns while you drive, so the first few drives are the least refined. Learned values are saved once a
minute in the `HondaNidecLongLearned` param. To start over:
`rm /data/params/d/HondaNidecLongLearned` with the car off.
