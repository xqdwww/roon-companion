"""Version-checked live lyric selection and editing."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import threading
import time
import unicodedata
from contextlib import closing
from pathlib import Path

import mutagen
import requests
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import ID3, USLT, ID3NoHeaderError
from mutagen.mp4 import MP4

from .ai_client import call_ai
from .file_transactions import edit_library_file, restore_library_file
from .lyrics_db import (
    _index_album_differs,
    _index_title_differs,
    _plain,
    _same_performance,
    audio_identity,
    norm_key,
    parse_lrc,
    strip_track_prefix,
)


class LibraryOffline(RuntimeError):
    def __init__(self):
        super().__init__("The configured music library is offline. Reconnect it and try again.")


class LyricConflict(ValueError):
    pass


def recording_id(track):
    return json.dumps([unicodedata.normalize("NFKC", x).strip().casefold() for x in track],
                      ensure_ascii=False, separators=(",", ":"))


def lyric_hash(lines):
    return hashlib.sha256(json.dumps(lines, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def needs_translation(line):
    text = line.get("text") or ""
    han = len(re.findall(r"[\u3400-\u9fff]", text))
    return not line.get("trans") and (
        bool(re.search(r"[\u3040-\u30ff\uac00-\ud7af]", text))
        or sum(x.isalpha() for x in text) > han * 3
    )


def translate_lines(lines, config):
    words = list(dict.fromkeys(row["text"] for row in lines if needs_translation(row)))
    if len(words) > 400 or sum(map(len, words)) > 30000:
        raise ValueError("Lyrics exceed the translation limit")
    result = {}
    for start in range(0, len(words), 24):
        batch = words[start:start + 24]
        reply = call_ai(
            config, json.dumps(dict(enumerate(batch)), ensure_ascii=False),
            system="Translate each lyric line into Simplified Chinese. Return only a JSON object with the same keys.",
            temperature=0.2, max_tokens=2400, timeout=12,
        )
        if not reply.get("ok"):
            raise RuntimeError("Lyric translation is unavailable")
        try:
            value = json.loads(re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", reply["text"], flags=re.I))
            if set(value) != {str(i) for i in range(len(batch))}:
                raise ValueError
            for i, original in enumerate(batch):
                text = value[str(i)].strip()
                if not re.search(r"[\u3400-\u9fff]", text) or len(text) > 2000 or "\n" in text:
                    raise ValueError
                result[original] = text
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("The translation did not include all lyric lines") from exc
    return [dict(row, trans=result[row["text"]]) if needs_translation(row) else row for row in lines]


def serialize_lyrics(lines):
    output = []
    for row in lines:
        timestamp = ""
        if row.get("t") is not None:
            ticks = round(row["t"] * 100)
            minutes, remainder = divmod(ticks, 6000)
            seconds, fraction = divmod(remainder, 100)
            timestamp = f"[{minutes:02}:{seconds:02}.{fraction:02}]"
        text = row["text"]
        if row.get("trans"):
            text += "（" + row["trans"] + "）"
        output.append(timestamp + text)
    return "\n".join(output)


def write_audio_lyrics(stream, suffix, raw):
    if suffix == ".flac":
        audio = FLAC(stream)
        audio["lyrics"] = [raw]
        audio.save(stream)
        stream.seek(0)
        verified = FLAC(stream)["lyrics"][0]
    elif suffix in {".m4a", ".mp4"}:
        audio = MP4(stream)
        if audio.tags is None:
            audio.add_tags()
        audio.tags["\xa9lyr"] = [raw]
        audio.save(stream)
        stream.seek(0)
        verified = MP4(stream).tags["\xa9lyr"][0]
    else:
        if suffix == ".dsf":
            audio = DSF(stream)
            if audio.tags is None:
                audio.add_tags()
            tags = audio.tags
        else:
            audio = None
            try:
                tags = ID3(stream)
            except ID3NoHeaderError:
                tags = ID3()
        tags.delall("USLT")
        tags.add(USLT(encoding=3, lang="eng", desc="", text=raw))
        (audio if audio is not None else tags).save(stream)
        stream.seek(0)
        checked = DSF(stream).tags if audio is not None else ID3(stream)
        verified = checked.getall("USLT")[0].text
    if verified != raw:
        raise OSError("The embedded lyrics could not be verified")


class LyricEditor:
    def __init__(self, db, state_dir, ai_settings):
        self.db = db
        self.state_dir = state_dir
        self.ai_settings = ai_settings
        self.lock = threading.RLock()
        self.candidates = {}

    def _selection(self, track):
        return self.db.get_setting("lyrics:" + recording_id(track), {}) or {}

    def enrich(self, track, original=None):
        selection = self._selection(track)
        doc = selection.get("document")
        if doc is None:
            doc = original if original is not None else self.db._find_original_lyrics(*track)
        lines = doc.get("lines") or []
        return {
            **doc, "original_hash": lyric_hash(lines) if lines else "",
            "selection_revision": selection.get("revision", 0),
            "corrected": bool(selection.get("corrected")),
            "translated": bool(lines and any(row.get("trans") for row in lines)),
            "can_translate": bool(self.ai_settings().get("enabled") and any(map(needs_translation, lines))),
        }

    def _checked(self, track, revision, original_hash=""):
        current = self.enrich(track)
        if revision != current["selection_revision"] or (
            original_hash and current["original_hash"] != original_hash
        ):
            raise LyricConflict("Lyrics have changed. Refresh and try again.")
        return current

    def _library_root(self):
        if not self.db.music_root:
            return None
        try:
            root = Path(self.db.music_root).resolve()
            if root.is_dir() and any((root / zone).is_dir() for zone in self.db.zones or ["."]):
                return root
        except (OSError, RuntimeError) as exc:
            raise LibraryOffline() from exc
        raise LibraryOffline()

    def _audio_path(self, track):
        root = self._library_root()
        if not root or not all(track):
            return None
        title, artist, album = track
        with self.db._lock, closing(self.db._conn()) as conn:
            found = conn.execute(
                """SELECT path, title, artist, album, norm_album FROM tracks_index
                   WHERE norm_title IN (?, ?) AND norm_artist=? AND norm_album=?""",
                (norm_key(title), norm_key(strip_track_prefix(title)), norm_key(artist), norm_key(album)),
            ).fetchall()
        paths = set()
        for row in found:
            path = root / row["path"]
            if (_index_title_differs(row["title"], title)
                    or _index_album_differs(row["album"], row["norm_album"], album)
                    or not path.is_relative_to(root)
                    or path.suffix.lower() not in {".flac", ".m4a", ".mp4", ".mp3", ".dsf"}):
                continue
            try:
                if path.resolve() != path or not path.is_file():
                    continue
                tagged, credit, release = audio_identity(path)
            except FileNotFoundError:
                continue
            except (mutagen.MutagenError, OSError, ValueError):
                # An unreadable plausible duplicate cannot safely be ruled out.
                return None
            if (norm_key(credit or row["artist"]) == norm_key(artist)
                    and _same_performance(title, album, tagged or row["title"], release or row["album"])):
                paths.add(path)
        self._library_root()
        return next(iter(paths)) if len(paths) == 1 else None

    def search(self, track, title, artist, duration, *, assisted=False):
        self._library_root()
        model = ""
        if assisted:
            reply = call_ai(
                self.ai_settings(), json.dumps({"title": title, "artist": artist}, ensure_ascii=False),
                system='Return only JSON with "title" and "artist" spelling for a lyrics search.',
                max_tokens=150, timeout=8,
            )
            if not reply.get("ok"):
                return {"candidates": [], "needs_ai": False}
            try:
                terms = json.loads(reply["text"])
                title = str(terms.get("title") or title)[:256]
                artist = str(terms.get("artist") or artist)[:256]
                model = reply.get("model") or ""
            except (AttributeError, KeyError, ValueError):
                return {"candidates": [], "needs_ai": False}
        params = {"track_name": title, "artist_name": artist} if artist else {"q": title}
        try:
            response = requests.get("https://lrclib.net/api/search", params=params, timeout=4)
            response.raise_for_status()
            results = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError("Lyric search is temporarily unavailable") from exc
        output = []
        if not isinstance(results, list):
            return {"candidates": [], "needs_ai": False}
        now = time.monotonic()
        with self.lock:
            self.candidates = {k: v for k, v in self.candidates.items() if v[0] > now}
            for row in results[:20]:
                if not isinstance(row, dict):
                    continue
                candidate_title = str(row.get("trackName") or "")
                candidate_artist = str(row.get("artistName") or "")
                if norm_key(candidate_title) != norm_key(title) or (
                    artist and norm_key(candidate_artist) != norm_key(artist)
                ):
                    continue
                if _index_title_differs(candidate_title, track[0]):
                    continue
                seconds = row.get("duration") or 0
                if not isinstance(seconds, (int, float)) or (duration and seconds and abs(seconds - duration) > 10):
                    continue
                raw = row.get("syncedLyrics") or row.get("plainLyrics") or ""
                if not isinstance(raw, str) or len(raw) > 60000:
                    continue
                document = parse_lrc(raw)
                if ((track[1] and norm_key(candidate_artist) != norm_key(track[1]))
                        or not _same_performance(track[0], track[2], candidate_title, row.get("albumName"))):
                    document = _plain(document)
                if not document["lines"]:
                    continue
                key = secrets.token_urlsafe(18)
                candidate = {
                    "id": key, "title": candidate_title, "artist": candidate_artist,
                    "album": str(row.get("albumName") or ""), "duration": seconds,
                    "synced": document["synced"], "source": "LRCLIB",
                }
                preview = {**document, "source": "LRCLIB", "preview_hash": lyric_hash(document["lines"])}
                self.candidates[key] = (now + 600, recording_id(track), preview)
                output.append(candidate)
            while len(self.candidates) > 300:
                self.candidates.pop(next(iter(self.candidates)))
        return {"candidates": output, "needs_ai": not output and bool(self.ai_settings().get("enabled")),
                "model": model, "storage_target": "file" if self._audio_path(track) else "companion"}

    def preview(self, candidate, track=None):
        with self.lock:
            entry = self.candidates.get(candidate)
            if not entry or entry[0] <= time.monotonic():
                raise ValueError("The lyric candidate has expired. Search again.")
            if track is not None and entry[1] != recording_id(track):
                raise LyricConflict("The lyric candidate belongs to another recording")
            return entry[2]

    def _save(self, track, current, doc, *, corrected, publish=False):
        previous = self._selection(track)
        operation = None
        target = self._audio_path(track) if publish else None
        if publish and target:
            raw = serialize_lyrics(doc["lines"])
            operation = edit_library_file(
                self.db.music_root, self.state_dir, target,
                lambda stage: write_audio_lyrics(stage, target.suffix.lower(), raw),
            )
        state = {**previous, "revision": current["selection_revision"] + 1,
                 "document": doc, "corrected": corrected}
        if operation:
            state["operation"] = operation
            state.setdefault("original_operation", operation)
        try:
            self.db.set_setting("lyrics:" + recording_id(track), state)
        except Exception:
            if operation:
                restore_library_file(self.db.music_root, self.state_dir, target, operation)
            raise
        return {**self.enrich(track), "storage_target": "file" if operation else "companion"}

    def correct(self, track, revision, candidate, preview_hash, expected_storage):
        with self.lock:
            self._library_root()
            current = self._checked(track, revision)
            preview = self.preview(candidate, track)
            target = "file" if self._audio_path(track) else "companion"
            if preview_hash != preview["preview_hash"] or expected_storage not in {"", target}:
                raise LyricConflict("Lyrics or storage changed. Preview again.")
            doc = {key: preview[key] for key in ("lines", "synced", "source")}
            return self._save(track, current, doc, corrected=True, publish=target == "file")

    def timing(self, track, revision, original_hash, offset_ms):
        with self.lock:
            self._library_root()
            current = self._checked(track, revision, original_hash)
            if not current["synced"] or not current["lines"]:
                raise ValueError("Timing requires synchronized lyrics")
            lines = [dict(row, t=round(max(0, row["t"] + offset_ms / 1000), 2)) for row in current["lines"]]
            if any(a["t"] != b["t"] and x["t"] == y["t"]
                   for a, b, x, y in zip(current["lines"], current["lines"][1:], lines, lines[1:])):
                raise ValueError("This offset would merge consecutive lyric lines")
            doc = {"lines": lines, "synced": True, "source": current.get("source")}
            return self._save(track, current, doc, corrected=True, publish=True)

    def translate(self, track, revision, original_hash):
        current = self._checked(track, revision, original_hash)
        if not current["can_translate"]:
            return current
        lines = translate_lines(current["lines"], self.ai_settings())
        with self.lock:
            self._checked(track, revision, current["original_hash"])
            doc = {"lines": lines, "synced": current["synced"], "source": current.get("source")}
            return self._save(track, current, doc, corrected=True)

    def restore(self, track, revision):
        with self.lock:
            selection = self._selection(track)
            operation = selection.get("operation")
            target = self._audio_path(track) if operation else None
            current = self._checked(track, revision)
            restored = None
            if operation:
                if not target:
                    raise LyricConflict("The original audio file is unavailable")
                original_job = Path(self.state_dir) / "file_transactions" / selection["original_operation"]
                newest_job = Path(self.state_dir) / "file_transactions" / operation
                original = original_job / "original"
                latest = json.loads((newest_job / "transaction.json").read_text(encoding="utf-8"))
                before = json.loads((original_job / "transaction.json").read_text(encoding="utf-8"))["before"]

                def restore_original(stage):
                    with original.open("rb") as source:
                        if hashlib.file_digest(source, "sha256").hexdigest() != before:
                            raise LyricConflict("Could not verify the original lyric backup")
                        source.seek(0)
                        stage.truncate(0)
                        shutil.copyfileobj(source, stage)

                restored = edit_library_file(
                    self.db.music_root, self.state_dir, target, restore_original, expected=latest["after"],
                )
            try:
                self.db.clear_recording_lyrics_cache(*track)
                self.db.set_setting("lyrics:" + recording_id(track), {"revision": current["selection_revision"] + 1})
            except Exception:
                if restored:
                    restore_library_file(self.db.music_root, self.state_dir, target, restored)
                raise
            return self.enrich(track)
