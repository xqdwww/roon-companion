"""FastAPI application for Roon Companion, OLED Display, and optional Concert Hall.

Importing this module never connects to Roon, opens sockets, or scans a music library.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, closing
from itertools import count
from pathlib import Path
from threading import Thread
from typing import Optional
from urllib.parse import quote
from urllib.request import urlopen

import qrcode
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from . import __version__
from .ai_client import list_ai_presets, reset_ai_circuit, test_ai_connection
from .bridge import MOOD_SCENES, BrowseAmbiguity, RoonBridge, group_album_search_results, nfc
from .classical_search import ClassicalSearchIndex
from .companion_features import CompanionFeaturesEngine
from .config import Config, env_locked_settings, load_config
from .daily_album import DailyAlbumCurator
from .favorites import (
    EXPORT_FILENAME,
    RADIO_FILENAME,
    ROON_FAVORITES,
    export_filename,
    favorite_paths,
    read_roon_favorites,
    relative_track,
)
from .file_transactions import edit_library_file
from .library import Library, owned
from .library import key as library_key
from .lyric_editing import LibraryOffline, LyricConflict, LyricEditor
from .lyrics_db import AUDIO_EXTS, SINGLE_ALBUMS, CompanionDB, norm_key
from .music_catalog import (
    build_netease_desktop_orpheus_url,
    get_music_provider_meta,
    list_music_presets,
    search_music_catalog,
    test_music_catalog,
)
from .radio_playlists import NATIVE_STATIONS, NativeRadioManager, publish_playlist
from .recording import fill_track_durations, match_display_track
from .settings_manager import SettingsManager, SettingsValidationError
from .smart_dj import SmartDJ
from .smart_radio import SmartRadioEngine
from .taste_analyzer import TasteAnalyzerEngine
from .track_art import track_art

STATIC = Path(__file__).parent / "static"
ACTIONS = {"play", "pause", "playpause", "stop", "next", "previous"}


class GuideTrackRow(BaseModel):
    idx: int = Field(ge=0, lt=400)
    title: str = Field(default="", max_length=1000)
    clean_title: str = Field(default="", max_length=1000)
    subtitle: str = Field(default="", max_length=1000)
    length: float = Field(default=0, ge=0, allow_inf_nan=False)
    duration_sec: float = Field(default=0, ge=0, allow_inf_nan=False)
    duration_text: str = Field(default="", max_length=16)


class AlbumGuidesRequest(BaseModel):
    album: str = Field(default="", max_length=1000)
    artist: str = Field(default="", max_length=1000)
    tracks: list[GuideTrackRow] = Field(default_factory=list, max_length=400)


class HallGuideTrack(BaseModel):
    release_track_id: str = Field(default="", max_length=256)
    path: str = Field(default="", max_length=4096)
    local_relative_path: str = Field(default="", max_length=4096)


class HallAlbumGuideRequest(BaseModel):
    tracks: list[HallGuideTrack] = Field(default_factory=list, max_length=240)


class PlayGuideRequest(BaseModel):
    guide_id: str = Field(min_length=1, max_length=256)
    zone_id: str | None = None
    action: str = "Play Now"


_ASSET_TOKEN_PREFIXES = (
    "/api/cover/",
    "/api/art/",
    "/api/qr",
    "/api/daily_album/cover/",
    "/api/booklet/",
    "/hall-app/api/audio/",
)

_NATIVE_STATION_STYLE = {
    "lights_out": ("linear-gradient(135deg,#17223b,#525775)", "☾"),
    "favorites": ("linear-gradient(135deg,#8c1c42,#dc4a6e)", "♥"),
    "hits": ("linear-gradient(135deg,#7c2d12,#d97706)", "🔥"),
    "deep_cuts": ("linear-gradient(135deg,#1e3a5f,#0284c7)", "💎"),
    "new_arrivals": ("linear-gradient(135deg,#3b1d5a,#9333ea)", "✨"),
    "live": ("linear-gradient(135deg,#6b1025,#e11d48)", "🎤"),
    "chinese": ("linear-gradient(135deg,#5b1e31,#c05621)", "🎙"),
    "japan": ("linear-gradient(135deg,#312e81,#ec4899)", "🌸"),
    "western": ("linear-gradient(135deg,#3f2305,#b45309)", "🎸"),
    "groove": ("linear-gradient(135deg,#134e4a,#0d9488)", "🎧"),
    "jazz": ("linear-gradient(135deg,#3b1f0e,#b7791f)", "🎷"),
    "classical": ("linear-gradient(135deg,#1c2b24,#9a7b3b)", "🎻"),
    "ost": ("linear-gradient(135deg,#0f2027,#2c5364)", "🎬"),
}

_SEARCH_ALIASES = [
    ("肖邦", "chopin", "frédéric chopin"),
    ("贝多芬", "beethoven", "ludwig van beethoven"),
    ("莫扎特", "mozart", "wolfgang amadeus mozart"),
    ("巴赫", "bach", "johann sebastian bach"),
    ("勃拉姆斯", "brahms", "johannes brahms"),
    ("柴可夫斯基", "tchaikovsky", "pyotr ilyich tchaikovsky"),
    ("拉赫玛尼诺夫", "rachmaninoff", "rachmaninov"),
    ("马勒", "mahler", "gustav mahler"),
    ("德彪西", "debussy", "claude debussy"),
    ("拉威尔", "ravel", "maurice ravel"),
    ("舒伯特", "schubert", "franz schubert"),
    ("舒曼", "schumann", "robert schumann"),
    ("海顿", "haydn", "joseph haydn"),
    ("维瓦尔第", "vivaldi", "antonio vivaldi"),
    ("门德尔松", "mendelssohn", "felix mendelssohn"),
    ("李斯特", "liszt", "franz liszt"),
    ("瓦格纳", "wagner", "richard wagner"),
    ("德沃夏克", "dvorak", "antonin dvorak"),
    ("普契尼", "puccini", "giacomo puccini"),
    ("威尔第", "verdi", "giuseppe verdi"),
    ("肖斯塔科维奇", "shostakovich", "dmitri shostakovich"),
    ("普罗科菲耶夫", "prokofiev", "sergei prokofiev"),
    ("斯特拉文斯基", "stravinsky", "igor stravinsky"),
    ("西贝柳斯", "sibelius", "jean sibelius"),
    ("布鲁克纳", "bruckner", "anton bruckner"),
    ("施特劳斯", "strauss", "richard strauss"),
    ("帕格尼尼", "paganini", "niccolo paganini"),
    ("圣桑", "saint saens", "camille saint-saens"),
    ("格里格", "grieg", "edvard grieg"),
    ("亨德尔", "handel", "george frideric handel"),
    ("埃尔加", "elgar", "edward elgar"),
    ("久石让", "joe hisaishi", "hisaishi"),
    ("坂本龙一", "ryuichi sakamoto", "sakamoto"),
    ("莫里康内", "ennio morricone", "morricone"),
    ("汉斯季默", "hans zimmer", "zimmer"),
    ("约翰威廉姆斯", "john williams"),
    ("卡拉扬", "karajan", "herbert von karajan"),
    ("阿格里奇", "argerich", "martha argerich"),
    ("古尔德", "gould", "glenn gould"),
    ("霍洛维茨", "horowitz", "vladimir horowitz"),
    ("阿巴多", "abbado", "claudio abbado"),
    ("伯恩斯坦", "bernstein", "leonard bernstein"),
    ("王菲", "faye wong"),
    ("张国荣", "leslie cheung"),
    ("陈奕迅", "eason chan"),
    ("周杰伦", "jay chou"),
    ("林忆莲", "sandy lam"),
    ("邓丽君", "teresa teng"),
    ("蔡琴", "tsai chin"),
    ("陶喆", "david tao"),
    ("孙燕姿", "stefanie sun"),
    ("林俊杰", "jj lin"),
    ("方大同", "khalil fong"),
    ("陈绮贞", "cheer chen"),
    ("伍佰", "wu bai"),
    ("李宗盛", "jonathan lee"),
    ("罗大佑", "lo ta-yu"),
]

_CLASSICAL_GENRES = {"classical", "orchestral", "symphony", "concerto", "chamber music", "opera", "choral"}
_JAZZ_GENRES = {"jazz", "vocal jazz", "jazz fusion"}
_ROCK_FAMILY = {
    "rock",
    "classic rock",
    "hard rock",
    "indie rock",
    "alternative rock",
    "progressive rock",
    "blues rock",
    "folk rock",
    "britpop",
    "j-rock",
    "metal",
}
_POP_FAMILY = {"pop", "mandopop", "cantopop", "j-pop", "vocal", "singer/songwriter", "r&b", "soul", "folk"}
_OST_FAMILY = {"soundtrack", "video game music"}
_PARENT_TO_CHILDREN = {
    "rock": _ROCK_FAMILY,
    "pop": _POP_FAMILY,
    "jazz": _JAZZ_GENRES,
    "classical": _CLASSICAL_GENRES,
    "soundtrack": _OST_FAMILY,
}


class ControlBody(BaseModel):
    zone_id: str = Field(default="", max_length=200)
    action: str


class VolumeBody(BaseModel):
    output_id: str = Field(default="", max_length=200)
    percent: Optional[int] = Field(default=None, ge=0, le=100)
    value: Optional[float] = Field(default=None, allow_inf_nan=False)
    method: str = "absolute"


class LyricTrack(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    artist: str = Field(default="", max_length=256)
    album: str = Field(default="", max_length=256)

    def identity(self):
        return self.title.strip(), self.artist.strip(), self.album.strip()


class LyricSelection(LyricTrack):
    selection_revision: int = Field(ge=0)
    original_hash: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")


class LyricTiming(LyricSelection):
    offset_ms: int = Field(strict=True, ge=-300000, le=300000, multiple_of=10)


class LyricCorrection(LyricSelection):
    candidate: str = Field(min_length=1, max_length=80)
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_storage: str = Field(default="", pattern=r"^(file|companion)?$")


class LyricAssist(LyricTrack):
    duration: float = Field(default=0, ge=0, allow_inf_nan=False)
    original_hash: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    selection_revision: int | None = Field(default=None, ge=0)
    recording_title: str = Field(default="", max_length=256)
    recording_artist: str = Field(default="", max_length=256)


def _get_lan_ip(bind: str) -> str:
    if bind in {"127.0.0.1", "::1", "localhost"}:
        return "127.0.0.1"
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _render_pwa_icon_png() -> bytes:
    im = Image.new("RGB", (512, 512), (14, 15, 22))
    dr = ImageDraw.Draw(im)
    dr.ellipse((46, 46, 466, 466), fill=(26, 28, 38), outline=(212, 175, 55), width=8)
    dr.ellipse((96, 96, 416, 416), outline=(65, 68, 86), width=3)
    dr.ellipse((136, 136, 376, 376), outline=(55, 58, 76), width=2)
    dr.ellipse((186, 186, 326, 326), fill=(212, 175, 55))
    dr.ellipse((238, 238, 274, 274), fill=(14, 15, 22))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _expand_search_terms(q: str) -> list[str]:
    clean = (q or "").strip()
    if not clean:
        return []
    out = [clean]
    nq = norm_key(clean)
    for grp in _SEARCH_ALIASES:
        norms = [norm_key(x) for x in grp]
        if any(nq == g or (len(nq) >= 2 and (nq in g or g in nq)) for g in norms if g):
            for alias in grp:
                if alias not in out:
                    out.append(alias)
    return out[:6]


def _score_text_match(text: str, terms: list[str]) -> int:
    nt = norm_key(text)
    if not nt:
        return 0
    best = 0
    for idx, term in enumerate(terms):
        nq = norm_key(term)
        if not nq:
            continue
        boost = 8 if idx == 0 else 0
        if nt == nq:
            best = max(best, 100 + boost)
        elif nt.startswith(nq):
            best = max(best, 80 + boost)
        elif nq in nt:
            best = max(best, 60 + boost)
    return best


def _genre_matches_profile(target_genre: str, prof: dict) -> bool:
    tg = (target_genre or "").strip().lower()
    if not tg or not prof:
        return True
    nas_gs = {str(g).strip().lower() for g in (prof.get("genres") or []) if g}
    if nas_gs:
        if tg in nas_gs:
            return True
        children = _PARENT_TO_CHILDREN.get(tg)
        if children and (nas_gs & children):
            return True
        return False
    return True


def _live_radio_card(preset: dict, station: dict | None) -> dict:
    roon_title = station["title"] if station is not None else ""
    title = (preset.get("name") or "").strip() or roon_title
    image_key = (station or {}).get("image_key") or ""
    return {
        "id": preset.get("id") or "",
        "title": title,
        "roon_title": roon_title,
        "display_title": preset.get("display_title") or title,
        "brand": preset.get("brand") or title,
        "tagline": preset.get("tagline") or "",
        "badge": preset.get("badge") or "LIVE RADIO",
        "colors": preset.get("colors") or ["#14151c", "#26384d", "#e6bf67"],
        "url": preset.get("url") or "",
        "image_key": image_key,
        "cover_url": f"/api/cover/{image_key}?size=240" if image_key else "",
        "in_roon": station is not None,
    }


def _merge_live_radio_stations(configured: list[dict], live: list[dict]) -> list[dict]:
    unmatched = dict(enumerate(live))
    by_title = defaultdict(deque)
    for idx, station in unmatched.items():
        by_title[nfc(station["title"]).strip().casefold()].append(idx)

    # Reserve exact names across all presets before trying any display titles.
    matches = {}
    for field in ("name", "display_title"):
        for idx, preset in enumerate(configured):
            key = nfc(preset.get(field)).strip().casefold()
            if idx not in matches and key and by_title.get(key):
                matches[idx] = unmatched.pop(by_title[key].popleft())

    ready, unadded = [], []
    for idx, preset in enumerate(configured):
        card = _live_radio_card(preset, matches.get(idx))
        (ready if card["in_roon"] else unadded).append(card)
    for station in unmatched.values():
        card = _live_radio_card({"tagline": station.get("subtitle"), "badge": "MY LIVE RADIO"}, station)
        card["from_roon"] = True
        ready.append(card)
    return ready + unadded


def create_app(config: Config | None = None, bridge: RoonBridge | None = None) -> FastAPI:
    cfg = config or load_config()
    cfg.validate()

    is_real_bridge = bridge is None or isinstance(bridge, RoonBridge)
    music_root_str = str(cfg.music_root) if cfg.music_root else ""
    music_zones = cfg.resolved_zones() if cfg.music_root else []

    ephemeral_dir: Optional[str] = None
    if is_real_bridge or cfg.music_root:
        cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        db_path = str(cfg.state_dir / "companion.db")
        state_dir_str = str(cfg.state_dir)
    else:
        ephemeral_dir = tempfile.mkdtemp(prefix="roon-companion-ephemeral-")
        db_path = os.path.join(ephemeral_dir, "companion.db")
        state_dir_str = ephemeral_dir

    db = CompanionDB(db_path, music_root=music_root_str, zones=music_zones)
    classical_index = ClassicalSearchIndex(cfg.hall_catalogue if cfg.hall_enabled else None)

    clients: set[WebSocket] = set()
    main_loop: Optional[asyncio.AbstractEventLoop] = None
    img_cache: dict[str, tuple[bytes, str]] = {}
    native_art_cache: dict[Path, tuple[float, str, int]] = {}
    fav_sync_lock = threading.Lock()
    favorite_sync: dict = db.get_setting("favorite_playlist_sync", {}) or {}
    pwa_icon_cache: list[bytes] = []

    async def _safe_send(ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception:
            clients.discard(ws)

    state_features = {"hall_enabled": cfg.hall_enabled, "core_configured": bool(cfg.roon_host)}

    fallback_sequence = count(time.time_ns() // 1000)
    fallback_boot_id = secrets.token_hex(16)

    def state_payload(st: dict) -> dict:
        if "state_seq" not in st:
            st = {**st, "state_seq": next(fallback_sequence)}
        guide_mtime = features.classical_guides.get_store_mtime_ns()
        return {"server_boot_id": fallback_boot_id, **st, **state_features,
                "classical_guides_enabled": bool(guide_mtime),
                "classical_guides_revision": str(guide_mtime),
                "favorites_rev": db.favorites_rev}

    def broadcast_state(st: dict) -> None:
        if not main_loop or not clients:
            return
        payload = state_payload(st)
        msg = json.dumps({"type": "state", "data": payload}, ensure_ascii=False)
        for ws in list(clients):
            asyncio.run_coroutine_threadsafe(_safe_send(ws, msg), main_loop)

    player = bridge or RoonBridge(cfg, db=db, broadcast_cb=broadcast_state)
    if isinstance(player, RoonBridge):
        if player.db is None:
            player.db = db
        if player.broadcast_cb is None:
            player.broadcast_cb = broadcast_state

    def require_zone(*hints: str | None, output: bool = False) -> None:
        resolve = getattr(player, "resolve_output" if output else "resolve_zone_id", None)
        if resolve and any(hint is not None and hint != "" and (not isinstance(hint, str) or not resolve(hint)) for hint in hints):
            raise HTTPException(409, "zone_unavailable")

    radio_mgr = NativeRadioManager(db, player, music_root=music_root_str, state_dir=state_dir_str)
    radio_mgr.lights_out_playlist = cfg.lights_out_playlist
    smart_radio = SmartRadioEngine(
        db, player, radio_mgr, music_root=music_root_str, state_dir=state_dir_str
    )
    daily_curator = DailyAlbumCurator(db, player, smart_radio, state_dir=state_dir_str)
    taste_analyzer = TasteAnalyzerEngine(db, player, smart_radio, state_dir=state_dir_str)

    is_loopback = cfg.bind in {"127.0.0.1", "::1", "localhost"}
    lan_sensitive_locked = (
        not is_loopback
        and cfg.allow_lan_no_auth
        and not cfg.access_token
        and not cfg.allow_lan_settings_write
    )
    init_ai_prov = cfg.ai_provider or ("openai_compat" if cfg.ai_base_url else "none")
    init_ai_enabled = bool(init_ai_prov != "none" and (cfg.ai_base_url or cfg.ai_provider))
    settings_mgr = SettingsManager(
        state_dir_str,
        bootstrap={
            "ai": {
                "enabled": init_ai_enabled,
                "provider": init_ai_prov,
                "base_url": cfg.ai_base_url,
                "api_key": cfg.ai_api_key,
                "model": cfg.ai_model or "gpt-4o-mini",
                "timeout_sec": 12,
            },
            "music": {
                "provider": cfg.music_provider or "apple_music",
                "country": cfg.music_country or "US",
                "open_mode": cfg.music_open_mode or "web",
            },
            "playback": {
                "default_zone": cfg.default_zone,
                "max_volume": cfg.max_volume,
                "auto_radio_enabled": bool(getattr(player, "auto_radio_enabled", True)),
                "playlist_rotation_days": int(getattr(player, "playlist_rotation_days", 7)),
                "playlist_random_start": bool(getattr(player, "playlist_random_start", True)),
                "taste_interval_hours": int(getattr(taste_analyzer, "interval_hours", 72) or 72),
            },
        },
        env_locks=env_locked_settings(),
        settings_readonly=cfg.settings_readonly,
        lan_sensitive_locked=lan_sensitive_locked,
        hard_max_volume=cfg.max_volume,
        allow_antigravity_local=False,
        legacy_db=db,
    )
    db.settings_getter = settings_mgr.get_effective
    lyric_editor = db.lyric_editor = LyricEditor(db, state_dir_str, settings_mgr.get_ai)
    daily_curator.settings_getter = settings_mgr.get_effective
    taste_analyzer.settings_getter = settings_mgr.get_effective

    features = CompanionFeaturesEngine(
        cfg,
        db,
        player,
        smart_radio,
        taste_analyzer,
        settings_mgr=settings_mgr,
    )
    if isinstance(player, RoonBridge):
        player.radio_mgr = radio_mgr
        player.smart_radio = smart_radio

    def _apply_playback_settings_to_runtime() -> None:
        pb = settings_mgr.get_playback()
        if isinstance(player, RoonBridge):
            player.default_zone = pb.get("default_zone", cfg.default_zone)
            player.global_max_volume = min(cfg.max_volume, pb.get("max_volume", cfg.max_volume))
        if hasattr(player, "auto_radio_enabled"):
            player.auto_radio_enabled = bool(pb.get("auto_radio_enabled", True))
        db.set_setting("auto_radio_enabled", bool(pb.get("auto_radio_enabled", True)))
        rd = max(1, min(30, int(pb.get("playlist_rotation_days", 7))))
        if hasattr(player, "playlist_rotation_days"):
            player.playlist_rotation_days = rd
        db.set_setting("playlist_rotation_days", rd)
        rs = bool(pb.get("playlist_random_start", True))
        if hasattr(player, "playlist_random_start"):
            player.playlist_random_start = rs
        db.set_setting("playlist_random_start", rs)
        ti = int(pb.get("taste_interval_hours", 72))
        if hasattr(taste_analyzer, "set_interval_hours"):
            taste_analyzer.set_interval_hours(ti)

    _apply_playback_settings_to_runtime()

    def _albums_cache() -> list[dict]:
        return list(getattr(player, "albums_cache", []) or [])

    def _artists_cache() -> list[dict]:
        return list(getattr(player, "artists_cache", []) or [])

    def _genres_cache() -> list[dict]:
        return list(getattr(player, "genres_cache", []) or [])

    def _composers_cache() -> list[dict]:
        return list(getattr(player, "composers_cache", []) or [])

    def _build_album_lookup():
        exact = {}
        norm_map = {}
        for a in _albums_cache():
            t = a.get("title") or ""
            if t:
                exact[t.lower()] = a
                nt = norm_key(t)
                if nt and nt not in norm_map:
                    norm_map[nt] = a
        return exact, norm_map

    def _resolve_native_station_meta(m3u_path: Path | None) -> tuple[str, int]:
        if m3u_path is None:
            return "", 0
        try:
            mtime = os.path.getmtime(m3u_path) if os.path.isfile(m3u_path) else 0.0
        except OSError:
            mtime = 0.0
        cached = native_art_cache.get(m3u_path)
        albs = _albums_cache()
        if cached and cached[0] == mtime and (cached[1] or not albs):
            return cached[1], cached[2]

        track_count = 0
        cover_url = ""
        if mtime > 0:
            try:
                with open(m3u_path, encoding="utf-8", errors="ignore") as fh:
                    rel_lines = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
                track_count = len(rel_lines)
                if rel_lines and albs:
                    alb_map = {}
                    for a in albs:
                        ik = a.get("image_key")
                        if ik:
                            nk = norm_key(a.get("title") or "")
                            if nk and nk not in alb_map:
                                alb_map[nk] = ik
                    for rp in rel_lines[:18]:
                        parts = [p for p in rp.replace("\\", "/").split("/") if p]
                        dirs = parts[:-1]
                        if dirs and re.match(r"^(?:cd|disc|disk|vol\.?)\s*\d+", dirs[-1], re.I):
                            dirs = dirs[:-1]
                        if not dirs:
                            continue
                        folder = dirs[-1]
                        cands = [norm_key(folder)]
                        if " - " in folder:
                            cands.append(norm_key(folder.split(" - ", 1)[-1]))
                        hit_ik = ""
                        for ck in cands:
                            if ck and ck in alb_map:
                                hit_ik = alb_map[ck]
                                break
                        if not hit_ik:
                            for ck in cands:
                                if ck and len(ck) >= 5:
                                    for ak, aik in alb_map.items():
                                        if ck in ak or ak in ck:
                                            hit_ik = aik
                                            break
                                if hit_ik:
                                    break
                        if hit_ik:
                            cover_url = f"/api/cover/{hit_ik}?size=140"
                            break
            except Exception:
                pass
        if albs:
            native_art_cache[m3u_path] = (mtime, cover_url, track_count)
        return cover_url, track_count

    def _sync_favorites_to_m3u() -> dict:
        partitions = radio_mgr.library_partitions()
        matched_tracks = 0
        written_zones = []
        written_ok = bool(partitions)
        for zone, paths in favorite_paths(db, partitions).items():
            root = partitions[zone]
            path = root / export_filename(zone, len(music_zones))
            legacy = root / EXPORT_FILENAME
            lines = [line for track in paths if (line := relative_track(track, root)) is not None]
            try:
                if lines or path.is_file():
                    publish_playlist(music_root_str, state_dir_str, path, ["#EXTM3U", *lines])
                if legacy != path and legacy.is_file():
                    edit_library_file(music_root_str, state_dir_str, legacy, None)
                if lines:
                    written_zones.append(zone)
                    matched_tracks += len(lines)
            except (OSError, ValueError):
                written_ok = False
        outcome = {
            "written_ok": written_ok, "synced": written_ok, "matched_tracks": matched_tracks,
            "zones": written_zones, "pending_roon_scan": bool(written_zones),
            "indexed_tracks": db.indexed_count,
        }
        db.set_setting("favorite_playlist_sync", outcome)
        favorite_sync.update(outcome)
        return outcome

    def _export_favorites() -> dict:
        with fav_sync_lock:
            return _sync_favorites_to_m3u()

    def _sync_roon_favorites(force: bool = False) -> dict:
        with fav_sync_lock:
            try:
                source = read_roon_favorites(player)
            except (OSError, ValueError, RuntimeError):
                source = None
            if source is None:
                return {"ok": False, "added": 0, "removed": 0, "error": "Roon Favorites could not be read"}
            playlists, items = source
            # A missing source is different from a playlist that was read successfully and emptied.
            added, removed = db.reconcile_roon_favorites(items, force=force) if playlists or items else (0, 0)
            meta = {
                "synced_at": int(time.time()), "playlists": playlists, "roon_tracks": len(items),
                "added": added, "removed": removed,
            }
            db.set_setting("roon_fav_sync_meta", meta)
            needs_export = (
                added or removed or force or not favorite_sync.get("written_ok")
                or db.indexed_count != favorite_sync.get("indexed_tracks")
            )
            m3u = _sync_favorites_to_m3u() if needs_export and music_root_str else None
            if added or removed:
                broadcast_state(player.state())
            return {"ok": True, **meta, "favorites_rev": db.favorites_rev, "m3u": m3u}

    def _toggle_favorite(body: dict) -> tuple[bool, dict]:
        with fav_sync_lock:
            favorite = db.toggle_favorite(
                body.get("title", ""), body.get("artist", ""), body.get("album", ""), body.get("image_key", ""),
            )
            result = _sync_favorites_to_m3u()
        broadcast_state(player.state())
        return favorite, result

    def _play_favorites_radio(zone_id: str | None, action: str, shuffle: bool | None) -> dict:
        if not (getattr(player, "connected", False) and hasattr(player, "play_playlist") and hasattr(player, "get_playlists")):
            return {"ok": False, "message": "Roon 未连接", "playlists": []}
        playlists = player.get_playlists() or []
        by_title = {row["title"].strip().casefold(): row for row in playlists if row.get("title")}
        resolve = getattr(player, "resolve_zone_id", None)
        if resolve:
            zone_id = resolve(zone_id)
            if not zone_id:
                return {"ok": False, "message": "音区不可用", "playlists": []}
        names = [Path(RADIO_FILENAME).stem, *ROON_FAVORITES]
        names.extend(
            Path(export_filename(partition, len(music_zones))).stem
            for partition in radio_mgr.library_partitions()
        )
        for name in names:
            hit = by_title.get(name.casefold())
            if not hit:
                continue
            count_match = re.search(r"\d+", hit.get("subtitle") or "")
            if count_match and int(count_match.group()) == 0:
                continue
            ok, message = player.play_playlist(zone_id, hit["title"], action=action)
            if ok and action == "Play Now" and hasattr(player, "set_shuffle"):
                enable_shuffle = getattr(player, "playlist_random_start", True) if shuffle is None else shuffle
                if enable_shuffle or shuffle is False:
                    player.set_shuffle(zone_id, enable_shuffle)
            return {"ok": ok, "message": message, "playlists": [hit["title"]] if ok else []}
        return {"ok": False, "message": "请先同步红心歌单，等待 Roon 扫描后播放", "playlists": []}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal main_loop
        main_loop = asyncio.get_running_loop()
        if cfg.roon_host and hasattr(player, "connect"):
            Thread(target=player.connect, daemon=True, name="roon-connection").start()
        if isinstance(player, RoonBridge):
            player.start_scheduler()
        if cfg.music_root and cfg.music_root.is_dir():
            db.rebuild_index_background(force=False)
            if db.indexed_count and smart_radio.needs_profile_refresh:
                Thread(target=smart_radio.refresh_outdated_profiles, daemon=True).start()

        async def _tick_broadcaster():
            try:
                while True:
                    await asyncio.sleep(2.5)
                    if clients and getattr(player, "connected", False):
                        broadcast_state(player.state())
            except asyncio.CancelledError:
                return

        async def _periodic_favorites_sync():
            while not getattr(player, "connected", False):
                await asyncio.sleep(2)
            await asyncio.sleep(4)
            while True:
                if getattr(player, "connected", False):
                    try:
                        await asyncio.to_thread(_sync_roon_favorites)
                    except (OSError, sqlite3.Error):
                        pass
                await asyncio.sleep(60)

        tasks = [asyncio.create_task(_tick_broadcaster())]
        if hasattr(player, "get_playlist_tracks"):
            tasks.append(asyncio.create_task(_periodic_favorites_sync()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            player.close()
            if ephemeral_dir:
                shutil.rmtree(ephemeral_dir, ignore_errors=True)

    app = FastAPI(title="Roon Companion", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def access_guard(request: Request, call_next):
        if cfg.bind in {"127.0.0.1", "::1", "localhost"}:
            hostname = request.url.hostname
            if hostname not in {"127.0.0.1", "::1", "localhost"}:
                return Response(status_code=403, content="Invalid host")
        path = request.url.path
        protected = path.startswith("/api/") or path.startswith("/hall-app/api/")
        if protected and cfg.access_token:
            supplied = request.headers.get("authorization", "")
            expected = "Bearer " + cfg.access_token
            ok_auth = secrets.compare_digest(supplied, expected)
            if not ok_auth and (path.startswith(_ASSET_TOKEN_PREFIXES) or path == "/api/track_cover"):
                qtok = request.query_params.get("token", "")
                ok_auth = bool(qtok) and secrets.compare_digest(qtok, cfg.access_token)
            if not ok_auth:
                return Response(status_code=401, content="Access token required")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    # --- Static Pages & PWA ---
    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/display", include_in_schema=False)
    def display():
        return FileResponse(STATIC / "display.html")

    @app.get("/static/volume-controls.js", include_in_schema=False)
    @app.get("/static/active-guide.js", include_in_schema=False)
    @app.get("/static/assets.js", include_in_schema=False)
    @app.get("/static/lyric-timing.js", include_in_schema=False)
    @app.get("/static/playback-state.js", include_in_schema=False)
    def browser_assets(req: Request):
        return FileResponse(STATIC / Path(req.url.path).name, media_type="text/javascript")

    @app.get("/static/icon-512.png", include_in_schema=False)
    def pwa_icon():
        if not pwa_icon_cache:
            pwa_icon_cache.append(_render_pwa_icon_png())
        return Response(
            pwa_icon_cache[0],
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/manifest.json", include_in_schema=False)
    def manifest():
        return JSONResponse(
            {
                "name": "Roon Companion",
                "short_name": "Roon伴侣",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0b0c10",
                "theme_color": "#0b0c10",
                "icons": [
                    {
                        "src": "/static/icon-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "any maskable",
                    }
                ],
            }
        )

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        if cfg.access_token:
            qtok = ws.query_params.get("token", "")
            hdr = ws.headers.get("authorization", "")
            ok_tok = (bool(qtok) and secrets.compare_digest(qtok, cfg.access_token)) or (
                secrets.compare_digest(hdr, "Bearer " + cfg.access_token)
            )
            if not ok_tok:
                await ws.close(code=1008)
                return
        await ws.accept()
        clients.add(ws)
        try:
            init_state = state_payload(player.state())
            await ws.send_text(json.dumps({"type": "state", "data": init_state}, ensure_ascii=False))
            while True:
                _ = await ws.receive_text()
        except (WebSocketDisconnect, Exception):
            clients.discard(ws)

    # --- Artwork Proxy ---
    def _proxy_artwork(image_key: str, size: int = 480) -> Response:
        size = max(64, min(1000, int(size)))
        ck = f"{image_key}:{size}"
        cached = img_cache.get(ck)
        if cached:
            return Response(
                cached[0],
                media_type=cached[1],
                headers={"Cache-Control": "public, max-age=86400"},
            )
        try:
            url = player.image_url(image_key, width=size, height=size)
        except TypeError:
            url = player.image_url(image_key)
        if url is None:
            raise HTTPException(404, "Artwork unavailable")
        try:
            with urlopen(url, timeout=4) as remote:
                media_type = remote.headers.get_content_type()
                if media_type not in {"image/jpeg", "image/png", "image/webp"}:
                    raise HTTPException(502, "Roon returned non-image content")
                data = remote.read(4_000_001)
                if len(data) > 4_000_000:
                    raise HTTPException(502, "Artwork exceeds size limit")
                if len(img_cache) > 400:
                    img_cache.clear()
                img_cache[ck] = (data, media_type)
                return Response(
                    data,
                    media_type=media_type,
                    headers={"Cache-Control": "public, max-age=86400"},
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, "Artwork request failed") from exc

    @app.get("/api/art/{image_key}")
    def art(image_key: str, size: int = 480):
        return _proxy_artwork(image_key, size=size)

    @app.get("/api/cover/{image_key}")
    def cover(image_key: str, size: int = 600):
        return _proxy_artwork(image_key, size=size)

    @app.get("/api/track_cover")
    def api_track_cover(album: str = "", title: str = "", artist: str = "",
                        fallback_key: str = "", size: int = 600):
        size = min(1000, max(120, size))
        data = track_art(db, album.strip(), title, artist.strip(), size)
        if data:
            return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
        if fallback_key and not any(c in fallback_key for c in "/?#") and fallback_key not in {".", ".."}:
            return _proxy_artwork(fallback_key, size)
        raise HTTPException(404, "Artwork unavailable")

    @app.get("/api/qr")
    def api_qr(target: str = "home"):
        ip = _get_lan_ip(cfg.bind)
        suffix = "/display" if target == "display" else ""
        url = f"http://{ip}:{cfg.port}{suffix}"
        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#11131a", back_color="#ffffff")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")

    # --- Core State, Info & Transport ---
    @app.get("/api/state")
    def api_state():
        return state_payload(player.state())

    @app.get("/api/info")
    def api_info():
        ip = _get_lan_ip(cfg.bind)
        ai_cfg = settings_mgr.get_ai()
        m_cfg = settings_mgr.get_music()
        pb_cfg = settings_mgr.get_playback()
        m_meta = get_music_provider_meta(m_cfg.get("provider", "apple_music"))
        ai_presets = {p["id"]: p for p in list_ai_presets(include_local=False)}
        ai_p = ai_presets.get(ai_cfg.get("provider", "none"), {})
        return {
            "lan_url": f"http://{ip}:{cfg.port}",
            "display_url": f"http://{ip}:{cfg.port}/display",
            "hall_enabled": cfg.hall_enabled,
            "auth_required": bool(cfg.access_token),
            "moods": list(MOOD_SCENES.values()),
            "genres_count": len(_genres_cache()),
            "artists_count": len(_artists_cache()),
            "albums_count": len(_albums_cache()),
            "composers_count": len(_composers_cache()),
            "tracks_count": db.indexed_count,
            "default_zone": pb_cfg.get("default_zone", ""),
            "max_volume": int(pb_cfg.get("max_volume", cfg.max_volume)),
            "settings_readonly": settings_mgr.settings_readonly,
            "lan_sensitive_locked": settings_mgr.lan_sensitive_locked,
            "ai_status": {
                "enabled": bool(ai_cfg.get("enabled") and ai_cfg.get("provider") != "none"),
                "provider": ai_cfg.get("provider", "none"),
                "label": ai_p.get("label", ai_cfg.get("provider", "none")),
                "model": ai_cfg.get("model", ""),
            },
            "music_provider": {
                "provider": m_meta["id"],
                "label": m_meta["label"],
                "short_label": m_meta["short_label"],
                "country": m_cfg.get("country", "US"),
                "open_mode": m_cfg.get("open_mode", "web"),
                "supports_app_uri": bool(m_meta.get("supports_app_uri")),
            },
        }

    @app.get("/api/lyrics")
    async def api_lyrics(title: str = "", artist: str = "", album: str = ""):
        identity = (title.strip(), artist.strip(), album.strip())
        result = await asyncio.to_thread(db.find_lyrics, *identity)
        if isinstance(player, RoonBridge) and identity[0]:
            player.publish_lyrics(identity, result, fill_only=True)
        return result

    @app.exception_handler(LibraryOffline)
    async def offline_library(request: Request, exc: LibraryOffline):
        return JSONResponse({"error": "library_offline", "detail": str(exc)}, status_code=503)

    async def write_lyrics(track, operation, *args):
        if settings_mgr.settings_readonly or settings_mgr.lan_sensitive_locked:
            raise HTTPException(403, "Lyric edits are disabled for this connection")
        identity = track.identity()
        if not identity[0]:
            raise HTTPException(422, "A recording title is required")
        try:
            result = await asyncio.to_thread(operation, identity, track.selection_revision, *args)
        except LibraryOffline:
            raise
        except LyricConflict as exc:
            latest = await asyncio.to_thread(db.find_lyrics, *identity)
            if isinstance(player, RoonBridge):
                player.publish_lyrics(identity, latest)
            return JSONResponse({"error": str(exc), "lyrics": latest}, status_code=409)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            raise HTTPException(503, "Lyrics could not be saved or the service is unavailable") from exc
        if isinstance(player, RoonBridge):
            player.publish_lyrics(identity, result)
        return result

    @app.post("/api/lyrics/timing")
    async def api_lyric_timing(track: LyricTiming):
        return await write_lyrics(track, lyric_editor.timing, track.original_hash, track.offset_ms)

    @app.post("/api/lyrics/correct")
    async def api_lyric_correct(track: LyricCorrection):
        return await write_lyrics(track, lyric_editor.correct, track.candidate, track.preview_hash, track.expected_storage)

    @app.post("/api/lyrics/restore")
    async def api_lyric_restore(track: LyricSelection):
        return await write_lyrics(track, lyric_editor.restore)

    @app.post("/api/lyrics/translate")
    async def api_lyric_translate(track: LyricSelection):
        return await write_lyrics(track, lyric_editor.translate, track.original_hash)

    @app.get("/api/lyrics/candidates")
    async def api_lyric_candidates(
        q: str = Query("", max_length=512), title: str = Query("", max_length=256),
        artist: str = Query("", max_length=256), album: str = Query("", max_length=256),
        search_title: str = Query("", max_length=256), search_artist: str = Query("", max_length=256),
        duration: float = Query(0, ge=0, allow_inf_nan=False),
    ):
        try:
            return await asyncio.to_thread(
                lyric_editor.search, (title, artist, album),
                search_title or title or q, search_artist or artist, duration,
            )
        except LibraryOffline:
            raise
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/api/lyrics/preview")
    def api_lyric_preview(candidate: str = Query(max_length=80)):
        try:
            return lyric_editor.preview(candidate)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/lyrics/assist")
    async def api_lyric_assist(track: LyricAssist):
        if track.selection_revision is not None:
            return await write_lyrics(track, lyric_editor.translate, track.original_hash)
        try:
            return await asyncio.to_thread(
                lyric_editor.search, (track.recording_title or track.title,
                                      track.recording_artist or track.artist, track.album),
                track.title, track.artist, track.duration, assisted=True,
            )
        except LibraryOffline:
            raise
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/api/control")
    def api_control(body: ControlBody):
        require_zone(body.zone_id)
        if body.action not in ACTIONS:
            raise HTTPException(400, "Unsupported playback action")
        if not player.control(body.zone_id, body.action):
            raise HTTPException(409, "zone_unavailable")
        return {"ok": True}

    @app.post("/api/volume")
    def api_volume(body: VolumeBody):
        require_zone(body.output_id, output=True)
        if (body.percent is None) == (body.value is None) or body.method not in {"absolute", "relative", "relative_step"}:
            raise HTTPException(422, "Specify exactly one volume value and a supported method")
        eff_max_vol = min(cfg.max_volume, int(settings_mgr.get_playback().get("max_volume", cfg.max_volume)))
        if body.percent is not None:
            if body.percent > eff_max_vol:
                raise HTTPException(400, "Configured volume limit exceeded")
            if not player.volume(body.output_id, body.percent):
                raise HTTPException(404, "Output unavailable or has fixed volume")
            return {"ok": True}
        val = float(body.value if body.value is not None else 0)
        if hasattr(player, "set_volume"):
            out_v = player.set_volume(body.output_id, val, body.method)
            return {"ok": out_v is not None, "volume": out_v}
        if int(val) > eff_max_vol:
            raise HTTPException(400, "Configured volume limit exceeded")
        ok = player.volume(body.output_id, int(val))
        return {"ok": ok, "volume": int(val) if ok else None}

    @app.post("/api/pause_all")
    def api_pause_all():
        return {"ok": bool(player.pause_all()) if hasattr(player, "pause_all") else False}

    @app.post("/api/queue/play")
    async def api_queue_play(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "play_queue_item"):
            return {"ok": False}
        options = {"session": b["queue_session"]} if b.get("queue_session") else {}
        return {"ok": await asyncio.to_thread(player.play_queue_item, b.get("zone_id"), int(b["queue_item_id"]), **options)}

    @app.post("/api/queue/add_next")
    def api_queue_add_next(body: dict):
        zone = body.get("zone_id")
        require_zone(zone)
        if not hasattr(player, "add_queue_items_next"):
            raise HTTPException(503, "roon_unavailable")
        ids = body.get("queue_item_ids", [body.get("queue_item_id")])
        options = {"session": body["queue_session"]} if body.get("queue_session") else {}
        result = player.add_queue_items_next(zone, ids, **options)
        if result.get("error") in {"invalid_queue_ids", "queue_limit"}:
            return JSONResponse(result, status_code=422)
        return result

    @app.post("/api/seek")
    async def api_seek(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "seek"):
            return {"ok": False}
        return {"ok": await asyncio.to_thread(player.seek, b.get("zone_id"), int(b.get("seconds", 0)))}

    @app.post("/api/mute")
    async def api_mute(req: Request):
        b = await req.json()
        require_zone(b.get("output_id"), output=True)
        if not hasattr(player, "set_mute"):
            return {"ok": False}
        return {"ok": player.set_mute(b.get("output_id"), b.get("mute"))}

    @app.post("/api/shuffle")
    async def api_shuffle(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "set_shuffle"):
            return {"ok": False}
        return {"ok": player.set_shuffle(b.get("zone_id"), bool(b.get("enabled")))}

    @app.post("/api/repeat")
    async def api_repeat(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "set_repeat"):
            return {"ok": False}
        return {"ok": player.set_repeat(b.get("zone_id"), b.get("mode", "disabled"))}

    @app.post("/api/transfer")
    async def api_transfer(req: Request):
        b = await req.json()
        require_zone(b.get("from_zone"), b.get("to_zone"))
        if not hasattr(player, "transfer_zone"):
            return {"ok": False}
        return {"ok": player.transfer_zone(b.get("from_zone"), b.get("to_zone"))}

    @app.post("/api/volume_guard")
    async def api_vol_guard(req: Request):
        b = await req.json()
        if not hasattr(player, "set_max_vol_guard"):
            return {"ok": False}
        res = player.set_max_vol_guard(b["output_name"], int(b["limit"]))
        return {"ok": True, "max_vol_guard": res}

    @app.post("/api/auto_radio")
    async def api_auto_radio(req: Request):
        b = await req.json()
        if not hasattr(player, "set_auto_radio"):
            return {"ok": False}
        val = player.set_auto_radio(bool(b.get("enabled", True)))
        try:
            settings_mgr.update({"playback": {"auto_radio_enabled": bool(val)}})
        except SettingsValidationError:
            pass
        return {"ok": True, "auto_radio_enabled": val}

    # --- Radio, Moods, DJ & Playlists ---
    @app.get("/api/moods")
    def api_moods():
        return {"moods": list(MOOD_SCENES.values())}

    @app.post("/api/mood/play")
    async def api_mood_play(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "play_mood"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.play_mood(b.get("zone_id"), b["scene_id"], b.get("mode", "album"))
        return {"ok": ok, "message": msg}

    @app.post("/api/radio/stop")
    async def api_radio_stop(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "stop_album_radio"):
            return {"ok": False}
        return {"ok": player.stop_album_radio(b.get("zone_id"))}

    @app.post("/api/radio/random")
    async def api_radio_random(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "start_album_radio"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.start_album_radio(b.get("zone_id"), ["ALL"], label="全库漫游 · 整专随机")
        return {"ok": ok, "message": msg}

    @app.post("/api/genre/play")
    async def api_genre_play(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "play_genre"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.play_genre(b.get("zone_id"), b["genre"], b.get("mode", "album"))
        return {"ok": ok, "message": msg}

    dj = SmartDJ(db, player, smart_radio, settings_mgr.get_ai, classical_index, _expand_search_terms)

    @app.post("/api/dj/resolve")
    def resolve_dj(body: dict):
        return dj.resolve(body.get("query"))

    @app.post("/api/dj/play")
    def play_dj(body: dict):
        require_zone(body.get("zone_id"))
        try:
            return dj.play(body.get("zone_id"), body.get("ids"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    @app.post("/api/dj/save")
    def save_dj(body: dict):
        if settings_mgr.settings_readonly or settings_mgr.lan_sensitive_locked:
            raise HTTPException(403, "Playlist writes are disabled for this connection")
        try:
            return dj.save(body.get("title"), body.get("ids"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    @app.get("/api/dj/saved")
    def saved_dj():
        return {"ok": True, "lists": dj.saved()}

    @app.post("/api/dj")
    async def api_dj(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "natural_dj"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.natural_dj(b.get("zone_id"), b.get("query", ""))
        return {"ok": ok, "message": msg}

    @app.get("/api/native_radio/status")
    def api_native_radio_status():
        last_ts = int(db.get_setting("last_m3u_refresh_ts", 0) or 0)
        rdays = max(1, int(getattr(player, "playlist_rotation_days", 7)))
        stations_out = []
        favorites = db.list_favorites(limit=None)
        for s in NATIVE_STATIONS:
            if s["id"] == "lights_out":
                if not cfg.lights_out_playlist:
                    continue
                entries = radio_mgr.lights_out_entries()
                zone, tcnt, cov = "multi", len(entries), ""
                if entries:
                    first = entries[0]
                    covers = {a["image_key"] for a in _albums_cache() if a.get("image_key")
                              and a.get("title") == first["album"] and a.get("subtitle") == first["artist"]}
                    if len(covers) == 1:
                        cov = f"/api/cover/{quote(covers.pop(), safe='')}?size=140"
            else:
                zone, path = radio_mgr.station_location(s)
                cov, tcnt = _resolve_native_station_meta(path)
            if s["id"] == "favorites" and not cov:
                image_key = next((f["image_key"] for f in favorites if f.get("image_key")), "")
                cov = f"/api/cover/{quote(image_key, safe='')}?size=140" if image_key else ""
            grad, ico = _NATIVE_STATION_STYLE.get(
                s["id"], ("linear-gradient(135deg,#2a2a35,#4a4a5e)", "♪")
            )
            stations_out.append(
                {
                    "id": s["id"],
                    "name": os.path.splitext(s["filename"])[0],
                    "zone": zone,
                    **({"kind": "favorites", "favorites_count": len(favorites), "target_tracks": s["target_tracks"]}
                       if s["id"] == "favorites" else {}),
                    "desc": s.get("desc", ""),
                    "cover_url": cov,
                    "track_count": tcnt,
                    "gradient": grad,
                    "icon": ico,
                }
            )
        return {
            "auto_radio_enabled": getattr(player, "auto_radio_enabled", True),
            "rotation_days": rdays,
            "playlist_random_start": getattr(player, "playlist_random_start", True),
            "last_refresh_ts": last_ts,
            "next_refresh_ts": (last_ts + rdays * 86400) if last_ts else None,
            "last_refresh": db.get_setting("last_m3u_refresh", None),
            "stations": stations_out,
        }

    @app.get("/api/native_radio/lights_out/tracks")
    def lights_out_tracks():
        tracks = [{key: row[key] for key in ("title", "artist", "album", "zone")}
                  for row in radio_mgr.lights_out_entries()]
        return {"tracks": tracks, "track_count": len(tracks)}

    def play_lights_out(zone):
        require_zone(zone)
        entries = radio_mgr.lights_out_entries()
        if not entries or not hasattr(player, "play_sequence"):
            return {"ok": False, "message": "Lights Out has no available recordings", "queued_count": 0}
        return player.play_sequence(zone, entries)

    @app.post("/api/native_radio/lights_out/play")
    async def api_lights_out_play(req: Request):
        body = await req.json() if await req.body() else {}
        return await asyncio.to_thread(play_lights_out, body.get("zone_id"))

    @app.post("/api/native_radio/favorites/play")
    async def api_native_radio_favorites_play(req: Request):
        body = await req.json() if await req.body() else {}
        zone = body.get("zone_id")
        require_zone(zone)
        return await asyncio.to_thread(_play_favorites_radio, zone, "Play Now", body.get("shuffle"))

    @app.post("/api/native_radio/refresh")
    async def api_native_radio_refresh():
        loop = asyncio.get_running_loop()
        sync = await asyncio.to_thread(_sync_roon_favorites) if getattr(player, "connected", False) else None
        res = await loop.run_in_executor(None, radio_mgr.full_sync_and_refresh)
        if res.get("ok"):
            await loop.run_in_executor(None, smart_radio.build_profiles, False)
            if sync is None or sync["ok"]:
                await asyncio.to_thread(_export_favorites)
        return res

    @app.get("/api/playlists")
    async def api_playlists():
        if not hasattr(player, "get_playlists"):
            return {"playlists": []}
        loop = asyncio.get_running_loop()
        items = await loop.run_in_executor(None, player.get_playlists)
        return {"playlists": items or []}

    @app.post("/api/playlists/play")
    async def api_playlists_play(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        title = str(b.get("title") or "").strip().casefold()
        station_id = b.get("station_id")
        if station_id:
            station = next((s for s in NATIVE_STATIONS if s["id"] == station_id), None)
            if not station:
                raise HTTPException(422, "Unknown station")
            b["title"] = Path(station["filename"]).stem
            title = b["title"].casefold()
            if (station["strategy"] not in {"full_albums", "favorites", "lights_out"}
                    and b.get("action", "Play Now") == "Play Now" and getattr(player, "playlist_random_start", False)):
                b["action"] = "Shuffle"
        if station_id == "lights_out" or (not station_id and cfg.lights_out_playlist and title in {
            "lights out", "关灯以后", cfg.lights_out_playlist.stem.casefold(),
        }):
            if b.get("action", "Play Now") != "Play Now":
                raise HTTPException(422, "Lights Out starts a new queue")
            return await asyncio.to_thread(play_lights_out, b.get("zone_id"))
        if station_id == "favorites" or title in {
            "favorites radio", "红心电台", Path(RADIO_FILENAME).stem.casefold(),
        }:
            return await asyncio.to_thread(
                _play_favorites_radio, b.get("zone_id"), b.get("action", "Play Now"), b.get("shuffle"),
            )
        if not hasattr(player, "play_playlist"):
            return {"ok": False, "message": "Roon 未连接"}
        loop = asyncio.get_running_loop()
        ok, msg = await loop.run_in_executor(
            None, player.play_playlist, b.get("zone_id"), b.get("title", ""), b.get("action", "Play Now")
        )
        return {"ok": ok, "message": msg}

    @app.get("/api/live_radio/current")
    async def api_live_radio_current():
        loop = asyncio.get_running_loop()
        live = (
            await loop.run_in_executor(None, player.get_live_radio_stations)
            if hasattr(player, "get_live_radio_stations")
            else []
        )
        cfg_file = cfg.live_radio_config or (STATIC / "live_radio_stations.json")
        configured = []
        if cfg_file.is_file():
            try:
                configured = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                configured = []
        merged = _merge_live_radio_stations(configured, live)
        return {
            "live": live,
            "configured": configured,
            "stations": merged,
            "ready_count": sum(1 for x in merged if x["in_roon"]),
        }

    @app.post("/api/live_radio/play")
    async def api_live_radio_play(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "play_live_radio"):
            return {"ok": False, "message": "Roon 未连接"}
        loop = asyncio.get_running_loop()
        ok, msg = await loop.run_in_executor(
            None, player.play_live_radio, b.get("zone_id"), b.get("title", "")
        )
        return {"ok": ok, "message": msg}

    # --- Daily Album & Taste Analyzer ---
    @app.get("/api/daily_album")
    async def api_daily_album(date: str = "", key: str = ""):
        loop = asyncio.get_running_loop()
        if key:
            item = await loop.run_in_executor(None, daily_curator.get_by_key, key)
            if item:
                return item
        return await loop.run_in_executor(None, daily_curator.get_today_pick, date or None)

    @app.post("/api/daily_album/reroll")
    async def api_daily_album_reroll(req: Request):
        b = await req.json()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            daily_curator.reroll_pick,
            b.get("exclude_key", ""),
            bool(b.get("pin_today", False)),
        )

    @app.get("/api/daily_album/history")
    async def api_daily_album_history(limit: int = 10):
        loop = asyncio.get_running_loop()
        items = await loop.run_in_executor(None, daily_curator.get_history_list, limit)
        return {"items": items}

    @app.get("/api/daily_album/cover/{key}")
    async def api_daily_album_cover(key: str):
        loop = asyncio.get_running_loop()
        raw = await loop.run_in_executor(None, daily_curator.get_local_cover_bytes, key)
        if not raw:
            return Response(status_code=404)
        return Response(
            content=raw,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/api/taste/report")
    async def api_taste_report():
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, taste_analyzer.analyze, False)

    @app.post("/api/taste/refresh")
    async def api_taste_refresh():
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, taste_analyzer.analyze, True)

    @app.post("/api/taste/config")
    async def api_taste_config(req: Request):
        b = await req.json()
        h = taste_analyzer.set_interval_hours(int(b.get("interval_hours", 72)))
        try:
            settings_mgr.update({"playback": {"taste_interval_hours": int(h)}})
        except SettingsValidationError:
            pass
        return {"ok": True, "interval_hours": h}

    @app.post("/api/taste/dismiss")
    async def api_taste_dismiss(req: Request):
        b = await req.json()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, taste_analyzer.dismiss_recommendation, b.get("key", "")
        )

    # --- Library Omni-Search, Genres & Playback ---
    @app.get("/api/library/genres")
    def api_lib_genres():
        return {"items": _genres_cache()}

    @app.get("/api/library/recent_albums")
    def api_lib_recent_albums(limit: int = 30):
        lim = max(1, min(60, limit or 30))
        releases = Library(player).albums
        first_seen = {}
        fs_path = os.path.join(state_dir_str, "album_first_seen.json") if state_dir_str else ""
        if fs_path and os.path.isfile(fs_path):
            try:
                first_seen = json.loads(Path(fs_path).read_text(encoding="utf-8"))
            except Exception:
                first_seen = {}

        if smart_radio.needs_profile_refresh and db.indexed_count:
            smart_radio.build_profiles()
        candidates = []
        seen_keys = set()
        if smart_radio.profiles:
            def added_at(profile):
                return float(first_seen.get(profile.get("dir")) or profile.get("first_seen") or 0)

            root = cfg.music_root.resolve() if cfg.music_root else None
            for prof in sorted(smart_radio.profiles.values(), key=added_at, reverse=True):
                if len(candidates) >= lim:
                    break
                ts = added_at(prof)
                if ts <= 0:
                    break
                dpath = (prof.get("dir") or "").strip()
                rt = (prof.get("roon_title") or "").strip()
                if not dpath or not rt:
                    continue
                path = Path(dpath)
                if path.name in SINGLE_ALBUMS or rt in SINGLE_ALBUMS:
                    continue
                if root:
                    try:
                        relative = path.resolve().relative_to(root)
                        if not relative.parts:
                            continue
                        partition = root / relative.parts[0] if "." not in music_zones else root
                        if partition.is_dir() and not any(
                            f.suffix.lower() in AUDIO_EXTS and f.is_file() and f.resolve().is_relative_to(root)
                            for pattern in ("*", "*/*") for f in path.glob(pattern)
                        ):
                            continue
                    except (ValueError, OSError, RuntimeError):
                        continue
                artist = prof.get("album_artist") or prof.get("artist") or ""
                options = [row for row in releases.get(library_key(rt), [])
                           if not artist or library_key(row["subtitle"]) == library_key(artist)]
                matched = options[0] if len(options) == 1 else {}
                sub_val = matched.get("subtitle") or artist
                dk = (library_key(rt), library_key(sub_val))
                if dk in seen_keys:
                    continue
                seen_keys.add(dk)
                candidates.append(
                    (
                        ts,
                        {
                            "title": matched.get("title") or rt,
                            "release_key": matched.get("release_key") or "",
                            "subtitle": sub_val,
                            "image_key": matched.get("image_key") or "",
                            "year": prof.get("year"),
                            "added_date": time.strftime("%Y-%m-%d", time.localtime(ts)),
                            "in_roon": bool(options),
                        },
                    )
                )
        return {"albums": [x[1] for x in candidates]}

    @app.get("/api/library/genre_albums")
    async def api_lib_genre_albums(genre: str):
        if not hasattr(player, "get_genre_albums"):
            return {"genre": genre, "albums": []}
        loop = asyncio.get_running_loop()
        albs = await loop.run_in_executor(None, player.get_genre_albums, genre)
        if not albs:
            return {"genre": genre, "albums": []}
        prof_by_norm = {}
        if smart_radio.profiles:
            for prof in smart_radio.profiles.values():
                rt = prof.get("roon_title") or ""
                if rt:
                    prof_by_norm[norm_key(rt)] = prof
        filtered = [
            a
            for a in albs
            if not prof_by_norm.get(norm_key(a.get("title") or ""))
            or _genre_matches_profile(genre, prof_by_norm[norm_key(a.get("title") or "")])
        ]
        return {"genre": genre, "albums": filtered}

    @app.get("/api/library/composer_albums")
    async def api_lib_composer_albums(composer: str, zone_id: str = ""):
        require_zone(zone_id)
        loop = asyncio.get_running_loop()
        roon_hits = (
            await loop.run_in_executor(None, player.get_composer_albums, zone_id or None, composer)
            if hasattr(player, "get_composer_albums")
            else []
        )
        seen = {norm_key(a.get("title") or "") for a in roon_hits if a.get("title")}
        merged = list(roon_hits)
        terms = _expand_search_terms(composer)
        _, alb_norm = _build_album_lookup()
        if smart_radio.profiles:
            for prof in smart_radio.profiles.values():
                comp = prof.get("composer") or ""
                if comp and _score_text_match(comp, terms) > 0:
                    rt = prof.get("roon_title") or ""
                    nrt = norm_key(rt)
                    if nrt and nrt not in seen:
                        seen.add(nrt)
                        merged.append(
                            alb_norm.get(nrt)
                            or {"title": rt, "subtitle": prof.get("artist") or composer, "image_key": ""}
                        )
        for a in _albums_cache():
            t = a.get("title") or ""
            nt = norm_key(t)
            if nt and nt not in seen and (
                _score_text_match(t, terms) > 0 or _score_text_match(a.get("subtitle") or "", terms) > 0
            ):
                seen.add(nt)
                merged.append(a)
        return {"composer": composer, "albums": group_album_search_results(merged, _albums_cache())}

    @app.get("/api/library/omni_search")
    def api_lib_omni_search(q: str = "", limit: int = 80):
        limit = max(1, min(80, limit))
        clean = (q or "").strip()
        if not clean:
            return {"query": "", "artists": [], "composers": [], "albums": [], "tracks": []}
        terms = _expand_search_terms(clean)
        exact_alb, norm_alb = _build_album_lookup()
        albs_cache = _albums_cache()
        dir_to_alb = {}
        if smart_radio.profiles:
            for prof in smart_radio.profiles.values():
                dname = os.path.basename((prof.get("dir") or "").rstrip("/"))
                rt = prof.get("roon_title") or ""
                if dname and rt:
                    alb_match = exact_alb.get(rt.lower()) or norm_alb.get(norm_key(rt))
                    if alb_match:
                        dir_to_alb[dname.lower()] = alb_match
                        dir_to_alb[norm_key(dname)] = alb_match

        cls_res = classical_index.search(
            clean, albs_cache, exact_alb, norm_alb, dir_to_alb, db=db, limit=limit
        )
        comp_terms = list(terms)
        for ct in cls_res.get("composer_terms") or []:
            if ct not in comp_terms:
                comp_terms.append(ct)

        artist_alb_cnt: dict[str, int] = {}
        for a in albs_cache:
            sub = (a.get("subtitle") or "").strip().lower()
            if sub:
                artist_alb_cnt[sub] = artist_alb_cnt.get(sub, 0) + 1

        art_hits = []
        for a in _artists_cache():
            sc = _score_text_match(a.get("title") or "", terms)
            if sc > 0:
                t = a.get("title") or ""
                art_hits.append(
                    (
                        sc,
                        len(t),
                        {
                            "title": t,
                            "subtitle": a.get("subtitle") or "",
                            "image_key": a.get("image_key") or "",
                            "album_count": artist_alb_cnt.get(t.lower(), 0),
                        },
                    )
                )
        art_hits.sort(key=lambda x: (-x[0], -x[2]["album_count"], x[1]))
        artists_out = [x[2] for x in art_hits[:24]]

        comp_map = {}
        for c in _composers_cache():
            t = (c.get("title") or "").strip()
            nt = norm_key(t)
            sc = _score_text_match(t, comp_terms) if nt else 0
            if sc > 0:
                comp_map[nt] = {
                    "score": sc + 5,
                    "title": t,
                    "image_key": c.get("image_key") or "",
                    "album_count": 0,
                }
        comp_sorted = sorted(
            comp_map.values(), key=lambda x: (-x["score"], -x["album_count"], len(x["title"]))
        )
        composers_out = [
            {"title": x["title"], "image_key": x["image_key"], "album_count": x["album_count"]}
            for x in comp_sorted[:20]
        ]

        seen_alb_norm = set()
        albums_out = []
        for ca in cls_res.get("albums") or []:
            nk = norm_key(ca.get("title") or "")
            if nk and nk not in seen_alb_norm:
                seen_alb_norm.add(nk)
                albums_out.append(ca)
        cls_specific = bool(
            cls_res.get("intent") and cls_res["intent"].get("specific") and cls_res.get("matched")
        )
        cls_qualified = bool((cls_res.get("intent") or {}).get("qualified"))
        if not cls_specific and not cls_qualified:
            alb_hits = []
            for a in albs_cache:
                t = a.get("title") or ""
                nt = norm_key(t)
                if nt in seen_alb_norm:
                    continue
                sub = a.get("subtitle") or ""
                sc = max(
                    _score_text_match(t, terms) + 20 if _score_text_match(t, terms) else 0,
                    _score_text_match(sub, terms),
                )
                if sc > 0:
                    alb_hits.append(
                        (sc, len(t), {"title": t, "subtitle": sub, "image_key": a.get("image_key") or ""})
                    )
            alb_hits.sort(key=lambda x: (-x[0], x[1]))
            albums_out.extend(x[2] for x in alb_hits)
        albums_out = group_album_search_results(albums_out, albs_cache)[:limit]

        tracks_out = []
        seen_tr = set()
        for ctr in cls_res.get("tracks") or []:
            tk = (norm_key(ctr.get("album") or ""), norm_key(ctr.get("title") or ""))
            if tk not in seen_tr:
                seen_tr.add(tk)
                tracks_out.append(ctr)
        if not cls_qualified and (not cls_specific or len(tracks_out) < 8):
            for tr in db.search_indexed_tracks_ranked(terms, limit=min(50, limit + 10)):
                nas_alb = tr.get("album") or ""
                alb_obj = (
                    dir_to_alb.get(nas_alb.lower())
                    or dir_to_alb.get(norm_key(nas_alb))
                    or exact_alb.get(nas_alb.lower())
                    or norm_alb.get(norm_key(nas_alb))
                )
                r_alb = alb_obj["title"] if alb_obj else nas_alb
                r_tit = tr.get("title") or ""
                tk = (norm_key(r_alb), norm_key(r_tit))
                if tk in seen_tr:
                    continue
                seen_tr.add(tk)
                tracks_out.append(
                    {
                        "title": r_tit,
                        "artist": tr.get("artist") or (alb_obj.get("subtitle") if alb_obj else ""),
                        "album": r_alb,
                        "image_key": alb_obj.get("image_key", "") if alb_obj else "",
                        "album_artist": alb_obj.get("subtitle", "") if alb_obj else "",
                        "release_key": alb_obj.get("release_key", "") if alb_obj else "",
                        "duration_sec": tr.get("duration_sec") or 0,
                        "_path": tr.get("path") or "",
                    }
                )
        tracks_out = tracks_out[:limit]
        with db._lock, closing(db._conn()) as connection:
            fill_track_durations(connection, tracks_out)
        for track in tracks_out:
            track.pop("_path", None)
            track.pop("path", None)
        return {
            "query": clean,
            "artists": artists_out,
            "composers": composers_out,
            "albums": albums_out,
            "tracks": db.attach_tracks_meta(tracks_out),
        }

    @app.get("/api/library/album_tracks")
    def api_album_tracks(
        album: str, zone_id: str = "", artist: str = "", image_key: str = "", release_key: str = ""
    ):
        require_zone(zone_id)
        started = time.perf_counter()
        try:
            if release_key and not getattr(player, "supports_release_versions", False):
                return JSONResponse(
                    {"error": "当前播放器无法确认所选版本，请重新搜索", "versions": []},
                    status_code=409,
                )
            if hasattr(player, "get_release_tracks"):
                if release_key:
                    tracks = player.get_release_tracks(
                        zone_id or None, album, artist, image_key, release_key
                    )
                else:
                    tracks = player.get_release_tracks(zone_id or None, album, artist, image_key)
            elif hasattr(player, "get_album_tracks"):
                tracks = player.get_album_tracks(zone_id or None, album)
            else:
                tracks = []
        except BrowseAmbiguity as exc:
            return JSONResponse(
                {"error": str(exc), "versions": exc.versions},
                status_code=409,
            )
        browsed = time.perf_counter()
        resolved_artist = artist or next(
            (str(row.get("album_artist") or "") for row in tracks if row.get("album_artist")),
            "",
        )
        result = db.enrich_album_tracks(album, tracks, album_artist=resolved_artist)
        if resolved_artist:
            result["album_artist"] = resolved_artist
        finished = time.perf_counter()
        timing = f"browse;dur={(browsed - started) * 1000:.1f}, enrich;dur={(finished - browsed) * 1000:.1f}"
        return JSONResponse(result, headers={"Server-Timing": timing})

    @app.get("/api/library/artist_albums")
    def api_artist_albums(artist: str, zone_id: str = ""):
        require_zone(zone_id)
        albs = (
            player.get_artist_albums(zone_id or None, artist)
            if hasattr(player, "get_artist_albums")
            else []
        )
        return {"artist": artist, "albums": albs}

    @app.post("/api/library/play_album")
    async def api_play_album(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        identity = {k: value for k, value in (("artist", b.get("album_artist")), ("image_key", b.get("album_image_key"))) if value}
        release_key = b.get("album_release_key") or ""
        if hasattr(player, "play_album_by_title"):
            if release_key and not getattr(player, "supports_release_versions", False):
                return {
                    "ok": False,
                    "message": "当前播放器无法确认所选版本，请重新搜索",
                }
            if release_key:
                identity["release_key"] = release_key
            ok, msg = await asyncio.to_thread(
                player.play_album_by_title,
                b.get("zone_id"), b["album"], b.get("action", "Play Now"), **identity
            )
            result = {"ok": ok, "message": msg}
            if getattr(msg, "versions", None):
                result["versions"] = msg.versions
            return result
        if release_key or identity or b.get("action", "Play Now") != "Play Now":
            return {"ok": False, "message": "当前播放器无法确认所选版本或队列动作"}
        ok = bool(player.play_album(b["album"], b.get("zone_id") or ""))
        return {"ok": ok, "message": "OK" if ok else "播放失败"}

    @app.post("/api/library/play_track")
    async def api_play_track(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        identity = {k: value for k, value in (("artist", b.get("album_artist")), ("image_key", b.get("album_image_key"))) if value}
        release_key = b.get("album_release_key") or ""
        if not hasattr(player, "play_track_in_album"):
            return {"ok": False, "message": "Roon 未连接"}
        if release_key and not getattr(player, "supports_release_versions", False):
            return {"ok": False, "message": "当前播放器无法确认所选版本，请重新搜索"}
        if release_key:
            identity["release_key"] = release_key
        if b.get("track_variant") and isinstance(player, RoonBridge):
            identity["track_variant"] = str(b["track_variant"])
            if b.get("track_artist"):
                identity["track_artist"] = str(b["track_artist"])
        ok, msg = await asyncio.to_thread(
            player.play_track_in_album,
            b.get("zone_id"),
            b.get("album", ""),
            b.get("track") or b.get("title", ""),
            b.get("action", "Play Now"), **identity,
        )
        result = {"ok": ok, "message": msg}
        if getattr(msg, "versions", None):
            result["versions"] = msg.versions
        return result

    @app.post("/api/library/play_work")
    async def api_play_work(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "play_work_tracks"):
            return {"ok": False, "message": "Roon 未连接"}
        loop = asyncio.get_running_loop()
        ok, msg = await loop.run_in_executor(
            None,
            player.play_work_tracks,
            b.get("zone_id"),
            b["album"],
            list(b.get("tracks") or []),
            b.get("action", "Play Now"),
        )
        return {"ok": ok, "message": msg}

    @app.post("/api/library/refresh")
    async def api_lib_refresh():
        loop = asyncio.get_running_loop()
        if hasattr(player, "refresh_library_cache"):
            await loop.run_in_executor(None, player.refresh_library_cache)
        await loop.run_in_executor(None, classical_index.reload)
        if cfg.music_root and cfg.music_root.is_dir():
            db.rebuild_index_background(force=True)
        return {"ok": True}

    # --- Unified Settings Center & Multi-Platform Music Catalog ---
    def _build_settings_response() -> dict:
        pub = settings_mgr.get_public_snapshot()
        zones_list = []
        try:
            st = player.state()
            for z in st.get("zones") or []:
                zones_list.append(
                    {"zone_id": z.get("zone_id") or z.get("id") or "", "name": z.get("name", "")}
                )
        except Exception:
            pass
        if is_loopback:
            auth_mode = "仅本机回环（127.0.0.1）"
        elif cfg.access_token:
            auth_mode = "局域网令牌鉴权（Bearer Token）"
        else:
            auth_mode = "局域网免鉴权（敏感接口已受保护）" if lan_sensitive_locked else "局域网免鉴权（已显式允许写入）"
        pub["presets"] = {
            "ai_providers": list_ai_presets(include_local=False),
            "music_providers": list_music_presets(),
            "countries": [
                {"code": "US", "label": "United States (US)"},
                {"code": "CN", "label": "中国大陆 (CN)"},
                {"code": "JP", "label": "Japan (JP)"},
                {"code": "HK", "label": "Hong Kong (HK)"},
                {"code": "TW", "label": "Taiwan (TW)"},
                {"code": "GB", "label": "United Kingdom (GB)"},
                {"code": "DE", "label": "Germany (DE)"},
                {"code": "FR", "label": "France (FR)"},
            ],
        }
        pub["system"] = {
            "roon_connected": bool(getattr(player, "connected", False)),
            "roon_core": f"{cfg.roon_host}:{cfg.roon_port}" if cfg.roon_host else "尚未配置 Roon Core",
            "bind": f"{cfg.bind}:{cfg.port}",
            "auth_mode": auth_mode,
            "music_root_mounted": bool(cfg.music_root and cfg.music_root.is_dir()),
            "music_zones": list(music_zones),
            "hall_enabled": bool(cfg.hall_enabled),
            "indexed_tracks": int(db.indexed_count or 0),
            "albums_count": len(_albums_cache()),
            "zones": zones_list,
        }
        return pub

    @app.get("/api/settings")
    def api_get_settings():
        return _build_settings_response()

    @app.patch("/api/settings")
    @app.post("/api/settings")
    async def api_update_settings(req: Request):
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "无效的 JSON 请求体"}, status_code=400)
        try:
            settings_mgr.update(body)
            _apply_playback_settings_to_runtime()
            reset_ai_circuit()
            resp = _build_settings_response()
            resp["ok"] = True
            return resp
        except SettingsValidationError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status_code)

    @app.post("/api/settings/test-ai")
    async def api_test_ai_settings(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        draft = (
            body.get("ai")
            if isinstance(body, dict) and isinstance(body.get("ai"), dict)
            else (body if isinstance(body, dict) else {})
        )
        try:
            resolved = settings_mgr.resolve_ai_draft(draft)
        except SettingsValidationError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "message": str(exc)},
                status_code=exc.status_code,
            )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, test_ai_connection, resolved)

    @app.post("/api/settings/test-music")
    async def api_test_music_settings(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        draft = (
            body.get("music")
            if isinstance(body, dict) and isinstance(body.get("music"), dict)
            else (body if isinstance(body, dict) else {})
        )
        try:
            resolved = settings_mgr.resolve_music_draft(draft)
        except SettingsValidationError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "message": str(exc)},
                status_code=exc.status_code,
            )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, test_music_catalog, resolved)

    @app.post("/api/settings/reset")
    def api_reset_settings():
        try:
            settings_mgr.reset_runtime()
            _apply_playback_settings_to_runtime()
            reset_ai_circuit()
            resp = _build_settings_response()
            resp["ok"] = True
            return resp
        except SettingsValidationError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status_code)

    @app.post("/api/settings/clear_lyrics_cache")
    def api_clear_lyrics_cache():
        removed = db.clear_lyrics_cache()
        if isinstance(player, RoonBridge):
            player.clear_lyrics_cache()
        return {"ok": True, "removed": removed, "message": f"已清空 {removed} 条在线歌词缓存"}

    @app.get("/api/catalog/search")
    async def api_catalog_search(q: str = "", limit: int = 8, provider: str = ""):
        loop = asyncio.get_running_loop()
        m_cfg = settings_mgr.get_music()
        return await loop.run_in_executor(
            None,
            lambda: search_music_catalog(m_cfg, q, limit=limit, provider_override=provider),
        )

    def _enrich_wantlist_items(items: list[dict]) -> list[dict]:
        if not items:
            return []
        library = Library(player)
        out = []
        for it in items:
            match = library.match(it)
            row = dict(it, local_match=match, in_library=owned(db, library, it))
            if match.get("image_key"):
                row["local_image_key"] = match["image_key"]
            prov = (row.get("provider") or "").lower()
            aid = str(row.get("album_id") or "").strip()
            eid = str(row.get("external_id") or "").strip()
            if prov == "netease":
                if aid:
                    row["album_desktop_app_url"] = build_netease_desktop_orpheus_url("album", aid, "download")
                    row["album_app_url"] = f"orpheus://album/{aid}"
                if eid:
                    kind = "album" if row.get("kind") == "album" else "song"
                    row["desktop_app_url"] = build_netease_desktop_orpheus_url(kind, eid, "download")
                    row["app_url"] = f"orpheus://{kind}/{eid}"
            out.append(row)
        return out

    @app.get("/api/wantlist")
    def api_list_wantlist(limit: int = 200):
        return {"items": _enrich_wantlist_items(db.list_wantlist(limit))}

    @app.post("/api/wantlist")
    async def api_add_wantlist(req: Request):
        try:
            b = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "无效的请求体"}, status_code=400)
        if not isinstance(b, dict) or any(
            field in b and not isinstance(b[field], (str, type(None)))
            for field in ("album", "artist", "title", "image_key", "track_title", "release_key", "album_artist")
        ):
            return JSONResponse({"ok": False, "error": "无效的请求体"}, status_code=400)
        if b.get("track_title"):
            await asyncio.to_thread(lambda: Library(player).pin(b))
        item = db.add_wantlist_item(b)
        if not item:
            return JSONResponse({"ok": False, "error": "缺少曲目或专辑名称"}, status_code=400)
        return {"ok": True, "item": item, "items": await asyncio.to_thread(_enrich_wantlist_items, db.list_wantlist(200))}

    @app.delete("/api/wantlist/{item_id}")
    def api_del_wantlist(item_id: int):
        db.delete_wantlist_item(item_id)
        return {"ok": True, "items": _enrich_wantlist_items(db.list_wantlist(200))}

    # --- Sleep Timer, Alarms, Stats, Favorites ---
    @app.post("/api/sleep")
    async def api_sleep(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        if not hasattr(player, "set_sleep_timer"):
            return {"ok": False}
        ok = player.set_sleep_timer(
            b.get("zone_id"), b.get("mode", "countdown"), int(b.get("minutes", 30))
        )
        return {"ok": ok}

    @app.get("/api/alarms")
    def api_list_alarms():
        return {"alarms": db.list_alarms()}

    @app.post("/api/alarms")
    async def api_save_alarm(req: Request):
        b = await req.json()
        try:
            aid = db.upsert_alarm(b)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Alarm could not be saved") from exc
        return {"ok": True, "id": aid, "alarms": db.list_alarms()}

    @app.delete("/api/alarms/{alarm_id}")
    def api_del_alarm(alarm_id: int):
        try:
            db.delete_alarm(alarm_id)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Alarm could not be deleted") from exc
        return {"ok": True, "alarms": db.list_alarms()}

    @app.get("/api/stats")
    def api_stats():
        stats = db.get_stats()
        if isinstance(player, RoonBridge):
            stats["recent"] = [player.decorate_play_history(row) for row in stats["recent"]]
        return stats

    @app.get("/api/bookmarks")
    def api_list_bookmarks(limit: int = 40):
        return {"items": db.list_bookmarks(limit)}

    @app.post("/api/bookmarks")
    async def api_add_bookmark(req: Request):
        try:
            item = db.add_bookmark(await req.json())
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(422, "Invalid bookmark") from exc
        if not item:
            raise HTTPException(422, "A recording title is required")
        return {"ok": True, "item": item, "items": db.list_bookmarks()}

    @app.delete("/api/bookmarks/{bookmark_id}")
    def api_delete_bookmark(bookmark_id: int):
        db.delete_bookmark(bookmark_id)
        return {"ok": True, "items": db.list_bookmarks()}

    @app.post("/api/bookmarks/{bookmark_id}/resume")
    async def api_resume_bookmark(bookmark_id: int, req: Request):
        body = await req.json() if await req.body() else {}
        zone = body.get("zone_id")
        require_zone(zone)
        bookmark = db.get_bookmark(bookmark_id)
        if not bookmark:
            raise HTTPException(404, "Bookmark not found")
        if not isinstance(player, RoonBridge):
            return {"ok": False, "message": "Roon playback is unavailable"}
        ok, message = await asyncio.to_thread(player.resume_bookmark, zone, bookmark)
        return {"ok": ok, "message": message, "bookmark": bookmark}

    @app.get("/api/favorites/layered")
    def api_layered_favorites():
        hearts = db.list_favorites(limit=None)
        playlists = (player.get_playlists() or []) if hasattr(player, "get_playlists") else []
        plans = []
        if cfg.hall_enabled:
            try:
                with (Path(state_dir_str) / "hall-user-state.json").open(encoding="utf-8") as stream:
                    plans = json.load(stream).get("saved_plans", [])
            except (OSError, ValueError, AttributeError):
                pass
        return {
            "companion_hearts": {"count": len(hearts), "items": hearts[:12], **favorite_sync},
            "roon_sync": db.get_setting("roon_fav_sync_meta", {}),
            "concert_listen_later": {"count": len(plans), "items": plans[:12], "enabled": cfg.hall_enabled},
            "roon_playlists": {"count": len(playlists), "items": playlists[:12]},
        }

    @app.post("/api/favorites/layered/sync")
    async def api_sync_layered_favorites():
        if getattr(player, "connected", False) and hasattr(player, "get_playlist_tracks"):
            outcome = await asyncio.to_thread(_sync_roon_favorites, True)
            m3u = outcome.get("m3u") or {}
            return {**outcome, **m3u, "ok": outcome["ok"] and m3u.get("written_ok", True)}
        outcome = await asyncio.to_thread(_export_favorites)
        return {"ok": outcome["written_ok"], **outcome}

    @app.post("/api/favorites/sync")
    async def api_sync_favorites():
        return await asyncio.to_thread(_sync_roon_favorites, True)

    @app.get("/api/favorites")
    def api_list_favorites(limit: int = 200):
        return {"items": db.list_favorites(limit=limit), "favorites_rev": db.favorites_rev}

    @app.get("/api/favorite/check")
    def api_check_favorite(title: str = "", artist: str = "", album: str = ""):
        return {"favorited": db.is_favorite(title, artist, album), "favorites_rev": db.favorites_rev}

    @app.post("/api/favorite/toggle")
    async def api_toggle_favorite(req: Request):
        favorite, sync_info = await asyncio.to_thread(_toggle_favorite, await req.json())
        return {
            "ok": True, "favorited": favorite, "favorites_rev": db.favorites_rev,
            "written_ok": sync_info["written_ok"], "roon_playlist_tracks": sync_info["matched_tracks"],
            "pending_roon_scan": sync_info["pending_roon_scan"],
        }

    # --- Companion Features: Specs, Booklets, 3-Step Trail, Instrumental Cue, Weekly Clues, Filters, Radio Preview ---
    @app.get("/api/track/specs")
    async def api_track_specs(
        title: str = "", artist: str = "", album: str = "", zone_name: str = "",
        length: float = Query(default=0, ge=0, allow_inf_nan=False),
    ):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, features.get_track_specs, title, artist, album, zone_name, length
        )

    @app.get("/api/track/ai_brief")
    async def api_track_ai_brief(
        title: str = "",
        artist: str = "",
        album: str = "",
        lang: str = "zh",
        force: int = 0,
    ):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, features.get_track_ai_brief, title, artist, album, lang, bool(force)
        )

    @app.get("/api/booklet/{token}")
    def api_booklet_file(token: str):
        res = features.resolve_booklet_file(token)
        if not res:
            return JSONResponse({"error": "not_found"}, status_code=404)
        real_fp, mime, fname = res
        return FileResponse(
            real_fp,
            media_type=mime,
            headers={"Content-Disposition": "inline; filename*=UTF-8''" + quote(fname, safe="")},
        )

    @app.get("/api/discovery/trail")
    async def api_discovery_trail(
        title: str = "", artist: str = "", album: str = "", use_ai: bool = True
    ):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, features.build_discovery_trail, title, artist, album, use_ai
        )

    @app.get("/api/display/instrumental_cue")
    async def api_display_inst_cue(
        title: str = "", artist: str = "", album: str = "",
        length: float = Query(default=0, ge=0, allow_inf_nan=False),
    ):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, features.get_instrumental_cue, title, artist, album, length
        )

    @app.get("/api/music-library/active/{guide_id}")
    def api_active_guide(guide_id: str):
        guide = features.classical_guides.load_active_guide_payload(guide_id)
        if guide is None:
            raise HTTPException(404, "guide_not_found")
        return guide

    @app.get("/api/music-library/companion/now_guide")
    def api_now_guide(
        title: str = "", artist: str = "", album: str = "",
        length: float = Query(default=0, ge=0, allow_inf_nan=False),
    ):
        return features.resolve_now_classical_guide(title, artist, album, length)

    @app.get("/api/music-library/companion/album_guides")
    def api_album_guides(album: str = "", artist: str = ""):
        return features.resolve_album_classical_guides(album, artist)

    @app.post("/api/music-library/companion/album_guides")
    def api_visible_album_guides(body: AlbumGuidesRequest):
        return features.resolve_album_classical_guides(
            body.album, body.artist, [track.model_dump() for track in body.tracks],
        )

    @app.get("/api/music-library/companion/hall_resolve")
    def api_hall_resolve(release_track_id: str = "", path: str = ""):
        store = features.classical_guides
        gid = store.resolve_guide_id(release_track_id=release_track_id, path=path)
        guide = store.load_active_guide_payload(gid)
        return {"matched": True, "guide_id": gid, "guide": guide} if guide else {"matched": False}

    @app.post("/api/music-library/companion/hall_album_lead")
    def api_hall_album_lead(body: HallAlbumGuideRequest):
        return features.classical_guides.lookup_hall_album_lead(
            [track.model_dump() for track in body.tracks],
        )

    @app.get("/api/music-library/companion/playable_meta/{guide_id}")
    def api_guide_playable_meta(guide_id: str):
        meta = features.classical_guides.lookup_playable_meta(guide_id)
        if meta is None:
            raise HTTPException(404, "guide_not_found")
        return {"ok": True, "meta": meta}

    @app.post("/api/music-library/companion/play_guide_track")
    def api_play_guide_track(body: PlayGuideRequest):
        require_zone(body.zone_id)
        if body.action not in {"Play Now", "Queue", "Add Next"}:
            raise HTTPException(422, "unsupported_playback_action")
        return features.play_classical_guide_track(body.guide_id, body.zone_id, body.action)

    @app.get("/api/weekly_clues")
    async def api_weekly_clues(force: bool = False):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, features.get_weekly_three_clues, force)

    @app.get("/api/filter_bookmarks")
    def api_list_filter_bookmarks():
        return {"items": db.list_filter_bookmarks()}

    @app.post("/api/filter_bookmarks")
    async def api_add_filter_bookmark(req: Request):
        b = await req.json()
        item = db.add_filter_bookmark(b.get("name", ""), b.get("criteria") or {})
        if not item:
            return JSONResponse({"ok": False, "error": "请填写筛选书签名称"}, status_code=400)
        return {"ok": True, "item": item, "items": db.list_filter_bookmarks()}

    @app.delete("/api/filter_bookmarks/{fb_id}")
    def api_del_filter_bookmark(fb_id: int):
        db.delete_filter_bookmark(fb_id)
        return {"ok": True, "items": db.list_filter_bookmarks()}

    @app.post("/api/filter_bookmarks/run")
    async def api_run_filter_bookmark(req: Request):
        b = await req.json()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, features.run_filter_bookmark, b.get("criteria") or b
        )

    @app.post("/api/radio/preview")
    async def api_radio_preview(req: Request):
        try:
            b = await req.json()
        except Exception:
            b = {}
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            features.preview_local_radio,
            str(b.get("mood_id") or ""),
            str(b.get("genre") or ""),
            str(b.get("mode") or "album"),
            list(b.get("locked_keys") or []),
            list(b.get("exclude_keys") or []),
        )

    @app.post("/api/radio/play_preview")
    async def api_radio_play_preview(req: Request):
        b = await req.json()
        require_zone(b.get("zone_id"))
        zid = b.get("zone_id")
        requested = []
        albums = b.get("albums")
        if not isinstance(albums, list) or not 1 <= len(albums) <= 5:
            raise HTTPException(422, "Choose one to five preview albums")
        for raw in albums:
            if isinstance(raw, dict):
                title = str(raw.get("album") or raw.get("title") or "").strip()
                if not title:
                    raise HTTPException(422, "Each preview release needs an album title")
                requested.append(
                    {
                        "album": title,
                        "artist": str(raw.get("album_artist") or raw.get("artist") or "").strip(),
                        "image_key": str(raw.get("image_key") or raw.get("album_image_key") or "").strip(),
                        "release_key": str(raw.get("release_key") or raw.get("album_release_key") or "").strip(),
                    }
                )
            elif isinstance(raw, str) and raw.strip():
                requested.append({"album": raw.strip(), "legacy": True})
            else:
                raise HTTPException(422, "Invalid preview release")
        action = str(b.get("mode") or b.get("action") or "Queue")
        if action not in ("Play Now", "Queue", "Add Next"):
            raise HTTPException(422, "Invalid radio preview mode")
        loop = asyncio.get_running_loop()

        def _run():
            played: list[str] = []
            played_items: list[dict] = []
            failures: list[dict] = []
            started = False
            if isinstance(player, RoonBridge):
                failures = player.validate_radio_preview(zid, requested, action)
                if failures:
                    return {"ok": False, "started": False, "queued_count": 0,
                            "failed": failures, "failures": failures, "items": [], "albums": [],
                            "requested_count": len(requested), "message": "One or more releases are unavailable"}
            items = list(reversed(requested)) if action == "Add Next" else requested
            for idx, item in enumerate(items):
                alb = item["album"]
                act = "Queue" if action == "Play Now" and idx > 0 else action
                msg = "播放失败"
                versions = []
                try:
                    if hasattr(player, "play_album_by_title"):
                        identity = {}
                        if not item.get("legacy"):
                            if item.get("artist"):
                                identity["artist"] = item["artist"]
                            if item.get("image_key"):
                                identity["image_key"] = item["image_key"]
                            if item.get("release_key"):
                                if not getattr(player, "supports_release_versions", False):
                                    raise BrowseAmbiguity("当前播放器无法确认所选版本，请重新搜索")
                                identity["release_key"] = item["release_key"]
                        result = player.play_album_by_title(zid, alb, act, **identity)
                        if isinstance(result, tuple):
                            raw_msg = result[1] or ""
                            versions = list(getattr(raw_msg, "versions", []) or [])
                            ok, msg = bool(result[0]), str(raw_msg)
                        else:
                            ok, msg = bool(result), "OK" if result else "播放失败"
                    elif item.get("legacy") and act == "Play Now":
                        ok = bool(player.play_album(alb, zid or ""))
                        msg = "OK" if ok else "播放失败"
                    else:
                        ok = False
                        msg = "当前播放器无法保留预览的队列动作或专辑版本"
                except BrowseAmbiguity as exc:
                    ok, msg, versions = False, str(exc), list(exc.versions or [])
                except Exception as exc:
                    ok, msg = False, str(exc) or "播放失败"
                if ok:
                    started = started or act == "Play Now"
                    played.append(alb)
                    played_items.append(dict(item))
                else:
                    failure = {"album": alb, "message": msg or "播放失败"}
                    if item.get("artist"):
                        failure["artist"] = item["artist"]
                    if versions:
                        failure["versions"] = versions
                    elif getattr(msg, "versions", None):
                        failure["versions"] = list(msg.versions)
                    failures.append(failure)
                    if act == "Play Now":
                        failures.extend({"album": pending["album"], "message": "Initial playback failed"}
                                        for pending in items[idx + 1:])
                        break
            total = len(requested)
            if not failures:
                message = f"已将 {len(played)} 张预览唱片加入 Roon"
            elif played:
                failed_names = "、".join(x["album"] for x in failures[:3])
                suffix = f"；未加入：{failed_names}" if failed_names else ""
                message = f"已将 {len(played)}/{total} 张预览唱片加入 Roon{suffix}"
            else:
                detail = failures[0].get("message") if failures else "播放失败"
                message = f"没有成功加入预览唱片：{detail}"
            return {
                "ok": bool(played) and (not failures or not b.get("mode")),
                "started": started,
                "queued_count": len(played) - int(started and bool(b.get("mode"))),
                "albums": played,
                "items": played_items,
                "requested_count": total,
                "failed": failures,
                "failures": failures,
                "message": message,
            }

        return await loop.run_in_executor(None, _run)

    # --- One-URL iOS Shortcuts / Siri Endpoints ---
    @app.get("/api/quick/status")
    @app.post("/api/quick/status")
    def quick_status(zone: str = ""):
        require_zone(zone)
        st = player.state()
        zones = st.get("zones") or []
        zid = player.resolve_zone_id(zone or None) if hasattr(player, "resolve_zone_id") else None
        z = next((x for x in zones if x.get("zone_id") == zid or x.get("id") == zid), zones[0] if zones else None)
        if not z:
            return {"connected": st.get("connected", False), "zone": None}
        np = z.get("now_playing") or {}
        out0 = (z.get("outputs") or [{}])[0]
        return {
            "zone": z.get("name"),
            "state": z.get("state"),
            "title": np.get("title", z.get("title", "")),
            "artist": np.get("artist", z.get("artist", "")),
            "album": np.get("album", z.get("album", "")),
            "volume": out0.get("volume"),
            "muted": out0.get("is_muted"),
            "sleep_remaining_sec": (z.get("sleep_timer") or {}).get("remaining_sec"),
        }

    @app.get("/api/quick/dj")
    @app.post("/api/quick/dj")
    def quick_dj(q: str = "", zone: str = ""):
        require_zone(zone)
        if not hasattr(player, "natural_dj"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.natural_dj(zone or None, q)
        return {"ok": ok, "message": msg}

    @app.get("/api/quick/random")
    @app.post("/api/quick/random")
    def quick_random(zone: str = ""):
        require_zone(zone)
        if not hasattr(player, "start_album_radio"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.start_album_radio(zone or None, ["ALL"], label="全库漫游 · 整专随机")
        return {"ok": ok, "message": msg}

    @app.get("/api/quick/vol/{val}")
    @app.post("/api/quick/vol/{val}")
    def quick_vol(val: str, zone: str = ""):
        require_zone(zone)
        if not hasattr(player, "resolve_zone_id"):
            return {"ok": False}
        zid = player.resolve_zone_id(zone or None)
        if val == "up":
            v = player.set_volume(zid, 3, method="relative")
            return {"ok": v is not None, "volume": v}
        if val == "down":
            v = player.set_volume(zid, -3, method="relative")
            return {"ok": v is not None, "volume": v}
        if val == "mute":
            return {"ok": player.set_mute(zid, None)}
        try:
            v = player.set_volume(zid, float(val), method="absolute")
            return {"ok": v is not None, "volume": v}
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid volume"}, status_code=400)

    @app.get("/api/quick/mood/{scene_id}")
    @app.post("/api/quick/mood/{scene_id}")
    def quick_mood(scene_id: str, zone: str = "", mode: str = "album"):
        require_zone(zone)
        if not hasattr(player, "play_mood"):
            return {"ok": False, "message": "Roon 未连接"}
        ok, msg = player.play_mood(zone or None, scene_id, mode=mode)
        return {"ok": ok, "message": msg}

    @app.get("/api/quick/sleep/{minutes}")
    @app.post("/api/quick/sleep/{minutes}")
    def quick_sleep(minutes: str, zone: str = ""):
        require_zone(zone)
        if not hasattr(player, "set_sleep_timer"):
            return {"ok": False}
        if minutes == "track":
            ok = player.set_sleep_timer(zone or None, "end_of_track")
            return {"ok": ok, "message": "播完当前曲目后自动暂停"}
        m = int(minutes)
        ok = player.set_sleep_timer(zone or None, "cancel" if m <= 0 else "countdown", m)
        return {"ok": ok, "message": "已取消睡眠定时" if m <= 0 else f"已设 {m} 分钟后渐弱关机"}

    @app.get("/api/quick/{cmd}")
    @app.post("/api/quick/{cmd}")
    def quick_cmd(cmd: str, zone: str = ""):
        require_zone(zone)
        if cmd == "lights_out":
            return play_lights_out(zone or None)
        if cmd in ("playpause", "play", "pause", "next", "previous", "prev", "stop"):
            act = "previous" if cmd == "prev" else cmd
            return {"ok": player.control(zone or "", act), "action": act}
        if cmd == "pause_all":
            return {"ok": player.pause_all() if hasattr(player, "pause_all") else False, "action": "pause_all"}
        if cmd == "transfer":
            ok = player.transfer_zone(zone or None, None) if hasattr(player, "transfer_zone") else False
            return {"ok": ok, "action": "transfer"}
        return JSONResponse({"ok": False, "error": f"Unknown quick cmd: {cmd}"}, status_code=400)

    if cfg.hall_enabled and cfg.hall_catalogue is not None:
        from .hall import create_hall_router

        def hall_check(album, zone):
            require_zone(zone)
            return bool(player.hall_release(album.title, album.artist, zone))

        def hall_play(album, zone):
            require_zone(zone)
            release = player.hall_release(album.title, album.artist, zone)
            return bool(release and player.play_hall_album(zone, release))

        def hall_status():
            return [{key: zone.get(key) for key in ("zone_id", "name", "state", "now_playing", "outputs")}
                    for zone in player.state().get("zones", [])]

        def hall_play_from(album, zone, start):
            require_zone(zone)
            release = player.hall_release(album.title, album.artist, zone)
            if not release or not release.get("release_key"):
                return False
            identity = {"artist": release["subtitle"], "image_key": release["image_key"],
                        "release_key": release["release_key"]}
            try:
                tracks = player.get_release_tracks(zone, release["title"], **identity)
            except BrowseAmbiguity:
                return False
            selected = []
            for index, track in enumerate(album.tracks[start:], start + 1):
                match = match_display_track(f"{index}. {track.title}", tracks)
                if not match or not match.get("track_variant"):
                    return False
                selected.append({**identity, **match, "album": release["title"]})
            return player.play_sequence(zone, selected)["ok"]

        def hall_classical_guide(album):
            store = features.classical_guides
            lead = store.lookup_hall_album_lead([
                {"release_track_id": track.release_track_id, "path": track.relative_path}
                for track in album.tracks[:240] if track.release_track_id or track.relative_path
            ])
            if lead["matched"]:
                return lead
            result = features.resolve_album_classical_guides(
                album.title, album.artist, [
                    {"idx": idx, "title": track.title, "length": track.duration_seconds}
                    for idx, track in enumerate(album.tracks[:400])
                ],
            )
            gid = result["summary"].get("lead_guide_id")
            guide = store.load_active_guide_payload(gid) if gid else None
            return {"matched": True, "guide_id": gid, "guide": guide} if guide else {"matched": False}

        app.include_router(
            create_hall_router(
                cfg.hall_catalogue,
                player.play_album,
                config=cfg,
                settings_mgr=settings_mgr,
                availability_checker=hall_check if isinstance(player, RoonBridge) else None,
                play_release=hall_play if isinstance(player, RoonBridge) else None,
                play_from=hall_play_from if isinstance(player, RoonBridge) else None,
                playback_status=hall_status,
                classical_guide_for_album=hall_classical_guide if cfg.classical_guides_store else None,
            )
        )

    return app
