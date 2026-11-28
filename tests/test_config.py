import json

import pytest

from roon_companion.config import Config, load_config


def test_empty_config_uses_loopback(tmp_path, monkeypatch):
    monkeypatch.delenv("ROON_CONFIG", raising=False)
    config = load_config(tmp_path / "missing.json")
    assert config.bind == "127.0.0.1"
    assert config.roon_host == ""


def test_lan_requires_token(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"bind": "0.0.0.0"}), encoding="utf-8")
    with pytest.raises(ValueError, match="ROON_ACCESS_TOKEN"):
        load_config(path)


def test_hall_needs_catalogue():
    with pytest.raises(ValueError, match="CONCERT_CATALOGUE"):
        Config(hall_enabled=True).validate()
