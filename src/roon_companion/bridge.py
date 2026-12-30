"""Roon Core adapter: transport, browse, lyrics cache, sleep timer, alarms, and volume guard.

Importing this module never connects to Roon or touches the network.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import stat
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Callable, Optional
from uuid import uuid4

from roonapi import RoonApi
from roonapi.roonapisocket import RoonApiWebSocket

from . import __version__
from .config import Config
from .library import RecordingIndex, credit_matches, identity, read_albums, releases
from .lyrics_db import T2S, norm_key
from .recording import (
    _cached_release_row,
    _release_identity,
    _release_key,
    _track_variant,
    match_display_track,
    nfc,
    release_signature,
    track_rows,
)

APP_INFO = {
    "extension_id": "org.rooncompanion.local",
    "display_name": "Roon Companion",
    "display_version": __version__,
    "publisher": "roon-companion contributors",
    "email": "noreply@example.invalid",
}

MOOD_SCENES = {
    "jazz_night": {
        "id": "jazz_night",
        "name": "深夜微醺爵士",
        "subtitle": "Jazz · Vocal Jazz · Fusion",
        "icon": "🎷",
        "gradient": "linear-gradient(135deg, #2d1b4e 0%, #7c3f1c 100%)",
        "genres": ["Jazz", "Vocal Jazz", "Jazz Fusion"],
    },
    "classical_hall": {
        "id": "classical_hall",
        "name": "沉浸古典音乐厅",
        "subtitle": "Classical · Symphony · Concerto",
        "icon": "🎻",
        "gradient": "linear-gradient(135deg, #1b2838 0%, #5a3e2b 100%)",
        "genres": ["Classical", "Symphony", "Concerto", "Chamber music", "Orchestral"],
    },
    "ost_cinema": {
        "id": "ost_cinema",
        "name": "电影原声漫游",
        "subtitle": "Soundtrack · Game OST",
        "icon": "🎬",
        "gradient": "linear-gradient(135deg, #0f2027 0%, #2c5364 100%)",
        "genres": ["Soundtrack", "Video Game Music"],
    },
    "rain_healing": {
        "id": "rain_healing",
        "name": "雨夜治愈纯音",
        "subtitle": "New Age · Instrumental · Folk",
        "icon": "🌧️",
        "gradient": "linear-gradient(135deg, #134e5e 0%, #2c3e50 100%)",
        "genres": ["New Age", "Instrumental", "Folk"],
    },
    "rock_energy": {
        "id": "rock_energy",
        "name": "经典摇滚 · 日摇燃曲",
        "subtitle": "Rock · J-Rock · BritPop",
        "icon": "🎸",
        "gradient": "linear-gradient(135deg, #4b1248 0%, #8e2de2 100%)",
        "genres": [
            "Rock",
            "Classic Rock",
            "J-Rock",
            "Alternative Rock",
            "BritPop",
            "Hard Rock",
            "Indie Rock",
        ],
    },
    "chinese_vocal": {
        "id": "chinese_vocal",
        "name": "华语 · 粤语 · 日系人声",
        "subtitle": "Mandopop · Cantopop · J-Pop",
        "icon": "🎙️",
        "gradient": "linear-gradient(135deg, #3a1c71 0%, #d76d77 100%)",
        "genres": ["Mandopop", "Cantopop", "J-Pop"],
    },
}

# Mood fallback is deliberately positive: only a scene made entirely from
# known style words and natural request fillers may start a mood radio. Any
# remaining name/descriptor is treated as an unresolved library request.
_NATURAL_DJ_MOOD_KEYWORDS = (
    (("爵士", "jazz", "萨克斯", "微醺", "酒吧", "深夜"), "jazz_night"),
    (("古典", "交响", "协奏", "钢琴", "小提琴", "大提琴", "classical"), "classical_hall"),
    (("电影", "原声", "配乐", "游戏", "ost", "soundtrack"), "ost_cinema"),
    (("雨", "治愈", "安静", "轻音乐", "助眠", "纯音", "发呆", "新世纪", "民谣", "吉他"), "rain_healing"),
    (("摇滚", "燃", "日摇", "英伦", "金属", "rock", "j-rock"), "rock_energy"),
    (("华语", "国语", "粤语", "港台", "流行", "怀旧", "人声", "日系", "j-pop"), "chinese_vocal"),
)
_NATURAL_DJ_FILLERS = (
    "我", "想", "要", "听", "来", "点", "放", "播放", "一首", "一张", "一些", "首", "张",
    "音乐", "歌曲", "歌", "的", "个", "吧", "呢", "请", "帮我", "给我", "适合", "喜欢",
    "轻松", "舒服", "放松", "来点", "听听", "让我", "一下", "please", "play", "some", "music",
    "listen", "want", "something",
)


def _natural_dj_residual(query: str) -> str:
    residual = norm_key(query)
    removable = list(_NATURAL_DJ_FILLERS)
    removable.extend(term for terms, _scene in _NATURAL_DJ_MOOD_KEYWORDS for term in terms)
    for term in sorted((norm_key(x) for x in removable if norm_key(x)), key=len, reverse=True):
        residual = residual.replace(term, "")
    return residual


def _natural_dj_scene_id(query: str) -> str | None:
    normalized = norm_key(query)
    if not normalized:
        return None
    residual = _natural_dj_residual(query)
    if residual:
        return None
    for terms, scene_id in _NATURAL_DJ_MOOD_KEYWORDS:
        if any(norm_key(term) in normalized for term in terms):
            return scene_id
    return None


def _natural_dj_track_matches(row: dict, query: str, scene_id: str | None) -> bool:
    nq = norm_key(query)
    title = norm_key(row.get("title") or "")
    if not title:
        return False
    residual = _natural_dj_residual(query)
    if not residual and title == nq:
        return True
    if not residual and not scene_id and nq and (nq in title or title in nq):
        return True
    # A pure scene request should reach the mood radio, not an arbitrary row
    # returned by a broad album/artist substring search.
    if scene_id:
        return False
    blob = norm_key(f"{row.get('artist', '')} {row.get('title', '')} {row.get('album', '')}")
    if residual and residual in blob:
        return True
    parts = [norm_key(x) for x in re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", query)]
    significant = [x for x in parts if x and len(x) >= 2 and x not in _NATURAL_DJ_FILLERS]
    return bool(significant and all(x in blob for x in significant))


def _find_live_radio_root(root: list[dict]) -> dict | None:
    titles = {"my live radio", "internet radio", "我的网络电台", "我的实时电台"}
    return next((x for x in root if nfc(x.get("title")).strip().casefold() in titles), None)


class BrowseAmbiguity(ValueError):
    """Several releases or tracks still match the visible selection."""

    def __init__(self, message: str, versions=None):
        super().__init__(message)
        self.versions = [dict(row) for row in (versions or [])]


class BrowseFailure(str):
    """A string-compatible play failure carrying only this call's release choices."""

    def __new__(cls, message: str, versions=None):
        value = str.__new__(cls, message)
        value.versions = [dict(row) for row in (versions or [])]
        return value


def select_browse_item(items, title, *, artist="", image_key="", track=False, partial=False):
    query = nfc(title).strip().casefold()
    if not query:
        return None

    def name(item):
        return nfc(item.get("title")).strip().casefold()

    if track:
        items = [item for item in items if item.get("hint") != "action" and name(item) != "play album"]
    matches = [item for item in items if name(item) == query]
    if not matches and track and re.fullmatch(r"\d+-\d+", query):
        matches = [item for item in items if name(item).startswith(query + " ")]
    if not matches and track:
        hit = match_display_track(title, items)
        matches = [hit] if hit else []
    if not matches and partial:
        matches = [item for item in items if query in name(item)]
    if artist:
        artist_name = nfc(artist).strip().casefold()
        matches = [item for item in matches if nfc(item.get("subtitle")).strip().casefold() == artist_name]
    if image_key:
        matches = [item for item in matches if item.get("image_key") == image_key]
    if len(matches) > 1:
        raise BrowseAmbiguity(f"《{title}》有多个匹配版本，无法唯一定位")
    return matches[0] if matches else None


def _release_candidates(matches) -> list[dict]:
    choices = {}
    for item in matches:
        identity = _release_identity(item)
        key = _release_key(identity)
        if key in choices:
            choices[key]["release_key"] = ""
        else:
            choices[key] = dict(identity, release_key=key)
    return list(choices.values())


def _select_release_item(items, title: str, *, artist="", image_key="", release_key=""):
    query = nfc(title).strip().casefold()
    if not query:
        return None
    same_title = [item for item in items if nfc(item.get("title")).strip().casefold() == query]
    matches = same_title
    if artist:
        artist_name = nfc(artist).strip().casefold()
        matches = [
            item for item in matches
            if nfc(item.get("subtitle") or item.get("artist")).strip().casefold() == artist_name
        ]
    if image_key:
        matches = [item for item in matches if item.get("image_key") == image_key]
    if release_key:
        matches = [item for item in matches if _release_key(_release_identity(item)) == release_key]

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and not release_key:
        raise BrowseAmbiguity(
            f"《{title}》有多个匹配版本，无法唯一定位", versions=_release_candidates(matches)
        )
    if artist or image_key or release_key:
        raise BrowseAmbiguity(
            f"无法确认《{title}》的所选版本，请重新选择", versions=_release_candidates(same_title)
        )
    return None


def _confirmed(reply) -> bool:
    return bool(reply) and (not isinstance(reply, str) or reply == "MOO/1 COMPLETE Success")


def group_album_search_results(results, library):
    if not results:
        return []
    counts = {}
    for row in library:
        title = nfc(row.get("title")).strip().casefold()
        artist = nfc(row.get("subtitle")).strip().casefold()
        for key in {(title, artist), (title, "")}:
            counts[key] = counts.get(key, 0) + 1

    output, grouped = [], set()
    for row in results:
        key = (nfc(row.get("title")).strip().casefold(), nfc(row.get("subtitle")).strip().casefold())
        if counts.get(key, 0) > 1:
            if key in grouped:
                continue
            grouped.add(key)
            row = dict(row, image_key="", year=None, match_count=counts[key])
        output.append(row)
    return output


class CompanionRoonSocket(RoonApiWebSocket):
    def __init__(self, host):
        super().__init__(host)
        self._sending = threading.RLock()

    def send_request(self, *args, **kwargs):
        with self._sending:
            return super().send_request(*args, **kwargs)

    def on_close(self, *args):
        with self._sending:
            return super().on_close(*args)

    def subscribe(self, service, endpoint, callback, opt_data=None):
        with self._sending:
            zone = (opt_data or {}).get("zone_or_output_id")
            if endpoint not in ("zones", "outputs") and not (endpoint == "queue" and zone):
                return super().subscribe(service, endpoint, callback, opt_data)
            if not self.connected:
                raise ConnectionError("Subscription requires a connected Core")
            # roonapi normally installs the callback after send(), losing a fast first frame.
            payload = dict(opt_data or {})
            if endpoint == "queue":
                self.forget_queue(zone)
                payload["max_item_count"] = 100
            request = self._requestid
            key = self._subkey
            self._subkey += 1
            self._subscriptions[request] = dict(
                service=service, endpoint=endpoint, callback=callback, request_id=request, subkey=key, zone=zone,
            )
            try:
                sent = self.send_request(service + "/subscribe_" + endpoint, dict(payload, subscription_key=key))
                if sent != request:
                    raise ConnectionError("Subscription interrupted")
            except Exception:
                self._subscriptions.pop(request, None)
                raise
            finally:
                self._results.pop(request, None)

    def forget_queue(self, zone):
        with self._sending:
            for request, item in list(self._subscriptions.items()):
                if item.get("zone") == zone and item.get("endpoint") == "queue":
                    del self._subscriptions[request]
                    if self.connected:
                        self.send_request(item["service"] + "/unsubscribe_queue", {"subscription_key": item["subkey"]})

    def on_message(self, socket, message=None):
        frame = socket if message is None else message
        if isinstance(frame, str):
            frame = frame.encode("utf-8")
        if isinstance(frame, bytes) and frame:
            super().on_message(socket, frame)

    def on_error(self, socket, error=None):
        # websocket-client already logs transport errors from run_forever.
        pass

    def run(self):
        had_error = self._socket.run_forever(ping_interval=10)
        if not self._exit:
            if not had_error:
                logging.getLogger(__name__).warning("Roon connection closed unexpectedly")
            self._exit = True
            self.failed_state = True


