# 2016 Civic with modified EPS firmware

This fork runs a 2016-18 Honda Civic (Nidec, EPS 39990-TBA) on torque control with modified EPS
firmware. The reverse engineering lives in the private `civic-nidec-eps` repo. The two firmware images this fork
flashes (v4 and the stock recovery image) are in `eps_tools/rwd/`.

What's different from upstream:
- `launch_env.sh` forces `FINGERPRINT=HONDA_CIVIC`, and the Civic always uses the modified-EPS tune.
- opendbc (`VirtuallyChris/opendbc`): panda safety limits for the modified EPS (safety param 32:
  max 3840, 2560 above 20 m/s, rate 140/frame, driver-torque limited), torque control with a command map
  shaped to v4's response, and starting torque params for the v4 firmware (`torque_data/override.toml`).
- Steering stability for v4 (`latcontrol_torque.py`): half the torque controller's proportional gain below
  10 m/s, and latAccelFactor never below 7.5 (see below).
  The panda firmware is built from this safety code and reflashed automatically on first start.
- Settings > Steering Tune: shows what openpilot learned and locks it in (see below).
- `eps_tools/`: EPS flasher (MIT, RiskyBiscuit-arc/eps-tools), with the v4 and stock images in `eps_tools/rwd/`.
- Settings > EPS Firmware: flash v4 or stock from the device screen.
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
- `civic_steer0_4x_linear_v4_cap3500.rwd`: the modified firmware (v4).
- `Civic Stock (eps-tools).rwd`: Honda's stock firmware, to go back. Don't use the original
  `Civic Stock.rwd`: its header addresses the wrong CAN ID (0x18DA03F1), so eps-tools can't reach the EPS with it.

On the device: **Settings > EPS Firmware**. Pick Modified or Stock, tap Start Flash with the car off, and follow
the screen. It shows every step and the flasher's full output:
1. openpilot hands the panda to the flasher (`selfdrive/car/eps_flashd.py`; pandad stops until you finish).
2. Ignition ON, engine OFF. The screen shows ignition and battery voltage from the panda.
3. Finds the EPS on bus 0/1, then a dry run: reads the EPS version and unlocks it, erases nothing. The EPS
   must report 39990-TBA-A000/A010/A020/A030, or the dry run fails. That ID picks the unlock key, so it's saved
   for a retry (`EpsFlashAppId` param).
4. Tap Flash and confirm. A progress bar runs while the firmware is written.
5. Ignition OFF, wait 10 seconds, tap Finish. The panda goes back to silent mode and openpilot takes it back.

If the flash fails, keep the ignition ON and tap Retry, or flash Stock. An EPS that was interrupted mid-write may
report a blank ID or none; the retry then unlocks it with the saved one. If the EPS rejects the key, don't keep
retrying: wrong keys count toward its security lockout.

The done screen repeats any warnings, such as the EPS not confirming its reset or returning a nonzero status from its
final check. They don't mean the write failed: do the ignition cycle, then check for an EPS warning light before
driving. The log of the last run is in `/data/eps_flash.log`.

Over SSH instead: `cd /data/openpilot/eps_tools && python3 flash.py` (stops openpilot, type FLASH to confirm).

The starting torque params assume the v4 firmware; on stock firmware steering will feel weak.

## Steering Tune (lock in the learned params)

openpilot learns the steering response live, but only within +/-30% of its starting estimate.
1. Drive with openpilot engaged until Settings > Steering Tune shows Learning: valid.
2. With the car off, tap Lock In. The learned values become the new baseline on the next drive,
   and learning restarts around them.
3. Repeat over a few drives until Learned stays close to Active Baseline.

Reset to Firmware Estimate goes back to the built-in starting values. Over SSH:
`python3 -m openpilot.selfdrive.car.civic_tune [status|lock|reset]`.

## Why the steering map and gains are shaped

The EPS doesn't apply the commanded torque directly. Its LKAS servo reads the command as a target steering speed and
pushes until the wheel turns that fast. v4 raises the target 4x (stock tops out near 22 deg/s, v4 near 90) and the
torque caps to 3500, and keeps Honda's servo gains. The earlier v3 raised the servo's P gain 4x instead, which shakes
the wheel in the sim.

v4's output isn't linear in the CAN command: it's steepest near center and flattens toward the cap. So the fork:
- maps openpilot's torque through the inverse of v4's curve (`honda/interface.py`), so torque is about linear in
  EPS output,
- starts latAccelFactor at 9 and keeps it at or above 7.5, live or locked in,
- halves the torque controller's proportional gain below 10 m/s, blending back to full by 15 m/s.

This comes from a closed-loop sim of the decompiled servo with openpilot's torque controller, over a range of motor
strengths, steering weights and EPS delays, because none of those were measured. With these settings v4 turns tighter
than the stock firmware and wobbles about as much as stock does in the same sim. More gain tracks better on most of
the range, but shakes in tight turns when the steering is light and the EPS responds late. Nothing here is tested on
the road yet: make the first drive slow, in an empty lot, and treat a wobble as real: take over and report it.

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
