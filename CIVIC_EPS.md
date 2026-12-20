# 2016 Civic with modified EPS firmware

This fork runs a 2016-18 Honda Civic (Nidec, EPS 39990-TBA) on torque control with modified EPS
firmware. Firmware images and the reverse engineering live in the private `civic-nidec-eps` repo;
nothing proprietary is in this fork.

What's different from upstream:
- `launch_env.sh` forces `FINGERPRINT=HONDA_CIVIC`, and the Civic always uses the modified-EPS tune.
- opendbc (`VirtuallyChris/opendbc`): panda safety limits for the modified EPS (safety param 32:
  max 3840, 2560 above 20 m/s, rate 140/frame, driver-torque limited), torque control with a linear
  0-3840 command map, and starting torque params for the v3 firmware (`torque_data/override.toml`).
  The panda firmware is built from this safety code and reflashed automatically on first start.
- Settings > Steering Tune: shows what openpilot learned and locks it in (see below).
- `eps_tools/`: EPS flasher (MIT, RiskyBiscuit-arc/eps-tools).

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

Then engage and confirm openpilot lets go when you hold the wheel.

Read the EPS software version before flashing (`python3 eps_tools/eps-diag.py -b 1`). It should be
39990-TBA-A000/A010/A020/A030 (either separator); the flasher refuses anything else.

## Flash the EPS

Copy the firmware from the private repo to the device, keeping the stock image outside the updater tree:

```sh
scp "Civic Stock (eps-tools).rwd" civic_steer0_4x_linear_v3_*.rwd comma@<device-ip>:/data/media/0/
ssh comma@<device-ip> 'cp /data/media/0/*.rwd /data/openpilot/eps_tools/rwd/'
ssh comma@<device-ip>
cd /data/openpilot/eps_tools && python3 flash.py   # validates, stops openpilot, dry run, type FLASH
```

The starting torque params assume the v3 firmware; on other firmware steering will feel weak.
To go back, flash `Civic Stock (eps-tools).rwd` the same way. Don't use the original `Civic Stock.rwd`:
its header addresses the wrong CAN ID (0x18DA03F1), so eps-tools can't talk to the EPS with it.

## Steering Tune (lock in the learned params)

openpilot learns the steering response live, but only within +/-30% of its starting estimate.
1. Drive with openpilot engaged until Settings > Steering Tune shows Learning: valid.
2. With the car off, tap Lock In. The learned values become the new baseline on the next drive,
   and learning restarts around them.
3. Repeat over a few drives until Learned stays close to Active Baseline.

Reset to Firmware Estimate goes back to the built-in starting values. Over SSH:
`python3 -m openpilot.selfdrive.car.civic_tune [status|lock|reset]`.
