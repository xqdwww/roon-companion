"""Optional Concert Hall router and catalogue scanner for Classical & Jazz libraries.

The router serves a read-only catalogue view, playback dispatch, side-by-side
version comparison, and dual timed listening plans with single-unit swap.
All catalogue values are rendered in the browser via textContent (never raw HTML
interpolation), and malformed or symlinked catalogue files fail closed.
"""

from __future__ import annotations

import html
import json
import os
import re
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field, StrictStr

from .companion_features import call_openai_compat, is_ai_enabled
from .config import Config

_ALLOWED_GENRES = frozenset({"Classical", "Jazz"})
_AUDIO_EXTS = frozenset({".flac", ".m4a", ".mp3", ".dsf", ".wav", ".alac", ".aac", ".aiff", ".ogg"})
_ZH_DIGITS = "零一二三四五六七八九"
_AVAILABILITY_TTL_SECONDS = 30.0


def _zh_number(value: int) -> str:
    """Render the small ordinals used by programme titles as written Chinese numerals."""
    number = max(0, int(value))
    if number < 10:
        return _ZH_DIGITS[number]
    if number < 20:
        return "十" if number == 10 else "十" + _ZH_DIGITS[number - 10]
    if number < 100:
        tens, ones = divmod(number, 10)
        return _ZH_DIGITS[tens] + "十" + (_ZH_DIGITS[ones] if ones else "")
    if number < 1000:
        hundreds, rest = divmod(number, 100)
        if not rest:
            return _ZH_DIGITS[hundreds] + "百"
        if rest < 10:
            return _ZH_DIGITS[hundreds] + "百零" + _ZH_DIGITS[rest]
        return _ZH_DIGITS[hundreds] + "百" + _zh_number(rest)
    return str(number)


def _roman_number(value: str) -> int | None:
    values = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
    total = 0
    previous = 0
    for char in reversed(str(value or "").lower()):
        current = values.get(char)
        if current is None:
            return None
        if current < previous:
            total -= current
        else:
            total += current
            previous = current
    return total or None