class CompanionRoonApi(RoonApi):
    def _on_state_change(self, msg):
        if isinstance(msg, dict) and "zones" in msg:
            # A fresh initial snapshot supersedes all zones from the old transport.
            seen = {z["zone_id"] for z in msg["zones"]}
            msg = dict(msg, zones_removed=list(self._zones.keys() - seen))
        if isinstance(msg, dict) and "zones_removed" in msg:
            msg = dict(msg, zones_removed=list(dict.fromkeys(
                z for z in msg["zones_removed"] if z in self._zones)))
        super()._on_state_change(msg)
        # roonapi removes zones from its map without notifying subscribers.
        if isinstance(msg, dict) and (removed := msg.get("zones_removed")):
            for callback, events, ids in self._state_callbacks:
                if (not events or "zones_removed" in events) and (not ids or set(ids).intersection(removed)):
                    callback("zones_removed", removed)

    def _server_registered(self, info):
        # Pin state callbacks to their originating socket, including after reconnect.
        from roonapi.constants import SERVICE_TRANSPORT
        socket = self._roonsocket

        def receive(message):
            if self._roonsocket is socket:
                self._on_state_change(message)

        self._token = info["token"]
        self._core_id = info["core_id"]
        self._core_name = info["display_name"]
        for endpoint in ("zones", "outputs"):
            socket.subscribe(SERVICE_TRANSPORT, endpoint, receive)
        self.ready = True

    def _server_setup(self, host, port):
        self.ready = False
        self._host, self._port = host, port
        self.__dict__.setdefault("_state_callbacks", [])
        self._zones, self._outputs = {}, {}
        address = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self._roonsocket = CompanionRoonSocket(f"ws://{address}:{port}/api")
        socket = self._roonsocket
        for callback, events, ids in self._state_callbacks:
            if not events and not ids:
                callback("reconnecting", [])

        def connected():
            if self._roonsocket is socket:
                self._socket_connected()

        def registered(info):
            if self._roonsocket is socket:
                self._server_registered(info)

        socket.register_connected_callback(connected)
        socket.register_registered_calback(registered)
        self._roonsocket.register_volume_controls_callback(self._on_volume_control_request)
        self._roonsocket.start()


@dataclass
class PlaybackSession:
    recording: tuple
    sampled_at: float
    playing: bool
    seconds: float = 0
    play_id: int | None = None
    saved_seconds: int = 0


