import os
import sys
from types import SimpleNamespace

from roon_companion.bridge import RoonBridge
from roon_companion.config import Config


def test_token_file_is_owner_only(tmp_path, monkeypatch):
    created = []

    class FakeRoonApi:
        def __init__(self, _info, _token, _host, _port, blocking_init):
            assert blocking_init is True
            self.token = "synthetic-pairing-token"
            self.zones = {}
            self.outputs = {}
            created.append(self)

        def stop(self):
            pass

    monkeypatch.setitem(sys.modules, "roonapi", SimpleNamespace(RoonApi=FakeRoonApi))
    bridge = RoonBridge(Config(roon_host="example.invalid", state_dir=tmp_path))
    bridge.connect()
    assert bridge.api is created[0]
    assert bridge.token_file.read_text() == "synthetic-pairing-token"
    assert os.stat(bridge.token_file).st_mode & 0o077 == 0


def test_insecure_existing_token_is_refused(tmp_path, monkeypatch):
    token = tmp_path / "roon_token.txt"
    token.write_text("synthetic-pairing-token")
    token.chmod(0o644)
    monkeypatch.setitem(
        sys.modules,
        "roonapi",
        SimpleNamespace(RoonApi=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError())),
    )
    bridge = RoonBridge(Config(roon_host="example.invalid", state_dir=tmp_path))
    bridge.connect()
    assert bridge.api is None
    assert "ValueError" in bridge.error
