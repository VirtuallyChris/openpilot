# EPS firmware for this fork

This fork ships two images for the 2016-18 Civic EPS (39990-TBA-A000..A030): Civic Angle Control
(`civic_angle_control.rwd`, Honda's firmware plus 0 mph steering and the angle mode) and the stock recovery image. Flash them from Settings > EPS Firmware, or with `python3 flash.py` over SSH.
See CIVIC_EPS.md at the repo root.

## Upstream eps-tools notes

This folder is intentionally retained. No `.rwd` firmware files are
distributed by eps-tools. Supply your own image for the exact EPS ECU,
retain a validated stock recovery image, and follow [the main README](../README.md).
Firmware files are ignored by Git. Do not commit them.

## Recommended flashing

Add the tools to your openpilot fork root and commit them. Once the fork is
installed on the comma, run the guided flasher from `/data/openpilot/eps_tools/`.
A standalone device copy under `/data/media/0/eps_tools/` is an alternative,
not the fork integration location. See the main README for both installations.
From the installed tools folder:

```sh
python3 flash.py
```

It handles selection, validation, power prompts, bus detection, and a recommended
dry run before explicit flash confirmation. Its optional EPS communication check
is a sanity check, not an indication that the flash failed. `eps-diag.py --recovery`
adds troubleshooting guidance when investigating an unsuccessful flash.
`eps-update.py` remains the older manual alternative and the guided tool's backend.