class RoonBridge:
    """Thread-safe Roon API bridge with owner-only token storage and rich offline features."""

    supports_release_versions = True

    def __init__(
        self,
        config: Config,
        db=None,
        broadcast_cb: Optional[Callable[[dict], None]] = None,
    ) -> None:
        self.config = config
        self.db = db
        self.broadcast_cb = broadcast_cb
        self.api = None
        self.host: Optional[str] = config.roon_host or None
        self.port: Optional[int] = config.roon_port if config.roon_host else None
        self.connected = False
        self._closed = False
        self.error = "尚未配置 Roon Core"
        self.lock = threading.RLock()
        self._browse_lock = threading.RLock()
        self._last_album_tracks = None
        self._stop_ev = threading.Event()
        self._scheduler_started = False

        # Library caches (loaded from Roon Core on connect)
        self.genres_cache: list[dict] = []
        self.artists_cache: list[dict] = []
        self.albums_cache: list[dict] = []
        self.composers_cache: list[dict] = []
        self.genre_albums_cache: dict[str, list[dict]] = {}
        self.composer_albums_cache: dict[str, list[dict]] = {}

        # Live runtime state
        self.queues: dict[str, list[dict]] = {}
        self._subscribed_queue_zones: dict[str, object] = {}
        self._queue_socket = None
        self._queue_retry = {}
        self._queue_skew = {}
        self._queue_sessions = {}
        self.recordings = None
        self.lyrics_cache: dict[tuple[str, str, str], dict] = {}
        self._live_seek: dict[str, tuple[str, float, float, bool]] = {}
        self._seek_requests: dict[str, object] = {}
        self._last_indexed_count = getattr(db, "indexed_count", 0) if db else 0
        self._playback_sessions: dict[str, PlaybackSession] = {}
        self._state_sequence = count(time.time_ns() // 1000)
        self._boot_id = uuid4().hex
        self.default_zone = config.default_zone
        self.global_max_volume = config.max_volume

        # Sleep timer, offline Album Radio, alarms, and auto-continue state
        self.sleep_timers: dict[str, dict] = {}
        self.album_radio: dict[str, dict] = {}
        self._fired_alarm_keys: set[str] = set()
        self.auto_radio_enabled = (
            bool(db.get_setting("auto_radio_enabled", True)) if db else True
        )
        self._auto_radio_last_ts: dict[str, float] = {}
        self._auto_radio_played: dict[str, list[str]] = {}
        self._vol_clamp_last_ts: dict[str, float] = {}
        self._last_m3u_day = ""
        self._m3u_refresh_running = False
        self.playlist_rotation_days = (
            max(1, int(db.get_setting("playlist_rotation_days", 7))) if db else 7
        )
        self.playlist_random_start = (
            bool(db.get_setting("playlist_random_start", True)) if db else True
        )
        self._queue_generation: dict[str, int] = {}
        self._finite_zones: set[str] = set()
        self.radio_mgr = None
        self.smart_radio = None
        self.max_vol_guard: dict[str, int] = (
            db.get_setting("max_vol_guard", {}) if db else {}
        )

    @property
    def token_file(self) -> Path:
        return self.config.state_dir / "roon_token.txt"

    def _read_token_secure(self) -> Optional[str]:
        if self.token_file.is_symlink():
            raise ValueError("Roon token file must not be a symlink")
        if self.token_file.exists() and (
            not self.token_file.is_file()
            or stat.S_IMODE(self.token_file.stat().st_mode) & 0o077
        ):
            raise ValueError("Roon token file must be owner-only")
        if self.token_file.exists():
            return self.token_file.read_text(encoding="utf-8").strip() or None
        return None

    def _save_token_secure(self, token: str) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.config.state_dir, 0o700)
        tmp = self.token_file.with_suffix(f".tmp.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token)
            os.replace(tmp, self.token_file)
            os.chmod(self.token_file, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _resolve_core_endpoint(self) -> tuple[str, int]:
        host = (self.config.roon_host or "").strip()
        port = int(self.config.roon_port)
        if host.lower() in {"auto", "discover"}:
            from roonapi import RoonDiscovery

            disc = RoonDiscovery(None)
            try:
                d_host, d_port = disc.first()
            finally:
                disc.stop()
            if not d_host:
                raise ConnectionError("Roon Core not found via LAN discovery")
            return str(d_host), int(d_port)
        return host, port

    def connect(self) -> None:
        """Connect to the configured Roon Core synchronously (safe to run in a worker thread)."""
        if not self.config.roon_host:
            return
        try:
            token = self._read_token_secure()
            host, port = self._resolve_core_endpoint()
            api = CompanionRoonApi(APP_INFO, token, host, port, blocking_init=True)
            with self.lock:
                if self._closed:
                    api.stop()
                    return
                self.api = api
                self.host = host
                self.port = port
                self.connected = True
                self.error = ""
            if api.token and api.token != token:
                self._save_token_secure(api.token)
            if hasattr(api, "register_state_callback"):
                with self.lock:
                    self._reset_queues()

                def receive_state(event, ids):
                    if api is self.api:
                        self._on_roon_state(event, ids)

                api.register_state_callback(receive_state)
                self._subscribe_queues()
                threading.Thread(
                    target=self.refresh_library_cache,
                    daemon=True,
                    name="roon-library-cache",
                ).start()
                self._emit_state()
        except Exception as exc:
            with self.lock:
                self.connected = False
                self.error = f"Roon 连接失败：{type(exc).__name__}"

    def start_scheduler(self) -> None:
        """Start background sleep-timer/alarm/playlist scheduler once (called from app lifespan)."""
        with self.lock:
            if self._scheduler_started or self._closed:
                return
            self._scheduler_started = True
        threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="roon-scheduler",
        ).start()

    def close(self) -> None:
        with self.lock:
            self._closed = True
            self._stop_ev.set()
            self._reset_queues()
            self.recordings = None
            self.connected = False
            api, self.api = self.api, None
        if api is not None:
            try:
                api.stop()
            except Exception:
                logging.getLogger(__name__).debug("Roon transport already closed")

    def stop(self) -> None:
        self.close()

    # --- Queue & Live State Callbacks ---
    def _drop_queue(self, zid):
        self._subscribed_queue_zones.pop(zid, None)
        self._queue_skew.pop(zid, None)
        self._queue_sessions.pop(zid, None)
        self.queues.pop(zid, None)

    def _reset_queues(self):
        for zid in self.queues.keys() | self._subscribed_queue_zones.keys():
            self._drop_queue(zid)
            self._queue_generation[zid] = self._queue_generation.get(zid, 0) + 1
        self._queue_retry.clear()
        self._finite_zones.clear()

    def _subscribe_queues(self, repair=None):
        api = self.api
        socket = getattr(api, "_roonsocket", None)
        active = set(api.zones or {}) if self._transport_available() else set()
        now = time.monotonic()
        with self.lock:
            if self._queue_socket is not socket:
                self._reset_queues()
                self._queue_socket = socket
            removed = (self.queues.keys() | self._subscribed_queue_zones.keys()) - active
            for zid in removed:
                self._drop_queue(zid)
                self._queue_retry.pop(zid, None)
                self._finite_zones.discard(zid)
                self.album_radio.pop(zid, None)
                self._queue_generation[zid] = self._queue_generation.get(zid, 0) + 1
        if isinstance(socket, CompanionRoonSocket):
            for zid in removed:
                try:
                    socket.forget_queue(zid)
                except (OSError, ConnectionError):
                    logging.getLogger(__name__).debug("Queue socket closed")
        if not hasattr(api, "register_queue_callback"):
            return
        for zid in active:
            with self.lock:
                if (zid in self._subscribed_queue_zones or now < self._queue_retry.get(zid, 0)
                        or api is not self.api or zid not in api.zones
                        or socket is not getattr(api, "_roonsocket", None)):
                    continue
                if repair == zid:
                    self._queue_retry[zid] = now + 5
                token = self._subscribed_queue_zones[zid] = object()
                self._queue_sessions[zid] = uuid4().hex

            def receive(items, zone=zid, subscription=token):
                if api is self.api and socket is getattr(api, "_roonsocket", None):
                    self._on_queue_update(zone, items, subscription)

            try:
                if api.register_queue_callback(receive, zid) is False:
                    raise ConnectionError("Queue subscription rejected")
            except Exception:
                with self.lock:
                    if self._subscribed_queue_zones.get(zid) is token:
                        self._drop_queue(zid)

    def _maintain_queues(self):
        now = time.monotonic()
        with self.lock:
            for zid, zone in list((self.api.zones if self.api else {}).items()):
                playing = self._format_queue_item(zone.get("now_playing") or {})
                queue = self.queues.get(zid)
                skew = False
                if (queue and playing["title"] and playing["length"]
                        and (zone.get("queue_items_remaining") or 0) > 0
                        and queue[0].get("is_current") is not False):
                    head = queue[0]
                    if head.get("queue_item_id") is not None and playing["queue_item_id"] is not None:
                        skew = head["queue_item_id"] != playing["queue_item_id"]
                    else:
                        skew = any(head.get(k) and playing[k] and head[k] != playing[k]
                                   for k in ("title", "artist", "album"))
                if not skew:
                    self._queue_skew.pop(zid, None)
                elif now - self._queue_skew.setdefault(zid, now) >= 5:
                    self._drop_queue(zid)
        self._subscribe_queues()

    def _format_queue_item(self, it: dict) -> dict:
        tl = it.get("three_line") or {}
        return {
            "queue_item_id": it.get("queue_item_id"),
            **({"is_current": it["is_current"]} if "is_current" in it else {}),
            "title": nfc(tl.get("line1") or ""),
            "artist": nfc(tl.get("line2") or ""),
            "album": nfc(tl.get("line3") or ""),
            "length": it.get("length") or 0,
            "image_key": it.get("image_key") or "",
        }

    def _queue_snapshot(self, zid, message):
        def items(rows):
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Invalid queue items")
            return [self._format_queue_item(row) for row in rows]

        if isinstance(message, list):
            return items(message)
        if not isinstance(message, dict) or not ("items" in message or "changes" in message):
            raise ValueError("Expected a queue snapshot or changes")
        current = items(message["items"]) if "items" in message else self.queues[zid].copy()
        for change in message.get("changes", []):
            offset = change["index"]
            if type(offset) is not int or not 0 <= offset <= len(current):
                raise ValueError("Invalid queue position")
            if change["operation"] == "insert":
                current[offset:offset] = items(change["items"])
            elif change["operation"] == "remove":
                count = change["count"]
                if type(count) is not int or not 0 <= count <= len(current) - offset:
                    raise ValueError("Invalid removal length")
                del current[offset:offset + count]
            else:
                raise ValueError("Unknown queue change")
        return current

    def _on_queue_update(self, zid: str, msg, subscription=None) -> None:
        with self.lock:
            if subscription and self._subscribed_queue_zones.get(zid) is not subscription:
                return
            try:
                # Apply deltas to the full subscription window, slice only for display.
                self.queues[zid] = self._queue_snapshot(zid, msg)
            except (KeyError, ValueError, TypeError, AttributeError):
                # Invalidate click targets before attempting a fresh snapshot.
                self._drop_queue(zid)
                now = time.monotonic()
                retry = now >= self._queue_retry.get(zid, 0)
            else:
                retry = False
        if retry and subscription:
            self._subscribe_queues(repair=zid)
        self._check_playback_hooks()
        self._emit_state()

    def _on_roon_state(self, event, changed_ids) -> None:
        if event == "reconnecting":
            with self.lock:
                self._reset_queues()
                self.albums_cache = []
                self.recordings = None
                self._last_album_tracks = None
                self._live_seek.clear()
                self.album_radio.clear()
                self._reload_on_zones = True
        if event in ("zones_added", "zones_changed", "zones_removed"):
            self._maintain_queues()
            if getattr(self, "_reload_on_zones", False) and self.api.zones:
                self._reload_on_zones = False
                threading.Thread(target=self.refresh_library_cache, daemon=True).start()
        now_ts = time.monotonic()
        with self.lock:
            zones = (self.api.zones or {}) if self.api else {}
            for zid in self._live_seek.keys() - zones.keys():
                self._live_seek.pop(zid)
            if event in ("zones_added", "zones_changed", "zones_seek_changed"):
                for zid in changed_ids or list(zones):
                    if zid in zones:
                        self._update_seek_anchor(zid, zones[zid], event, now_ts)
        self._check_playback_hooks(from_callback=True)
        self._emit_state()

    @staticmethod
    def _seek_signature(zone: dict) -> str:
        lines = (zone.get("now_playing") or {}).get("three_line") or {}
        return "|".join(nfc(lines.get(key)) for key in ("line1", "line2", "line3"))

    def _update_seek_anchor(self, zid: str, zone: dict, event: str, now: float) -> None:
        signature = self._seek_signature(zone)
        playing = zone.get("state") == "playing"
        previous = self._live_seek.get(zid)
        reported = zone.get("seek_position")
        if event == "zones_seek_changed" and reported is not None:
            position = float(reported)
            if previous and previous[0] == signature and previous[1] > 12 and position < 5:
                self._restart_history_track(zid)
                lines = (zone.get("now_playing") or {}).get("three_line") or {}
                key = tuple(nfc(lines.get(f"line{i}")) for i in range(1, 4))
                cached = self.lyrics_cache.get(key)
                if cached and not cached.get("lines") and not cached.get("loading"):
                    self.lyrics_cache.pop(key, None)
        elif previous is None or previous[0] != signature:
            position = float((zone.get("now_playing") or {}).get("seek_position") or 0)
        elif playing != previous[3]:
            position = previous[1] + (max(0, now - previous[2]) if previous[3] else 0)
        else:
            # RoonApi merges patch events, so even the top-level seek can be stale here.
            return
        self._live_seek[zid] = (signature, position, now, playing)

    def _emit_state(self) -> None:
        if not self.broadcast_cb:
            return
        try:
            self.broadcast_cb(self.state())
        except Exception:
            pass

    # --- Browse Cache ---
    def _load_all_browse(
        self, hier: str, zid: Optional[str] = None, *, expected_count: int | None = None,
    ) -> list[dict]:
        items: list[dict] = []
        offset = 0
        while True:
            opts: dict = {"hierarchy": hier, "offset": offset, "count": 100}
            if zid:
                opts["zone_or_output_id"] = zid
            r = self.api.browse_load(opts)
            if expected_count is not None and (not isinstance(r, dict) or not isinstance(r.get("items"), list)):
                raise ValueError("Roon browse page unavailable")
            batch = (r or {}).get("items", []) or []
            items.extend(batch)
            total = (r or {}).get("list", {}).get("count", expected_count if expected_count is not None else len(items))
            offset += len(batch)
            if expected_count is not None and (total != expected_count or (not batch and offset < total)):
                raise ValueError("Roon browse result changed or was incomplete")
            if not batch or offset >= total:
                break
        return items

    def refresh_library_cache(self) -> None:
        if not self.api or not self.connected or not hasattr(self.api, "browse_browse"):
            return
        with self._browse_lock:
            try:
                api = self.api
                socket = getattr(api, "_roonsocket", None)
                new_genres = list(self.genres_cache)
                self.api.browse_browse({"hierarchy": "browse", "pop_all": True})
                root = self._load_all_browse("browse")
                gnode = next((x for x in root if x.get("title") == "Genres"), None)
                if gnode:
                    self.api.browse_browse({"hierarchy": "browse", "item_key": gnode["item_key"]})
                    gs = self._load_all_browse("browse")
                    new_genres = [
                        {
                            "title": nfc(x.get("title")),
                            "subtitle": nfc(x.get("subtitle")),
                            "image_key": x.get("image_key") or "",
                        }
                        for x in gs
                        if x.get("title")
                    ]
                self.api.browse_browse({"hierarchy": "artists", "pop_all": True})
                arts = self._load_all_browse("artists")
                new_artists = [
                    {
                        "title": nfc(x.get("title")),
                        "subtitle": nfc(x.get("subtitle")),
                        "image_key": x.get("image_key") or "",
                    }
                    for x in arts
                    if x.get("title")
                ]
                self.api.browse_browse({"hierarchy": "albums", "pop_all": True})
                albs = self._load_all_browse("albums")
                new_albums = releases([x for x in albs if x.get("title")])
                try:
                    self.api.browse_browse({"hierarchy": "composers", "pop_all": True})
                    comps = self._load_all_browse("composers")
                    new_composers = [
                        {
                            "title": nfc(x.get("title")),
                            "subtitle": nfc(x.get("subtitle")),
                            "image_key": x.get("image_key") or "",
                        }
                        for x in comps
                        if x.get("title") and x.get("title") != "No Results"
                    ]
                except Exception:
                    new_composers = list(self.composers_cache)
                with self.lock:
                    if (api is not self.api or socket is not getattr(api, "_roonsocket", None)
                            or not self._transport_available() or self._closed):
                        return
                    self.genres_cache = new_genres
                    self.artists_cache = new_artists
                    self.albums_cache = new_albums
                    self.recordings = None
                if new_albums:
                    threading.Thread(
                        target=self._index_recordings, args=(api, new_albums),
                        name="roon-recordings", daemon=True,
                    ).start()
                self.composers_cache = new_composers
                self.genre_albums_cache.clear()
                self.composer_albums_cache.clear()
                if self.smart_radio and self.smart_radio.needs_profile_refresh:
                    threading.Thread(target=self.smart_radio.refresh_outdated_profiles, daemon=True).start()
            except Exception as exc:
                print(f"[RoonBridge] refresh_library_cache error: {exc}", flush=True)

    def _index_recordings(self, api, albums):
        socket = getattr(api, "_roonsocket", None)

        def current():
            return (api is self.api and albums is self.albums_cache and self._transport_available()
                    and socket is getattr(api, "_roonsocket", None) and not self._closed)

        try:
            index = RecordingIndex(read_albums(api, current))
            if Counter(map(identity, index.albums)) != Counter(map(identity, albums)):
                raise ValueError("Library changed during indexing")
            with self.lock:
                if current():
                    self.recordings = index
        except InterruptedError:
            return
        except Exception as exc:
            logging.getLogger(__name__).warning("Recording index unavailable (%s)", type(exc).__name__)

    def _transport_available(self) -> bool:
        socket = getattr(self.api, "_roonsocket", None)
        return (self.api is not None and not getattr(socket, "failed_state", False)
                and getattr(socket, "connected", True) is not False)

    def _find_zone(self, hint: str) -> Optional[str]:
        zones = self.api.zones or {}
        if not isinstance(hint, str):
            return None
        if hint in zones:
            return hint
        name = nfc(hint).strip().casefold()
        outputs = getattr(self.api, "outputs", None)
        matches = [
            zid for zid, zone in zones.items()
            if nfc(zone.get("display_name")).strip().casefold() == name
            or ((outputs is None or hint in outputs)
                and any(out.get("output_id") == hint for out in zone.get("outputs") or []))
        ]
        return matches[0] if len(matches) == 1 else None

    def resolve_zone_id(self, zone_hint: Optional[str] = None) -> Optional[str]:
        if not self._transport_available() or not self.api.zones:
            return None
        if zone_hint:
            return self._find_zone(zone_hint)
        if self.default_zone and (preferred := self._find_zone(self.default_zone)):
            return preferred
        return next(
            (zid for zid, z in self.api.zones.items() if z.get("state") == "playing"),
            next(iter(self.api.zones)),
        )

    def resolve_output(self, hint: Optional[str] = None) -> Optional[dict]:
        if not self._transport_available():
            return None
        outputs = getattr(self.api, "outputs", None)
        if isinstance(hint, str):
            if outputs is not None and hint in outputs:
                return outputs[hint]
            if outputs is None:
                for zone in (self.api.zones or {}).values():
                    for output in zone.get("outputs") or []:
                        if output.get("output_id") == hint:
                            return output
        zid = self.resolve_zone_id(hint)
        output = next(iter(self.api.zones[zid].get("outputs") or []), None) if zid else None
        if not output:
            return None
        return outputs.get(output.get("output_id")) if outputs is not None else output

    def state(self) -> dict:
        """Return unified state compatible with both minimal clients and the full Companion UI."""
        with self.lock:
            api = self.api
            seq = next(self._state_sequence)
            if not self._transport_available():
                return {
                    "state_seq": seq,
                    "server_boot_id": self._boot_id,
                    "connected": False,
                    "message": self.error,
                    "core": None,
                    "server_time": time.time(),
                    "zones": [],
                    "max_vol_guard": self.max_vol_guard,
                    "auto_radio_enabled": self.auto_radio_enabled,
                    "indexed_tracks": getattr(self.db, "indexed_count", 0) if self.db else 0,
                    "indexing": getattr(self.db, "indexing", False) if self.db else False,
                }
            zones_out = []
            for zid, z in (api.zones or {}).items():
                np = z.get("now_playing") or {}
                tl = np.get("three_line") or {}
                title = nfc(tl.get("line1"))
                artist = nfc(tl.get("line2"))
                album = nfc(tl.get("line3"))
                outs = []
                for o in z.get("outputs") or []:
                    o = (getattr(api, "outputs", None) or {}).get(o.get("output_id"), o)
                    v = o.get("volume") or {}
                    oname = nfc(o.get("display_name"))
                    oid = o.get("output_id", "")
                    outs.append(
                        {
                            "id": oid,
                            "output_id": oid,
                            "name": oname,
                            "volume": v.get("value"),
                            "min": v.get("min", 0),
                            "max": v.get("max", 100),
                            "step": v.get("step", 1),
                            "is_muted": bool(v.get("is_muted", False)),
                            "max_guard": self.effective_volume_max(o),
                        }
                    )
                st = self.sleep_timers.get(zid)
                sleep_info = None
                if st:
                    rem = (
                        max(0, int(st["end_ts"] - time.time()))
                        if st["mode"] == "countdown"
                        else None
                    )
                    sleep_info = {
                        "mode": st["mode"],
                        "remaining_sec": rem,
                        "fading": bool(st.get("fading")),
                    }
                ar = self.album_radio.get(zid)
                radio_info = (
                    {"enabled": True, "label": ar["label"], "genres": ar["genres"]}
                    if (ar and ar.get("enabled"))
                    else None
                )

                # Non-blocking cached lyrics lookup
                lyr = None
                if self.db and title:
                    if self.db.indexed_count > self._last_indexed_count:
                        self._last_indexed_count = self.db.indexed_count
                        for k in [
                            k
                            for k, v in self.lyrics_cache.items()
                            if self._lyrics_can_refresh(v)
                        ]:
                            self.lyrics_cache.pop(k, None)
                    lk = (title, artist, album)
                    cached = self.lyrics_cache.get(lk)
                    if cached and self._lyrics_can_refresh(cached):
                        ttl = (30 if self.db.indexing else 300) if cached.get("lines") else (2 if self.db.indexing else 8)
                        if time.time() - cached.get("_ts", 0) > ttl:
                            self.lyrics_cache.pop(lk, None)
                            cached = None
                    if (cached and cached.get("lines") and not cached.get("selection_revision")
                            and time.time() - cached.get("_ts", 0) > 30 and not self._lyrics_can_refresh(cached)):
                        cached["_ts"] = time.time()
                        threading.Thread(target=self._fetch_lyrics_bg, args=(lk, cached), daemon=True).start()
                    if cached:
                        lyr = cached
                    else:
                        self.lyrics_cache[lk] = {
                            "synced": False,
                            "lines": [],
                            "loading": True,
                            "_ts": time.time(),
                        }
                        threading.Thread(
                            target=self._fetch_lyrics_bg, args=(lk, self.lyrics_cache[lk]), daemon=True
                        ).start()
                        lyr = self.lyrics_cache[lk]

                sig = f"{title}|{artist}|{album}"
                length_sec = float(np.get("length") or 0)
                st_str = z.get("state") or "stopped"
                ls = self._live_seek.get(zid)
                if ls and ls[0] == sig:
                    live_pos = ls[1]
                    if st_str == "playing":
                        elapsed = max(0.0, time.monotonic() - ls[2])
                        live_pos += elapsed
                else:
                    raw_seek = (
                        z.get("seek_position")
                        if ls is None and z.get("seek_position") is not None
                        else (np.get("seek_position") or 0)
                    )
                    live_pos = float(raw_seek or 0)
                    self._live_seek[zid] = (sig, live_pos, time.monotonic(), st_str == "playing")
                if length_sec > 0:
                    live_pos = max(0.0, min(length_sec, live_pos))

                edition = None
                if title and album and self.recordings:
                    edition = self.recordings.transport(album, title, artist, np.get("image_key"))
                zones_out.append(
                    {
                        "id": zid,
                        "zone_id": zid,
                        "name": nfc(z.get("display_name")),
                        "state": st_str,
                        "title": title,
                        "artist": artist,
                        "album": album,
                        "image_key": np.get("image_key") or "",
                        "seek_position": round(live_pos, 2),
                        "length": np.get("length") or 0,
                        "settings": z.get("settings") or {},
                        "is_previous_allowed": bool(z.get("is_previous_allowed")),
                        "is_next_allowed": bool(z.get("is_next_allowed")),
                        "is_seek_allowed": bool(z.get("is_seek_allowed")),
                        "now_playing": {
                            "title": title,
                            "artist": artist,
                            "album": album,
                            "length": np.get("length") or 0,
                            "seek_position": round(live_pos, 2),
                            "image_key": np.get("image_key") or "",
                            "queue_item_id": np.get("queue_item_id"),
                            "album_artist": edition["album_artist"] if edition else "",
                            "album_image_key": edition["image_key"] if edition else "",
                            "release_key": edition["release_key"] if edition else "",
                        }
                        if title
                        else None,
                        "lyrics": lyr,
                        "outputs": outs,
                        "queue": self.queues.get(zid, [])[:25],
                        "queue_session": self._queue_sessions.get(zid, ""),
                        "sleep_timer": sleep_info,
                        "album_radio": radio_info,
                    }
                )
            preferred = self._find_zone(self.default_zone) if self.default_zone else None
            zones_out.sort(key=lambda z: (z["id"] != preferred, z["name"]))
            return {
                "connected": True,
                "state_seq": seq,
                "server_boot_id": self._boot_id,
                "message": "",
                "core": f"{self.host}:{self.port}" if self.host else None,
                "server_time": time.time(),
                "zones": zones_out,
                "default_zone_id": self.resolve_zone_id(),
                "max_vol_guard": self.max_vol_guard,
                "auto_radio_enabled": self.auto_radio_enabled,
                "indexed_tracks": getattr(self.db, "indexed_count", 0) if self.db else 0,
                "indexing": getattr(self.db, "indexing", False) if self.db else False,
            }

    def get_full_state(self) -> dict:
        return self.state()

    def _fetch_lyrics_bg(self, lk: tuple[str, str, str], pending: dict) -> None:
        title, artist, album = lk
        try:
            res = self.db.find_lyrics(title, artist, album) if self.db else {"synced": False, "lines": [], "source": None}
        except Exception:
            res = {"synced": False, "lines": [], "source": None}
        res["loading"] = False
        res["_ts"] = time.time()
        with self.lock:
            if self.lyrics_cache.get(lk) is not pending:
                return
            if pending.get("lines") and not res.get("lines"):
                return
            self.lyrics_cache[lk] = res
        self._emit_state()

    @staticmethod
    def _lyrics_can_refresh(doc):
        return not doc.get("loading") and not doc.get("selection_revision") and (
            not doc.get("lines") or str(doc.get("source") or "").casefold() in {"lrclib", "netease"}
        )

    def clear_lyrics_cache(self):
        with self.lock:
            self.lyrics_cache.clear()
        self._emit_state()

    def publish_lyrics(self, track, doc, *, fill_only=False):
        changed = False
        with self.lock:
            key = self.db._lyrics_cache_key(*track)
            for cached, current in self.lyrics_cache.items():
                if self.db._lyrics_cache_key(*cached) != key:
                    continue
                old_revision = current.get("selection_revision") or 0
                revision = doc.get("selection_revision") or 0
                if revision < old_revision:
                    continue
                if (fill_only and revision == old_revision and not self._lyrics_can_refresh(current)
                        and not current.get("loading") and (revision or not doc.get("lines")
                        or doc.get("source") in {"LRCLIB", "NetEase"})):
                    continue
                self.lyrics_cache[cached] = {**doc, "_ts": time.time(), "loading": False}
                changed = True
        if changed:
            self._emit_state()

    # --- Transport & Volume ---
    def control(self, zone_id: str, action: str) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False
        zone = self.api.zones.get(zid, {})
        if (action in {"play", "playpause"} and zone.get("state") == "stopped"
                and zone.get("is_play_allowed") is False and zone.get("is_previous_allowed") is True):
            if not _confirmed(self.api.playback_control(zid, "previous")):
                return False
            time.sleep(0.18)
            if self.api.zones.get(zid, {}).get("state") == "playing":
                return True
            action = "play"
        return _confirmed(self.api.playback_control(zid, action))

    def playback(self, zone_id: str, control: str) -> bool:
        return self.control(zone_id, control)

    def pause_all(self) -> bool:
        with self.lock:
            if not self.api:
                return False
            self.api.pause_all()
            return True

    def add_queue_items_next(self, zone_id, ids, *, session=""):
        if not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids):
            return {"ok": False, "error": "invalid_queue_ids", "message": "请选择有效的队列项"}
        ids = list(dict.fromkeys(ids))
        if len(ids) > 20:
            return {"ok": False, "error": "queue_limit", "message": "一次最多插播 20 首"}
        if not self._transport_available():
            return {"ok": False, "error": "roon_unavailable", "message": "Roon 未连接"}
        zid = self.resolve_zone_id(zone_id)
        if not zid:
            return {"ok": False, "error": "zone_unavailable", "message": "音区不可用"}
        api = self.api
        socket = getattr(api, "_roonsocket", None)
        subscription = self._subscribed_queue_zones.get(zid)
        rows = {row.get("queue_item_id"): row for row in self.queues.get(zid, ())}
        errors = {}

        def valid(row):
            return (self.api is api and self._transport_available() and zid in api.zones
                    and socket is getattr(api, "_roonsocket", None)
                    and self._subscribed_queue_zones.get(zid) is subscription
                    and (not session or session == self._queue_sessions.get(zid))
                    and row in self.queues.get(zid, ()))

        # Add Next inserts at the head. Serialize the batch, but allow transport updates.
        with self._browse_lock:
            for qid in reversed(ids):
                row = rows.get(qid)
                if not row:
                    errors[qid] = "队列尚未同步" if zid not in self.queues else "曲目不在当前队列"
                    continue
                if not valid(row):
                    errors[qid] = "队列已变更，请重新选择"
                    continue
                if not (row.get("album") or "").strip() or not (row.get("title") or "").strip():
                    errors[qid] = "无归属专辑" if not (row.get("album") or "").strip() else "缺少曲名"
                    continue
                try:
                    index = self.recordings
                    recording = index.transport(row["album"], row["title"], row.get("artist"),
                                                row.get("image_key")) if index else None
                    selectors = dict(image_key=row.get("image_key", ""), track_artist=row.get("artist", ""))
                    if recording:
                        selectors.update(image_key=recording["image_key"], artist=recording["album_artist"],
                                         release_key=recording["release_key"], track_variant=recording["track_variant"])
                    ok, msg = self.play_track_in_album(
                        zid, row["album"], recording["play_track"] if recording else row["title"],
                        action="Add Next", **selectors,
                        guard=lambda: valid(row),
                    )
                    if not ok:
                        errors[qid] = str(msg)
                except Exception:
                    errors[qid] = "Roon 未确认插播"
        added = [i for i in ids if i not in errors]
        failed = [dict(queue_item_id=i, title=rows.get(i, {}).get("title", ""),
                       length=rows.get(i, {}).get("length", 0), message=errors[i])
                  for i in ids if i in errors]
        message = f"已按序插播 {len(added)} 首" if added else failed[0]["message"]
        if added and failed:
            message += f"，{len(failed)} 首未插播"
        return dict(ok=bool(added), partial=bool(added and failed), added_ids=added,
                    added_count=len(added), total=len(ids), failed=failed, message=message)

    def play_queue_item(self, zone_id: str, queue_item_id: int, *, session="") -> bool:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False
        from roonapi.constants import SERVICE_TRANSPORT

        api = self.api
        socket = getattr(api, "_roonsocket", None)
        subscription = self._subscribed_queue_zones.get(zid)
        before = self.queues.get(zid, [])
        qid = int(queue_item_id)
        target = next((row for row in before if row.get("queue_item_id") == qid), None)
        if session and session != self._queue_sessions.get(zid):
            return False
        if target is None or zid not in api.zones or not self._transport_available():
            return False
        previous = api.zones[zid].get("now_playing") or {}
        reply = api._request(SERVICE_TRANSPORT + "/play_from_here",
                             {"zone_or_output_id": zid, "queue_item_id": qid})
        if reply and not _confirmed(reply):
            return False

        def matches(item, now):
            current = self._format_queue_item(now)
            return bool(current["title"] and item.get("title") == current["title"] and all(
                not item.get(key) or not current[key] or item[key] == current[key]
                for key in ("artist", "album", "length", "image_key")
            ))

        for _ in range(8):
            zone = api._get_zones().get(zid, {})
            if (api is not self.api or zid not in api.zones or socket is not getattr(api, "_roonsocket", None)
                    or self._subscribed_queue_zones.get(zid) is not subscription):
                return False
            current = zone.get("now_playing") or {}
            queue = self.queues.get(zid)
            if zone.get("state") == "playing":
                if current.get("queue_item_id") is not None:
                    if current["queue_item_id"] == qid:
                        return True
                elif queue is not None and matches(target, current):
                    if queue and queue[0].get("queue_item_id") == qid and queue[0].get("is_current") is not False:
                        return True
                    if (_confirmed(reply) and not matches(target, previous)
                            and all(row.get("queue_item_id") != qid for row in queue)
                            and sum(matches(row, current) for row in before) == 1):
                        return True
            time.sleep(0.12)
        return False

    def seek(self, zone_id: str, seconds: int) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False
        api = self.api
        target = int(max(0, seconds))
        request = object()
        with self.lock:
            zone = api.zones.get(zid) or {}
            signature = self._seek_signature(zone)
            previous = self._live_seek.get(zid)
            self._seek_requests[zid] = request
        confirmed = False
        try:
            confirmed = _confirmed(api.seek(zid, target, method="absolute"))
        finally:
            with self.lock:
                if self._seek_requests.get(zid) is request:
                    self._seek_requests.pop(zid)
                    zone = api.zones.get(zid) or {}
                    if confirmed and self.api is api and signature == self._seek_signature(zone) and signature != "||":
                        anchor = self._live_seek.get(zid)
                        # Keep a Core tick that has already confirmed this seek.
                        if anchor is previous or anchor is None or abs(anchor[1] - target) > 2:
                            self._live_seek[zid] = (
                                signature, float(target), time.monotonic(), zone.get("state") == "playing",
                            )
        if not confirmed:
            return False
        self._emit_state()
        return True

    def set_shuffle(self, zone_id: str, enabled: bool) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if zid and self.api:
            return _confirmed(self.api.shuffle(zid, enabled))
        return False

    def set_repeat(self, zone_id: str, mode: str) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if zid and self.api:
            return _confirmed(self.api.repeat(zid, mode))
        return False

    def effective_volume_max(self, output: dict) -> Optional[float]:
        volume = output.get("volume") or {}
        if volume.get("value") is None or volume.get("type") == "fixed":
            return None
        lower, upper = float(volume.get("min", 0)), float(volume.get("max", 100))
        cap = min(self.global_max_volume, self.config.max_volume,
                  self.max_vol_guard.get(nfc(output.get("display_name")), 100))
        if volume.get("type") == "db":
            return lower + (upper - lower) * cap / 100
        return max(lower, min(upper, cap))

    def volume(self, output_id: str, percent: int) -> bool:
        out = self.resolve_output(output_id)
        if out is None or not 0 <= percent <= min(self.config.max_volume, self.global_max_volume):
            return False
        vol = out.get("volume") or {}
        lower, upper = float(vol.get("min", 0)), float(vol.get("max", 100))
        return self._write_output_volume(out, lower + (upper - lower) * percent / 100) is not None

    def _write_output_volume(self, output: dict, value: float) -> Optional[float]:
        limit = self.effective_volume_max(output)
        if limit is None or not math.isfinite(value):
            return None
        vol = output["volume"]
        lower = float(vol.get("min", 0))
        step = float(vol.get("step") or 1)
        target = max(lower, min(limit, value))
        if step > 0:
            units = min(round((target - lower) / step), math.floor((limit - lower) / step + 1e-8))
            target = min(limit, lower + units * step)
        reply = self.api.change_volume_raw(output["output_id"], target, method="absolute")
        return target if _confirmed(reply) else None

    def set_volume(self, output_id: str, value: float, method: str = "absolute") -> Optional[float]:
        out = self.resolve_output(output_id)
        if out is None or method not in {"relative", "relative_step", "absolute"}:
            return None
        current = (out.get("volume") or {}).get("value")
        if current is None:
            return None
        if method == "relative_step":
            value *= float(out["volume"].get("step") or 1)
        target = float(current) + value if method != "absolute" else value
        return self._write_output_volume(out, target)

    def set_mute(self, output_id: str, mute: Optional[bool] = None) -> bool:
        out = self.resolve_output(output_id)
        if out is None:
            return False
        output_id = out["output_id"]
        if mute is None:
            mute = not bool((out.get("volume") or {}).get("is_muted", False))
        return _confirmed(self.api.mute(output_id, mute))

    def set_max_vol_guard(self, output_name: str, limit: int) -> dict[str, int]:
        limit = max(10, min(100, int(limit)))
        self.max_vol_guard[output_name] = limit
        if self.db:
            self.db.set_setting("max_vol_guard", self.max_vol_guard)
        self._emit_state()
        return self.max_vol_guard

    def set_auto_radio(self, enabled: bool) -> bool:
        self.auto_radio_enabled = bool(enabled)
        if self.db:
            self.db.set_setting("auto_radio_enabled", self.auto_radio_enabled)
        self._emit_state()
        return self.auto_radio_enabled

    def transfer_zone(self, from_zone: str, to_zone: Optional[str] = None) -> bool:
        if not self.api or len(self.api.zones or {}) < 2:
            return False
        fz = self.resolve_zone_id(from_zone)
        if not fz:
            return False
        tz = (
            self.resolve_zone_id(to_zone)
            if to_zone
            else next((z for z in self.api.zones.keys() if z != fz), None)
        )
        if not tz or tz == fz:
            return False
        return _confirmed(self.api.transfer_zone(fz, tz))

    def image_url(self, image_key: str, width: int = 480, height: int = 480) -> Optional[str]:
        with self.lock:
            if self.api is None:
                return None
            if not image_key or len(image_key) > 200 or "/" in image_key or "\\" in image_key:
                return None
            sz = max(64, min(1200, int(width)))
            sh = max(64, min(1200, int(height)))
            return self.api.get_image(image_key, width=sz, height=sh)

    # --- Browse & Play ---
    def _live_release(self, items, title, zid, artist, image_key, release_key):
        if not isinstance(release_key, str):
            raise BrowseAmbiguity("版本标识无效")
        if not release_key.startswith("tracks_"):
            return _select_release_item(items, title, artist=artist, image_key=image_key,
                                        release_key=release_key)
        matches = []
        opts = dict(hierarchy="albums", zone_or_output_id=zid)
        for item in items:
            if (nfc(item.get("title")) != title or (artist and nfc(item.get("subtitle")) != artist)
                    or (image_key and item.get("image_key") != image_key)):
                continue
            response = self.api.browse_browse(dict(opts, item_key=item["item_key"]))
            count = (response.get("list") or {}).get("count") if isinstance(response, dict) else None
            if count is None:
                raise BrowseAmbiguity("无法核实版本曲序")
            tracks = track_rows(self._load_all_browse("albums", zid, expected_count=count))
            if release_signature(tracks) == release_key:
                matches.append(item)
            back = self.api.browse_browse(dict(opts, pop_levels=1))
            if not isinstance(back, dict) or back.get("list", {}).get("level") != 0:
                raise BrowseAmbiguity("无法返回专辑目录")
        if len(matches) != 1:
            raise BrowseAmbiguity("曲序已变化或仍有多个版本，请重新选择")
        return matches[0]

    def _browse_navigate_and_act(
        self, zid: str, path: list[str], action: str = "Play Now", hierarchy: str = "browse",
        artist: str = "", image_key: str = "", release_key: str = "", *,
        track_variant: str = "", validate_only: bool = False, require_unique_release: bool = False,
        track_artist: str = "", guard=None,
    ) -> tuple[bool, str]:
        with self._browse_lock:
            self.api.browse_browse({"hierarchy": hierarchy, "pop_all": True, "zone_or_output_id": zid})
            album_credit = ""
            for idx, el in enumerate(path):
                items = self._load_all_browse(hierarchy, zid)
                album = hierarchy == "albums" and idx == 0
                try:
                    if album:
                        if require_unique_release:
                            # Recheck the unqualified release during the live action browse.
                            _select_release_item(items, el, artist=artist)
                        if track_artist and not release_key:
                            named = [a for a in items if nfc(a.get("title")) == nfc(el)]
                            if len(named) > 1 and not image_key:
                                artist = track_artist
                            if len(named) == 1 and named[0].get("image_key") != image_key:
                                # Transport artwork may identify a track on a compilation.
                                image_key = ""
                        hit = self._live_release(items, el, zid, artist, image_key, release_key)
                        album_credit = (hit or {}).get("subtitle") or ""
                    else:
                        if track_artist and hierarchy == "albums":
                            exact = [t for t in items if nfc(t.get("subtitle")) == nfc(track_artist)]
                            credited = [t for t in items if credit_matches(t.get("subtitle"), track_artist)
                                        or (not t.get("subtitle") and credit_matches(album_credit, track_artist))]
                            items = exact if match_display_track(el, exact) else credited
                        if track_variant and hierarchy == "albums" and idx > 0:
                            items = [item for item in items if _track_variant(item) == track_variant]
                        hit = select_browse_item(
                            items, el, track=hierarchy == "albums" and idx > 0,
                            partial=hierarchy not in {"albums", "playlists"},
                        )
                except BrowseAmbiguity as exc:
                    return False, BrowseFailure(str(exc), exc.versions if album else [])
                if not hit:
                    return False, f"未在 Roon 找到：{el}"
                self.api.browse_browse(
                    {"hierarchy": hierarchy, "item_key": hit["item_key"], "zone_or_output_id": zid}
                )

            items = self._load_all_browse(hierarchy, zid)
            act_item = next(
                (x for x in items if nfc(x.get("title")).lower() == action.lower()), None
            )
            if not act_item:
                al = next((x for x in items if x.get("hint") == "action_list"), None)
                if al:
                    self.api.browse_browse(
                        {"hierarchy": hierarchy, "item_key": al["item_key"], "zone_or_output_id": zid}
                    )
                    sub = self._load_all_browse(hierarchy, zid)
                    act_item = next(
                        (x for x in sub if nfc(x.get("title")).lower() == action.lower()), None
                    )

            if not act_item:
                return False, f"未找到播放动作：{action}"
            if guard and not guard():
                return False, "队列已变更，请重新选择"
            if validate_only:
                return True, "OK"
            reply = self.api.browse_browse(
                {"hierarchy": hierarchy, "item_key": act_item["item_key"], "zone_or_output_id": zid}
            )
            if not _confirmed(reply):
                return False, "Roon did not confirm the playback action"
            if action in {"Play Now", "Shuffle"}:
                self._queue_generation[zid] = self._queue_generation.get(zid, 0) + 1
                self._finite_zones.discard(zid)
            return True, "OK"

    def hall_release(self, title, artist, zone):
        if not self.resolve_zone_id(zone) or not self.albums_cache:
            return None
        try:
            row = _select_release_item(self.albums_cache, title, artist=artist)
        except BrowseAmbiguity:
            return None
        return _cached_release_row(row) if row else None

    def play_album(self, album_id: str, zone_id: str, *, artist: str = "", image_key: str = "",
        release_key: str = "") -> bool:
        """Play album by title or Roon item id (compatible with Concert Hall and unit tests)."""
        with self.lock:
            if self.api is None:
                return False
            zid = self.resolve_zone_id(zone_id)
            if not zid or zid not in (self.api.zones or {}):
                return False
        if release_key or artist or image_key or any(
            nfc(row.get("title")).casefold() == nfc(album_id).casefold()
            for row in self.albums_cache
        ):
            ok, _ = self.play_album_by_title(
                zid,
                album_id,
                artist=artist,
                image_key=image_key,
                release_key=release_key,
            )
            return ok
        if hasattr(self.api, "play_id"):
            return bool(self.api.play_id(zid, album_id))
        return False

    def play_album_by_title(
        self, zone_id: str, album_title: str, action: str = "Play Now", keep_radio: bool = False,
        *, artist: str = "", image_key: str = "", release_key: str = ""
    ) -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        ok, message = self._browse_navigate_and_act(
            zid,
            [album_title],
            action=action,
            hierarchy="albums",
            artist=artist,
            image_key=image_key,
            release_key=release_key,
        )
        if ok and not keep_radio and action == "Play Now":
            self.album_radio.pop(zid, None)
        return ok, message

    def validate_radio_preview(self, zone, items, mode):
        zid = self.resolve_zone_id(zone)
        if not zid:
            return [{"album": item["album"], "message": "zone_unavailable"} for item in items]
        failures = []
        for index, item in enumerate(items):
            action = "Queue" if mode == "Play Now" and index else mode
            ok, message = self._browse_navigate_and_act(
                zid, [item["album"]], action, "albums", item.get("artist", ""),
                item.get("image_key", ""), item.get("release_key", ""), validate_only=True,
            )
            if not ok:
                failures.append({"album": item["album"], "message": str(message),
                                 "versions": getattr(message, "versions", [])})
        return failures

    def resume_bookmark(self, zone, bookmark):
        zid = self.resolve_zone_id(zone)
        album, title = bookmark.get("album"), bookmark.get("title")
        if not zid or not album or not title:
            return False, "The bookmarked recording or room is unavailable"
        identity = self.history_release(album, bookmark.get("image_key"))
        ok, message = self.play_track_in_album(
            zid, album, title, artist=identity.get("album_artist", ""),
            image_key=bookmark.get("image_key") or "", release_key=identity.get("release_key", ""),
        )
        if not ok or not bookmark.get("position_sec"):
            return ok, message
        for _ in range(12):
            current = self.api.zones.get(zid, {})
            track = current.get("now_playing") or {}
            lines = track.get("three_line") or {}
            if (current.get("state") == "playing" and norm_key(lines.get("line3")) == norm_key(album)
                    and match_display_track(title, [{"title": lines.get("line1")}])
                    and (not bookmark.get("image_key") or bookmark["image_key"] == track.get("image_key"))):
                seconds = min(bookmark["position_sec"], int(track.get("length") or bookmark["position_sec"]))
                return self.seek(zid, seconds), "Bookmark resumed"
            time.sleep(0.25)
        return False, "Roon did not confirm the bookmarked recording"

    def get_album_tracks(
        self, zone_id: str, album_title: str, artist: str = "", image_key: str = "", release_key: str = ""
    ) -> list[dict]:
        return self.get_release_tracks(zone_id, album_title, artist, image_key, release_key)

    def get_release_tracks(
        self, zone_id: str, album_title: str, artist: str = "", image_key: str = "", release_key: str = ""
    ) -> list[dict]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api or not hasattr(self.api, "browse_browse"):
            return []
        with self._browse_lock:
            identity = (zid, album_title, artist, image_key, release_key)
            cached = self._last_album_tracks
            if (cached and cached[0] is self.api and cached[1] is self.albums_cache
                    and cached[2] == identity and time.monotonic() < cached[3]):
                return [dict(row) for row in cached[4]]
            self.api.browse_browse({"hierarchy": "albums", "pop_all": True, "zone_or_output_id": zid})
            items = self._load_all_browse("albums", zid)
            hit = self._live_release(items, album_title, zid, artist, image_key, release_key)
            if not hit:
                return []
            self.api.browse_browse(
                {"hierarchy": "albums", "item_key": hit["item_key"], "zone_or_output_id": zid}
            )
            items = self._load_all_browse("albums", zid)
            album_artist = nfc(hit.get("subtitle") or hit.get("artist") or "")
            out = [
                {
                    "title": nfc(x.get("title")),
                    "subtitle": nfc(x.get("subtitle")),
                    "play_track": nfc(x.get("title")),
                    "duration_sec": x.get("duration_sec") or x.get("length") or x.get("duration") or 0,
                    "track_variant": _track_variant(x),
                    "album_artist": album_artist,
                }
                for x in items
                if nfc(x.get("title")) and nfc(x.get("title")) != "Play Album" and x.get("hint") != "action"
            ]
            if out:
                self._last_album_tracks = (self.api, self.albums_cache, identity, time.monotonic() + 15, out)
            return [dict(row) for row in out]

    def play_track_in_album(
        self, zone_id: str, album_title: str, track_title: str, action: str = "Play Now",
        *, artist: str = "", image_key: str = "", release_key: str = "", track_variant: str = "",
        require_unique_release: bool = False, track_artist: str = "", guard=None,
    ) -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        return self._browse_navigate_and_act(
            zid,
            [album_title, track_title],
            action=action,
            hierarchy="albums",
            artist=artist,
            image_key=image_key,
            release_key=release_key,
            track_variant=track_variant,
            require_unique_release=require_unique_release, track_artist=track_artist, guard=guard,
        )

    def _ordered_playback(self, zid):
        zone = (self.api.zones or {}).get(zid) if self.api else None
        if zone is None:
            return False
        return not (zone.get("settings") or {}).get("shuffle") or self.set_shuffle(zid, False)

    def play_hall_album(self, zone, release):
        zid = self.resolve_zone_id(zone)
        with self._browse_lock:
            if not zid or not self._ordered_playback(zid):
                return False
            ok, _ = self._browse_navigate_and_act(
                zid, [release["title"]], hierarchy="albums", artist=release["subtitle"],
                image_key=release["image_key"], release_key=release["release_key"], require_unique_release=True,
            )
            if ok:
                self.album_radio.pop(zid, None)
                self._finite_zones.add(zid)
            return ok

    def play_sequence(self, zone, tracks, *, selected_versions=False):
        """Queue a finite selection in order. A newer Play Now owns the remaining queue."""
        zid = self.resolve_zone_id(zone)
        if not zid or not tracks:
            return {"ok": False, "queued_count": 0, "message": "No playable selection"}
        generation = self._queue_generation.get(zid, 0)
        for index, row in enumerate(tracks):
            with self._browse_lock:
                if self._queue_generation.get(zid, 0) != generation:
                    return {"ok": False, "queued_count": index, "message": "Selection changed"}
                if index == 0 and not self._ordered_playback(zid):
                    return {"ok": False, "queued_count": 0, "message": "Ordered playback unavailable"}
                ok, message = self.play_track_in_album(
                    zid, row["album"], row.get("play_track") or row["title"], "Queue" if index else "Play Now",
                    artist=row.get("album_artist") or row.get("artist") or "",
                    image_key=row.get("image_key", ""), release_key=row.get("release_key", ""),
                    track_variant=row.get("track_variant", ""), require_unique_release=not selected_versions,
                )
                if not ok:
                    return {"ok": False, "queued_count": index, "message": str(message)}
                if not index:
                    generation = self._queue_generation.get(zid, 0)
                    self.album_radio.pop(zid, None)
                    self._finite_zones.add(zid)
        return {"ok": True, "queued_count": len(tracks)}

    def play_work_tracks(
        self, zone_id: str, album_title: str, track_queries: list[str], action: str = "Play Now"
    ) -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        if not track_queries:
            return self.play_album_by_title(zid, album_title, action=action)
        with self._browse_lock:
            self.api.browse_browse({"hierarchy": "albums", "pop_all": True, "zone_or_output_id": zid})
            albs = self._load_all_browse("albums", zid)
            try:
                hit_alb = select_browse_item(albs, album_title)
            except BrowseAmbiguity as exc:
                return False, str(exc)
            if not hit_alb:
                return False, f"未在 Roon 找到专辑：{album_title}"
            self.api.browse_browse(
                {"hierarchy": "albums", "item_key": hit_alb["item_key"], "zone_or_output_id": zid}
            )
            tracks = self._load_all_browse("albums", zid)

            played = 0
            for idx, q in enumerate(track_queries):
                if idx > 0:
                    self.api.browse_browse(
                        {"hierarchy": "albums", "pop_all": True, "zone_or_output_id": zid}
                    )
                    albs2 = self._load_all_browse("albums", zid)
                    try:
                        ha2 = select_browse_item(albs2, hit_alb["title"], artist=hit_alb.get("subtitle"), image_key=hit_alb.get("image_key"))
                    except BrowseAmbiguity as exc:
                        return False, str(exc)
                    if not ha2:
                        break
                    self.api.browse_browse(
                        {"hierarchy": "albums", "item_key": ha2["item_key"], "zone_or_output_id": zid}
                    )
                    tracks = self._load_all_browse("albums", zid)
                try:
                    tr_hit = select_browse_item(tracks, q, track=True, partial=True)
                except BrowseAmbiguity as exc:
                    return False, str(exc)
                if not tr_hit:
                    continue
                self.api.browse_browse(
                    {"hierarchy": "albums", "item_key": tr_hit["item_key"], "zone_or_output_id": zid}
                )
                acts = self._load_all_browse("albums", zid)
                want_act = action if played == 0 else "Queue"
                act_item = next(
                    (x for x in acts if nfc(x.get("title")).lower() == want_act.lower()), None
                )
                if not act_item:
                    al = next((x for x in acts if x.get("hint") == "action_list"), None)
                    if al:
                        self.api.browse_browse(
                            {"hierarchy": "albums", "item_key": al["item_key"], "zone_or_output_id": zid}
                        )
                        sub = self._load_all_browse("albums", zid)
                        act_item = next(
                            (x for x in sub if nfc(x.get("title")).lower() == want_act.lower()), None
                        )

                if act_item:
                    self.api.browse_browse(
                        {"hierarchy": "albums", "item_key": act_item["item_key"], "zone_or_output_id": zid}
                    )
                    if played == 0 and action == "Play Now":
                        self.album_radio.pop(zid, None)
                    played += 1

            if played == 0:
                return False, f"未在《{album_title}》中匹配到对应乐章"
            return True, f"已推送 {played} 个乐章到 Roon"

    def get_artist_albums(self, zone_id: str, artist_name: str) -> list[dict]:
        al = artist_name.strip().lower()
        hits = [
            a
            for a in self.albums_cache
            if a["subtitle"].lower() == al or al in a["subtitle"].lower()
        ]
        if hits or not self.api or not hasattr(self.api, "browse_browse"):
            return hits
        zid = self.resolve_zone_id(zone_id)
        with self._browse_lock:
            try:
                self.api.browse_browse(
                    {"hierarchy": "artists", "pop_all": True, "zone_or_output_id": zid}
                )
                arts = self._load_all_browse("artists", zid)
                hit = next((x for x in arts if nfc(x.get("title")).lower() == al), None)
                if not hit:
                    hit = next((x for x in arts if al in nfc(x.get("title")).lower()), None)
                if not hit:
                    return []
                self.api.browse_browse(
                    {"hierarchy": "artists", "item_key": hit["item_key"], "zone_or_output_id": zid}
                )
                items = self._load_all_browse("artists", zid)
                out = []
                for x in items:
                    t = nfc(x.get("title"))
                    if not t or t.lower().startswith("play ") or x.get("hint") in ("action", "action_list"):
                        continue
                    out.append(
                        {
                            "title": t,
                            "subtitle": nfc(x.get("subtitle") or artist_name),
                            "image_key": x.get("image_key") or "",
                        }
                    )
                return out
            except Exception:
                return []

    def get_composer_albums(self, zone_id: str, composer_name: str) -> list[dict]:
        ck = composer_name.strip().lower()
        if ck in self.composer_albums_cache and self.composer_albums_cache[ck]:
            return self.composer_albums_cache[ck]
        if not self.api or not hasattr(self.api, "browse_browse"):
            return []
        zid = self.resolve_zone_id(zone_id)
        known_albs = {
            nfc(a.get("title")).strip().lower(): a for a in self.albums_cache if a.get("title")
        }
        out = []
        seen: set[str] = set()
        with self._browse_lock:
            try:
                self.api.browse_browse(
                    {"hierarchy": "composers", "pop_all": True, "zone_or_output_id": zid}
                )
                comps = self._load_all_browse("composers", zid)
                hit = next((x for x in comps if nfc(x.get("title")).lower() == ck), None)
                if not hit:
                    hit = next(
                        (
                            x
                            for x in comps
                            if ck in nfc(x.get("title")).lower()
                            or nfc(x.get("title")).lower() in ck
                        ),
                        None,
                    )
                if hit:
                    self.api.browse_browse(
                        {"hierarchy": "composers", "item_key": hit["item_key"], "zone_or_output_id": zid}
                    )
                    lvl1 = self._load_all_browse("composers", zid)
                    alb_node = next(
                        (x for x in lvl1 if nfc(x.get("title")).lower() == "albums"), None
                    )
                    if alb_node:
                        self.api.browse_browse(
                            {
                                "hierarchy": "composers",
                                "item_key": alb_node["item_key"],
                                "zone_or_output_id": zid,
                            }
                        )
                        items = self._load_all_browse("composers", zid)
                        for x in items:
                            t = nfc(x.get("title")).strip()
                            tl = t.lower()
                            if (
                                not t
                                or tl in seen
                                or tl.startswith("play ")
                                or x.get("hint") in ("action", "action_list")
                            ):
                                continue
                            seen.add(tl)
                            out.append(
                                known_albs.get(tl)
                                or {
                                    "title": t,
                                    "subtitle": nfc(x.get("subtitle") or composer_name),
                                    "image_key": x.get("image_key") or "",
                                }
                            )
            except Exception:
                pass
        if out:
            self.composer_albums_cache[ck] = out
        return out

    def _open_browse_list(self, hierarchy: str, item_key: str | None = None) -> list[dict]:
        opts = {"hierarchy": hierarchy}
        opts.update({"item_key": item_key} if item_key is not None else {"pop_all": True})
        reply = self.api.browse_browse(opts)
        if not isinstance(reply, dict) or "list" not in reply:
            raise ValueError("Roon browse list unavailable")
        return self._load_all_browse(hierarchy, expected_count=int(reply["list"]["count"]))

    def get_playlists(self) -> list[dict] | None:
        if not self.connected or not self._transport_available() or not hasattr(self.api, "browse_browse"):
            return None
        with self._browse_lock:
            try:
                return [
                    {"title": nfc(x["title"]), "subtitle": nfc(x.get("subtitle")), "image_key": x.get("image_key") or ""}
                    for x in self._open_browse_list("playlists")
                    if x.get("title") and x.get("title") != "No Results"
                ]
            except (AttributeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
                return None

    def _get_collection_items(self, hierarchy: str, path: tuple[str, ...], limit: int | None) -> list[dict] | None:
        if not self.connected or not self._transport_available() or not path[-1] or not hasattr(self.api, "browse_browse"):
            return None
        with self._browse_lock:
            try:
                items = self._open_browse_list(hierarchy)
                for part in path:
                    want = nfc(part).strip().casefold()
                    hit = next((x for x in items if nfc(x.get("title")).strip().casefold() == want), None)
                    if not hit:
                        # A named playlist can disappear between the roster and this read.
                        return None if hierarchy == "playlists" else []
                    items = self._open_browse_list(hierarchy, hit["item_key"])
                out = []
                for item in items:
                    title = nfc(item.get("title")).strip()
                    if not title or title == "No Results" or item.get("hint") == "action":
                        continue
                    if title.casefold() in {"play playlist", "play tag", "play all", "播放歌单", "播放标签", "播放全部"}:
                        continue
                    out.append({
                        "title": title,
                        "artist": nfc(item.get("subtitle")).strip(),
                        "album": nfc(item.get("album")).strip(),
                        "image_key": item.get("image_key") or "",
                    })
                return out[:limit] if limit is not None else out
            except (AttributeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
                return None

    def get_playlist_tracks(self, playlist_title: str, limit: int | None = 200) -> list[dict] | None:
        """Return tracks, or None if the playlist could not be read in full."""
        return self._get_collection_items("playlists", (playlist_title,), limit)

    def get_tag_items(self, tag_title: str, limit: int | None = 200) -> list[dict] | None:
        return self._get_collection_items("browse", ("Library", "Tags", tag_title), limit)

    def play_playlist(self, zone_id: str, playlist_title: str, action: str = "Play Now") -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        self.album_radio.pop(zid, None)
        ok, msg = self._browse_navigate_and_act(
            zid, [playlist_title], action=action, hierarchy="playlists"
        )
        self._emit_state()
        return ok, (f"正在播放原生电台歌单：{playlist_title}" if ok else msg)

    def get_live_radio_stations(self) -> list[dict]:
        if not self.api or not self.connected or not hasattr(self.api, "browse_browse"):
            return []
        with self._browse_lock:
            try:
                self.api.browse_browse({"hierarchy": "browse", "pop_all": True})
                root = self._load_all_browse("browse")
                node = _find_live_radio_root(root)
                if not node:
                    return []
                self.api.browse_browse({"hierarchy": "browse", "item_key": node["item_key"]})
                items = self._load_all_browse("browse")
                return [
                    {
                        "title": nfc(x.get("title")),
                        "subtitle": nfc(x.get("subtitle")),
                        "image_key": x.get("image_key") or "",
                        "hint": x.get("hint") or "",
                    }
                    for x in items
                    if nfc(x.get("title")).strip().casefold() not in {"", "no results"}
                ]
            except Exception:
                return []

    def play_live_radio(self, zone_id: str, station_title: str) -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        self.album_radio.pop(zid, None)
        with self._browse_lock:
            try:
                self.api.browse_browse(
                    {"hierarchy": "browse", "pop_all": True, "zone_or_output_id": zid}
                )
                root = self._load_all_browse("browse", zid)
                node = _find_live_radio_root(root)
                if not node:
                    return False, "未在 Roon 找到 My Live Radio"
                self.api.browse_browse(
                    {"hierarchy": "browse", "item_key": node["item_key"], "zone_or_output_id": zid}
                )
                items = self._load_all_browse("browse", zid)
                want = nfc(station_title).strip().casefold()
                hit = partial = None
                for item in items:
                    title = nfc(item.get("title")).strip().casefold()
                    if not title or not want or title == "no results":
                        continue
                    if title == want:
                        hit = item
                        break
                    if partial is None and (want in title or title in want):
                        partial = item
                hit = hit or partial
                if not hit:
                    return False, f"未在 My Live Radio 找到电台：{station_title}"

                def open_item(item):
                    return self.api.browse_browse(
                        {"hierarchy": "browse", "item_key": item["item_key"], "zone_or_output_id": zid}
                    ) or {}

                reply = open_item(hit)
                # Roon may play directly or open nested action menus. Never pick an
                # arbitrary action (e.g. Queue) just because it comes first.
                for _ in range(3):
                    if reply.get("action") not in ("list", "replace_item"):
                        break
                    actions = self._load_all_browse("browse", zid)
                    action = None
                    for item in actions:
                        label = nfc(item.get("title")).strip().casefold()
                        if label in {"play now", "play", "立即播放"} or label.startswith("play now "):
                            action = item
                            break
                        if action is None and item.get("hint") == "action_list":
                            action = item
                    if not action:
                        return False, f"未找到电台的播放操作：{station_title}"
                    reply = open_item(action)
                if reply.get("action") in ("list", "replace_item"):
                    return False, f"未找到电台的播放操作：{station_title}"
                self._queue_generation[zid] = self._queue_generation.get(zid, 0) + 1
                self._finite_zones.discard(zid)
                self._emit_state()
                return True, f"正在收听网络电台：{nfc(hit.get('title'))}"
            except Exception as exc:
                return False, f"启动电台失败：{exc}"

    def get_genre_albums(self, genre_name: str) -> list[dict]:
        if genre_name in self.genre_albums_cache and self.genre_albums_cache[genre_name]:
            return self.genre_albums_cache[genre_name]
        if not self.api or not hasattr(self.api, "browse_browse"):
            return []
        zid = self.resolve_zone_id(None)
        with self._browse_lock:
            try:
                self.api.browse_browse(
                    {"hierarchy": "browse", "pop_all": True, "zone_or_output_id": zid}
                )
                for el in ["Genres", genre_name, "Albums"]:
                    items = self._load_all_browse("browse", zid)
                    hit = next(
                        (x for x in items if nfc(x.get("title")).lower() == nfc(el).lower()),
                        None,
                    )
                    if not hit:
                        return []
                    self.api.browse_browse(
                        {"hierarchy": "browse", "item_key": hit["item_key"], "zone_or_output_id": zid}
                    )
                albs = self._load_all_browse("browse", zid)
                out = [_cached_release_row(x) for x in albs if x.get("title")]
                release_counts: dict[str, int] = {}
                for row in out:
                    key = row.get("release_key") or ""
                    if key:
                        release_counts[key] = release_counts.get(key, 0) + 1
                for row in out:
                    key = row.get("release_key") or ""
                    if key and release_counts.get(key, 0) > 1:
                        row["release_key"] = ""
                self.genre_albums_cache[genre_name] = out
                return out
            except Exception:
                return []

    def play_genre(self, zone_id: str, genre_name: str, mode: str = "album") -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        if mode == "shuffle":
            self.album_radio.pop(zid, None)
            self._emit_state()
            return self._browse_navigate_and_act(
                zid, ["Genres", genre_name, "Play Genre"], action="Shuffle"
            )
        return self.start_album_radio(zid, [genre_name], label=f"{genre_name} · 整专连播")

    def start_album_radio(
        self, zone_id: str, genres: list[str], label: str = "整专随心听", action: str = "Play Now"
    ) -> tuple[bool, str]:
        zid = self.resolve_zone_id(zone_id)
        if not zid or not self.api:
            return False, "Roon 未连接"
        pool = []
        if not genres or genres == ["ALL"]:
            pool = list(self.albums_cache)
        else:
            seen: set[str] = set()
            for g in genres:
                for a in self.get_genre_albums(g):
                    release = a.get("release_key") or ""
                    pool_key = release or json.dumps(
                        {
                            "title": a.get("title") or "",
                            "subtitle": a.get("subtitle") or a.get("artist") or "",
                            "image_key": a.get("image_key") or "",
                            "year": a.get("year") or "",
                            "edition": a.get("edition") or "",
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    if pool_key not in seen:
                        seen.add(pool_key)
                        pool.append(a)
        if not pool:
            return False, f"流派 {genres} 下未找到专辑"
        st = self.album_radio.get(zid)
        played = set(st["played_albums"]) if (st and st.get("label") == label) else set()
        fresh = [a for a in pool if a["title"] not in played]
        if not fresh:
            played.clear()
            fresh = pool
        pick = random.choice(fresh)
        played.add(pick["title"])
        self.album_radio[zid] = {
            "enabled": True,
            "genres": genres,
            "label": label,
            "played_albums": list(played)[-50:],
            "last_auto_ts": time.time(),
        }
        try:
            self.api.shuffle(zid, False)
        except Exception:
            pass
        ok, msg = self.play_album_by_title(
            zid,
            pick["title"],
            action=action,
            keep_radio=True,
            artist=pick.get("subtitle") or pick.get("artist") or "",
            image_key=pick.get("image_key") or "",
            release_key=pick.get("release_key") or "",
        )
        self._emit_state()
        return ok, (f"正在整专播放：{pick['title']} — {pick['subtitle']}" if ok else msg)

    def stop_album_radio(self, zone_id: str) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if zid:
            self.album_radio.pop(zid, None)
            self._emit_state()
        return True

    def play_mood(self, zone_id: str, scene_id: str, mode: str = "album") -> tuple[bool, str]:
        sc = MOOD_SCENES.get(scene_id)
        if not sc:
            return False, f"未知场景：{scene_id}"
        zid = self.resolve_zone_id(zone_id)
        if not zid:
            return False, "Roon 未连接"
        if mode == "shuffle":
            self.album_radio.pop(zid, None)
            g = random.choice(sc["genres"])
            ok, msg = self._browse_navigate_and_act(
                zid, ["Genres", g, "Play Genre"], action="Shuffle"
            )
            self._emit_state()
            return ok, (f"已开启 {sc['name']}（{g} 随机）" if ok else msg)
        return self.start_album_radio(zid, sc["genres"], label=sc["name"])

    def natural_dj(self, zone_id: str, query: str) -> tuple[bool, str]:
        q = (query or "").strip()
        if not q:
            return False, "请输入想听的内容"
        zid = self.resolve_zone_id(zone_id)
        if not zid:
            return False, "Roon 未连接"

        sleep_note = ""
        m_min = re.search(r"(\d{1,3})\s*(?:分钟|分|min)", q, re.I)
        if m_min and any(w in q for w in ("睡", "关", "停", "定时", "sleep")):
            mins = int(m_min.group(1))
            self.set_sleep_timer(zid, "countdown", mins)
            sleep_note = f"（已同步设 {mins} 分钟渐弱关机）"
            q = re.sub(r"(\d{1,3})\s*(?:分钟|分|min)", "", q, flags=re.I)

        ql = q.lower().strip()
        nq = norm_key(q)
        scene_id = _natural_dj_scene_id(q)
        exact_title_alb = [
            a
            for a in self.albums_cache
            if a["title"].lower() == ql
        ]
        if len(exact_title_alb) > 1:
            return False, f"《{q}》有多个匹配版本，无法唯一定位"
        if exact_title_alb:
            pick = exact_title_alb[0]
            ok, msg = self.play_album_by_title(
                zid,
                pick["title"],
                action="Play Now",
                artist=pick.get("subtitle") or pick.get("artist") or "",
                image_key=pick.get("image_key") or "",
                release_key=pick.get("release_key") or "",
            )
            return ok, (f"已为你播放《{pick['title']}》— {pick['subtitle']}{sleep_note}" if ok else msg)

        exact_artist_alb = [
            a
            for a in self.albums_cache
            if a["subtitle"].lower() == ql
        ]
        if exact_artist_alb:
            pick = random.choice(exact_artist_alb[:8])
            ok, msg = self.play_album_by_title(
                zid,
                pick["title"],
                action="Play Now",
                artist=pick.get("subtitle") or pick.get("artist") or "",
                image_key=pick.get("image_key") or "",
                release_key=pick.get("release_key") or "",
            )
            return ok, (f"已为你播放《{pick['title']}》— {pick['subtitle']}{sleep_note}" if ok else msg)

        tracks = self.db.search_indexed_tracks(q, limit=25) if self.db else []
        if not tracks and " " in q.strip() and self.db:
            toks = [t for t in q.strip().split() if t]
            if len(toks) >= 2:
                cand_t = self.db.search_indexed_tracks(toks[-1], limit=25) or self.db.search_indexed_tracks(
                    toks[0], limit=25
                )
                tracks = [
                    r
                    for r in cand_t
                    if all(norm_key(tk) in norm_key(f"{r['artist']} {r['title']} {r['album']}") for tk in toks)
                ]
        if tracks:
            if not scene_id:
                matched_tracks = [
                    row for row in tracks if _natural_dj_track_matches(row, q, scene_id)
                ]
                identities = {
                    (norm_key(row.get("artist") or ""), norm_key(row.get("album") or ""))
                    for row in matched_tracks
                }
                if len(identities) > 1:
                    return False, f"曲目「{q}」有多个匹配版本，无法唯一定位"

            def _tscore(r):
                nt_r = norm_key(r["title"])
                sc = 0
                if nt_r == nq:
                    sc += 100
                elif nq and (nq in nt_r or nt_r in nq):
                    sc += 40
                if r.get("album") and r["album"] != "单曲":
                    sc += 10
                if "live" in (r.get("album") or "").lower():
                    sc -= 5
                return sc

            tracks.sort(key=_tscore, reverse=True)
            best_t = tracks[0]
            if _natural_dj_track_matches(best_t, q, scene_id) and (norm_key(best_t["title"]) == nq or not any(
                ql in a["title"].lower() or ql in a["subtitle"].lower() for a in self.albums_cache
            )):
                alb_name = best_t["album"]
                if alb_name:
                    ok, msg = self.play_track_in_album(
                        zid, alb_name, best_t["title"], action="Play Now"
                    )
                    if ok:
                        return True, f"已定位单曲《{best_t['title']} — {best_t['artist']}》并立即播放{sleep_note}"

        partial_alb = [
            a for a in self.albums_cache if ql in a["title"].lower() or ql in a["subtitle"].lower()
        ]
        if partial_alb:
            pick = random.choice(partial_alb[:8])
            ok, msg = self.play_album_by_title(
                zid,
                pick["title"],
                action="Play Now",
                artist=pick.get("subtitle") or pick.get("artist") or "",
                image_key=pick.get("image_key") or "",
                release_key=pick.get("release_key") or "",
            )
            return ok, (f"已为你播放《{pick['title']}》— {pick['subtitle']}{sleep_note}" if ok else msg)

        if scene_id:
            ok, msg = self.play_mood(zid, scene_id, mode="album")
            return ok, f"{msg}{sleep_note}"

        if tracks:
            best_t = tracks[0]
            if _natural_dj_track_matches(best_t, q, scene_id) and best_t.get("album"):
                ok, msg = self.play_track_in_album(
                    zid, best_t["album"], best_t["title"], action="Play Now"
                )
                if ok:
                    return True, f"匹配到曲目《{best_t['title']} — {best_t['artist']}》，立即播放{sleep_note}"

        return False, f"本地库未找到与「{query}」匹配的曲目、专辑或流派"

    # --- Sleep Timer & Playback Hooks ---
    def set_sleep_timer(self, zone_id: str, mode: str, minutes: int = 30) -> bool:
        zid = self.resolve_zone_id(zone_id)
        if not zid:
            return False
        if mode == "cancel" or (mode == "countdown" and minutes <= 0):
            self.sleep_timers.pop(zid, None)
            self._emit_state()
            return True
        if mode == "end_of_track":
            np = ((self.api.zones or {}).get(zid) or {}).get("now_playing") or {}
            tl = np.get("three_line") or {}
            sig = f"{tl.get('line1')}|{tl.get('line2')}"
            self.sleep_timers[zid] = {"mode": "end_of_track", "track_sig": sig, "fading": False}
        else:
            self.sleep_timers[zid] = {
                "mode": "countdown",
                "end_ts": time.time() + int(minutes) * 60,
                "fade_sec": 25,
                "orig_vol": None,
                "fading": False,
            }
        self._emit_state()
        return True

    def _norm_cmp(self, s: str) -> str:
        s = unicodedata.normalize("NFKC", nfc(s).lower()).translate(T2S)
        s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
        s = re.sub(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）", "", s)
        return re.sub(r"[\W_]+", "", s)

    def history_release(self, album, image_key):
        matches = [
            item for item in self.albums_cache
            if nfc(item.get("title")).strip().casefold() == nfc(album).strip().casefold()
            and (not image_key or item.get("image_key") == image_key)
        ]
        if len(matches) != 1:
            return {}
        row = _cached_release_row(matches[0])
        return {"album_artist": row["subtitle"], "release_key": row["release_key"],
                "image_key": image_key or row["image_key"]}

    def decorate_play_history(self, row):
        out = dict(row)
        release = self.history_release(row.get("album"), row.get("image_key"))
        radio = bool(out.get("is_radio") or (not out.get("duration") and not release))
        playable = bool(out.get("album") and out.get("title") and not radio)
        out.update(
            image_key=out.get("image_key") or release.get("image_key", ""),
            album_artist=(out.get("album_artist") or release.get("album_artist", "")) if not radio else "",
            release_key=(out.get("release_key") or release.get("release_key", "")) if not radio else "",
            play_track=(out.get("play_track") or out.get("title", "")) if playable else "",
            is_radio=radio, playable=playable,
            unplayable_reason="" if playable else "A local Roon recording is not available",
        )
        return out

    def _restart_history_track(self, zid):
        with self.lock:
            session = self._playback_sessions.get(zid)
            if session:
                self._flush_play_duration(zid, session, remove=True)

    def _flush_play_duration(self, zid, session, *, remove=False):
        if session.play_id and int(session.seconds) != session.saved_seconds:
            self.db.update_play_duration(session.play_id, int(session.seconds))
            session.saved_seconds = int(session.seconds)
        if remove:
            self._playback_sessions.pop(zid, None)

    def _track_play_time(self, zid: str, zone: dict, recording: tuple, native: dict) -> None:
        if not self.db:
            return
        with self.lock:
            now = time.monotonic()
            session = self._playback_sessions.get(zid)
            playing = zone.get("state") == "playing"
            if session and session.playing:
                session.seconds += now - session.sampled_at
            if session and (session.recording != recording or zone.get("state") == "stopped"):
                self._flush_play_duration(zid, session, remove=True)
                session = None
            if not recording[0] or zone.get("state") == "stopped":
                return
            if session is None:
                self._playback_sessions[zid] = PlaybackSession(recording, now, playing)
                return
            session.sampled_at, session.playing = now, playing
            if session.play_id:
                if not playing or session.seconds - session.saved_seconds >= 10:
                    self._flush_play_duration(zid, session)
                return
            if session.seconds < 35:
                return
            title, artist, album, image = recording
            length = native.get("length") or 0
            release = self.history_release(album, image)
            radio = bool(native.get("is_radio") or (not length and not release))
            session.saved_seconds = int(session.seconds)
            session.play_id = self.db.record_play(
                nfc(zone.get("display_name")), title, artist, album, length,
                image or release.get("image_key", ""),
                album_artist=release.get("album_artist", "") if not radio else "",
                release_key=release.get("release_key", "") if not radio else "",
                play_track=title if not radio else "", is_radio=radio, listened_sec=session.saved_seconds,
            )

    def _clamp_output(self, oid, limit):
        try:
            self.set_volume(oid, limit)
        except (OSError, ValueError):
            pass

    def _check_playback_hooks(self, *, from_callback=False) -> None:
        if not self._transport_available() or not self.api.zones:
            with self.lock:
                for zid, session in list(self._playback_sessions.items()):
                    self._flush_play_duration(zid, session, remove=True)
            return
        now = time.time()
        zones = dict(self.api.zones)
        with self.lock:
            for zid in self._playback_sessions.keys() - zones.keys():
                self._flush_play_duration(zid, self._playback_sessions[zid], remove=True)
        for zid, z in zones.items():
            np = z.get("now_playing") or {}
            tl = np.get("three_line") or {}
            title, artist, album = (nfc(tl.get(f"line{i}")) for i in range(1, 4))
            sig = f"{title}|{artist}"

            for output in z.get("outputs") or []:
                oid = output.get("output_id")
                o = self.resolve_output(oid) if oid else None
                if not o:
                    continue
                current = (o.get("volume") or {}).get("value")
                limit = self.effective_volume_max(o)
                if limit is not None and float(current) > limit and now - self._vol_clamp_last_ts.get(oid, 0) > 1:
                    self._vol_clamp_last_ts[oid] = now
                    if from_callback:
                        threading.Thread(target=self._clamp_output, args=(oid, limit), daemon=True).start()
                    else:
                        self._clamp_output(oid, limit)

            self._track_play_time(zid, z, (title, artist, album, np.get("image_key")), np)

            st = self.sleep_timers.get(zid)
            if (
                st
                and st["mode"] == "end_of_track"
                and title
                and st.get("track_sig")
                and sig != st["track_sig"]
            ):
                self.sleep_timers.pop(zid, None)
                try:
                    self.api.playback_control(zid, "pause")
                except Exception:
                    pass

            if zid not in self.queues or zid in self._finite_zones:
                continue
            ar = self.album_radio.get(zid)
            if ar and ar.get("enabled") and z.get("state") == "playing":
                q_items = self.queues.get(zid, [])
                if len(q_items) <= 1 and (now - ar.get("last_auto_ts", 0)) > 60:
                    ar["last_auto_ts"] = now
                    threading.Thread(
                        target=self._continue_album_radio,
                        args=(zid, ar, self._queue_generation.get(zid, 0)),
                        daemon=True,
                    ).start()
            elif (
                self.auto_radio_enabled
                and z.get("state") == "playing"
                and title
                and not (st and st["mode"] == "end_of_track")
            ):
                q_items = self.queues.get(zid, [])
                seek_p = float(np.get("seek_position") or 0)
                length_s = float(np.get("length") or 0)
                near_end = (length_s > 30 and (length_s - seek_p) <= 75) or seek_p >= 25
                if len(q_items) <= 1 and near_end and (now - self._auto_radio_last_ts.get(zid, 0)) > 90:
                    self._auto_radio_last_ts[zid] = now
                    threading.Thread(
                        target=self._native_auto_continue,
                        args=(zid, album, artist, self._queue_generation.get(zid, 0)),
                        daemon=True,
                    ).start()

    def _continue_album_radio(self, zid, station, generation):
        with self._browse_lock:
            if self.album_radio.get(zid) is station and self._queue_generation.get(zid, 0) == generation:
                self.start_album_radio(zid, station["genres"], station["label"], "Queue")

    def _native_auto_continue(self, zid, current_album, current_artist, generation):
        def enqueue(title):
            with self._browse_lock:
                if self._queue_generation.get(zid, 0) != generation or zid in self._finite_zones:
                    return False, ""
                return self.play_album_by_title(zid, title, action="Queue", keep_radio=True)

        try:
            played = self._auto_radio_played.setdefault(zid, [])
            if current_album and current_album not in played:
                played.append(current_album)
            if self.smart_radio:
                pick, _ = self.smart_radio.recommend_next(
                    current_album, current_artist, played_titles=played
                )
                if pick:
                    played.append(pick["title"])
                    if len(played) > 45:
                        del played[:-45]
                    ok, _ = enqueue(pick["title"])
                    if ok:
                        return
            pool = list(self.albums_cache)
            if not pool:
                return
            fresh = [a for a in pool if a["title"] not in played and a["title"] != current_album] or pool
            pick = random.choice(fresh)
            played.append(pick["title"])
            enqueue(pick["title"])
        except Exception:
            pass

    def _scheduler_loop(self) -> None:
        while not self._stop_ev.is_set():
            now = time.time()
            if self.api and self.connected:
                self._maintain_queues()
            if self._transport_available() and self.connected:
                self._check_playback_hooks()
                for zid, st in list(self.sleep_timers.items()):
                    if st["mode"] != "countdown":
                        continue
                    rem = st["end_ts"] - now
                    z = (self.api.zones or {}).get(zid) or {}
                    outs = z.get("outputs") or []
                    out0 = outs[0] if outs else None
                    if rem <= 0:
                        self.sleep_timers.pop(zid, None)
                        try:
                            self.api.playback_control(zid, "pause")
                            if out0 and st.get("orig_vol") is not None and out0["output_id"] == st.get("orig_output_id"):
                                time.sleep(1.2)
                                self.set_volume(st["orig_output_id"], st["orig_vol"])
                        except Exception:
                            pass
                        self._emit_state()
                    elif rem <= st.get("fade_sec", 25) and out0 and out0.get("volume"):
                        if st.get("orig_vol") is None:
                            st["orig_vol"] = float(out0["volume"].get("value", 30))
                            st["orig_output_id"] = out0["output_id"]
                        if out0["output_id"] != st.get("orig_output_id"):
                            continue
                        st["fading"] = True
                        ratio = max(0.0, rem / float(st.get("fade_sec", 25)))
                        vmin = float(out0["volume"].get("min", 0))
                        new_v = round(vmin + (st["orig_vol"] - vmin) * ratio)
                        try:
                            self.set_volume(out0["output_id"], new_v)
                        except Exception:
                            pass

                dt = datetime.now()
                hhmm = dt.strftime("%H:%M")
                dow = dt.weekday()
                day_key = dt.strftime("%Y-%m-%d %H:%M")
                if self.db:
                    for al in self.db.list_alarms():
                        if not al["enabled"]:
                            continue
                        fkey = f"{al['id']}:{day_key}"
                        if al["time_hhmm"] == hhmm and dow in al["days"] and fkey not in self._fired_alarm_keys:
                            self._fired_alarm_keys.add(fkey)
                            threading.Thread(target=self._run_alarm, args=(al,), daemon=True).start()

                    if self.radio_mgr and not self._m3u_refresh_running and dt.hour >= 4 and dt.second == 0:
                        last_ts = int(self.db.get_setting("last_m3u_refresh_ts", 0) or 0)
                        interval_sec = max(1, int(self.playlist_rotation_days)) * 86400 - 1800
                        today_str = dt.strftime("%Y-%m-%d")
                        if (now - last_ts) >= interval_sec and self._last_m3u_day != today_str:
                            self._last_m3u_day = today_str
                            self._m3u_refresh_running = True

                            def _nightly() -> None:
                                try:
                                    self.radio_mgr.full_sync_and_refresh()
                                    if self.smart_radio:
                                        self.smart_radio.build_profiles(force=False)
                                finally:
                                    self._m3u_refresh_running = False

                            threading.Thread(target=_nightly, daemon=True).start()
            self._stop_ev.wait(1.0)

    def _run_alarm(self, al: dict) -> None:
        zid = self.resolve_zone_id(al.get("zone_name"))
        if not zid or not self.api:
            return
        z = (self.api.zones or {}).get(zid) or {}
        outs = z.get("outputs") or []
        out0 = outs[0] if outs else None
        start_v = int(al.get("start_vol", 12))
        end_v = int(al.get("end_vol", 35))
        fade_s = max(5, int(al.get("fade_sec", 45)))
        if out0:
            self.set_volume(out0["output_id"], start_v, method="absolute")
            self.set_mute(out0["output_id"], False)
        if al["mode"] == "mood":
            self.play_mood(zid, al["target"], mode="album")
        elif al["mode"] == "genre":
            self.play_genre(zid, al["target"], mode="album")
        elif al["mode"] == "album":
            self.play_album_by_title(zid, al["target"], action="Play Now")
        if out0 and end_v > start_v:
            time.sleep(2.0)
            steps = max(5, fade_s // 2)
            for i in range(1, steps + 1):
                if self._stop_ev.is_set():
                    break
                cur_z = (self.api.zones or {}).get(zid) or {}
                if i > 2 and cur_z.get("state") not in ("playing", "loading"):
                    break
                v = round(start_v + (end_v - start_v) * (i / steps))
                self.set_volume(out0["output_id"], v, method="absolute")
                time.sleep(fade_s / steps)
