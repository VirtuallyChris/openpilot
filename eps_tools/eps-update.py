import gzip
import os
import struct
import sys
import time
import tqdm
import traceback
from argparse import ArgumentParser
from app_id import norm_id, pick_app_id
from opendbc.car.structs import CarParams
from rwd_format.x5a import x5a
from panda import Panda
from opendbc.car.uds import UdsClient, SESSION_TYPE, ACCESS_TYPE, ROUTINE_CONTROL_TYPE, ROUTINE_IDENTIFIER_TYPE, DATA_IDENTIFIER_TYPE, RESET_TYPE, \
                            MessageTimeoutError, NegativeResponseError
from unittest import mock

# Honda EPS firmware decryption-key DID. Not present in stock opendbc
# DATA_IDENTIFIER_TYPE (only the old flasher-branch opendbc defined it).
FLASH_DECRYPTION_KEY = 0xF101

# NRCs that mean the ECU's security-access delay timer is running — waiting and
# re-requesting the seed is the only way through. 0x35 (invalid key) is
# deliberately absent: re-sending a key increments the ECU's failed-attempt
# counter and restarts the timer, making the lockout worse.
SEED_DELAY_NRCS = {0x36: 'exceed number of attempts', 0x37: 'required time delay not expired'}
INVALID_KEY_NRC = 0x35
SEED_RETRY_INTERVAL_S = 10.0
DEFAULT_SEED_TIMEOUT_S = 120.0
# The EPS refuses security access for a period after power-up and immediately
# after a session change; don't send the first seed request into that window.
SESSION_SETTLE_S = 0.5
# "not supported in active session", for a session change and for any other request
SESSION_CHANGE_NRC, SESSION_NRC = 0x7E, 0x7F
# The EPS leaves a diagnostic session after about 5 s without a request. While waiting out its delay timer it has to hear from
# us more often than that. And the programming session, where a dry run leaves it, ends no other way: there it needs silence.
KEEP_ALIVE_S = 2.0
SESSION_END_S = 8.0
SESSION_END_TRIES = 3

# Checksum constants and validation are canonical in check_rwd.py.
# The former duplicate validator was retired: unknown lengths used to pass,
# and its checksum assertion could be disabled by optimized Python.

def auto_int(i):
  return int(i, 0)

def read_file(fn):
  f_name, f_ext = os.path.splitext(fn)
  open_fn = open
  if f_ext == ".gz":
    open_fn = gzip.open
  f_name, f_ext = os.path.splitext(f_name)

  with open_fn(fn, 'rb') as f:
    f_data = f.read()

  return f_data

def validate_fw(fw, skip_checksum):
  from check_rwd import validate_container, validate_firmware
  validate_container(fw)
  if not skip_checksum:
    validate_firmware(fw)


def calculate_session_key(const_bytes, seed_bytes):
  k0, k1, k2 = struct.unpack('!HHH', const_bytes)
  seed = struct.unpack('!H', seed_bytes)[0]
  if k2 == 0:
    k2 = 0x10000

  key = ((seed + k0) ^ (seed * k1) % k2) & 0xFFFF
  return struct.pack('!H', key)

def get_uds_client(can_addr, bus, use_mock=False):
  if not use_mock:
    try:
      panda = Panda(disable_checks=True)
      panda.set_safety_mode(CarParams.SafetyModel.elm327)
    except Exception as e:
      raise SystemExit(f"Could not open the Panda ({e}). Stop openpilot, check the connection, "
                       "or pass --mock to rehearse without hardware.") from e
    uds_client = UdsClient(panda, can_addr, bus=bus)
    print("Using real client")
  else:
    mock_helper = mock.patch('opendbc.car.uds.UdsClient', autospec=True)
    uds_client = mock_helper.start()
    uds_client.security_access.return_value = b'1234'
    uds_client.request_download.return_value = 514
    uds_client.read_data_by_identifier.return_value = b'39990-TG7-A060\x00\x00'
    print("Using mock client")

  return uds_client

def read_app_id(uds_client):
  """The software ID the EPS reports, or None. It may not have one to report after an interrupted flash."""
  try:
    app_id = uds_client.read_data_by_identifier(DATA_IDENTIFIER_TYPE.APPLICATION_SOFTWARE_IDENTIFICATION)
  except (MessageTimeoutError, NegativeResponseError) as e:
    print(f"Application Software ID could not be read ({e})")
    return None
  print(f"Application Software ID = {app_id}")
  return app_id

def get_seed_secret(fw, app_id, last_app_id=None):
  """The image's security-access secret for this EPS, looked up by software ID (see app_id.py)."""
  headers = fw.file_headers
  ids = [bytes(v.value) for v in headers[3].values]
  use = pick_app_id(app_id, last_app_id, ids)
  if use is None:
    raise RuntimeError(f"Couldn't find software seed for software application ID {app_id} (last known ID: {last_app_id}). "
                       "After an interrupted flash, pass the ID the EPS had before it with --last-app-id")
  if app_id is None or norm_id(app_id) != norm_id(use):
    print("The EPS isn't reporting a valid software ID (can happen after an interrupted flash). Using its last known one")
  print(f"Unlocking as software ID {norm_id(use)}")
  return headers[4].values[ids.index(use)].value

