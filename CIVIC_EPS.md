# 2016 Civic with modified EPS firmware

This fork steers a 2016-18 Honda Civic (Nidec, EPS 39990-TBA) by angle: openpilot sends the angle it wants and the EPS turns the
wheel there itself, like in a Tesla. That needs the **Civic Angle Control** EPS firmware:
Honda's stock firmware plus the angle mode and steering down to 0 mph.
The reverse engineering lives in the private `civic-nidec-eps` repo.

With Civic Angle Control on the EPS:

| What steers | How |
|---|---|
| Honda's own lane keeping (comma unplugged) | As Honda made it |
| Regular openpilot | As on any Civic, plus some steering below 12 mph |
| This fork | By angle. With Settings > Toggles > Angle Steering off: like regular openpilot |

It is openpilot 1.0 (`5df3948e3`) with one commit on top.

What's different from upstream:
- `launch_env.sh` forces `FINGERPRINT=HONDA_CIVIC`.
- Angle Steering, on by default, with Tesla-style panda limits (`VirtuallyChris/opendbc`, safety param 64, see below). The panda firmware is built from
  this safety code and reflashed automatically on first start. With it off, steering and its limits are upstream's.
- While steering by angle, the blinker asks the model for a turn below 20 mph (see Tight turns).
- Lost steering messages no longer leave the panda blocking every later one (see below).
- `eps_tools/`: EPS flasher (MIT, RiskyBiscuit-arc/eps-tools), with the Civic Angle Control and stock images in `eps_tools/rwd/`.
- Settings > EPS Firmware: flash Civic Angle Control or stock from the device screen.
- Drives go to your own server (`API_HOST` in `openpilot/common/api.py`), on Wi-Fi, never to comma. No comma account, pairing or remote access.
- Gas and brake: mvl-boston's Nidec longitudinal (see below). While engaged with your foot on the gas, the panda lets openpilot repeat your pedal
  position to the PCM, up to the usual gas limit.
- Comma pedal: found by itself, and then openpilot presses the gas pedal instead of asking the cruise control (see below).

## Install

On the comma 3X: Settings > Software > uninstall, then at setup choose custom software and enter
`installer.comma.ai/VirtuallyChris/master`. Or over SSH:

```sh
cd /data && rm -rf openpilot && git clone --recurse-submodules https://github.com/VirtuallyChris/openpilot.git openpilot && sudo reboot
```

The first boot builds from source, which takes a while.

Coming from the fork's older version (0.10.4), the normal update does it: Settings > Software > Download, on Wi-Fi, then Install Update. openpilot 1.0 keeps its big
files on Hugging Face instead of GitHub, about 0.9 GB, and brings a new system (AGNOS 20.8). `launch_env.sh` fetches the big files if the old
updater left them out. Keep the device on power and Wi-Fi until it's back on the home screen.
The first download can fail once, because the old updater looks for the files in the old place. It tries again by itself after 5 minutes, or tap Check again.

## Check before flashing the EPS

With the car on and openpilot running:

```sh
# safety: expect hondaNidec and a safetyParam that includes 64 (Angle Steering on)
python3 -c "import openpilot.cereal.messaging as m; sm=m.SubMaster(['pandaStates']); [sm.update(1000) for _ in range(5)]; p=sm['pandaStates'][0]; print(p.safetyModel, p.safetyParam)"
# driver torque sign: turn the wheel RIGHT by hand, expect a NEGATIVE value (openpilot is left-positive)
python3 -c "import openpilot.cereal.messaging as m; sm=m.SubMaster(['carState']); [(sm.update(100), print(sm['carState'].steeringTorque)) for _ in range(50)]"
```

On an EPS without Civic Angle Control, the first drive shows a steering fault, because the EPS doesn't confirm the angle mode. openpilot then turns Angle Steering off
for the next drive and shows an alert. Flashing it from the device screen turns it back on. After flashing over SSH, set it yourself in Settings > Toggles.

## Flash the EPS

Both firmware images ship in `eps_tools/rwd/`, so they're on the device after install:
- `civic_angle_control.rwd`: Civic Angle Control, Honda's firmware plus the angle mode and steering down to 0 mph.
- `Civic Stock (eps-tools).rwd`: Honda's stock firmware, to go back. Don't use the original
  `Civic Stock.rwd`: its header addresses the wrong CAN ID (0x18DA03F1), so eps-tools can't reach the EPS with it.

On the device: **Settings > EPS Firmware**. Pick Civic Angle Control or Stock, tap Start Flash with the car off, and follow
the screen. It shows every step and the flasher's full output:
1. openpilot hands the panda to the flasher (`openpilot/selfdrive/car/eps_flashd.py`; pandad stops until you finish).
2. Ignition ON (not ACCESSORY), engine OFF. The screen shows ignition and battery voltage from the panda. Below 11.0 V, or if it can't read the voltage, it won't flash,
   unless the last write didn't finish: then the EPS needs it either way.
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

If another modified firmware (2x or 4x torque) is on the EPS, flash Civic Angle Control before driving with this version. openpilot can't always tell from
the EPS's ID which one is on it, and those steer up to four times as hard as openpilot's torque control expects.

## Car trouble codes

Settings > Developer > Car Trouble Codes lists the codes the car has stored and clears them with one button (`openpilot/selfdrive/car/car_codes.py`).
The engine computer only answers on the OBD-II port, so plug comma power into the port and into the harness box first, with the car off. Then
start with the car off, turn the ignition ON (engine off) when the screen asks, and turn it OFF again for 10 seconds at the end. Codes
whose cause is still there come back. Permanent codes only go away by driving. The airbags are left alone.

## Angle Steering

