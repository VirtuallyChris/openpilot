import re
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pathlib import Path

from openpilot.common.test import OpenpilotTestCase
from openpilot.common.params import Params
from openpilot.system.athena.registration import register, UNREGISTERED_DONGLE_ID
from openpilot.common.hardware.hw import Paths


class TestRegistration(OpenpilotTestCase):

  def setup_method(self):
    # clear params and setup key paths
    self.params = Params()

    persist_dir = Path(Paths.persist_root()) / "comma"
    persist_dir.mkdir(parents=True, exist_ok=True)

    self.priv_key = persist_dir / "id_rsa"
    self.pub_key = persist_dir / "id_rsa.pub"
    self.dongle_id = persist_dir / "dongle_id"

  def _generate_keys(self):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(self.priv_key, "wb") as f:
      f.write(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    with open(self.pub_key, "wb") as f:
      f.write(k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

  def test_valid_cache(self):
    # if all params are written, return the cached dongle id.
    # should work with a dongle ID on either /persist/ or normal params
    self._generate_keys()

    dongle = "DONGLE_ID_123"
    for persist, params in [(True, True), (True, False), (False, True)]:
      if params:
        self.params.put("DongleId", dongle, block=True)
      else:
        self.params.remove("DongleId")
      with open(self.dongle_id, "w") as f:
        f.write(dongle if persist else "")
      assert register() == dongle

  def test_no_keys(self):
    # missing pubkey
    dongle = register()
    assert dongle == UNREGISTERED_DONGLE_ID
    assert self.params.get("DongleId") == dongle

  def test_id_from_key(self):
    # keys exist but no dongle id: it makes its own, always the same one
    self._generate_keys()
    dongle = register()
    assert re.fullmatch("[0-9a-f]{16}", str(dongle))
    assert self.params.get("DongleId") == dongle
    assert register() == dongle

    for lost in (None, "", UNREGISTERED_DONGLE_ID):
      if lost is None:
        self.params.remove("DongleId")
      else:
        self.params.put("DongleId", lost)
      assert register() == dongle

  def test_no_server(self, mocker):
    # nothing goes to comma, or anywhere
    self._generate_keys()
    m = mocker.patch("requests.Session.request")
    register()
    assert not m.called