def _normalize_chinese_act(title: str) -> str:
    """Normalize act labels (``Act 2``/``Act II``/``第2幕``) for Chinese readers.

    This intentionally only rewrites an explicit act marker.  Catalogue titles
    such as ``Op. 27`` or ``No. 2`` are not guessed to be acts.
    """
    text = str(title or "")

    def replace_chinese(match: re.Match[str]) -> str:
        number = int(match.group(1))
        return f"第{_zh_number(number)}幕"

    text = re.sub(r"第\s*(\d{1,3})\s*幕", replace_chinese, text)

    def replace_entracte(match: re.Match[str]) -> str:
        raw = match.group(1)
        if not raw:
            return "幕间奏曲"
        number = int(raw) if raw.isdigit() else _roman_number(raw)
        return match.group(0) if number is None else f"第{_zh_number(number)}幕间奏曲"

    text = re.sub(
        r"\bentr['’]?acte?\b(?:\s*(?:no\.?\s*)?(\d{1,3}|[ivxlc]+))?",
        replace_entracte,
        text,
        flags=re.IGNORECASE,
    )

    def replace_act(match: re.Match[str]) -> str:
        raw = match.group(1)
        number = int(raw) if raw.isdigit() else _roman_number(raw)
        return match.group(0) if number is None else f"第{_zh_number(number)}幕"

    text = re.sub(
        r"\b(?:acte?|act)\s*(?:no\.?\s*)?(\d{1,3}|[ivxlc]+)\b",
        replace_act,
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class _Track:
    title: str
    duration_seconds: int
    release_track_id: str = ""
    relative_path: str = ""

    def as_public_dict(self) -> dict[str, object]:
        return {
            "title": _normalize_chinese_act(self.title),
            "duration_seconds": self.duration_seconds,
        }


@dataclass(frozen=True)
class _Album:
    album_id: str
    title: str
    artist: str
    genre: str
    year: int
    tracks: tuple[_Track, ...]

    @property
    def total_seconds(self) -> int:
        return sum(t.duration_seconds for t in self.tracks)

    def as_public_dict(self) -> dict[str, object]:
        return {
            "id": self.album_id,
            "title": self.title,
            "artist": self.artist,
            "genre": self.genre,
            "year": self.year,
            "tracks": [track.as_public_dict() for track in self.tracks],
        }


class _PlayRequest(BaseModel):
    album_id: StrictStr = Field(min_length=1)
    zone_id: StrictStr = Field(min_length=1)
    start: int | None = Field(default=None, ge=0, strict=True)


class _CompareRequest(BaseModel):
    album_ids: list[StrictStr] = Field(min_length=2, max_length=4)


class _CurateDualRequest(BaseModel):
    mood: str = Field(default="", max_length=200)
    minutes: int = Field(default=60, ge=15, le=240)
    genre: str = Field(default="all", max_length=40)


class _SwapUnitRequest(BaseModel):
    current_ids: list[StrictStr] = Field(default_factory=list, max_length=30)
    replace_id: StrictStr = Field(min_length=1)
    genre: str = Field(default="all", max_length=40)


class _GuideRequest(BaseModel):
    album_id: StrictStr = Field(min_length=1)
    question: str = Field(default="", max_length=300)


def _non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _catalogue_release_track_id(value: object) -> str:
    """Keep only opaque, single-token release identities from optional catalogue data."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > 256 or any(char.isspace() or ord(char) < 0x20 for char in value):
        return ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", value):
        return ""
    return value


def _catalogue_relative_path(value: object) -> str:
    """Keep a portable relative path while rejecting traversal and absolute forms."""
    if not isinstance(value, str):
        return ""
    value = value.strip().replace("\\", "/")
    if (
        not value
        or len(value) > 4096
        or any(ord(char) < 0x20 for char in value)
        or ":" in value
    ):
        return ""
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return ""
    return value


def _parse_catalogue(payload: object) -> tuple[_Album, ...]:
    """Return a fully validated public catalogue, or an empty one."""
    if not isinstance(payload, dict):
        return ()

    raw_albums = payload.get("albums")
    if not isinstance(raw_albums, list):
        return ()

    albums: list[_Album] = []
    seen_ids: set[str] = set()
    for raw_album in raw_albums:
        if not isinstance(raw_album, dict):
            return ()

        album_id = raw_album.get("id")
        title = raw_album.get("title")
        artist = raw_album.get("artist")
        genre = raw_album.get("genre")
        year = raw_album.get("year")
        raw_tracks = raw_album.get("tracks")

        if (
            not _non_empty_text(album_id)
            or not _non_empty_text(title)
            or not _non_empty_text(artist)
            or not isinstance(genre, str)
            or genre not in _ALLOWED_GENRES
            or not _integer(year)
            or not isinstance(raw_tracks, list)
        ):
            return ()

        if album_id in seen_ids:
            return ()
        seen_ids.add(album_id)

        tracks: list[_Track] = []
        for raw_track in raw_tracks:
            if not isinstance(raw_track, dict):
                return ()

            track_title = raw_track.get("title")
            duration_seconds = raw_track.get("duration_seconds")
            if (
                not _non_empty_text(track_title)
                or not _integer(duration_seconds)
                or duration_seconds < 0
            ):
                return ()
            raw_relative_path = raw_track.get("relative_path")
            if raw_relative_path is None:
                raw_relative_path = raw_track.get("local_relative_path")
            if raw_relative_path is None:
                raw_relative_path = raw_track.get("path")
            tracks.append(
                _Track(
                    title=track_title,
                    duration_seconds=duration_seconds,
                    release_track_id=_catalogue_release_track_id(raw_track.get("release_track_id")),
                    relative_path=_catalogue_relative_path(raw_relative_path),
                )
            )

        albums.append(
            _Album(
                album_id=album_id,
                title=title,
                artist=artist,
                genre=genre,
                year=year,
                tracks=tuple(tracks),
            )
        )

    return tuple(albums)


def _contains_symlink(path: Path) -> bool:
    """Check the exact path and its parents without resolving it."""
    try:
        candidate = Path(os.fspath(path))
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate

        current = Path(candidate.anchor)
        for component in candidate.parts[1:]:
            if component == "..":
                current = current.parent
                continue
            if component == ".":
                continue
            current /= component
            if current.is_symlink():
                return True
        return False
    except OSError:
        return True


def _load_catalogue(catalogue_path: Path) -> tuple[_Album, ...]:
    """Load exactly one regular, non-symlink JSON file, failing closed."""
    path = Path(catalogue_path)
    if _contains_symlink(path) or not path.is_file():
        return ()

    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ()

    return _parse_catalogue(payload)


def _local_guide(album: _Album, question: str = "") -> dict[str, object]:
    """Return a deterministic guide that remains useful without an AI provider."""
    tracks = [_normalize_chinese_act(track.title) for track in album.tracks if track.title]
    year = f"（{album.year}）" if album.year else ""
    body = f"{album.artist} · 《{album.title}》{year}"
    if tracks:
        body += f"。从《{tracks[0]}》开始"
        if len(tracks) > 1:
            body += f"，听到末曲《{tracks[-1]}》时，比较两首的开场节奏"
        body += "。"
        longest = max(album.tracks, key=lambda track: track.duration_seconds)
        if longest.duration_seconds:
            name = _normalize_chinese_act(longest.title)
            body += f"《{name}》时长 {_format_mmss(longest.duration_seconds)}"
            if len(tracks) > 1:
                body += f"，全辑 {len(tracks)} 首共 {_format_mmss(album.total_seconds)}"
            body += "。"
    return {
        "album_id": album.album_id,
        "title": album.title,
        "artist": album.artist,
        "guide": body,
        "model": "本地导聆",
        "source": "local",
        "ai_used": False,
    }


class _HallUserState:
    """Small optional state store; disk replacement succeeds before memory changes."""

    _MAX_PLANS = 30

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._state = self._load()

    @staticmethod
    def _default() -> dict[str, object]:
        return {
            "schema_version": 1,
            "preferences": {"theme": "dark"},
            "saved_plans": [],
        }

    def _load(self) -> dict[str, object]:
        base = self._default()
        if self.path is None or not self.path.is_file():
            return base
        try:
            info = os.lstat(self.path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return base
            raw = self.path.read_bytes()
            if len(raw) > 4 * 1024 * 1024:
                return base
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return base
        if not isinstance(data, dict):
            return base
        if isinstance(data.get("preferences"), dict):
            theme = data["preferences"].get("theme")
            if theme in {"dark", "light"}:
                base["preferences"] = {"theme": theme}
        plans = data.get("saved_plans")
        if isinstance(plans, list):
            base["saved_plans"] = plans[: self._MAX_PLANS]
        return base

    def _clone_locked(self) -> dict[str, object]:
        return json.loads(json.dumps(self._state, ensure_ascii=False))

    def _save_locked(self, candidate: Mapping[str, object]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            info = None
        if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)):
            raise OSError("Hall state path must be a regular file")

        payload = json.dumps(candidate, ensure_ascii=False, indent=2).encode("utf-8")
        fd, temp_name = tempfile.mkstemp(
            prefix=".hall-user-state-", suffix=".tmp", dir=str(self.path.parent)
        )
        temp_path: Path | None = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return self._clone_locked()

    def update_preferences(self, preferences: Mapping[str, object]) -> dict[str, object]:
        with self._lock:
            candidate = self._clone_locked()
            current = candidate["preferences"]
            if not isinstance(current, dict):
                current = {"theme": "dark"}
                candidate["preferences"] = current
            theme = preferences.get("theme")
            if theme in {"dark", "light"}:
                current["theme"] = theme
            self._save_locked(candidate)
            self._state = candidate
            return {"preferences": dict(current)}

    def save_plan(self, plan: Mapping[str, object]) -> dict[str, object]:
        with self._lock:
            candidate = self._clone_locked()
            plans = candidate.get("saved_plans")
            if not isinstance(plans, list):
                plans = []
            clean = json.loads(json.dumps(dict(plan), ensure_ascii=False))
            plan_id = str(clean.get("id") or "")
            plans = [item for item in plans if not isinstance(item, dict) or item.get("id") != plan_id]
            plans.insert(0, clean)
            candidate["saved_plans"] = plans[: self._MAX_PLANS]
            self._save_locked(candidate)
            self._state = candidate
            return {"plan": clean, "saved_plans": list(candidate["saved_plans"])}

    def delete_plan(self, plan_id: str) -> dict[str, object]:
        with self._lock:
            candidate = self._clone_locked()
            plans = candidate.get("saved_plans")
            if not isinstance(plans, list):
                plans = []
            candidate["saved_plans"] = [
                item for item in plans if not isinstance(item, dict) or item.get("id") != plan_id
            ]
            self._save_locked(candidate)
            self._state = candidate
            return {"saved_plans": list(candidate["saved_plans"])}


def _normalise_match(value: object) -> str:
    return re.sub(r"[^\w\u3400-\u9fff]+", "", str(value or "").casefold())


class _AvailabilityCache:
    """Short-lived read-only availability confirmations shared by Hall actions."""

    def __init__(
        self,
        play_album: Callable[[str, str], bool],
        checker: Callable[..., object] | None = None,
    ) -> None:
        self._play_album = play_album
        self._checker = checker
        self._lock = threading.RLock()
        self._items: dict[tuple[str, str], tuple[float, bool | None, str]] = {}

    @staticmethod
    def _result(value: object) -> tuple[bool | None, str]:
        if isinstance(value, Mapping):
            raw = value.get("available", value.get("ok"))
            if raw is None:
                return None, str(value.get("message") or value.get("reason") or "")
            return bool(raw), str(value.get("message") or value.get("reason") or "")
        if isinstance(value, tuple) and value:
            reason = str(value[1]) if len(value) > 1 else ""
            return bool(value[0]), reason
        if value is None:
            return None, ""
        return bool(value), ""

    def _call_checker(self, album: _Album, zone_id: str) -> tuple[bool | None, str]:
        if self._checker is not None:
            for args in ((album, zone_id), (album.album_id, zone_id), (album.album_id,), (album,)):
                try:
                    return self._result(self._checker(*args))
                except TypeError:
                    continue
                except Exception:
                    return False, "无法确认馆藏可用性"

        player = getattr(self._play_album, "__self__", None)
        if player is None:
            return None, ""

        for name in ("confirm_album_available", "check_album_available", "is_album_available"):
            method = getattr(player, name, None)
            if callable(method):
                for args in ((album.album_id, zone_id), (album.album_id,), (album, zone_id), (album,)):
                    try:
                        return self._result(method(*args))
                    except TypeError:
                        continue
                    except Exception:
                        return False, "无法确认馆藏可用性"

        tracks_method = getattr(player, "get_release_tracks", None)
        if callable(tracks_method):
            for args in (
                (zone_id, album.title, album.artist),
                (zone_id, album.title),
                (album.title, album.artist),
            ):
                try:
                    tracks = tracks_method(*args)
                    return bool(tracks), "" if tracks else "Roon 中没有确认到这张专辑"
                except TypeError:
                    continue
                except Exception:
                    return False, "无法确认馆藏可用性"

        rows = getattr(player, "albums_cache", None)
        if isinstance(rows, list):
            title = _normalise_match(album.title)
            artist = _normalise_match(album.artist)
            for row in rows:
                if not isinstance(row, Mapping) or _normalise_match(row.get("title")) != title:
                    continue
                row_artist = _normalise_match(row.get("subtitle") or row.get("artist"))
                if artist and row_artist and artist != row_artist:
                    continue
                return True, ""
            return False, "Roon 中没有确认到这张专辑"
        return None, ""

    def check(self, album: _Album, zone_id: str) -> tuple[bool | None, str, bool]:
        key = (album.album_id, str(zone_id or "").strip())
        now = time.monotonic()
        with self._lock:
            hit = self._items.get(key)
            if hit is not None and now - hit[0] < _AVAILABILITY_TTL_SECONDS:
                return hit[1], hit[2], True
        available, reason = self._call_checker(album, key[1])
        with self._lock:
            self._items[key] = (time.monotonic(), available, reason)
        return available, reason, False

    def record_playback(self, album_id: str, zone_id: str, ok: bool) -> None:
        with self._lock:
            self._items[(album_id, str(zone_id or "").strip())] = (
                time.monotonic(),
                bool(ok),
                "" if ok else "播放未确认成功",
            )

    def cached_count(self) -> int:
        now = time.monotonic()
        with self._lock:
            return sum(1 for stamp, _ok, _reason in self._items.values() if now - stamp < _AVAILABILITY_TTL_SECONDS)


def scan_catalogue_dir(music_dir: Path, output_path: Path, default_genre: str = "Classical") -> dict:
    """Scan local audio directories with mutagen and write a validated Concert Hall catalogue.json."""
    from mutagen import File as MutagenFile

    root = Path(music_dir).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Music directory not found: {root}")
    fallback_genre = default_genre if default_genre in _ALLOWED_GENRES else "Classical"

    by_dir: dict[Path, list[Path]] = {}
    for cur, _dirs, files in os.walk(root):
        audio = sorted(
            Path(cur) / f
            for f in files
            if not f.startswith(".") and Path(f).suffix.lower() in _AUDIO_EXTS
        )
        if audio:
            by_dir[Path(cur)] = audio

    albums: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for idx, (folder, audio_files) in enumerate(sorted(by_dir.items()), start=1):
        album_title = folder.name
        album_artist = folder.parent.name if folder.parent != root else "Unknown Artist"
        album_genre = fallback_genre
        album_year = 0
        tracks: list[dict[str, object]] = []

        for fp in audio_files:
            t_title = re.sub(r"^\d{1,3}[\s._-]+", "", fp.stem).strip() or fp.stem
            dur = 0
            try:
                mf = MutagenFile(fp, easy=True)
                if mf is not None:
                    if getattr(mf, "info", None) and getattr(mf.info, "length", None):
                        dur = max(0, int(round(float(mf.info.length))))
                    tags = getattr(mf, "tags", None) or {}
                    if tags.get("title"):
                        t_title = str(tags["title"][0]).strip() or t_title
                    if tags.get("album"):
                        album_title = str(tags["album"][0]).strip() or album_title
                    art_val = tags.get("albumartist") or tags.get("artist")
                    if art_val:
                        album_artist = str(art_val[0]).strip() or album_artist
                    if tags.get("genre"):
                        g_raw = " ".join(str(x) for x in tags["genre"]).lower()
                        if "jazz" in g_raw or "爵士" in g_raw:
                            album_genre = "Jazz"
                        elif any(k in g_raw for k in ("classical", "symphony", "concerto", "chamber", "opera", "古典")):
                            album_genre = "Classical"
                    date_val = tags.get("date") or tags.get("originaldate")
                    if date_val and album_year == 0:
                        m = re.search(r"(19\d\d|20\d\d)", str(date_val[0]))
                        if m:
                            album_year = int(m.group(1))
            except Exception:
                pass
            tracks.append({"title": t_title, "duration_seconds": dur, "relative_path": fp.relative_to(root).as_posix()})

        path_low = str(folder).lower()
        if "jazz" in path_low or "爵士" in str(folder):
            album_genre = "Jazz"
        elif "classical" in path_low or "古典" in str(folder):
            album_genre = "Classical"

        slug = re.sub(r"[^a-z0-9]+", "-", f"{album_artist}-{album_title}".lower()).strip("-")[:48]
        aid = f"{slug or 'album'}-{idx}"
        while aid in seen_ids:
            aid = f"{aid}-x"
        seen_ids.add(aid)

        albums.append(
            {
                "id": aid,
                "title": album_title,
                "artist": album_artist,
                "genre": album_genre,
                "year": album_year,
                "tracks": tracks,
            }
        )

    payload = {"albums": albums}
    parsed = _parse_catalogue(payload)
    if len(parsed) != len(albums):
        raise ValueError("Generated catalogue failed schema validation")

    out = Path(output_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out)
    return {"ok": True, "albums": len(albums), "output": str(out)}


def _format_mmss(total_seconds: int) -> str:
    mins = max(0, int(total_seconds)) // 60
    secs = max(0, int(total_seconds)) % 60
    return f"{mins}:{secs:02d}"


def _build_guide(
    album: _Album,
    question: str = "",
    config: Config | None = None,
    settings_mgr: object | None = None,
) -> dict[str, object]:
    """Try the configured AI once, then return a deterministic local guide."""
    if is_ai_enabled(config, settings_mgr):
        tracks = "、".join(_normalize_chinese_act(track.title) for track in album.tracks[:8])
        prompt = (
            "你是一位克制、专业的家庭音乐厅导聆。严格基于给出的馆藏信息，"
            "用不超过三句中文介绍聆听抓手；不编造录音、年代或乐手细节。"
            f"\n专辑：{album.title}\n艺术家：{album.artist}\n类型：{album.genre}\n"
            f"曲目：{tracks or '未知'}\n用户问题：{question.strip() or '无'}"
        )
        try:
            text, source = call_openai_compat(
                config,
                prompt,
                max_tokens=220,
                timeout=10,
                settings_mgr=settings_mgr,
            )
        except Exception:
            text, source = "", "local"
        if text and source == "ai":
            return {
                "album_id": album.album_id,
                "title": album.title,
                "artist": album.artist,
                "guide": text,
                "model": "AI 导聆",
                "source": "ai",
                "ai_used": True,
            }
    return _local_guide(album, question)


def _build_compare_summary(
    selected: list[_Album], config: Config | None = None, settings_mgr: object | None = None
) -> dict[str, object]:
    """Build side-by-side comparison card with optional multi-provider AI notes and local fallback."""
    rows = []
    for alb in selected:
        dur = alb.total_seconds
        rows.append(
            {
                "id": alb.album_id,
                "title": alb.title,
                "artist": alb.artist,
                "genre": alb.genre,
                "year": alb.year,
                "track_count": len(alb.tracks),
                "total_seconds": dur,
                "duration_label": _format_mmss(dur),
                "opening_track": alb.tracks[0].title if alb.tracks else "",
            }
        )

    ai_used = False
    verdict = ""
    if is_ai_enabled(config, settings_mgr):
        brief = "\n".join(
            f"- 《{r['title']}》 | {r['artist']} | {r['genre']} | {r['year'] or '年份未知'} | {r['track_count']} 轨 / {r['duration_label']}"
            for r in rows
        )
        prompt = (
            "你是一位克制、专业的古典与爵士唱片导聆顾问。请对比以下版本/专辑，"
            "用简洁中文分两点说明：1) 演绎阵容、年代与曲目规模差异；2) 分别适合什么聆听心境。"
            f"不要编造未给出的录音室细节。\n{brief}"
        )
        ai_txt, ai_src = call_openai_compat(
            config, prompt, max_tokens=320, timeout=10, settings_mgr=settings_mgr
        )
        if ai_txt and ai_src == "ai":
            verdict = ai_txt
            ai_used = True

    if not verdict:
        years = [r["year"] for r in rows if r["year"]]
        span = f"年代跨越 {min(years)}–{max(years)}" if len(years) >= 2 and min(years) != max(years) else ""
        longest = max(rows, key=lambda r: r["total_seconds"])
        shortest = min(rows, key=lambda r: r["total_seconds"])
        parts = [f"共对比 {len(rows)} 张馆藏唱片。"]
        if span:
            parts.append(span + "。")
        if longest["id"] != shortest["id"] and longest["total_seconds"] > 0:
            parts.append(
                f"《{longest['title']}》时长较长（{longest['duration_label']}），"
                f"《{shortest['title']}》更紧凑（{shortest['duration_label']}）。"
            )
        common = set.intersection(*({t.title for t in album.tracks if t.title} for album in selected))
        if common:
            title = next(t.title for t in selected[0].tracks if t.title in common)
            examples = []
            for album in selected:
                matches = [t for t in album.tracks if t.title == title]
                if len(matches) == 1 and matches[0].duration_seconds:
                    examples.append(f"{album.artist} {_format_mmss(matches[0].duration_seconds)}")
            if len(examples) > 1:
                parts.append(f"同曲《{title}》可对照聆听，" + "、".join(examples) + "。")
        verdict = " ".join(parts)

    return {"items": rows, "verdict": verdict, "ai_used": ai_used}


def _pack_plan(pool: list[_Album], target_sec: int, prefer_genre: str = "") -> list[_Album]:
    ordered = list(pool)
    if prefer_genre:
        ordered.sort(key=lambda a: (0 if a.genre == prefer_genre else 1, -a.total_seconds, a.title))
    else:
        ordered.sort(key=lambda a: (-a.total_seconds, a.title))
    chosen: list[_Album] = []
    acc = 0
    for alb in ordered:
        dur = alb.total_seconds or 1800
        if not chosen or acc + dur <= int(target_sec * 1.2):
            chosen.append(alb)
            acc += dur
        if acc >= int(target_sec * 0.85) or len(chosen) >= 4:
            break
    return chosen


def _build_dual_plans(
    albums: tuple[_Album, ...],
    mood: str,
    minutes: int,
    genre: str,
    config: Config | None = None,
    settings_mgr: object | None = None,
) -> dict[str, object]:
    pool = [a for a in albums if genre == "all" or a.genre.lower() == genre.lower()]
    if not pool:
        return {"plans": [], "ai_used": False, "note": "当前筛选下没有可用馆藏。"}

    target_sec = max(900, int(minutes) * 60)
    mood_l = (mood or "").strip().lower()
    if mood_l:
        scored = sorted(
            pool,
            key=lambda a: (
                0
                if (
                    mood_l in a.title.lower()
                    or mood_l in a.artist.lower()
                    or mood_l in a.genre.lower()
                    or any(mood_l in t.title.lower() for t in a.tracks)
                )
                else 1,
                -a.total_seconds,
                a.title,
            ),
        )
    else:
        scored = list(pool)

    plan_a_items = _pack_plan(scored, target_sec, prefer_genre="Classical" if genre == "all" else "")
    used_a = {a.album_id for a in plan_a_items}
    rem = [a for a in scored if a.album_id not in used_a] or list(reversed(scored))
    plan_b_items = _pack_plan(rem, target_sec, prefer_genre="Jazz" if genre == "all" else "")

    def _fmt_plan(pid: str, name: str, subtitle: str, items: list[_Album]) -> dict[str, object]:
        total = sum(a.total_seconds for a in items)
        return {
            "id": pid,
            "name": name,
            "subtitle": subtitle,
            "total_seconds": total,
            "duration_label": _format_mmss(total),
            "units": [
                {
                    "id": a.album_id,
                    "title": a.title,
                    "artist": a.artist,
                    "genre": a.genre,
                    "year": a.year,
                    "duration_label": _format_mmss(a.total_seconds),
                    "track_count": len(a.tracks),
                }
                for a in items
            ],
        }

    plans = [
        _fmt_plan("plan-a", "方案 A · 主线沉浸整作", "完整专辑连贯推进，减少情绪跳切", plan_a_items),
        _fmt_plan("plan-b", "方案 B · 对比换景编排", "不同演绎与色彩交替，适合深度探索", plan_b_items),
    ]

    note = ""
    ai_used = False
    if is_ai_enabled(config, settings_mgr):
        a_names = "、".join(a.title for a in plan_a_items)
        b_names = "、".join(a.title for a in plan_b_items)
        prompt = (
            f"用户想听约 {minutes} 分钟音乐（心境关键词：{mood or '自由沉浸'}）。\n"
            f"方案 A：{a_names}\n方案 B：{b_names}\n"
            "请用两句简洁中文点评两套整作方案的差异与选听建议。"
        )
        ai_txt, ai_src = call_openai_compat(
            config, prompt, max_tokens=200, timeout=10, settings_mgr=settings_mgr
        )
        if ai_txt and ai_src == "ai":
            note = ai_txt
            ai_used = True

    if not note:
        note = f"已按约 {minutes} 分钟整作时长生成两套方案；点击任一单元的「换一首」可单点替换而不打乱整体结构。"

    return {"plans": plans, "ai_used": ai_used, "note": note}


def _render_index(include_classical_guide: bool = False, local_audio: bool = False) -> str:
    """Build the static ES2018 page; catalogue values arrive through JSON and DOM textContent."""

    page_title = html.escape("古典与爵士音乐厅")
    local_option = '<option value="local">本机</option>' if local_audio else ""
    classical_guide_asset = (
        '<script src="/static/active-guide.js"></script>' if include_classical_guide else ""
    )
    classical_guide_markup = ""
    classical_guide_functions = ""
    classical_guide_open = ""
    if include_classical_guide:
        classical_guide_markup = """
    <div id="classical-guide-panel" class="classical-guide-panel hidden" aria-label="馆藏导聆">
      <div class="toolbar">
        <h4 id="classical-guide-title">馆藏导聆</h4>
        <span class="spacer"></span>
        <button type="button" id="classical-guide-back" hidden>返回导聆摘要</button>
      </div>
      <div id="classical-guide-view"></div>
    </div>
"""
        classical_guide_functions = """
        var classicalGuidePanel = document.querySelector("#classical-guide-panel");
        var classicalGuideTitle = document.querySelector("#classical-guide-title");
        var classicalGuideBack = document.querySelector("#classical-guide-back");
        var classicalGuideView = document.querySelector("#classical-guide-view");
        var classicalGuidePayload = null;
        var classicalGuideRevision = 0;

        function classicalGuideIsCurrent(revision) {
          return classicalGuideRevision === revision && !classicalGuidePanel.classList.contains("hidden");
        }

        function classicalGuideZone() {
          if (document.body.classList.contains("embedded") && window.parent && window.parent !== window) {
            try {
              if (typeof window.parent.getZone === "function") {
                var selected = window.parent.getZone();
                return selected ? selected.zone_id : "";
              }
            } catch (error) { /* A restricted parent keeps the local selection. */ }
          }
          return (zoneInput.value || "").trim();
        }

        function classicalGuideHooks() {
          return {
            onPlayTrack: function (guideId, label, action) {
              playClassicalGuideTrack(guideId, action || "Play Now");
            },
            onOpenGuide: function (guideId, label) {
              inspectClassicalGuide(guideId, label);
            }
          };
        }

        function renderClassicalGuide(guide, title, showBack) {
          classicalGuideTitle.textContent = title || "馆藏导聆";
          classicalGuideBack.hidden = !showBack;
          if (!guide || typeof window.renderActiveMusicGuide !== "function") {
            classicalGuideView.textContent = guide ? "馆藏导聆组件暂不可用。" : "暂无馆藏导聆。";
            return;
          }
          var revision = classicalGuideRevision;
          window.renderActiveMusicGuide(
            classicalGuideView,
            guide,
            function () { return classicalGuideIsCurrent(revision); },
            classicalGuideHooks()
          );
        }

        function showClassicalGuide(payload) {
          if (!payload || !payload.matched || !payload.guide_id || !payload.guide) return;
          classicalGuidePayload = payload;
          classicalGuideRevision += 1;
          classicalGuidePanel.classList.remove("hidden");
          renderClassicalGuide(payload.guide, "馆藏导聆", false);
        }

        function resetClassicalGuide() {
          classicalGuideRevision += 1;
          classicalGuidePayload = null;
          classicalGuidePanel.classList.add("hidden");
          classicalGuideBack.hidden = true;
          classicalGuideView.textContent = "";
        }

        function loadClassicalGuide(albumId) {
          var revision = classicalGuideRevision;
          fetch("./api/classical-guide?album_id=" + encodeURIComponent(albumId), {
            headers: authenticatedHeaders({ "Accept": "application/json" })
          })
            .then(function (response) {
              if (!response.ok) throw new Error("classical guide failed");
              return response.json();
            })
            .then(function (payload) {
              if (classicalGuideRevision === revision && payload && payload.matched) {
                showClassicalGuide(payload);
              }
            })
            .catch(function () { /* The local/AI guide remains the primary insight. */ });
        }

        function playClassicalGuideTrack(guideId, action) {
          var zoneId = zoneInput.value === "local" ? "" : zoneInput.value || classicalGuideZone();
          if (!zoneId) {
            status.textContent = "请先选择 Roon 音区。";
            zoneInput.focus();
            return;
          }
          playback.clear();
          var ticket = playback.revision();
          fetch("/api/music-library/companion/play_guide_track", {
            method: "POST",
            headers: authenticatedHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ guide_id: guideId, zone_id: zoneId, action: action || "Play Now" })
          })
            .then(function (response) {
              return response.json().then(function (payload) {
                if (!response.ok || !payload || !payload.ok) throw new Error("guide playback failed");
              });
            })
            .then(function () { if (ticket === playback.revision()) status.textContent = "已请求播放导聆曲目。"; })
            .catch(function () { if (ticket === playback.revision()) status.textContent = "导聆曲目播放未启动，请检查音区与 Roon 连接。"; });
        }

        function inspectClassicalGuide(guideId, label) {
          if (!guideId || typeof window.activeMusicGuide !== "function") {
            classicalGuideView.textContent = "馆藏导聆组件暂不可用。";
            return;
          }
          classicalGuideRevision += 1;
          var revision = classicalGuideRevision;
          classicalGuidePanel.classList.remove("hidden");
          classicalGuideTitle.textContent = label ? "比较导聆 · " + label : "比较导聆";
          classicalGuideBack.hidden = false;
          window.activeMusicGuide(
            classicalGuideView,
            guideId,
            function () { return classicalGuideIsCurrent(revision); },
            classicalGuideHooks()
          );
        }

        classicalGuideBack.addEventListener("click", function () {
          if (!classicalGuidePayload) return;
          classicalGuideRevision += 1;
          renderClassicalGuide(classicalGuidePayload.guide, "馆藏导聆", false);
        });