def get_can_address(fw):
  return 0x18da00f1 | struct.unpack('!B', fw.file_headers[2].values[0].value)[0] << 8

def leave_last_session(uds_client):
  """Right after a dry run the EPS is still in the programming session, and refuses to start over. Wait until it has left that."""
  for _ in range(SESSION_END_TRIES):
    try:
      uds_client.diagnostic_session_control(SESSION_TYPE.DEFAULT)
      return
    except NegativeResponseError as e:
      if e.error_code != SESSION_CHANGE_NRC:
        return
    print(f"  the EPS hasn't finished the last run yet, waiting {SESSION_END_S:.0f}s")
    time.sleep(SESSION_END_S)
  # An EPS without firmware may never leave it. Go on, it says so itself if that doesn't work.

def wait_in_session(uds_client, seconds):
  """Sleep, but keep the EPS from leaving the diagnostic session meanwhile."""
  while seconds > 0:
    time.sleep(min(KEEP_ALIVE_S, seconds))
    seconds -= KEEP_ALIVE_S
    try:
      uds_client.tester_present()
    except (MessageTimeoutError, NegativeResponseError):
      pass  # the next seed request shows what's wrong

def request_seed(uds_client, timeout_s):
  """Request a security-access seed, waiting out the ECU's delay timer.

  Per ISO 14229 the ECU restarts its security-access delay timer at power-up if
  the failed-attempt counter was non-zero when it lost power, so a seed request
  made seconds after ignition-on can be refused with NRC 0x37 even on the first
  attempt of a session. Retry on a slow interval until the timer expires.
  """
  deadline = time.monotonic() + timeout_s
  started = time.monotonic()
  attempt = 0
  reentered = False
  while True:
    attempt += 1
    try:
      seed = uds_client.security_access(ACCESS_TYPE.REQUEST_SEED)
      if attempt > 1:
        print(f"  seed granted after {time.monotonic() - started:.0f}s ({attempt} attempts)")
      return seed
    except NegativeResponseError as e:
      if e.error_code == SESSION_NRC and attempt > 1 and not reentered:
        reentered = True  # it left the session during the wait after all
        uds_client.diagnostic_session_control(SESSION_TYPE.EXTENDED_DIAGNOSTIC)
        time.sleep(SESSION_SETTLE_S)
        continue
      if e.error_code not in SEED_DELAY_NRCS:
        raise
      reason = SEED_DELAY_NRCS[e.error_code]
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        print(f"  still refused ({reason}) after {timeout_s:.0f}s over {attempt} attempts.")
        print("  The EPS security-access lockout has not expired. Leave the ignition ON")
        print("  (engine OFF) and retry with a longer --seed-timeout.")
        raise
      wait = min(SEED_RETRY_INTERVAL_S, remaining)
      print(f"  attempt {attempt}: {reason} — waiting {wait:.0f}s "
            f"({remaining:.0f}s of {timeout_s:.0f}s budget left)")
      wait_in_session(uds_client, wait)

def check_dependencies(uds_client):
  """Ask the EPS to check what was written, and show its answer.

  A refused or unanswered check fails the flash. A nonzero status only warns: Honda's values aren't documented, so it
  may not mean a bad write.
  """
  status = uds_client.routine_control(ROUTINE_CONTROL_TYPE.START, ROUTINE_IDENTIFIER_TYPE.CHECK_PROGRAMMING_DEPENDENCIES)
  print(f"  the EPS answered, status bytes: {bytes(status or b'').hex() or 'none'}")
  if any(status or b''):
    print(f"WARNING: the EPS's own check of the new firmware returned status {bytes(status).hex()}, not zero. " +
          "It may have rejected the write")
  return status

def reset_ecu(uds_client):
  """The write is finished by now, so an unanswered reset (the EPS may reboot first) isn't a failed flash."""
  try:
    return uds_client.ecu_reset(RESET_TYPE.HARD)
  except Exception as e:
    print(f"WARNING: the EPS didn't confirm the reset ({e}). The write is complete, turning the ignition off resets it")
    return None

def leave_diagnostic_session(uds_client):
  """Drop back to the default session so the EPS isn't left in extended/programming."""
  try:
    uds_client.diagnostic_session_control(SESSION_TYPE.DEFAULT)
    print("Returned EPS to default diagnostic session.")
  except Exception as e:
    print(f"Could not return EPS to default session ({e}) — power-cycle the car.")


