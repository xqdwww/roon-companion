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
    music_zones: tuple[str, ...] = ()
    default_zone: str = ""
    max_volume: int = 80
    hall_enabled: bool = False
    hall_catalogue: Path | None = None
    hall_guides: Path | None = None
    hall_work_notes: Path | None = None
    hall_acoustic: Path | None = None
    access_token: str = ""
    allow_lan_no_auth: bool = False
    settings_readonly: bool = False
    allow_lan_settings_write: bool = False
    ai_provider: str = ""
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_model: str = "gpt-4o-mini"
    music_provider: str = "apple_music"
    music_country: str = "US"
    music_open_mode: str = "web"
    live_radio_config: Path | None = None
    lights_out_playlist: Path | None = None
    classical_guides_store: Path | None = None

    def validate(self) -> None:
        if not 1 <= self.port <= 65535 or not 1 <= self.roon_port <= 65535:
            raise ValueError("Ports must be between 1 and 65535")
        if not 0 <= self.max_volume <= 100:
            raise ValueError("ROON_MAX_VOLUME must be between 0 and 100")
        is_loopback = self.bind in {"127.0.0.1", "::1", "localhost"}
        if not is_loopback and not self.allow_lan_no_auth and len(self.access_token) < 24:
            raise ValueError("LAN binding requires ROON_ACCESS_TOKEN of at least 24 characters")
        if self.hall_enabled and self.hall_catalogue is None:
            raise ValueError("Concert hall requires CONCERT_CATALOGUE")
        if not self.state_dir.is_absolute():
            raise ValueError("ROON_STATE_DIR must be an absolute path")
        if self.ai_base_url and not (
            self.ai_base_url.startswith("http://") or self.ai_base_url.startswith("https://")
        ):
            raise ValueError("AI_BASE_URL must start with http:// or https://")

    def resolved_zones(self) -> list[str]:
        """Return configured top-level library partitions inside music_root, or ['.']."""
        if self.music_zones:
            return [z for z in self.music_zones if z and ".." not in z]
        if self.music_root and self.music_root.is_dir():
            subs = sorted(
                d.name
                for d in self.music_root.iterdir()
                if d.is_dir() and not d.name.startswith((".", "_"))
            )
            if subs:
                return subs[:12]
        return ["."]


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

    def boolean(value: object, name: str) -> bool:
        if isinstance(value, bool):
            return value
        low = str(value).strip().lower()
        if low in {"1", "true", "yes"}:
            return True
        if low in {"0", "false", "no", ""}:
            return False
        raise ValueError(f"{name} must be a boolean")

    raw_zones = pick("ROON_MUSIC_ZONES", "music_zones", ())
    if isinstance(raw_zones, str):
        zones = tuple(p.strip() for p in raw_zones.split(",") if p.strip())
    elif isinstance(raw_zones, (list, tuple)):
        zones = tuple(str(p).strip() for p in raw_zones if str(p).strip())
    else:
        zones = ()

    cfg = Config(
        bind=str(pick("ROON_BIND", "bind", "127.0.0.1")),
        port=int(pick("ROON_PORT", "port", 8899)),
        roon_host=str(pick("ROON_HOST", "roon_host", "")),
        roon_port=int(pick("ROON_CORE_PORT", "roon_port", 9100)),
        state_dir=Path(str(pick("ROON_STATE_DIR", "state_dir", Config.state_dir))).expanduser(),
        music_root=optional_path(pick("ROON_MUSIC_ROOT", "music_root", None)),
        music_zones=zones,
        default_zone=str(pick("ROON_DEFAULT_ZONE", "default_zone", "")),
        max_volume=int(pick("ROON_MAX_VOLUME", "max_volume", 80)),
        hall_enabled=boolean(pick("CONCERT_HALL_ENABLED", "hall_enabled", False), "CONCERT_HALL_ENABLED"),
        hall_catalogue=optional_path(pick("CONCERT_CATALOGUE", "hall_catalogue", None)),
        hall_guides=optional_path(pick("CONCERT_GUIDES", "hall_guides", None)),
        hall_work_notes=optional_path(pick("CONCERT_WORK_NOTES", "hall_work_notes", None)),
        hall_acoustic=optional_path(pick("CONCERT_ACOUSTIC", "hall_acoustic", None)),
        access_token=str(pick("ROON_ACCESS_TOKEN", "access_token", "")),
        allow_lan_no_auth=boolean(
            pick("ROON_ALLOW_LAN_NO_AUTH", "allow_lan_no_auth", False),
            "ROON_ALLOW_LAN_NO_AUTH",
        ),
        settings_readonly=boolean(
            pick("ROON_SETTINGS_READONLY", "settings_readonly", False),
            "ROON_SETTINGS_READONLY",
        ),
        allow_lan_settings_write=boolean(
            pick("ROON_ALLOW_LAN_SETTINGS_WRITE", "allow_lan_settings_write", False),
            "ROON_ALLOW_LAN_SETTINGS_WRITE",
        ),
        ai_provider=str(pick("AI_PROVIDER", "ai_provider", "")).strip().lower(),
        ai_base_url=str(pick("AI_BASE_URL", "ai_base_url", "")).strip(),
        ai_api_key=str(pick("AI_API_KEY", "ai_api_key", "")).strip(),
        ai_model=str(pick("AI_MODEL", "ai_model", "gpt-4o-mini")).strip() or "gpt-4o-mini",
        music_provider=str(pick("ROON_MUSIC_PROVIDER", "music_provider", "apple_music")).strip().lower() or "apple_music",
        music_country=str(pick("ROON_MUSIC_COUNTRY", "music_country", "US")).strip().upper() or "US",
        music_open_mode=str(pick("ROON_MUSIC_OPEN_MODE", "music_open_mode", "web")).strip().lower() or "web",
        lights_out_playlist=optional_path(pick("ROON_LIGHTS_OUT_PLAYLIST", "lights_out_playlist", None)),
        live_radio_config=optional_path(pick("ROON_LIVE_RADIO_CONFIG", "live_radio_config", None)),
        classical_guides_store=optional_path(pick("CLASSICAL_GUIDES_STORE", "classical_guides_store", None)),
    )
    cfg.validate()
    return cfg


def env_locked_settings() -> set[str]:
    """Return dotted setting keys explicitly pinned via environment variables."""
    mapping = {
        "AI_PROVIDER": "ai.provider",
        "AI_BASE_URL": "ai.base_url",
        "AI_API_KEY": "ai.api_key",
        "AI_MODEL": "ai.model",
        "ROON_MUSIC_PROVIDER": "music.provider",
        "ROON_MUSIC_COUNTRY": "music.country",
        "ROON_MUSIC_OPEN_MODE": "music.open_mode",
        "ROON_DEFAULT_ZONE": "playback.default_zone",
        "ROON_MAX_VOLUME": "playback.max_volume",
    }
    return {dotted for env_k, dotted in mapping.items() if os.environ.get(env_k, "").strip() != ""}