"""
        classical_guide_open = """
          resetClassicalGuide();
          loadClassicalGuide(albumId);
"""
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{page_title}</title>
    <style>
      :root {{
        --bg: #0c1013;
        --bg-grad: radial-gradient(circle at 82% 0%, #233338, #0c1013 55%);
        --surface: #151d22;
        --surface-2: #1e282e;
        --border: #2c383d;
        --text: #f3f1ea;
        --muted: #9aa8a8;
        --accent: #d8b26a;
        --accent-soft: rgba(216, 178, 106, 0.14);
        --hall-bottom-clearance: 5.5rem;
        font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", sans-serif;
      }}
      body.theme-light {{
        --bg: #f6f3ec;
        --bg-grad: radial-gradient(circle at 82% 0%, #ede4d3, #f6f3ec 60%);
        --surface: #ffffff;
        --surface-2: #f1ece1;
        --border: #ded5c5;
        --text: #1f1c18;
        --muted: #6c6458;
        --accent: #8f631c;
        --accent-soft: rgba(143, 99, 28, 0.10);
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0 auto;
        max-width: 68rem;
        padding: 1.4rem 1.25rem calc(var(--hall-bottom-clearance) + env(safe-area-inset-bottom, 0px));
        background: var(--bg);
        background-image: var(--bg-grad);
        color: var(--text);
        min-height: 100vh;
      }}
      body.embedded {{
        max-width: 100%;
        padding: 0.9rem 1rem var(--hall-bottom-clearance);
        background-image: none;
      }}
      @supports not (padding: max(0px)) {{
        body {{ padding-bottom: 5.5rem; }}
        body.embedded {{ padding-bottom: 5.5rem; }}
      }}
      body.embedded .back-link {{ display: none; }}
      header {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 1rem;
        flex-wrap: wrap;
        margin-bottom: 1.25rem;
      }}
      h1 {{ font-size: clamp(1.45rem, 3.2vw, 2.15rem); margin: 0.15rem 0 0; font-weight: 650; }}
      h2 {{ margin: 0; font-size: 1.05rem; font-weight: 600; }}
      h3 {{ margin: 0 0 0.45rem; font-size: 0.95rem; }}
      a {{ color: var(--accent); text-decoration: none; font-size: 0.9rem; }}
      label {{ display: inline-flex; gap: 0.45rem; align-items: center; color: var(--muted); font-size: 0.9rem; }}
      input, select, button {{
        font: inherit;
        padding: 0.48rem 0.78rem;
        border-radius: 0.6rem;
        border: 1px solid var(--border);
        background: var(--surface-2);
        color: var(--text);
      }}
      button {{ cursor: pointer; font-size: 0.88rem; }}
      button:hover {{ border-color: var(--accent); }}
      button.active, button.primary {{
        background: var(--accent-soft);
        border-color: var(--accent);
        color: var(--accent);
      }}
      .toolbar {{
        display: flex;
        flex-wrap: wrap;
        gap: 0.6rem;
        align-items: center;
        margin-bottom: 1rem;
      }}
      .toolbar .spacer {{ flex: 1 1 auto; }}
      .panel {{
        border: 1px solid var(--border);
        background: var(--surface);
        border-radius: 1rem;
        padding: 1rem 1.1rem;
        margin-bottom: 1rem;
      }}
      .panel.hidden {{ display: none; }}
      .plan-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr));
        gap: 0.85rem;
        margin-top: 0.75rem;
      }}
      .plan-card {{
        border: 1px solid var(--border);
        background: var(--surface-2);
        border-radius: 0.85rem;
        padding: 0.85rem;
      }}
      .unit-row {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.5rem;
        padding: 0.45rem 0;
        border-top: 1px solid var(--border);
        font-size: 0.88rem;
      }}
      .unit-actions {{ display: flex; gap: 0.35rem; flex-shrink: 0; }}
      .guide-panel {{ border-top: 1px solid var(--border); margin-top: 0.8rem; padding-top: 0.8rem; }}
      .classical-guide-panel {{ border-top: 1px solid var(--border); margin-top: 0.8rem; padding-top: 0.8rem; }}
      ul#albums {{
        list-style: none;
        padding: 0;
        margin: 0;
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(18.5rem, 1fr));
        gap: 0.9rem;
      }}
      li.album {{
        border: 1px solid var(--border);
        background: var(--surface);
        border-radius: 1rem;
        padding: 1rem 1.05rem;
        display: flex;
        flex-direction: column;
        justify-content: space-between;
      }}
      .album-heading {{ display: flex; flex-direction: column; gap: 0.25rem; }}
      li.album ul {{
        list-style: none;
        padding: 0;
        margin: 0.7rem 0 0.85rem;
        color: var(--muted);
        font-size: 0.85rem;
        max-height: 7.5rem;
        overflow-y: auto;
      }}
      li.album li {{ padding: 0.14rem 0; }}
      .card-actions {{ display: flex; gap: 0.45rem; flex-wrap: wrap; }}
      .muted {{ color: var(--muted); font-size: 0.86rem; }}
      .compare-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr));
        gap: 0.65rem;
        margin: 0.65rem 0;
      }}
      .compare-col {{
        border: 1px solid var(--border);
        background: var(--surface-2);
        border-radius: 0.75rem;
        padding: 0.75rem;
        font-size: 0.86rem;
      }}
      .hall-track {{ padding: 4px 0; text-align:left; border:none; background:none; color:inherit; }}
      .hall-track[aria-current="true"] {{ color:var(--gold); font-weight:700; }}
      #status {{ min-height: 1.3em; margin: 0 0 0.85rem; }}
      @supports not (gap: 1px) {{
        .toolbar {{ margin-left: -0.3rem; }}
        .toolbar > * {{ margin: 0 0.3rem 0.3rem 0.3rem; }}
        .toolbar > * + * {{ margin-left: 0.6rem; }}
        .card-actions > * + *, .unit-actions > * + * {{ margin-left: 0.35rem; }}
        .plan-grid > *, .compare-grid > * {{ margin: 0.425rem; }}
      }}
      @supports (-webkit-touch-callout: none) {{
        body.embedded {{ padding-bottom: calc(5.5rem + env(safe-area-inset-bottom, 0px)); }}
      }}
    </style>
  </head>
  <body>
    <header>
      <div>
        <a class="back-link" href="/">← 返回主控</a>
        <h1>{page_title}</h1>
      </div>
      <label>播放到 <select id="zone-id" name="zone"><option value="">选择音区</option>
        {local_option}</select></label>
      <div class="toolbar">
        <button id="hall-pause" type="button" hidden>暂停 / 继续</button>
        <input id="hall-volume" type="range" disabled aria-label="音量" style="touch-action:none;width:110px">
        <output id="hall-level" for="hall-volume"></output>
      </div>
    </header>

    <div class="toolbar">
      <button type="button" class="genre-btn active" data-genre="all">全部</button>
      <button type="button" class="genre-btn" data-genre="Classical">古典</button>
      <button type="button" class="genre-btn" data-genre="Jazz">爵士</button>
      <input id="hall-search" type="search" placeholder="搜索曲目、演奏家、作曲家…">
      <span class="spacer"></span>
      <button type="button" id="toggle-curate">定时双方案排单</button>
      <button type="button" id="run-compare" disabled>版本对比 (0)</button>
    </div>

    <section id="curate-panel" class="panel hidden" aria-label="双方案定时排单">
      <div class="toolbar">
        <input id="curate-mood" type="text" placeholder="心境或作曲家，如 深夜钢琴 / 室内乐">
        <select id="curate-minutes">
          <option value="45">45 分钟</option>
          <option value="60" selected>60 分钟</option>
          <option value="90">90 分钟</option>
          <option value="120">120 分钟</option>
        </select>
        <button type="button" id="curate-go" class="primary">生成双方案</button>
      </div>
      <p id="curate-note" class="muted"></p>
      <div id="curate-plans" class="plan-grid"></div>
    </section>

    <section id="compare-panel" class="panel hidden" aria-label="并排版本对比">
      <div class="toolbar">
        <h3>版本并排对比卡</h3>
        <span class="spacer"></span>
        <button type="button" id="clear-compare">清空选择</button>
      </div>
      <div id="compare-cols" class="compare-grid"></div>
      <p id="compare-verdict" class="muted"></p>
    </section>

    <p id="status" class="muted" role="status" aria-live="polite">正在读取馆藏…</p>
    <section id="guide-panel" class="panel hidden" aria-label="本地与 AI 导聆">
      <div class="toolbar">
        <h3 id="guide-title">导聆</h3>
        <span class="spacer"></span>
        <button type="button" id="close-guide">关闭</button>
      </div>
      <p id="guide-copy" class="muted"></p>
      {classical_guide_markup}
    </section>
    <button type="button" id="reset-filter" hidden>清除筛选</button>
    <ul id="albums" aria-label="馆藏专辑"></ul>

    <script src="/static/playback-state.js"></script>
    <script src="/static/volume-controls.js"></script>
    {classical_guide_asset}
    <script>
      (function () {{
        "use strict";
        var list = document.querySelector("#albums");
        var status = document.querySelector("#status");
        var zoneInput = document.querySelector("#zone-id");
        var searchInput = document.querySelector("#hall-search");
        var compareBtn = document.querySelector("#run-compare");
        var comparePanel = document.querySelector("#compare-panel");
        var compareCols = document.querySelector("#compare-cols");
        var compareVerdict = document.querySelector("#compare-verdict");
        var guidePanel = document.querySelector("#guide-panel");
        var guideTitle = document.querySelector("#guide-title");
        var guideCopy = document.querySelector("#guide-copy");
        var curatePanel = document.querySelector("#curate-panel");
        var curatePlans = document.querySelector("#curate-plans");
        var curateNote = document.querySelector("#curate-note");
{classical_guide_functions}

        var resetFilter = document.querySelector("#reset-filter");
        var allAlbums = null;
        var activeGenre = "all";
        var selectedCompare = [];
        var lastDualPlans = [];
        var availabilityById = {{}};
        var hallActive = true;
        var statusTimer = null;
        var statusRequestPending = false;

        var params = new URLSearchParams(window.location.search || "");
        if (params.get("embed") === "1") {{
          document.body.classList.add("embedded");
        }}
        function applyTheme(theme) {{
          if (theme === "light") {{
            document.body.classList.add("theme-light");
          }} else {{
            document.body.classList.remove("theme-light");
          }}
        }}
        if (params.get("theme") === "light") {{
          applyTheme("light");
        }}
        window.addEventListener("message", function (ev) {{
          if (!ev || ev.origin !== window.location.origin) return;
          if (ev.data && ev.data.type === "rc-theme") {{
            applyTheme(ev.data.theme);
          }}
          if (ev.data && ev.data.type === "companion-hall-active") {{
            hallActive = Boolean(ev.data.active);
            updateStatusPolling();
            if (hallActive && !document.hidden) pollHallStatus();
          }}
        }});

        var fixedOptions = zoneInput.options.length;
        var savedZone = "";
        try {{ savedZone = sessionStorage.getItem("roonCompanionZone") || ""; }} catch (error) {{}}
        if (savedZone === "local" && fixedOptions === 1) savedZone = "";
        var pauseButton = document.querySelector("#hall-pause");
        var localLevel = 100;
        var rooms = [];
        var guideRequest = 0;
        function tabToken() {{
          try {{ return sessionStorage.getItem("roonCompanionToken") || ""; }} catch (error) {{ return ""; }}
        }}
        function authenticatedHeaders(headers) {{
          var token = tabToken();
          if (token) headers.Authorization = "Bearer " + token;
          return headers;
        }}
        function post(path, body) {{
          return fetch(path, {{
            method:"POST", headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body:JSON.stringify(body)
          }}).then(function(response) {{
            if (!response.ok) throw new Error("Request failed");
            return response.json();
          }}).then(function(result) {{
            if (!result.ok) throw new Error("Playback unavailable");
            return result;
          }});
        }}
        var hallVolume = createVolumeControls({{
          slider: document.querySelector("#hall-volume"),
          paint: function(value) {{
            document.querySelector("#hall-level").textContent = value == null ? "" : String(value);
          }},
          send: function(id, value) {{
            if (id !== "local") return post("/api/volume", {{output_id:id, value:value, method:"absolute"}});
            localLevel = value;
            var player = playback.audio();
            if (player) player.volume = value / 100;
            return Promise.resolve({{ok:true, volume:value}});
          }},
          onError: function() {{ status.textContent = "暂时无法调整音量。"; }}
        }});
        var probe = new Audio();
        try {{ probe.volume = 0.5; }} catch (error) {{}}
        var canSetLocalVolume = probe.volume === 0.5;
        var playback = createHallPlayback({{
          prepare: function(album, index) {{
            var url = "./api/audio/" + index + "?album_id=" + encodeURIComponent(album.id);
            var token = tabToken();
            return token ? url + "&token=" + encodeURIComponent(token) : url;
          }},
          open: function(url) {{
            var audio = new Audio(url);
            if (canSetLocalVolume) audio.volume = localLevel / 100;
            return audio;
          }},
          remote: function(zone, album, start) {{
            return post("./api/play", {{zone_id:zone, album_id:album.id, start:start}});
          }},
          report: function(text) {{ status.textContent = text; }},
          highlight: function(album, index) {{
            Array.prototype.forEach.call(list.querySelectorAll(".hall-track"), function(button) {{
              button.setAttribute("aria-current", String(!!album && button.album === album && button.index === index));
            }});
          }}
        }});
        function syncTarget() {{
          var id = zoneInput.value;
          var local = id === "local";
          var zone = rooms.find(function(room) {{ return room.zone_id === id; }});
          playback.select(id);
          pauseButton.hidden = !local;
          hallVolume.sync(local ? (canSetLocalVolume ? {{output_id:"local", volume:localLevel}} : null)
                                : zone && zone.outputs && zone.outputs[0]);
          return zone;
        }}
        function acceptHallStatus(ticket, data) {{
          if (!canPollHallStatus() || ticket !== playback.revision() || !data || !data.zones) return;
          rooms = data.zones;
          var selected = zoneInput.value || savedZone;
          if (!selected && rooms.length) selected = rooms[0].zone_id;
          while (zoneInput.options.length > fixedOptions) zoneInput.remove(fixedOptions);
          rooms.forEach(function(room) {{ zoneInput.add(new Option(room.name, room.zone_id)); }});
          zoneInput.value = selected;
          var zone = syncTarget();
          if (selected && !zoneInput.value) status.textContent = "所选音区不可用，请重新选择。";
          playback.observe(ticket, zone);
        }}
        zoneInput.addEventListener("change", function () {{
          savedZone = zoneInput.value;
          try {{ sessionStorage.setItem("roonCompanionZone", savedZone); }} catch (error) {{}}
          syncTarget();
        }});
        if (savedZone === "local") {{ zoneInput.value = savedZone; syncTarget(); }}
        pauseButton.addEventListener("click", playback.toggle);

        function canPollHallStatus() {{
          return !document.hidden && hallActive;
        }}

        function pollHallStatus() {{
          if (!canPollHallStatus() || statusRequestPending) return;
          var ticket = playback.revision();
          statusRequestPending = true;
          fetch("./api/status", {{
            headers: authenticatedHeaders({{ "Accept": "application/json" }})
          }})
            .then(function (response) {{
              if (!response.ok) throw new Error("hall status failed");
              return response.json();
            }})
            .then(function (data) {{ acceptHallStatus(ticket, data); }})
            .catch(function () {{ return null; }})
            .then(function () {{ statusRequestPending = false; }});
        }}

        function stopStatusPolling() {{
          if (statusTimer !== null) {{
            window.clearInterval(statusTimer);
            statusTimer = null;
          }}
        }}

        function updateStatusPolling() {{
          if (!canPollHallStatus()) {{
            stopStatusPolling();
            return;
          }}
          if (statusTimer === null) {{
            statusTimer = window.setInterval(pollHallStatus, 2500);
          }}
        }}

        document.addEventListener("visibilitychange", function () {{
          updateStatusPolling();
          if (canPollHallStatus()) pollHallStatus();
        }});

        function clearNode(node) {{
          while (node.firstChild) {{
            node.removeChild(node.firstChild);
          }}
        }}

        var zhDigits = "零一二三四五六七八九";
        function zhNumber(value) {{
          var n = Math.max(0, parseInt(value, 10) || 0);
          if (n < 10) return zhDigits.charAt(n);
          if (n < 20) return n === 10 ? "十" : "十" + zhDigits.charAt(n - 10);
          if (n < 100) return zhDigits.charAt(Math.floor(n / 10)) + "十" + (n % 10 ? zhDigits.charAt(n % 10) : "");
          return String(n);
        }}
        function romanNumber(value) {{
          var table = {{ i: 1, v: 5, x: 10, l: 50, c: 100 }};
          var total = 0;
          var previous = 0;
          var chars = String(value || "").toLowerCase().split("").reverse();
          for (var i = 0; i < chars.length; i += 1) {{
            var current = table[chars[i]];
            if (!current) return null;
            total += current < previous ? -current : current;
            previous = Math.max(previous, current);
          }}
          return total || null;
        }}
        function normalizeActTitle(value) {{
          // Examples: Act I -> 第一幕; Act II -> 第二幕.
          var text = String(value || "");
          text = text.replace(/第\\s*(\\d{{1,3}})\\s*幕/g, function (_all, number) {{
            return "第" + zhNumber(number) + "幕";
          }});
          text = text.replace(/\\bentr['’]?acte?\\b(?:\\s*(?:no\\.?\\s*)?(\\d{{1,3}}|[ivxlc]+))?/gi, function (_all, raw) {{
            if (!raw) return "幕间奏曲";
            var number = /^\\d+$/.test(raw) ? parseInt(raw, 10) : romanNumber(raw);
            return number ? "第" + zhNumber(number) + "幕间奏曲" : _all;
          }});
          return text.replace(/\\b(?:acte?|act)\\s*(?:no\\.?\\s*)?(\\d{{1,3}}|[ivxlc]+)\\b/gi, function (_all, raw) {{
            var number = /^\\d+$/.test(raw) ? parseInt(raw, 10) : romanNumber(raw);
            return number ? "第" + zhNumber(number) + "幕" : _all;
          }});
        }}

        function updateCompareButton() {{
          compareBtn.textContent = "版本对比 (" + selectedCompare.length + ")";
          compareBtn.disabled = selectedCompare.length < 2;
        }}

        function toggleCompareId(albumId) {{
          var idx = selectedCompare.indexOf(albumId);
          if (idx >= 0) {{
            selectedCompare.splice(idx, 1);
          }} else if (selectedCompare.length < 4) {{
            selectedCompare.push(albumId);
          }}
          updateCompareButton();
          renderFiltered();
        }}

        function requestPlayback(albumId, button, start) {{
          var album = allAlbums.find(function(row) {{ return row.id === albumId; }});
          if (!zoneInput.value || !album) {{
            status.textContent = "请选择播放输出。";
            zoneInput.focus();
            return;
          }}
          if (button) button.disabled = true;
          playback.play(album, start).then(function () {{
            if (button) button.disabled = false;
          }});
        }}

        function requestGuide(albumId) {{
          var revision = ++guideRequest;
          guidePanel.classList.remove("hidden");
          guideTitle.textContent = "正在整理导聆…";
          guideCopy.textContent = "";
{classical_guide_open}
          fetch("./api/ai/guide", {{
            method: "POST",
            headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body: JSON.stringify({{ album_id: albumId }})
          }})
            .then(function (response) {{
              if (!response.ok) throw new Error("guide failed");
              return response.json();
            }})
            .then(function (data) {{
              if (revision !== guideRequest) return;
              guideTitle.textContent = (data && data.title) || "导聆";
              guideCopy.textContent = (data && data.guide) || "暂无导聆。";
            }})
            .catch(function () {{
              if (revision !== guideRequest) return;
              guideTitle.textContent = "导聆暂不可用";
              guideCopy.textContent = "请稍后重试。";
            }});
        }}

        function loadAvailability() {{
          if (!allAlbums || !allAlbums.length) return;
          var ids = allAlbums.map(function (album) {{ return encodeURIComponent(album.id); }}).join(",");
          fetch("./api/availability?album_ids=" + ids, {{
            headers: authenticatedHeaders({{ "Accept": "application/json" }})
          }})
            .then(function (response) {{
              if (!response.ok) throw new Error("availability failed");
              return response.json();
            }})
            .then(function (data) {{
              ((data && data.albums) || []).forEach(function (item) {{
                if (item && item.id) availabilityById[item.id] = item.available;
              }});
              renderFiltered();
            }})
            .catch(function () {{ /* Availability is an enhancement; playback remains authoritative. */ }});
        }}

        function renderAlbums(albums) {{
          clearNode(list);
          resetFilter.hidden = true;
          if (albums.length === 0) {{
            if (!allAlbums.length) {{
              status.textContent = "音乐厅还没有专辑。用 roon-companion scan-hall 扫描音乐目录，再将配置项 hall_catalogue 指向生成的馆藏文件。";
            }} else {{
              status.textContent = "没有匹配的专辑。";
              resetFilter.hidden = false;
            }}
            return;
          }}

          albums.forEach(function (album) {{
            var item = document.createElement("li");
            item.className = "album";

            var top = document.createElement("div");
            var heading = document.createElement("div");
            heading.className = "album-heading";
            var title = document.createElement("h2");
            title.textContent = album.title;
            var artist = document.createElement("span");
            artist.className = "muted";
            artist.textContent = album.artist + " · " + album.genre + (album.year ? " · " + album.year : "");
            heading.appendChild(title);
            heading.appendChild(artist);
            var availability = availabilityById[album.id];
            if (availability === false) {{
              var unavailable = document.createElement("span");
              unavailable.className = "muted";
              unavailable.textContent = "Roon 中暂未确认";
              heading.appendChild(unavailable);
            }}
            top.appendChild(heading);

            var tracks = document.createElement("ul");
            album.tracks.forEach(function (track, index) {{
              var trackItem = document.createElement("li");
              var row = document.createElement("button");
              row.type = "button";
              row.className = "hall-track";
              row.album = album;
              row.index = index;
              row.textContent = normalizeActTitle(track.title) + " · " + track.duration_seconds + "s";
              row.addEventListener("click", function() {{ requestPlayback(album.id, row, index); }});
              trackItem.appendChild(row);
              tracks.appendChild(trackItem);
            }});
            top.appendChild(tracks);
            item.appendChild(top);

            var actions = document.createElement("div");
            actions.className = "card-actions";

            var button = document.createElement("button");
            button.type = "button";
            button.className = "primary";
            button.textContent = "▶";
            button.title = "播放整张专辑 · " + album.title;
            button.setAttribute("aria-label", button.title);
            button.addEventListener("click", function () {{
              requestPlayback(album.id, button);
            }});
            actions.appendChild(button);

            var guideBtn = document.createElement("button");
            guideBtn.type = "button";
            guideBtn.textContent = "导聆";
            guideBtn.addEventListener("click", function () {{
              requestGuide(album.id);
            }});
            actions.appendChild(guideBtn);

            var cmpBtn = document.createElement("button");
            cmpBtn.type = "button";
            var isPicked = selectedCompare.indexOf(album.id) >= 0;
            cmpBtn.textContent = isPicked ? "已选对比" : "加入对比";
            if (isPicked) {{
              cmpBtn.className = "active";
            }}
            cmpBtn.addEventListener("click", function () {{
              toggleCompareId(album.id);
            }});
            actions.appendChild(cmpBtn);

            item.appendChild(actions);
            list.appendChild(item);
          }});
          status.textContent = "馆藏 " + albums.length + " 张专辑";
        }}

        function renderFiltered() {{
          if (allAlbums === null) return;
          var q = (searchInput.value || "").trim().toLowerCase();
          var filtered = allAlbums.filter(function (alb) {{
            if (activeGenre !== "all" && alb.genre !== activeGenre) {{
              return false;
            }}
            if (!q) {{
              return true;
            }}
            var hay = (alb.title + " " + alb.artist + " " + alb.genre).toLowerCase();
            if (hay.indexOf(q) >= 0) {{
              return true;
            }}
            for (var i = 0; i < alb.tracks.length; i += 1) {{
              if ((alb.tracks[i].title || "").toLowerCase().indexOf(q) >= 0) {{
                return true;
              }}
            }}
            return false;
          }});
          renderAlbums(filtered);
        }}

        function renderPlans() {{
          clearNode(curatePlans);
          lastDualPlans.forEach(function (plan, pIdx) {{
            var card = document.createElement("div");
            card.className = "plan-card";
            var h = document.createElement("h3");
            h.textContent = plan.name + " (" + plan.duration_label + ")";
            var sub = document.createElement("div");
            sub.className = "muted";
            sub.textContent = plan.subtitle;
            card.appendChild(h);
            card.appendChild(sub);

            (plan.units || []).forEach(function (unit, uIdx) {{
              var row = document.createElement("div");
              row.className = "unit-row";
              var info = document.createElement("div");
              info.textContent = unit.title + " — " + unit.artist + " (" + unit.duration_label + ")";
              var btns = document.createElement("div");
              btns.className = "unit-actions";

              var playBtn = document.createElement("button");
              playBtn.type = "button";
              playBtn.textContent = "播放";
              playBtn.addEventListener("click", function () {{
                requestPlayback(unit.id, playBtn);
              }});

              var swapBtn = document.createElement("button");
              swapBtn.type = "button";
              swapBtn.textContent = "换一首";
              swapBtn.addEventListener("click", function () {{
                swapUnit(pIdx, uIdx);
              }});

              btns.appendChild(playBtn);
              btns.appendChild(swapBtn);
              row.appendChild(info);
              row.appendChild(btns);
              card.appendChild(row);
            }});
            curatePlans.appendChild(card);
          }});
        }}

        function swapUnit(planIndex, unitIndex) {{
          var plan = lastDualPlans[planIndex];
          if (!plan || !plan.units || !plan.units[unitIndex]) {{
            return;
          }}
          var currentIds = plan.units.map(function (u) {{ return u.id; }});
          var replaceId = plan.units[unitIndex].id;
          fetch("./api/ai/swap-unit", {{
            method: "POST",
            headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body: JSON.stringify({{ current_ids: currentIds, replace_id: replaceId, genre: activeGenre }})
          }})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              if (data && data.unit) {{
                plan.units[unitIndex] = data.unit;
                renderPlans();
              }}
            }})
            .catch(function () {{
              curateNote.textContent = "暂无更多可替换馆藏。";
            }});
        }}

        Array.prototype.forEach.call(document.querySelectorAll(".genre-btn"), function (btn) {{
          btn.addEventListener("click", function () {{
            activeGenre = btn.getAttribute("data-genre") || "all";
            Array.prototype.forEach.call(document.querySelectorAll(".genre-btn"), function (b) {{
              b.classList.remove("active");
            }});
            btn.classList.add("active");
            renderFiltered();
          }});
        }});

        resetFilter.addEventListener("click", function () {{
          searchInput.value = "";
          document.querySelector('.genre-btn[data-genre="all"]').click();
          searchInput.focus();
        }});
        searchInput.addEventListener("input", renderFiltered);

        document.querySelector("#toggle-curate").addEventListener("click", function () {{
          curatePanel.classList.toggle("hidden");
        }});

        document.querySelector("#curate-go").addEventListener("click", function () {{
          var mood = (document.querySelector("#curate-mood").value || "").trim();
          var mins = parseInt(document.querySelector("#curate-minutes").value, 10) || 60;
          curateNote.textContent = "正在生成双方案…";
          fetch("./api/ai/curate-dual", {{
            method: "POST",
            headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body: JSON.stringify({{ mood: mood, minutes: mins, genre: activeGenre }})
          }})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              lastDualPlans = (data && data.plans) || [];
              curateNote.textContent = (data && data.note) || "";
              renderPlans();
            }})
            .catch(function () {{
              curateNote.textContent = "排单生成失败。";
            }});
        }});

        compareBtn.addEventListener("click", function () {{
          if (selectedCompare.length < 2) {{
            return;
          }}
          comparePanel.classList.remove("hidden");
          compareVerdict.textContent = "正在整理版本对比…";
          fetch("./api/ai/compare-card", {{
            method: "POST",
            headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body: JSON.stringify({{ album_ids: selectedCompare }})
          }})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              clearNode(compareCols);
              ((data && data.items) || []).forEach(function (it) {{
                var col = document.createElement("div");
                col.className = "compare-col";
                var t = document.createElement("strong");
                t.textContent = it.title;
                var meta = document.createElement("div");
                meta.className = "muted";
                meta.textContent = it.artist + " · " + (it.year || "年份未知");
                var spec = document.createElement("div");
                spec.textContent = it.track_count + " 轨 · " + it.duration_label;
                col.appendChild(t);
                col.appendChild(meta);
                col.appendChild(spec);
                compareCols.appendChild(col);
              }});
              compareVerdict.textContent = (data && data.verdict) || "";
            }})
            .catch(function () {{
              compareVerdict.textContent = "对比生成失败。";
            }});
        }});

        document.querySelector("#clear-compare").addEventListener("click", function () {{
          selectedCompare = [];
          comparePanel.classList.add("hidden");
          updateCompareButton();
          renderFiltered();
        }});

        document.querySelector("#close-guide").addEventListener("click", function () {{
          guideRequest++;
          guidePanel.classList.add("hidden");
        }});

        fetch("./api/catalogue", {{
          headers: authenticatedHeaders({{ "Accept": "application/json" }})
        }})
          .then(function (response) {{
            if (!response.ok) {{
              throw new Error("catalogue failed");
            }}
            return response.json();
          }})
          .then(function (payload) {{
            allAlbums = (payload && payload.albums) || [];
            renderFiltered();
            loadAvailability();
            updateStatusPolling();
            pollHallStatus();
          }})
          .catch(function () {{
            clearNode(list);
            status.textContent = "馆藏暂不可用。";
          }});
      }}());
    </script>
  </body>
</html>
"""