The EPS closes the loop itself, 500 times a second. The first version of the firmware was driven on 2026-12-30: it worked, but the wheel ran 0.17 to 0.25 s behind the plan,
took over a second to catch up after the driver let go, and went wide in sharp turns. The next one, driven on 2026-12-31, was better, but the steering column buzzed at about
50 Hz when the driver pulled the wheel at 3 to 25 mph. **The version here now fixes that with the same force to pull the wheel, and has only run in a simulator and an emulator,
with that whole drive replayed through it.** Next to real Teslas on their own public drives, the simulated Civic is 0.08 to 0.16 s behind, the Teslas 0.16 to 0.19 s.

All versions have the same name and the EPS can't tell which one it has. If you flashed before this update, flash again.

1. Update openpilot, then flash Civic Angle Control (Settings > EPS Firmware). After the ignition cycle there must be no EPS warning light.
2. First check the stock side: unplug the comma and use Honda's own lane keeping, or drive with Settings > Toggles > Angle Steering off. It has to
   feel like a normal Civic.
3. Parked, make sure Angle Steering is on. Changing it restarts openpilot, and it can't be changed while engaged.
4. Dry empty lot, walking speed, hands near the wheel. Engage, let it make gentle turns, then hold the wheel: openpilot must
   let go. Then build up to 10 mph corners, then a quiet road.
   Not on ice, snow or loose gravel: with little self-centering the wheel can overshoot, by several degrees in the sim.
5. A wobble, a tug the wrong way, or not letting go: take over, turn the setting off and keep the log.

How it's kept safe (`opendbc/safety/modes/honda.h`, modelled on `tesla.h`):
- The panda only allows an angle after the EPS confirms the mode on CAN (0x18F), so an angle can't be taken for a torque.
- Angle and angle change are limited by speed with the same vehicle-model checks as Tesla's (lateral acceleration and
  jerk), with a hard limit of 384 degrees and 4 degrees per message. openpilot itself stays at 3 degrees per message.
- Steering has to start from where the wheel is, and the command is zero whenever openpilot isn't steering.
- The EPS gives way bit by bit as you pull: from 1.8 Nm, down to nothing at about 3.3 Nm. After that only
  some drag is left while the wheel moves.
- Holding the wheel firmly makes openpilot let go of it, and the panda enforces that too. It takes over again after the
  wheel has been free for 0.1 s. Tesla's own EPS does this part; here Honda's watchdog would otherwise shut off steering.
- If the EPS doesn't confirm the mode, openpilot shows a steering fault and turns the setting off for the next drive.
  Flashing firmware without angle mode turns it off as well.

## Lost steering messages

The panda blocks a steering command that changes too fast, and then expects the next one to start over from zero. So a
single message lost on its way to the panda used to leave every later one blocked, without an alert. openpilot now sees
the blocked messages, starts over within a few hundredths of a second, and shows a steering fault if they keep coming back.

## Tight turns

A right-angle street turn needs about a full turn of the steering wheel within 2 to 3 seconds. The EPS turns the wheel at up to 200 deg/s, with up to twice
the force of Honda's lane keeping. In the sim, a typical Civic takes
90 degree corners with a radius of 8 to 12 m within 0.2 m. One with heavy steering ends up to 0.65 m wide and cuts them by up to 1.9 m, so watch the curb.

- Below 20 mph, one blinker on asks the driving model for a turn to that side for as long as it's on. Upstream only uses
  the blinker for lane changes, above 20 mph. After the blinker goes off the model may still want the turn for up to 5
  seconds. How well the model plans turns this way hasn't been checked. Signal when you're at the turn: too early and it
  may pick a driveway, and it does the same when you signal to pull over. Only with Angle Steering on.
- openpilot allows no curvature above 0.2 (5 m radius) and no more than 3 m/s^2 of lateral acceleration, and it doesn't slow down for a street
  corner by itself. Go in at 7 to 12 mph, and keep your thumbs out of the spokes.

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

## Comma pedal

A comma pedal sits in the wiring of the gas pedal and lets openpilot press it. The car answers its gas pedal in about 0.6 s, its cruise
control in about 1.1 s. In the sim the car then misses the planned acceleration by 0.13 m/s^2 instead of 0.21, and drives off from
a stop about as planned. It hasn't been driven yet, so try it in an empty lot first.

- **Hooking it up:** in the gas pedal's connector, and to the car's CAN bus that the harness is on (F-CAN). It needs comma's pedal firmware, and that has to be
  on the board already: nothing here flashes it. openpilot finds the pedal by its message (`0x201`, 6 bytes, bus 0) when the ignition comes on.
- **Engaging:** turn the main switch on and press SET, at any speed. RES works once there's a max speed to go back to. openpilot keeps the max speed itself (it starts at your speed, or 25 mph if you are slower), and turns the
  car's own cruise control off whenever that comes on. Brake, CANCEL and the main switch disengage. With your foot on the gas openpilot sends none.
- **How it's tuned:** `opendbc/car/honda/nidec_pedal.py` has the acceleration for each pedal position and speed, from 4 hours of this
  car driven by foot. The hill and the plan 0.6 s ahead go in as well, and a small integral corrects the rest.
- **Limits:** at most 180 of the pedal's 255 units, never together with the brake or Honda's emergency braking, and only in D, S or L. The panda blocks more than that, and any gas while openpilot isn't engaged,
  Honda's emergency braking is on or your foot is on the pedal (safety param 128). Without commands for 0.2 s the board only passes your foot through, and after 2 s of that openpilot shows a cruise fault.
- **Going back:** Settings > Toggles > Comma Pedal off, and the gas goes through the cruise control again.
