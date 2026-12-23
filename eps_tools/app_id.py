"""Which software ID unlocks the EPS.

The .rwd maps each software ID to its security-access secret. A working EPS reports its ID, but after an interrupted
flash it may report a blank one or none, and then the retry that would repair it can't pick a secret. The last ID this
EPS reported (saved at the dry run) stands in for it. IDs are never guessed: each wrong key counts toward the EPS's
security lockout.
"""
import re

PART_NUMBER = re.compile(r"^[0-9A-Z]{5},[0-9A-Z]{3},[0-9A-Z]{4}$")


def norm_id(value):
    """'-' and ',' are interchangeable separators (modified images use ','); the ECU pads with NULs."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("latin-1")
    return value.replace("-", ",").strip("\x00").strip()


def is_part_number(value):
    return value is not None and PART_NUMBER.match(norm_id(value)) is not None


def pick_app_id(live, last_known, supported):
    """The supported ID to unlock with, or None. live: what the EPS reports now (None if it didn't answer).

    last_known is used only when live isn't a part number at all: a readable ID the image doesn't list means another
    EPS or software version, and must be refused.
    """
    by_norm = {norm_id(s): s for s in supported}
    if live is not None and norm_id(live) in by_norm:
        return by_norm[norm_id(live)]
    if is_part_number(live) or last_known is None:
        return None
    return by_norm.get(norm_id(last_known))