def create_hall_router(
    catalogue_path: Path,
    play_album: Callable[[str, str], bool],
    *,
    config: Config | None = None,
    settings_mgr: object | None = None,
    availability_checker: Callable[..., object] | None = None,
    user_state_path: Path | None = None,
    play_release: Callable[[_Album, str], bool] | None = None,
    classical_guide_for_album: Callable[[_Album], dict] | None = None,
    playback_status: Callable[[], list] | None = None,
    play_from: Callable[[_Album, str, int], bool] | None = None,
) -> APIRouter:
    """Create the optional concert-hall API and native HTML view."""

    albums = _load_catalogue(catalogue_path)
    albums_by_id = {album.album_id: album for album in albums}
    availability = _AvailabilityCache(play_album, availability_checker)
    if user_state_path is None and config is not None:
        state_dir = getattr(config, "state_dir", None)
        if state_dir:
            user_state_path = Path(state_dir) / "hall-user-state.json"
    user_state = _HallUserState(user_state_path)
    router = APIRouter(prefix="/hall-app")

    @router.get("/", response_class=HTMLResponse)
    def hall_index() -> HTMLResponse:
        local_audio = bool(config and config.music_root and any(
            track.relative_path for album in albums for track in album.tracks
        ))
        return HTMLResponse(_render_index(classical_guide_for_album is not None, local_audio))

    @router.get("/api/catalogue")
    def get_catalogue(
        include_availability: bool = False,
        with_availability: bool = False,
        zone_id: str = "",
    ) -> dict[str, object]:
        public_albums = [album.as_public_dict() for album in albums]
        if include_availability or with_availability:
            for public in public_albums:
                album = albums_by_id[public["id"]]
                ok, reason, cached = availability.check(album, zone_id)
                public.update({"available": ok, "availability_reason": reason, "availability_cached": cached})
        return {"albums": public_albums}

    @router.get("/api/availability")
    def get_availability(
        album_ids: str = "",
        album_id: str = "",
        zone_id: str = "",
    ) -> dict[str, object]:
        raw_ids = [part.strip() for part in (album_ids or "").split(",") if part.strip()]
        if album_id.strip():
            raw_ids.append(album_id.strip())
        wanted = []
        seen: set[str] = set()
        for aid in raw_ids or [album.album_id for album in albums]:
            if aid in seen or aid not in albums_by_id:
                continue
            seen.add(aid)
            wanted.append(aid)
        rows = []
        for aid in wanted:
            ok, reason, cached = availability.check(albums_by_id[aid], zone_id)
            rows.append(
                {
                    "id": aid,
                    "available": ok,
                    "cached": cached,
                    "reason": reason,
                }
            )
        return {"albums": rows}

    @router.get("/api/status")
    def get_status() -> dict[str, object]:
        status = {"ok": True, "availability_cached": availability.cached_count()}
        if playback_status:
            status["zones"] = playback_status()
        return status

    @router.get("/api/audio/{index}")
    def local_audio(index: int, album_id: str):
        album = albums_by_id.get(album_id)
        root = config.music_root if config else None
        if root and album and 0 <= index < len(album.tracks):
            relative = album.tracks[index].relative_path
            root = root.resolve()
            path = root / relative
            if (relative and path.suffix.lower() in _AUDIO_EXTS and path.resolve() == path
                    and path.is_relative_to(root) and path.is_file()):
                return FileResponse(path)
        raise HTTPException(404, "Recording unavailable")

    @router.post("/api/play")
    def play(request: _PlayRequest) -> dict[str, bool]:
        if request.album_id not in albums_by_id:
            raise HTTPException(status_code=404, detail="Unknown album")
        album = albums_by_id[request.album_id]
        if request.start is not None:
            if request.start >= len(album.tracks) or play_from is None:
                raise HTTPException(422, "Track unavailable")
            ok = bool(play_from(album, request.zone_id, request.start))
        elif play_release is None:
            ok = bool(play_album(request.album_id, request.zone_id))
        else:
            ok = bool(play_release(albums_by_id[request.album_id], request.zone_id))
        availability.record_playback(request.album_id, request.zone_id, ok)
        return {"ok": ok}

    @router.post("/api/ai/guide")
    def guide(request: _GuideRequest) -> dict[str, object]:
        album = albums_by_id.get(request.album_id)
        if album is None:
            raise HTTPException(status_code=404, detail="Unknown album")
        return _build_guide(
            album,
            question=request.question,
            config=config,
            settings_mgr=settings_mgr,
        )

    if classical_guide_for_album is not None:

        @router.get("/api/classical-guide")
        def classical_guide(album_id: str = "") -> dict[str, object]:
            album = albums_by_id.get(album_id)
            if album is None:
                raise HTTPException(status_code=404, detail="Unknown album")
            try:
                payload = classical_guide_for_album(album)
            except Exception:
                return {"matched": False}
            if not isinstance(payload, Mapping):
                return {"matched": False}
            matched = bool(payload.get("matched"))
            if not matched:
                return {"matched": False}
            guide_id = payload.get("guide_id")
            guide = payload.get("guide")
            if not isinstance(guide_id, str) or not guide_id.strip() or not isinstance(guide, Mapping):
                return {"matched": False}
            return {
                "matched": True,
                "guide_id": guide_id,
                "guide": dict(guide),
            }

    @router.get("/api/user-state")
    def get_user_state() -> dict[str, object]:
        return user_state.snapshot()

    @router.post("/api/user-state")
    def update_user_state(payload: dict[str, Any]) -> dict[str, object]:
        action = str(payload.get("action") or "")
        try:
            if action == "update_preferences":
                preferences = payload.get("preferences")
                if not isinstance(preferences, dict):
                    raise HTTPException(status_code=400, detail="Invalid preferences")
                return user_state.update_preferences(preferences)
            if action == "save_plan":
                plan = payload.get("plan")
                if not isinstance(plan, dict) or not str(plan.get("id") or ""):
                    raise HTTPException(status_code=400, detail="Invalid plan")
                return user_state.save_plan(plan)
            if action == "delete_plan":
                return user_state.delete_plan(str(payload.get("plan_id") or ""))
        except HTTPException:
            raise
        except OSError:
            raise HTTPException(status_code=500, detail="Unable to persist Hall state")
        raise HTTPException(status_code=400, detail="Unknown user-state action")

    @router.post("/api/ai/compare-card")
    def compare_card(request: _CompareRequest) -> dict[str, object]:
        selected = [albums_by_id[aid] for aid in request.album_ids if aid in albums_by_id]
        if len(selected) < 2:
            raise HTTPException(status_code=400, detail="Select at least two known albums")
        return _build_compare_summary(selected, config=config, settings_mgr=settings_mgr)

    @router.post("/api/ai/curate-dual")
    def curate_dual(request: _CurateDualRequest) -> dict[str, object]:
        return _build_dual_plans(
            albums,
            mood=request.mood,
            minutes=request.minutes,
            genre=request.genre,
            config=config,
            settings_mgr=settings_mgr,
        )

    @router.post("/api/ai/swap-unit")
    def swap_unit(request: _SwapUnitRequest) -> dict[str, object]:
        excluded = set(request.current_ids)
        excluded.add(request.replace_id)
        candidates = [
            a
            for a in albums
            if a.album_id not in excluded
            and (request.genre == "all" or a.genre.lower() == request.genre.lower())
        ]
        if not candidates:
            raise HTTPException(status_code=404, detail="No replacement album available")
        pick = candidates[0]
        return {
            "ok": True,
            "unit": {
                "id": pick.album_id,
                "title": pick.title,
                "artist": pick.artist,
                "genre": pick.genre,
                "year": pick.year,
                "duration_label": _format_mmss(pick.total_seconds),
                "track_count": len(pick.tracks),
            },
        }

    return router
