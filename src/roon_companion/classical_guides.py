"""Read user-supplied classical listening guides without modifying the store."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import unicodedata
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _key(value):
    return unicodedata.normalize("NFC", _text(value).replace("\\", "/")).casefold()


def _relative_path(value):
    raw = _text(value).replace("\\", "/")
    path = PurePosixPath(raw)
    return raw if path.parts and not path.is_absolute() and ".." not in path.parts and ":" not in raw else ""


def _fields(value, *keys):
    return {key: _text(value.get(key)) for key in keys if _text(value.get(key))} if isinstance(value, dict) else {}


def _objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _substantive(text):
    return text and not re.fullmatch(
        r"(?:暂无(?:导聆|评论|资料)|no (?:review|guide|notes)(?: available)?|"
        r"(?:recorded |录于)?\d{4}(?:[./-]\d{1,2}){0,2}年?)[.。…]*", text, re.I,
    )


def _items(value):
    for item in _objects(value):
        out = _fields(item, "label", "summary", "text", "collection", "track_id")
        for field in ("summary", "text"):
            if not _substantive(out.get(field)):
                out.pop(field, None)
        if not out:
            continue
        sources = [_fields(s, "title", "book_title", "author", "critic", "printed", "url")
                   for s in _objects(item.get("sources"))]
        if sources:
            out["sources"] = [source for source in sources if source]
        yield out


def _number(value):
    try:
        n = float(value or 0)
        return n if math.isfinite(n) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _unique(values):
    hits = set(values)
    return next(iter(hits)) if len(hits) == 1 else ""


def _section_items(guide, kind):
    return [item for section in guide.get("sections", []) if section.get("kind") == kind
            for item in section.get("items", [])]


class ClassicalGuideStore:
    def __init__(self, path: Path | None, music_root: Path | None = None):
        self.path = path
        self.music_root = music_root
        self._path_lock = threading.Lock()
        self._path_mtime = 0
        self._paths = {}
        self._tracks_with_paths = set()

    def get_store_mtime_ns(self) -> int:
        try:
            return self.path.stat().st_mtime_ns if self.path and self.path.is_file() else 0
        except OSError:
            return 0

    @contextmanager
    def _read(self):
        con = None
        if self.get_store_mtime_ns():
            try:
                con = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.25)
                con.row_factory = sqlite3.Row
            except (OSError, sqlite3.Error):
                pass
        if con is None:
            yield None
        else:
            with closing(con):
                yield con

    @staticmethod
    def _table(con, name):
        return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    @staticmethod
    def _alias(con, key):
        return {str(r[0]) for r in con.execute("SELECT DISTINCT id FROM aliases WHERE key=? LIMIT 2", (key,))}

    @staticmethod
    def _track_id(con, guide_id):
        if con.execute("SELECT 1 FROM tracks WHERE id=?", (guide_id,)).fetchone():
            return guide_id
        return _unique(ClassicalGuideStore._alias(con, guide_id))

    def _path_index(self, con):
        mtime = self.get_store_mtime_ns()
        with self._path_lock:
            if mtime != self._path_mtime:
                paths = defaultdict(set)
                for key, track_id in con.execute("SELECT key, id FROM aliases WHERE key LIKE 'path:%'"):
                    paths[_key(key[5:])].add(str(track_id))
                if self._table(con, "file_manifest"):
                    for path, track_id in con.execute("SELECT relative_path, track_id FROM file_manifest WHERE track_id IS NOT NULL"):
                        if path := _relative_path(path):
                            paths[_key(path)].add(str(track_id))
                self._paths = paths
                self._tracks_with_paths = set().union(*paths.values()) if paths else set()
                self._path_mtime = mtime
            return self._paths

    def _path_hits(self, con, path):
        index = self._path_index(con)
        hits = set(index.get(_key(path), ()))
        if self.music_root:
            root = _key(str(self.music_root.absolute())).rstrip("/") + "/"
            if _key(path).startswith(root):
                hits.update(index.get(_key(path)[len(root):], ()))
        return hits

    def _resolve(self, con, *, nas_id=None, release_track_id="", path="", track_id=""):
        supplied = []
        if track_id:
            supplied.append({self._track_id(con, track_id)} - {""})
        if nas_id:
            supplied.append(self._alias(con, f"nas-{nas_id}"))
        if release_track_id:
            supplied.append(self._alias(con, release_track_id))
        if path:
            supplied.append(self._path_hits(con, path))
        if not supplied or any(len(hits) != 1 for hits in supplied):
            return ""
        hit = _unique(hit for hits in supplied for hit in hits)
        return hit if hit and con.execute("SELECT 1 FROM tracks WHERE id=?", (hit,)).fetchone() else ""

    def resolve_guide_id(self, *, nas_id=None, release_track_id="", path="", track_id="") -> str:
        try:
            with self._read() as con:
                return self._resolve(con, nas_id=nas_id, release_track_id=release_track_id,
                                     path=path, track_id=track_id) if con else ""
        except sqlite3.Error:
            return ""

    def resolve_local_guide_id(self, nas_id: int, path: str) -> str:
        """The indexed path must agree with the alias when both identify a recording."""
        return self.bind_local_tracks([{"id": nas_id, "path": path}]).get(nas_id, "")

    def _payload(self, con, track_id, raw=None, comparisons=True):
        if raw is None:
            row = con.execute("SELECT base FROM tracks WHERE id=?", (track_id,)).fetchone()
            if not row:
                return None
            raw = row[0]
        base = json.loads(raw)
        if not isinstance(base, dict):
            return None
        guide = {
            "track": _fields(base.get("track"), "movement", "subtitle", "identity"),
            "work": _fields(base.get("work"), "title", "composer"),
            "current_recording_review": bool(base.get("current_recording_review")),
            "matched_work": bool(base.get("matched_work")),
            "matched_movement": bool(base.get("matched_movement")),
            "sections": [
                dict(_fields(section, "kind", "title"), items=list(_items(section.get("items"))),
                     extension=list(_items(section.get("extension"))))
                for section in _objects(base.get("sections"))
            ],
        }
        if comparisons:
            self._compare_recordings(con, track_id, base, guide)
        return guide

    def _compare_recordings(self, con, track_id, base, guide):
        sections = guide["sections"]
        section = next((s for s in sections if s.get("kind") == "recommendations"), None)
        entries = list(section["items"]) if section else []
        if self._table(con, "comparisons"):
            row = con.execute("SELECT payload FROM comparisons WHERE id=?", (track_id,)).fetchone()
            if row:
                try:
                    entries.extend(_items(json.loads(row[0])))
                except (TypeError, ValueError):
                    pass

        def work_key(data):
            work = data.get("work") or {}
            identifier = work.get("id") or data.get("work_id")
            if identifier:
                return ("id", str(identifier))
            if _text(work.get("title")) and _text(work.get("composer")):
                return (_key(work["composer"]), _key(work["title"]))
            return None

        def recording(data, details):
            return _key(details.get("isrc") or data.get("isrc") or (data.get("track") or {}).get("isrc"))

        current_work = work_key(base)
        movement = _key(guide["track"].get("movement"))
        # Look up peers by work, never by a common tempo marking alone.
        if current_work and movement:
            if current_work[0] == "id":
                condition = "CAST(coalesce(json_extract(base,'$.work.id'), json_extract(base,'$.work_id')) AS TEXT)=?"
                params = (current_work[1],)
            else:
                condition = "lower(json_extract(base,'$.work.title'))=?"
                params = (current_work[1],)
            for row in con.execute(
                f"SELECT id FROM tracks WHERE json_valid(base) AND {condition} AND id<>? ORDER BY id LIMIT 120",
                (*params, track_id),
            ):
                entries.append({"track_id": row[0]})
        if not entries:
            return
        columns = {col[1] for col in con.execute("PRAGMA table_info(tracks)")}
        fields = "base, details" if "details" in columns else "base, NULL"

        def read(key):
            row = con.execute(f"SELECT {fields} FROM tracks WHERE id=?", (key,)).fetchone()
            if row:
                try:
                    data, details = json.loads(row[0]), json.loads(row[1] or "{}")
                    if isinstance(data, dict) and isinstance(details, dict):
                        return data, details
                except (TypeError, ValueError):
                    pass
            return {}, {}

        _, details = read(track_id)
        codes = {recording(base, details)}
        seen = {track_id}
        cards = []
        for entry in entries:
            other = entry.get("track_id")
            if not other or other in seen:
                continue
            seen.add(other)
            data, details = read(other)
            if not data or not current_work or work_key(data) != current_work:
                continue
            track = _fields(data.get("track"), "movement", "subtitle", "identity")
            if not movement or _key(track.get("movement")) != movement:
                continue
            code = recording(data, details)
            if code and code in codes:
                continue
            codes.add(code)
            if not entry.get("label"):
                credit = _text(details.get("performer")) or track.get("subtitle") or track.get("identity")
                if not credit:
                    continue
                year = str(details.get("year") or "")
                entry["label"] = " · ".join(filter(None, (credit, _text(details.get("orchestra")),
                                                         year if year.isdecimal() else "")))
                duration = int(_number(details.get("duration_sec") or details.get("duration")))
                if duration:
                    entry["summary"] = f"{track['movement']} · {duration // 60}:{duration % 60:02d}"
                if con.execute("SELECT 1 FROM aliases WHERE id=? AND (key LIKE 'nas-%' OR key LIKE 'path:%')",
                               (other,)).fetchone():
                    entry["collection"] = "Playable"
            cards.append(entry)
            if len(cards) == 6:
                break
        if section:
            section["items"] = cards
        elif cards:
            sections.append({"kind": "recommendations", "items": cards, "extension": []})

    def load_active_guide_payload(self, guide_id: str) -> dict | None:
        if not guide_id:
            return None
        try:
            with self._read() as con:
                track_id = self._track_id(con, guide_id) if con else ""
                return self._payload(con, track_id) if track_id else None
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return None

    def lookup_cue_for_nas_id(self, nas_id: int, *, guide_id: str = "") -> dict | None:
        try:
            with self._read() as con:
                if not con:
                    return None
                guide_id = guide_id or self._resolve(con, nas_id=nas_id)
                guide = self._payload(con, guide_id, comparisons=False) if guide_id else None
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return None
        if not guide:
            return None
        has_review = guide["current_recording_review"]
        kinds = ("recording", "listening", "work") if has_review else ("listening", "work")
        for kind in kinds:
            items = [i for i in _section_items(guide, kind) if i.get("text")]
            if items:
                item = next((i for i in items if i.get("sources")), items[0])
                cue = re.split(r"(?<=[。！？])|(?<=[.!?])\s+", item["text"])[0]
                cue = (cue[:137].rstrip() + "…") if len(cue) > 138 else cue
                source = next((s.get("title") or s.get("book_title") for s in item.get("sources", [])
                               if s.get("title") or s.get("book_title")), "")
                return {"guide_id": guide_id, "cue": cue, "source_label": source or "古典导聆",
                        "has_review": has_review, "work_title": guide["work"].get("title", ""),
                        "composer": guide["work"].get("composer", "")}
        return None

    def lookup_playable_meta(self, guide_id: str) -> dict | None:
        try:
            with self._read() as con:
                track_id = self._track_id(con, guide_id) if con and guide_id else ""
                if not track_id:
                    return None
                row = con.execute("SELECT album_id, disc, track, details, base FROM tracks WHERE id=?", (track_id,)).fetchone()
                if not row:
                    return None
                details = json.loads(row["details"] or "{}")
                base = json.loads(row["base"] or "{}")
                aliases = [a[0] for a in con.execute("SELECT key FROM aliases WHERE id=?", (track_id,))]
                manifest = []
                if self._table(con, "file_manifest"):
                    manifest = [r[0] for r in con.execute("SELECT relative_path FROM file_manifest WHERE track_id=?", (track_id,))]
                keys = {}
                if self._table(con, "track_keys"):
                    found = con.execute("SELECT nas_id, release_track_id, path, local_relative_path FROM track_keys WHERE id=? LIMIT 2", (track_id,)).fetchall()
                    if len(found) == 1:
                        keys = dict(found[0])
                if len(set(manifest)) > 1:
                    return None
                path = _relative_path(_unique(manifest) or keys.get("local_relative_path") or details.get("path"))
                if not path:
                    path = _relative_path(_unique(a[5:] for a in aliases if a.startswith("path:")))
                if path and self._path_hits(con, path) - {track_id}:
                    return None
                nas = {int(a[4:]) for a in aliases if a.startswith("nas-") and a[4:].isdigit()
                       and self._alias(con, a) == {track_id}}
                if keys.get("nas_id") and self._alias(con, f"nas-{keys['nas_id']}") == {track_id}:
                    nas.add(int(keys["nas_id"]))
                release = keys.get("release_track_id") or _unique(
                    a for a in aliases if re.fullmatch(r"[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}", a, re.I))
                if release and self._alias(con, release) != {track_id}:
                    release = ""
                track = _fields(base.get("track"), "movement", "subtitle")
                return {
                    "guide_id": track_id, "album_id": row["album_id"], "disc": int(row["disc"] or 0),
                    "track": int(row["track"] or 0), "nas_id": _unique(nas) or None, "release_track_id": release,
                    "relative_path": path, "path": path,
                    "title": _text(details.get("title")) or track.get("movement", ""),
                    "work_title": _fields(base.get("work"), "title").get("title", ""),
                    "subtitle": track.get("subtitle", ""), "performer": _text(details.get("performer")),
                }
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return None

    def lookup_album_guides(self, guide_ids) -> dict[str, dict]:
        ids = tuple(dict.fromkeys(guide_id for guide_id in guide_ids if guide_id))
        results = {}
        if not ids:
            return results
        try:
            with self._read() as con:
                if con:
                    for offset in range(0, len(ids), 400):
                        batch = ids[offset:offset + 400]
                        markers = ",".join("?" for _ in batch)
                        for track_id, base in con.execute(f"SELECT id, base FROM tracks WHERE id IN ({markers})", batch):
                            guide = self._payload(con, track_id, base, comparisons=False)
                            if guide:
                                results[track_id] = {
                                    "guide_id": track_id,
                                    "has_review": guide["current_recording_review"],
                                    "has_work_evidence": guide["matched_work"] or guide["matched_movement"],
                                }
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return {}
        return results

    def bind_local_tracks(self, rows) -> dict[int, str]:
        try:
            with self._read() as con:
                if not con:
                    return {}
                bound = {}
                for row in rows:
                    hits = self._path_hits(con, row["path"])
                    aliases = self._alias(con, f"nas-{row['id']}")
                    if not hits:
                        hits = aliases - self._tracks_with_paths
                    if len(hits) == 1 and (not aliases or aliases == hits):
                        bound[row["id"]] = _unique(hits)
                return bound
        except sqlite3.Error:
            return {}

    def disambiguate_candidate_nas_ids(self, nas_ids, *, artist="", title="", album="", length=0.0,
                                       guide_ids=None) -> tuple[int | None, bool]:
        ids = tuple(dict.fromkeys(nas_ids))
        if len(ids) <= 1:
            return (ids[0], True) if ids else (None, False)
        context = _key(f"{title} {album} {artist}")
        performer = _key(artist)
        years = set(re.findall(r"\b(?:19|20)\d{2}\b", context))
        disc = re.search(r"\b(?:cd|disc)\s*0*(\d+)\b|^\s*0*(\d+)-\d+", context)
        disc_no = int(disc[1] or disc[2]) if disc else 0
        scores = []
        try:
            with self._read() as con:
                if not con:
                    return None, False
                for nid in ids:
                    gid = guide_ids.get(nid, "") if guide_ids is not None else _unique(self._alias(con, f"nas-{nid}"))
                    row = con.execute("SELECT disc, details, base FROM tracks WHERE id=?", (gid,)).fetchone()
                    if not row:
                        return None, False
                    details, base = json.loads(row["details"] or "{}"), json.loads(row["base"] or "{}")
                    track = _fields(base.get("track"), "subtitle", "identity")
                    credits = [_key(details.get(k)) for k in ("performer", "orchestra")]
                    credits += [_key(track.get("subtitle")), _key(track.get("identity"))]
                    credit_match = any(len(c) >= 4 and performer and
                                       (c in performer or (len(performer) >= 4 and performer in c)) for c in credits)
                    year_match = bool(years & set(re.findall(r"\b(?:19|20)\d{2}\b", " ".join(credits) + " " + str(details.get("year") or ""))))
                    duration = _number(details.get("duration") or details.get("duration_sec") or details.get("local_duration_seconds"))
                    distance = abs(duration - length) if duration > 0 and length > 0 else 0
                    duration_score = (40 if distance <= 2.5 else 26 if distance <= 5 else
                                      10 if distance <= 12 else -15 if distance >= 18 else 0)
                    score = 50 * bool(disc_no and disc_no == _number(row["disc"]))
                    score += 35 * credit_match + 25 * year_match
                    score += duration_score if duration > 0 and length > 0 else 0
                    scores.append((score, nid))
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return None, False
        scores.sort(reverse=True)
        return (scores[0][1], True) if scores[0][0] > 0 and scores[0][0] - scores[1][0] > 4 else (None, False)

    def lookup_hall_album_lead(self, tracks: list[dict]) -> dict:
        try:
            with self._read() as con:
                if not con:
                    return {"matched": False}
                best = None
                for track in tracks:
                    gid = self._resolve(con, release_track_id=_text(track.get("release_track_id")),
                                        path=_text(track.get("path") or track.get("local_relative_path")))
                    guide = self._payload(con, gid, comparisons=False) if gid else None
                    if guide:
                        score = 2 if guide["current_recording_review"] else int(guide["matched_work"] or guide["matched_movement"])
                        if not best or score > best[0]:
                            best = (score, gid)
                        if score == 2:
                            break
                if best and (guide := self._payload(con, best[1])):
                    return {"matched": True, "guide_id": best[1], "guide": guide}
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            pass
        return {"matched": False}