if __name__ == "__main__":
  parser = ArgumentParser()
  parser.add_argument("rwd", help="RWD firmware file to flash")
  parser.add_argument("-b", "--bus", default=1, type=auto_int, help="CAN bus number (default 1)")
  parser.add_argument("--debug", action="store_true", help="Enable debug output")
  parser.add_argument("--danger", action="store_true", help="Run in danger mode that actually performs mutating actions")
  parser.add_argument("--skip-checksum", action="store_true", help="Skip firmware checksum validation (not recommended — an image with bad checksums can brick the EPS)")
  parser.add_argument("--mock", action="store_true", help="Rehearse the dry-run flow with a mock client instead of a Panda")
  parser.add_argument("--seed-timeout", default=DEFAULT_SEED_TIMEOUT_S, type=float,
                      help=f"Seconds to keep retrying the security-access seed request while the EPS "
                           f"reports a delay/lockout (default {DEFAULT_SEED_TIMEOUT_S:.0f})")
  parser.add_argument("--last-app-id", help="Software ID the EPS last reported (e.g. 39990-TBA-A030), used to unlock it "
                                            "only if it reports no valid one after an interrupted flash")
  args = parser.parse_args()

  try:
    fw = x5a(read_file(args.rwd))
    validate_fw(fw, args.skip_checksum)
  except (OSError, ValueError) as e:
    raise SystemExit(f"Image validation failed: {e}") from e

  print(fw)

  can_addr = get_can_address(fw)
  print(f"Connecting to CAN address 0x{can_addr:08X}")
  uds_client = get_uds_client(can_addr, args.bus, args.mock)
  # --danger must never proceed on the mock fallback — it would "succeed" without
  # programming the EPS.
  if args.danger and isinstance(uds_client, mock.Mock):
    raise SystemExit("ERROR: --danger requires a real Panda connection (got mock client)")

  debug_output = list()

  try:
    print("tester present ...")
    uds_client.tester_present()
    leave_last_session(uds_client)

    print("Getting software version")
    app_id = read_app_id(uds_client)
    secret_key = get_seed_secret(fw, app_id, args.last_app_id)

    print("Set diagnostic session type to 3 (extended diagnostic)")
    data = uds_client.diagnostic_session_control(SESSION_TYPE.EXTENDED_DIAGNOSTIC)
    debug_output = debug_output + [data]
    time.sleep(SESSION_SETTLE_S)

    print("Security access request key for seed 1")
    data = request_seed(uds_client, args.seed_timeout)
    debug_output = debug_output + [data]
    if data is None:
      raise ValueError("Security access request returned no seed data")
    key = calculate_session_key(secret_key, data[-2:])
    print("key = ", key)

    print("Security access send key for seed 1")
    data = uds_client.security_access(ACCESS_TYPE.SEND_KEY, key)
    debug_output = debug_output + [data]

    print("Set diagnostic session type to programming")
    data = uds_client.diagnostic_session_control(SESSION_TYPE.PROGRAMMING)
    debug_output = debug_output + [data]

    if not args.danger:
      raise RuntimeError('Safe mode: aborting before mutating actions')

    print("Erasing flash")
    data = uds_client.routine_control(ROUTINE_CONTROL_TYPE.START, ROUTINE_IDENTIFIER_TYPE.ERASE_MEMORY)
    debug_output = debug_output + [data]

    print("Setting firmware decryption key")
    data = uds_client.write_data_by_identifier(FLASH_DECRYPTION_KEY, fw.keys)
    debug_output = debug_output + [data]

    print("Requesting download")
    if len(fw.firmware_blocks) != 1:
      raise ValueError("exactly one firmware block is required")
    block = fw.firmware_blocks[0]
    length = block["length"]
    max_chunk_size = uds_client.request_download(block["start"], length)
    max_chunk_size -= 2 # subtract header bytes
    if max_chunk_size <= 0:
      # A zero chunk would never advance the transfer loop below.
      raise ValueError(f"ECU reported an unusable max block length ({max_chunk_size + 2} bytes)")

    with tqdm.tqdm(total=length, unit='B', unit_scale=True) as t:
      cursor = 0x0
      seq = 1
      while cursor < length:
        block_size = min(max_chunk_size, length - cursor)
        data = uds_client.transfer_data(seq, fw.firmware_encrypted[0][cursor:cursor+block_size])
        debug_output = debug_output + [data]
        seq = (seq + 1) & 0xFF
        cursor += block_size
        t.update(block_size)

    print("Requesting transfer exit")
    data = uds_client.request_transfer_exit()
    debug_output = debug_output + [data]

    print("Checking programming dependencies")
    data = check_dependencies(uds_client)
    debug_output = debug_output + [data]

    print("Resetting ECU")
    data = reset_ecu(uds_client)
    debug_output = debug_output + [data]

  except Exception as e:
    expected_abort = isinstance(e, RuntimeError) and str(e) == "Safe mode: aborting before mutating actions"
    if expected_abort:
      print(str(e))
    else:
      print(traceback.format_exc())
      if isinstance(e, NegativeResponseError) and getattr(e, "error_code", None) == INVALID_KEY_NRC:
        print("The EPS rejected the unlock key. Don't keep retrying: each wrong key counts toward its security lockout.")
    if not isinstance(uds_client, mock.Mock):
      leave_diagnostic_session(uds_client)
    # Dry-run intentionally raises here; treat that as success. Any other failure
    # must be a non-zero exit so callers (e.g. flash.py) don't treat it as done.
    if expected_abort:
      sys.exit(0)
    else:
      sys.exit(1)

  if args.debug:
    print("\nDebug output:")
    print(*debug_output, sep="\n")
