"""Explicit, user-owned configuration; no host-specific defaults."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    bind: str = "127.0.0.1"
    port: int = 8899
    roon_host: str = ""
    roon_port: int = 9100
    state_dir: Path = Path.home() / ".local" / "state" / "roon-companion"
    music_root: Path | None = None
    default_zone: str = ""
    max_volume: int = 80
    hall_enabled: bool = False
    hall_catalogue: Path | None = None
    access_token: str = ""

    def validate(self) -> None:
        if not 1 <= self.port <= 65535 or not 1 <= self.roon_port <= 65535:
            raise ValueError("Ports must be between 1 and 65535")
        if not 0 <= self.max_volume <= 100:
            raise ValueError("ROON_MAX_VOLUME must be between 0 and 100")
        if self.bind not in {"127.0.0.1", "::1", "localhost"} and len(self.access_token) < 24:
            raise ValueError("LAN binding requires ROON_ACCESS_TOKEN of at least 24 characters")
        if self.hall_enabled and self.hall_catalogue is None:
            raise ValueError("Concert hall requires CONCERT_CATALOGUE")
        if not self.state_dir.is_absolute():
            raise ValueError("ROON_STATE_DIR must be an absolute path")


def load_config(path: Path | None = None) -> Config:
    """Load JSON then environment overrides. No file is created here."""
    path = path or Path(os.environ.get("ROON_CONFIG", "config.json"))
    raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be a JSON object")

    def pick(env: str, key: str, default: object) -> object:
        return os.environ.get(env, raw.get(key, default))

    def optional_path(value: object) -> Path | None:
        return Path(str(value)).expanduser() if value else None

    def boolean(value: object) -> bool:
        if isinstance(value, bool):
            return value
        if str(value).lower() in {"1", "true", "yes"}:
            return True
        if str(value).lower() in {"0", "false", "no"}:
            return False
        raise ValueError("CONCERT_HALL_ENABLED must be a boolean")

    cfg = Config(
        bind=str(pick("ROON_BIND", "bind", "127.0.0.1")),
        port=int(pick("ROON_PORT", "port", 8899)),
        roon_host=str(pick("ROON_HOST", "roon_host", "")),
        roon_port=int(pick("ROON_CORE_PORT", "roon_port", 9100)),
        state_dir=Path(str(pick("ROON_STATE_DIR", "state_dir", Config.state_dir))).expanduser(),
        music_root=optional_path(pick("ROON_MUSIC_ROOT", "music_root", None)),
        default_zone=str(pick("ROON_DEFAULT_ZONE", "default_zone", "")),
        max_volume=int(pick("ROON_MAX_VOLUME", "max_volume", 80)),
        hall_enabled=boolean(pick("CONCERT_HALL_ENABLED", "hall_enabled", False)),
        hall_catalogue=optional_path(pick("CONCERT_CATALOGUE", "hall_catalogue", None)),
        access_token=str(pick("ROON_ACCESS_TOKEN", "access_token", "")),
    )
    cfg.validate()
    return cfg
