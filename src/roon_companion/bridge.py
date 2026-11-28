"""Small Roon API adapter. It only connects when a Core is configured."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from threading import RLock

from .config import Config

APP_INFO = {
    "extension_id": "org.rooncompanion.local",
    "display_name": "Roon Companion",
    "display_version": "0.1.0",
    "publisher": "roon-companion contributors",
    "email": "noreply@example.invalid",
}


class RoonBridge:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.api = None
        self._closed = False
        self.error = "尚未配置 Roon Core"
        self.lock = RLock()

    @property
    def token_file(self) -> Path:
        return self.config.state_dir / "roon_token.txt"

    def connect(self) -> None:
        if not self.config.roon_host:
            return
        try:
            from roonapi import RoonApi

            if self.token_file.is_symlink():
                raise ValueError("Roon token file must not be a symlink")
            if self.token_file.exists() and (
                not self.token_file.is_file()
                or stat.S_IMODE(self.token_file.stat().st_mode) & 0o077
            ):
                raise ValueError("Roon token file must be owner-only")
            token = self.token_file.read_text(encoding="utf-8").strip() if self.token_file.exists() else None
            api = RoonApi(
                APP_INFO, token, self.config.roon_host, self.config.roon_port, blocking_init=True
            )
            with self.lock:
                if self._closed:
                    api.stop()
                    return
                self.api = api
                self.error = ""
            if api.token and api.token != token:
                self.config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(self.config.state_dir, 0o700)
                tmp = self.token_file.with_suffix(".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(api.token)
                os.replace(tmp, self.token_file)
        except Exception as exc:
            with self.lock:
                self.error = f"Roon 连接失败：{type(exc).__name__}"

    def state(self) -> dict:
        with self.lock:
            api = self.api
            if api is None:
                return {"connected": False, "message": self.error, "zones": []}
            zones = []
            for zone_id, zone in (api.zones or {}).items():
                now = zone.get("now_playing") or {}
                lines = now.get("three_line") or {}
                zones.append({
                    "id": zone_id,
                    "name": zone.get("display_name", ""),
                    "state": zone.get("state", ""),
                    "title": lines.get("line1", ""),
                    "artist": lines.get("line2", ""),
                    "album": lines.get("line3", ""),
                    "image_key": now.get("image_key", ""),
                    "seek_position": zone.get("seek_position", 0),
                    "length": now.get("length", 0),
                    "outputs": [
                        {"id": output.get("output_id", ""),
                         "name": output.get("display_name", ""),
                         "volume": (output.get("volume") or {}).get("value")}
                        for output in (zone.get("outputs") or [])
                    ],
                })
            return {"connected": True, "zones": zones}

    def control(self, zone_id: str, action: str) -> bool:
        with self.lock:
            if self.api is None or zone_id not in self.api.zones:
                return False
            self.api.playback_control(zone_id, action)
            return True

    def volume(self, output_id: str, percent: int) -> bool:
        with self.lock:
            if self.api is None or output_id not in self.api.outputs:
                return False
            if percent > self.config.max_volume:
                return False
            return self.api.set_volume_percent(output_id, percent) is not None

    def image_url(self, image_key: str) -> str | None:
        with self.lock:
            if self.api is None:
                return None
            if not image_key or len(image_key) > 200 or "/" in image_key or "\\" in image_key:
                return None
            return self.api.get_image(image_key, width=480, height=480)

    def play_album(self, album_id: str, zone_id: str) -> bool:
        with self.lock:
            if self.api is None or zone_id not in self.api.zones:
                return False
            return bool(self.api.play_id(zone_id, album_id))

    def close(self) -> None:
        with self.lock:
            self._closed = True
            if self.api is not None:
                self.api.stop()
                self.api = None
