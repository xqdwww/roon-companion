import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import mutagen
import requests
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

ZONES: list[str] = []
SINGLE_ALBUMS = {"单曲", "雜錦單曲", "杂锦单曲", "單曲", "Singles"}
AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".dsf", ".wav", ".alac", ".aac", ".ogg", ".wma", ".mp4"}

CORRUPT_LYR_RE = re.compile(
    r"<\?xml|<result\b|errcode=|errmsg=|<html\b|<!doctype|404\s+not\s+found|502\s+bad\s+gateway|"
    r"search\s+id\s+or\s+code\s+error|暂?无歌词|没有找到歌词|找不到歌词",
    re.I,
)
AD_LINE_RE = re.compile(r"\[Add by Kebot\.me\]|kebot\.me|www\.lrcgc\.com", re.I)

T2S = str.maketrans(
    "遊誡紅來紀兒羅愛見螢書風雲闇樹輝時蹟跡頂開門見山實國聲語體遠靜夢變癡黎廣東歲輕無勝親會還離點線音樂專萬廣與為從過誰舊遇追憶傷聽這鏗鏘讓姊陽輩戀沒薔發藍淚農徹永遠將靈齡膽豐",
    "游诫红来纪儿罗爱见萤书风云暗树辉时迹迹顶开门见山实国声语体远静梦变痴黎广东岁轻无胜亲会还离点线音乐专万广与为从过谁旧遇追忆伤听这铿锵让姐阳辈恋没蔷发蓝泪农彻永远将灵龄胆丰",
)

def norm_key(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s or "").lower()).translate(T2S)
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|（[^）]*）|【[^】]*】", "", s)
    return re.sub(r"[\W_]+", "", s)


def strip_track_prefix(title: str) -> str:
    """Strip Roon browse track-number prefix ('1. ', '1-2 ', '2-04. ') without mangling numeric titles ('21 Guns')."""
    s = str(title or "").strip()
    cleaned = re.sub(r"^\s*(?:[A-Za-z]\d{1,3}[.)-]?|\d{1,2}\s*-\s*\d{1,3}\.?|\d{1,3}\.)\s+", "", s).strip()
    return cleaned or s


_VERSION_CHARS = str.maketrans("館現場錄麥陳製粵單帶臺灣華樂會闊聲", "馆现场录麦陈制粤单带台湾华乐会阔声")
_LIVE = re.compile(r"\b(?:live|concert|unplugged)\b|现场|演唱会|音乐会|巡演|拉阔|武道馆")
_VERSION = re.compile(r"\b(?:studio|acoustic|demo|remix|mix|version|take|edit|karaoke|instrumental)\b|混音|伴奏|录音室|版$")


def _fold(value):
    return unicodedata.normalize("NFKC", value or "").casefold().translate(T2S).translate(_VERSION_CHARS)


def _title_qualifiers(title):
    parts = set()
    for group in re.findall(r"[(\[【]([^()\[\]【】]+)[)\]】]", _fold(title)):
        for raw in re.split(r"[/|·]", group):
            part = " ".join(raw.split())
            if not part or re.fullmatch(r"(?:19|20)\d{2}年?", part):
                continue
            if re.search(r"remaster|重制|重塑母带", part) and not (
                _LIVE.search(part) or re.search(r"\b(?:acoustic|remix|studio|demo|take)\b", part)
            ):
                continue
            parts.add(part)
    if any(_LIVE.search(part) for part in parts - {"live"}):
        parts.discard("live")
    return parts


def _index_title_differs(index_title, requested_title):
    """A shortened filename can omit a subtitle, but an explicit alternate take conflicts."""
    if not index_title or not requested_title or index_title.strip().isdecimal():
        return False
    indexed, wanted = map(_title_qualifiers, (index_title, requested_title))
    if indexed and wanted:
        return indexed != wanted
    return any(_VERSION.search(part) or _LIVE.search(part) for part in indexed)


def _index_album_differs(index_album, index_norm_album, requested_album):
    indexed = norm_key(_fold(index_album)) or norm_key(_fold(index_norm_album))
    wanted = norm_key(_fold(requested_album))
    return bool(indexed and wanted and indexed not in {"single", "单曲"}
                and indexed not in wanted and wanted not in indexed)


def same_recording_title(left, right):
    return (norm_key(strip_track_prefix(left)) == norm_key(strip_track_prefix(right))
            and _title_qualifiers(left) == _title_qualifiers(right))


def _same_performance(title, album, other_title, other_album):
    if not same_recording_title(title, other_title):
        return False
    if album and other_album:
        return (norm_key(_fold(album)) == norm_key(_fold(other_album))
                and _title_qualifiers(album) == _title_qualifiers(other_album))
    # A generic live title needs the concert identity from both releases.
    return not (_LIVE.search(_fold(f"{title} {album} {other_title} {other_album}"))
                or _title_qualifiers(album) or _title_qualifiers(other_album))


def _plain(document):
    return {**document, "synced": False, "lines": [dict(line, t=None) for line in document["lines"]]}


def audio_identity(path):
    """Read tags independently of the filename-derived index. Missing fields stay empty."""
    suffix = os.path.splitext(path)[1].lower()
    if suffix in {".mp3", ".dsf"}:
        tags = ID3(path) if suffix == ".mp3" else DSF(path).tags or {}
        return tuple(str(tags.get(key) or "") for key in ("TIT2", "TPE1", "TALB"))
    if suffix in {".mp4", ".m4a"}:
        tags = MP4(path).tags or {}
        keys = ("©nam", "©ART", "©alb")
    else:
        tags = mutagen.File(path, easy=True) or {}
        keys = ("title", "artist", "album")
    return tuple(str((tags.get(key) or [""])[0]) for key in keys)


def fmt_track_duration(sec) -> str:
    """Format duration in seconds as M:SS or H:MM:SS; returns '' when unknown."""
    try:
        n = int(round(float(sec or 0)))
    except Exception:
        return ""
    if n <= 0:
        return ""
    h, rem = divmod(n, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def _split_inline_bilingual(text: str):
    """Split 'Foreign lyric（中文翻译）' into (orig, trans) when prefix is foreign and suffix is Chinese."""
    m = re.match(r"^(.+?)\s*（([^（）]{2,})）\s*$", text)
    if not m:
        return text, None
    orig, zh = m.group(1).strip(), m.group(2).strip()
    zh_han = len(re.findall(r"[\u4e00-\u9fff]", zh))
    if zh_han < 2:
        return text, None
    # Prefix should be foreign (Latin/Kana/Hangul/Cyrillic/Greek/Arabic/Thai) and not predominantly Chinese
    orig_han = len(re.findall(r"[\u4e00-\u9fff]", orig))
    orig_foreign = len(re.findall(r"[A-Za-z\u00c0-\u024f\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0370-\u03ff\u0600-\u06ff\u0e00-\u0e7f]", orig))
    has_kana = bool(re.search(r"[\u3040-\u30ff]", orig))
    has_hangul = bool(re.search(r"[\uac00-\ud7af]", orig))
    if has_kana or has_hangul or (orig_foreign >= 3 and orig_han <= max(2, orig_foreign // 4)):
        return orig, zh
    return text, None

def _is_likely_bilingual_pair(first_text: str, second_text: str) -> bool:
    """Return True only when two same-timestamp lines show real translation evidence (distinct scripts)."""
    a = (first_text or "").strip()
    b = (second_text or "").strip()
    if not a or not b or a == b:
        return False
    a_han = len(re.findall(r"[\u4e00-\u9fff]", a))
    b_han = len(re.findall(r"[\u4e00-\u9fff]", b))
    a_kana = bool(re.search(r"[\u3040-\u30ff]", a))
    b_kana = bool(re.search(r"[\u3040-\u30ff]", b))
    a_latin = len(re.findall(r"[A-Za-z\u00c0-\u024f\uac00-\ud7af\u0400-\u04ff]", a))
    b_latin = len(re.findall(r"[A-Za-z\u00c0-\u024f\uac00-\ud7af\u0400-\u04ff]", b))
    # Original is Latin/Kana/Hangul/Cyrillic and second is predominantly Chinese translation
    if (a_latin >= 2 or a_kana) and b_han >= 2 and b_han >= b_latin:
        return True
    # Or first is Chinese and second is foreign translation
    if a_han >= 2 and a_han >= a_latin and (b_latin >= 3 or b_kana) and b_han <= max(1, b_latin // 4):
        return True
    return False


def parse_lrc(raw_text: str):
    """Parse LRC text into synced [{t, text, trans?}] or unsynced plain lines (rejects XML/error spam)."""
    if not raw_text or not raw_text.strip() or CORRUPT_LYR_RE.search(raw_text):
        return {"synced": False, "lines": []}
    raw_norm = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    offset_ms = 0
    for ln in raw_norm.split("\n"):
        mo = re.match(r"^\s*\[offset:\s*([+-]?\d+)\s*\]\s*$", ln, re.I)
        if mo:
            try:
                offset_ms = int(mo.group(1))
            except ValueError:
                offset_ms = 0

    lines = []
    ts_pat = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")
    meta_pat = re.compile(r"^\[(?:ti|ar|al|by|offset|re|ve|id|length|au):.*\]$", re.I)
    for ln in raw_norm.split("\n"):
        s = ln.strip()
        if not s or AD_LINE_RE.search(s) or meta_pat.match(s):
            continue
        matches = list(ts_pat.finditer(s))
        if matches:
            lyric = ts_pat.sub("", s).strip()
            if not lyric:
                continue
            orig, trans = _split_inline_bilingual(lyric)
            for m in matches:
                mm = int(m.group(1))
                ss = int(m.group(2))
                frac = m.group(3) or "0"
                ms = int(frac.ljust(3, "0")[:3])
                t = max(0.0, mm * 60 + ss + ms / 1000.0 - offset_ms / 1000.0)
                row = {"t": round(t, 2), "text": orig}
                if trans:
                    row["trans"] = trans
                lines.append(row)
    if len(lines) >= 1:
        lines.sort(key=lambda x: x["t"])
        # Merge dual-line same-timestamp bilingual lyrics ONLY when script/language evidence confirms translation
        merged = []
        for ln in lines:
            if (
                merged
                and abs(ln["t"] - merged[-1]["t"]) <= 0.05
                and not merged[-1].get("trans")
                and not ln.get("trans")
                and _is_likely_bilingual_pair(merged[-1]["text"], ln["text"])
            ):
                merged[-1]["trans"] = ln["text"]
            else:
                merged.append(ln)
        return {"synced": True, "lines": merged}
    plain_rows = []
    for ln in raw_norm.split("\n"):
        s = ln.strip()
        if not s or AD_LINE_RE.search(s) or meta_pat.match(s):
            continue
        s = ts_pat.sub("", s).strip()
        if not s:
            continue
        orig, trans = _split_inline_bilingual(s)
        row = {"t": None, "text": orig}
        if trans:
            row["trans"] = trans
        plain_rows.append(row)
    return {"synced": False, "lines": plain_rows}

def _sidecar(path):
    sidecar = Path(path).with_suffix(".lrc")
    if sidecar.is_symlink() or not sidecar.is_file():
        return ""
    try:
        with sidecar.open("rb") as stream:
            raw = stream.read(512001)
        if len(raw) <= 512000:
            return raw.decode("utf-8-sig")
    except (OSError, UnicodeError):
        pass
    return ""


def _lyric_stamp(path):
    # File changes within one second and newly-added sidecars both invalidate a hit.
    def signature(info):
        return info.st_ino, info.st_size, info.st_mtime_ns

    other = Path(path).with_suffix(".lrc")
    sidecar = signature(other.stat()) if not other.is_symlink() and other.is_file() else None
    # The legacy SQLite column stores REAL. Keep all bits representable.
    fingerprint = repr((signature(os.stat(path)), sidecar)).encode()
    return int.from_bytes(hashlib.blake2b(fingerprint, digest_size=6).digest(), "big")


def extract_lyrics_from_file(fp: str) -> str:
    if not fp or not os.path.isfile(fp):
        return ""
    ext = os.path.splitext(fp)[1].lower()
    for attempt in range(2):
        try:
            if ext == ".flac":
                m = FLAC(fp)
                for k in ("lyrics", "unsyncedlyrics", "syncedlyrics"):
                    if m.get(k):
                        return str(m[k][0])
            elif ext in {".m4a", ".mp4"}:
                m = MP4(fp)
                if m.tags and m.tags.get("\xa9lyr"):
                    return str(m.tags["\xa9lyr"][0])
            elif ext == ".mp3":
                t = ID3(fp)
                for k in t.keys():
                    if k.startswith("USLT") and getattr(t[k], "text", ""):
                        return str(t[k].text)
                if "TXXX:LYRICS" in t and getattr(t["TXXX:LYRICS"], "text", None):
                    return str(t["TXXX:LYRICS"].text[0])
            elif ext == ".dsf":
                m = DSF(fp)
                if m.tags:
                    for k in m.tags.keys():
                        if k.startswith("USLT") and getattr(m.tags[k], "text", ""):
                            return str(m.tags[k].text)
                    if "TXXX:LYRICS" in m.tags and getattr(m.tags["TXXX:LYRICS"], "text", None):
                        return str(m.tags["TXXX:LYRICS"].text[0])
            break
        except (mutagen.MutagenError, OSError, ValueError):
            if attempt == 0:
                time.sleep(0.15)
    return _sidecar(fp)

class CompanionDB:
    def __init__(self, db_path: str, music_root: str = "", zones: list[str] | None = None):
        self.db_path = str(db_path)
        self.music_root = str(music_root or "")
        self.zones = list(zones or [])
        parent_dir = os.path.dirname(self.db_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        self._lock = threading.Lock()
        self.favorites_rev = 0
        self.indexing = False
        self.indexed_count = 0
        self.settings_getter = None
        self.lyric_editor = None
        self._init_db()

    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=15)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self):
        with self._lock, self._conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS tracks_index (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    norm_title TEXT,
                    norm_artist TEXT,
                    norm_album TEXT,
                    title TEXT,
                    artist TEXT,
                    album TEXT,
                    genre TEXT,
                    path TEXT UNIQUE,
                    duration_sec INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_norm_title ON tracks_index(norm_title);
                CREATE INDEX IF NOT EXISTS idx_norm_album ON tracks_index(norm_album);

                CREATE TABLE IF NOT EXISTS play_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    played_at INTEGER,
                    zone TEXT,
                    title TEXT,
                    artist TEXT,
                    album TEXT,
                    duration INTEGER,
                    image_key TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_hist_time ON play_history(played_at DESC);

                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    enabled INTEGER DEFAULT 1,
                    time_hhmm TEXT NOT NULL,
                    days_json TEXT DEFAULT '[0,1,2,3,4,5,6]',
                    zone_name TEXT DEFAULT '',
                    mode TEXT DEFAULT 'mood',
                    target TEXT DEFAULT 'jazz_night',
                    start_vol INTEGER DEFAULT 12,
                    end_vol INTEGER DEFAULT 35,
                    fade_sec INTEGER DEFAULT 45,
                    label TEXT DEFAULT '晨间唤醒'
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS track_lyrics_cache (
                    cache_key TEXT PRIMARY KEY,
                    synced INTEGER DEFAULT 0,
                    source TEXT,
                    lines_json TEXT NOT NULL,
                    file_path TEXT DEFAULT '',
                    file_mtime REAL DEFAULT 0,
                    updated_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fav_key TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    image_key TEXT DEFAULT '',
                    created_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    work_hint TEXT DEFAULT '',
                    position_sec INTEGER DEFAULT 0,
                    duration_sec INTEGER DEFAULT 0,
                    note TEXT DEFAULT '',
                    image_key TEXT DEFAULT '',
                    zone_name TEXT DEFAULT '',
                    created_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_bm_time ON bookmarks(created_at DESC);

                CREATE TABLE IF NOT EXISTS filter_bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    criteria_json TEXT NOT NULL,
                    created_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS wantlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    want_key TEXT UNIQUE NOT NULL,
                    kind TEXT DEFAULT 'album',
                    title TEXT NOT NULL,
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    cover_url TEXT DEFAULT '',
                    provider TEXT DEFAULT '',
                    external_id TEXT DEFAULT '',
                    album_id TEXT DEFAULT '',
                    web_url TEXT DEFAULT '',
                    album_web_url TEXT DEFAULT '',
                    source_note TEXT DEFAULT '',
                    created_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_want_time ON wantlist(created_at DESC);
            """)
            fb_cnt = c.execute("SELECT COUNT(*) AS n FROM filter_bookmarks").fetchone()["n"]
            if fb_cnt == 0:
                now_ts = int(time.time())
                defaults = [
                    ("爵士 · 近90天未听", {"genre": "Jazz", "unplayed_days": 90}),
                    ("古典 · 无损馆藏", {"genre": "Classical", "lossless_only": True}),
                    ("原声 · 深夜未听", {"genre": "Soundtrack", "unplayed_days": 60}),
                ]
                for nm, crit in defaults:
                    c.execute(
                        "INSERT INTO filter_bookmarks(name, criteria_json, created_at) VALUES(?,?,?)",
                        (nm, json.dumps(crit, ensure_ascii=False), now_ts),
                    )
            want_columns = {r["name"] for r in c.execute("PRAGMA table_info(wantlist)")}
            for name in ("album_artist", "image_key", "release_key", "size"):
                if name not in want_columns:
                    spec = "INTEGER DEFAULT 0" if name == "size" else "TEXT DEFAULT ''"
                    c.execute(f"ALTER TABLE wantlist ADD COLUMN {name} {spec}")
            cols = {r["name"] for r in c.execute("PRAGMA table_info(tracks_index)").fetchall()}
            if "duration_sec" not in cols:
                c.execute("ALTER TABLE tracks_index ADD COLUMN duration_sec INTEGER DEFAULT 0")
            history_columns = {r["name"] for r in c.execute("PRAGMA table_info(play_history)")}
            for field, ddl in (
                ("album_artist", "TEXT DEFAULT ''"), ("release_key", "TEXT DEFAULT ''"),
                ("play_track", "TEXT DEFAULT ''"), ("is_radio", "INTEGER DEFAULT 0"),
                ("listened_sec", "INTEGER"),
            ):
                if field not in history_columns:
                    c.execute(f"ALTER TABLE play_history ADD COLUMN {field} {ddl}")
            row = c.execute("SELECT COUNT(*) AS n FROM tracks_index").fetchone()
            self.indexed_count = row["n"] if row else 0

    # --- Settings ---
    def get_setting(self, key: str, default=None):
        with self._lock, self._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]

    def set_setting(self, key: str, value):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                      (key, json.dumps(value, ensure_ascii=False)))

    def get_all_settings(self):
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT key, value FROM settings").fetchall()
            out = {}
            for r in rows:
                try:
                    out[r["key"]] = json.loads(r["value"])
                except Exception:
                    out[r["key"]] = r["value"]
            return out

    # --- Companion Roon Favorites (Hearts) ---
    def _fav_key(self, title: str, artist: str = "", album: str = "") -> str:
        nt = norm_key(title)
        na = norm_key(artist)
        nal = norm_key(album)
        if nal:
            return f"{nt}|{na}|{nal}"
        return f"{nt}|{na}"

    def _legacy_fav_key(self, title: str, artist: str = "") -> str:
        return f"{norm_key(title)}|{norm_key(artist)}"

    def is_favorite(self, title: str, artist: str = "", album: str = "") -> bool:
        fk = self._fav_key(title, artist, album)
        lfk = self._legacy_fav_key(title, artist)
        if not norm_key(title):
            return False
        with self._lock, closing(self._conn()) as c:
            row = c.execute(
                "SELECT 1 FROM favorites WHERE fav_key=? OR fav_key=?",
                (fk, lfk),
            ).fetchone()
            return row is not None

    def toggle_favorite(self, title: str, artist: str = "", album: str = "", image_key: str = "") -> bool:
        if not norm_key(title):
            return False
        fk = self._fav_key(title, artist, album)
        lfk = self._legacy_fav_key(title, artist)
        with self._lock, closing(self._conn()) as c:
            with c:
                row = c.execute(
                    "SELECT fav_key FROM favorites WHERE fav_key=? OR fav_key=?",
                    (fk, lfk),
                ).fetchone()
                if row:
                    c.execute("DELETE FROM favorites WHERE fav_key IN (?, ?)", (fk, lfk))
                    self._disown_roon_favorite(c, lfk)
                    self.favorites_rev += 1
                    return False
                c.execute(
                    "INSERT OR REPLACE INTO favorites(fav_key, title, artist, album, image_key, created_at) VALUES(?,?,?,?,?,?)",
                    (fk, title.strip(), artist.strip(), album.strip(), image_key or "", int(time.time())),
                )
                self.favorites_rev += 1
                return True

    @staticmethod
    def _roon_favorite_snapshot(c) -> dict:
        row = c.execute(
            "SELECT value FROM settings WHERE key='roon_fav_playlist_snapshot'"
        ).fetchone()
        snapshot = json.loads(row["value"]) if row else {}
        return snapshot if isinstance(snapshot, dict) else {}

    @staticmethod
    def _save_roon_favorite_snapshot(c, snapshot: dict) -> None:
        c.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES('roon_fav_playlist_snapshot', ?)",
            (json.dumps(snapshot, ensure_ascii=False),),
        )

    def _disown_roon_favorite(self, c, legacy_key: str) -> None:
        snapshot = self._roon_favorite_snapshot(c)
        if snapshot.get(legacy_key, {}).get("owned"):
            snapshot[legacy_key]["owned"] = False
            self._save_roon_favorite_snapshot(c, snapshot)

    def _remove_favorite(self, c, title: str, artist: str, album: str = "", *, exact_legacy_only: bool = False) -> int:
        key = self._legacy_fav_key(title, artist) if exact_legacy_only else self._fav_key(title, artist, album)
        return c.execute("DELETE FROM favorites WHERE fav_key=?", (key,)).rowcount

    def reconcile_roon_favorites(self, items: dict[str, dict], *, force: bool = False) -> tuple[int, int]:
        """Commit a complete Roon snapshot together with its Companion changes."""
        added = removed = 0
        with self._lock, closing(self._conn()) as c:
            with c:
                previous = self._roon_favorite_snapshot(c)
                snapshot = {}
                for key, item in items.items():
                    owned = previous.get(key, {}).get("owned", False)
                    if force or key not in previous:
                        title, artist, album = item["title"], item["artist"], item["album"]
                        if not album:
                            matches = c.execute(
                                "SELECT DISTINCT album FROM tracks_index WHERE norm_title=? AND norm_artist=? AND album<>''",
                                (norm_key(title), norm_key(artist)),
                            ).fetchall()
                            if len(matches) == 1:
                                album = matches[0]["album"]
                        # A release-specific local heart satisfies the import without granting Roon deletion rights.
                        existing = c.execute(
                            "SELECT 1 FROM favorites WHERE fav_key=? OR fav_key GLOB ? LIMIT 1", (key, key + "|*")
                        ).fetchone()
                        if existing is None:
                            c.execute(
                                "INSERT INTO favorites(fav_key, title, artist, album, image_key, created_at) VALUES(?,?,?,?,?,?)",
                                (key, title, artist, album, item["image_key"], int(time.time())),
                            )
                            added += 1
                            owned = True
                    snapshot[key] = {**item, "owned": owned}
                for key in previous.keys() - items.keys():
                    old = previous[key]
                    if old.get("owned"):
                        removed += self._remove_favorite(c, old["title"], old["artist"], exact_legacy_only=True)
                self._save_roon_favorite_snapshot(c, snapshot)
            if added or removed:
                self.favorites_rev += 1
        return added, removed

    def list_favorites(self, limit: int | None = 200):
        with self._lock, closing(self._conn()) as c:
            if limit is None or int(limit) <= 0:
                rows = c.execute(
                    "SELECT title, artist, album, image_key, created_at FROM favorites ORDER BY created_at DESC"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT title, artist, album, image_key, created_at FROM favorites ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def _load_fav_key_set(self) -> set[str]:
        with self._lock, closing(self._conn()) as c:
            return {r["fav_key"] for r in c.execute("SELECT fav_key FROM favorites").fetchall()}

    def _is_fav_in_set(
        self,
        fav_keys: set[str],
        clean_title: str,
        artist: str = "",
        album: str = "",
        album_artist: str = "",
        raw_title: str = "",
    ) -> bool:
        if not fav_keys:
            return False
        candidates = []
        for t in (clean_title, raw_title):
            if not norm_key(t):
                continue
            for ar in (artist, album_artist):
                candidates.append(self._fav_key(t, ar, album))
                candidates.append(self._legacy_fav_key(t, ar))
            if not artist and not album_artist:
                candidates.append(self._fav_key(t, "", album))
                candidates.append(self._legacy_fav_key(t, ""))
        return any(k in fav_keys for k in candidates)

    def enrich_album_tracks(self, album: str, tracks: list[dict], album_artist: str = "") -> dict:
        """Attach clean_title, cached/probed duration, and Companion favorite state to album track rows."""
        raw_list = list(tracks or [])
        nal = norm_key(album)
        fav_keys = self._load_fav_key_set()
        idx_rows = []
        hist_dur: dict[str, int] = {}

        with self._lock, closing(self._conn()) as c:
            if nal:
                idx_rows = [
                    dict(r)
                    for r in c.execute(
                        """SELECT id, norm_title, norm_artist, norm_album, title, artist, album, path,
                                  COALESCE(duration_sec, 0) AS duration_sec
                           FROM tracks_index WHERE norm_album=? LIMIT 200""",
                        (nal,),
                    ).fetchall()
                ]
                if not idx_rows and len(nal) >= 2:
                    idx_rows = [
                        dict(r)
                        for r in c.execute(
                            """SELECT id, norm_title, norm_artist, norm_album, title, artist, album, path,
                                      COALESCE(duration_sec, 0) AS duration_sec
                               FROM tracks_index WHERE norm_album LIKE ? LIMIT 200""",
                            (f"%{nal}%",),
                        ).fetchall()
                    ]
            if not idx_rows and raw_list:
                nts = [norm_key(strip_track_prefix(t.get("title") or "")) for t in raw_list]
                nts = [x for x in dict.fromkeys(nts) if x][:80]
                if nts:
                    ph = ",".join("?" for _ in nts)
                    idx_rows = [
                        dict(r)
                        for r in c.execute(
                            f"""SELECT id, norm_title, norm_artist, norm_album, title, artist, album, path,
                                       COALESCE(duration_sec, 0) AS duration_sec
                                FROM tracks_index WHERE norm_title IN ({ph}) LIMIT 200""",
                            tuple(nts),
                        ).fetchall()
                    ]
            if album:
                for hr in c.execute(
                    "SELECT title, duration FROM play_history WHERE duration > 0 AND album = ? ORDER BY id DESC LIMIT 120",
                    (album,),
                ).fetchall():
                    hnt = norm_key(strip_track_prefix(hr["title"] or ""))
                    if hnt and hnt not in hist_dur:
                        hist_dur[hnt] = int(hr["duration"] or 0)

        def _extract_track_no(s: str) -> str:
            m = re.match(r"^\s*(?:(\d{1,2})\s*-\s*)?(\d{1,3})\.?\s+", str(s or ""))
            if not m:
                return ""
            return f"{int(m.group(1))}-{int(m.group(2))}" if m.group(1) else str(int(m.group(2)))

        def _file_track_no(fp: str) -> str:
            base = os.path.basename(fp or "")
            m = re.match(r"^\s*(?:(\d{1,2})\s*[-–.]\s*)?(\d{1,3})(?:\s*[-–.\s])", base)
            if not m:
                return ""
            return f"{int(m.group(1))}-{int(m.group(2))}" if m.group(1) else str(int(m.group(2)))

        matched_rows: list[dict | None] = []
        to_probe: dict[int, str] = {}
        na_alb = norm_key(album_artist)
        directory_files: dict[str, list[tuple[str, str, str]]] = {}
        album_dirs = {os.path.dirname(r["path"]) for r in idx_rows
                      if r["path"] and nal and nal in (r["norm_album"] or "")}

        def scan_directory(directory):
            if directory not in directory_files:
                files = []
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            stem, ext = os.path.splitext(entry.name)
                            if entry.name.startswith(".") or ext.lower() not in AUDIO_EXTS or not entry.is_file():
                                continue
                            name = re.sub(r"^\s*(?:\d{1,2}\s*[-–.]\s*)?\d{1,3}\s*[-–.\s]+", "", stem)
                            files.append((entry.path, norm_key(name), _file_track_no(entry.path)))
                except OSError:
                    pass
                directory_files[directory] = files
            return directory_files[directory]

        for idx_i, t in enumerate(raw_list):
            raw_title = str(t.get("title") or "").strip()
            clean_title = strip_track_prefix(raw_title)
            nt = norm_key(clean_title)
            sub = str(t.get("subtitle") or "").strip()
            na = norm_key(sub) or na_alb
            tno = _extract_track_no(raw_title)

            best = None
            best_sc = -1
            for r in idx_rows:
                sc = 0
                rnt = r.get("norm_title") or ""
                rna = r.get("norm_artist") or ""
                rnal = r.get("norm_album") or ""
                if nt and rnt == nt:
                    sc += 50
                elif rnt and len(nt) >= 2 and (nt in rnt or rnt in nt):
                    sc += 24
                same_number = bool(tno and rnal and nal and nal in rnal and _file_track_no(r.get("path") or "") == tno)
                if not sc and not same_number:
                    continue
                if nal and rnal == nal:
                    sc += 25
                elif nal and len(nal) >= 2 and (nal in rnal or rnal in nal):
                    sc += 12
                if na and rna and (na == rna or na in rna or rna in na):
                    sc += 14
                if same_number:
                    sc += 18
                if sc > best_sc:
                    best_sc = sc
                    best = r
            if best is not None and best_sc < 24:
                best = None
            matched_rows.append(best)

            cached_path = (best or {}).get("path") or ""
            if cached_path and os.path.isfile(cached_path):
                if not best.get("duration_sec"):
                    to_probe[idx_i] = cached_path
                continue

            # Restrict repairs to this track's directory. A tied match is ambiguous.
            directories = [os.path.dirname(cached_path)] if cached_path else album_dirs
            candidates = []
            for directory in directories:
                for path, stem, number in scan_directory(directory):
                    if not stem or not nt or (nt not in stem and stem not in nt):
                        continue
                    score = (stem == nt, bool(tno and tno == number))
                    candidates.append((score, path))
            candidates.sort(reverse=True)
            if candidates and (len(candidates) == 1 or candidates[0][0] > candidates[1][0]):
                to_probe[idx_i] = candidates[0][1]

        def probe_duration(path):
            try:
                audio = mutagen.File(path)
                return max(0, round(audio.info.length)) if audio is not None and audio.info else 0
            except (OSError, mutagen.MutagenError, AttributeError, ValueError):
                return 0

        probed_durs: dict[int, int] = {}
        if to_probe:
            with ThreadPoolExecutor(max_workers=6) as pool:
                for i, sec in zip(to_probe, pool.map(probe_duration, to_probe.values())):
                    if sec > 0:
                        probed_durs[i] = sec
        if probed_durs:
            with self._lock, closing(self._conn()) as c, c:
                for i, sec in probed_durs.items():
                    row, path = matched_rows[i], to_probe[i]
                    if row and path == row["path"]:
                        c.execute("UPDATE tracks_index SET duration_sec=? WHERE id=? AND path=?", (sec, row["id"], path))
                        continue
                    title = strip_track_prefix(raw_list[i].get("title") or "")
                    if row:
                        # Keep the original artist, album, genre and row ID on a rename.
                        updated = c.execute(
                            """UPDATE OR IGNORE tracks_index SET path=?, duration_sec=?, title=?, norm_title=?
                               WHERE id=? AND path=?""", (path, sec, title, norm_key(title), row["id"], row["path"]),
                        )
                        if updated.rowcount == 0:
                            # An index refresh may already have added the replacement path.
                            if c.execute("UPDATE tracks_index SET duration_sec=? WHERE path=?", (sec, path)).rowcount:
                                c.execute("DELETE FROM tracks_index WHERE id=? AND path=?", (row["id"], row["path"]))
                    else:
                        artist = raw_list[i].get("subtitle") or album_artist
                        c.execute(
                            """INSERT INTO tracks_index
                               (norm_title, norm_artist, norm_album, title, artist, album, genre, path, duration_sec)
                               VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET duration_sec=excluded.duration_sec""",
                            (norm_key(title), norm_key(artist), nal, title, artist, album, "", path, sec),
                        )

        enriched = []
        total_sec = 0
        for idx_i, (t, row) in enumerate(zip(raw_list, matched_rows)):
            raw_title = str(t.get("title") or "").strip()
            clean_title = strip_track_prefix(raw_title)
            sub = str(t.get("subtitle") or "").strip()
            track_artist = (row or {}).get("artist") or sub or album_artist or ""
            dur_sec = probed_durs.get(idx_i) or int((row or {}).get("duration_sec") or 0)
            if dur_sec <= 0:
                dur_sec = hist_dur.get(norm_key(clean_title), 0)
            if dur_sec > 0:
                total_sec += dur_sec
            is_fav = self._is_fav_in_set(
                fav_keys,
                clean_title=clean_title,
                artist=track_artist,
                album=album,
                album_artist=album_artist,
                raw_title=raw_title,
            )
            enriched.append({
                "title": raw_title,
                "clean_title": clean_title,
                "subtitle": sub,
                "artist": track_artist,
                "duration_sec": dur_sec,
                "guide_duration_sec": t.get("duration_sec") or 0,
                "track_variant": t.get("track_variant") or "",
                "duration_text": fmt_track_duration(dur_sec),
                "favorited": is_fav,
            })

        return {
            "album": album,
            "track_count": len(enriched),
            "total_duration_sec": total_sec,
            "total_duration_text": fmt_track_duration(total_sec),
            "tracks": enriched,
        }

    def attach_tracks_meta(self, tracks: list[dict], album_artist: str = "") -> list[dict]:
        """Fast SQLite-only enrichment for search result single tracks (favorited + cached duration)."""
        if not tracks:
            return tracks
        fav_keys = self._load_fav_key_set()
        nts = [norm_key(strip_track_prefix(t.get("title") or "")) for t in tracks]
        nts = [x for x in dict.fromkeys(nts) if x][:80]
        indexed = {}
        if nts:
            ph = ",".join("?" for _ in nts)
            with self._lock, closing(self._conn()) as c:
                for row in c.execute(
                    f"""SELECT norm_title, norm_album, artist, duration_sec FROM tracks_index
                        WHERE norm_title IN ({ph})""", tuple(nts),
                ):
                    indexed.setdefault((row["norm_title"], row["norm_album"]), []).append(row)
        for t in tracks:
            raw_title = str(t.get("title") or "").strip()
            clean_title = strip_track_prefix(raw_title)
            nt = norm_key(clean_title)
            nal = norm_key(t.get("album") or "")
            matches = indexed.get((nt, nal), [])
            artist = t.get("artist") or ""
            if artist:
                matches = [row for row in matches if norm_key(row["artist"]) == norm_key(artist)]
            elif len(matches) == 1:
                artist = matches[0]["artist"]
            t["artist"] = artist or album_artist
            t["clean_title"] = clean_title
            dur_sec = int(t.get("duration_sec") or 0)
            if not dur_sec and len(matches) == 1:
                dur_sec = int(matches[0]["duration_sec"] or 0)
            t["duration_sec"] = dur_sec
            t["duration_text"] = fmt_track_duration(dur_sec)
            t["favorited"] = self._is_fav_in_set(
                fav_keys,
                clean_title=clean_title,
                artist=t.get("artist") or "",
                album=t.get("album") or "",
                raw_title=raw_title,
            )
        return tracks

    # --- Play History ---
    def record_play(self, zone: str, title: str, artist: str, album: str, duration: int, image_key: str,
                    *, album_artist="", release_key="", play_track="", is_radio=False, listened_sec=None):
        if not title:
            return
        now = int(time.time())
        with self._lock, self._conn() as c:
            last = c.execute(
                "SELECT title, artist, album, image_key, played_at FROM play_history WHERE zone=? ORDER BY id DESC LIMIT 1",
                (zone,),
            ).fetchone()
            if listened_sec is None and last and (last["title"], last["artist"], last["album"], last["image_key"]) == (
                title, artist, album, image_key
            ) and (now - last["played_at"]) < 120:
                return
            return c.execute(
                """INSERT INTO play_history
                   (played_at, zone, title, artist, album, duration, image_key, album_artist,
                    release_key, play_track, is_radio, listened_sec)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (now, zone, title, artist, album, int(duration or 0), image_key or "",
                 album_artist, release_key, play_track, int(is_radio), listened_sec),
            ).lastrowid

    def update_play_duration(self, play_id, seconds):
        with self._lock, closing(self._conn()) as c, c:
            c.execute("UPDATE play_history SET listened_sec=? WHERE id=?", (seconds, play_id))

    def get_stats(self):
        with self._lock, self._conn() as c:
            tot = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(COALESCE(listened_sec, duration)),0) AS sec FROM play_history").fetchone()
            day_ago = int(time.time()) - 86400
            today = c.execute("SELECT COUNT(*) AS n FROM play_history WHERE played_at >= ?", (day_ago,)).fetchone()
            recent = [dict(r) for r in c.execute(
                "SELECT * FROM play_history ORDER BY id DESC LIMIT 30"
            ).fetchall()]
            top_artists = [dict(r) for r in c.execute(
                "SELECT artist, COUNT(*) AS plays, MAX(image_key) AS image_key FROM play_history WHERE artist != '' GROUP BY artist ORDER BY plays DESC LIMIT 10"
            ).fetchall()]
            top_albums = [dict(r) for r in c.execute(
                "SELECT album, artist, COUNT(*) AS plays, MAX(image_key) AS image_key FROM play_history WHERE album != '' GROUP BY album ORDER BY plays DESC LIMIT 10"
            ).fetchall()]
            return {
                "total_plays": tot["n"],
                "total_minutes": round(tot["sec"] / 60.0, 1),
                "today_plays": today["n"],
                "recent": recent,
                "top_artists": top_artists,
                "top_albums": top_albums,
                "indexed_tracks": self.indexed_count,
                "indexing": self.indexing,
            }

    # --- Alarms ---
    def list_alarms(self):
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM alarms ORDER BY time_hhmm ASC, id ASC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                try:
                    d["days"] = json.loads(d["days_json"])
                except Exception:
                    d["days"] = [0, 1, 2, 3, 4, 5, 6]
                out.append(d)
            return out

    def upsert_alarm(self, data: dict):
        days_s = json.dumps(data.get("days", [0, 1, 2, 3, 4, 5, 6]))
        with self._lock, self._conn() as c:
            if data.get("id"):
                c.execute(
                    """UPDATE alarms SET enabled=?, time_hhmm=?, days_json=?, zone_name=?,
                       mode=?, target=?, start_vol=?, end_vol=?, fade_sec=?, label=? WHERE id=?""",
                    (
                        1 if data.get("enabled", True) else 0,
                        data["time_hhmm"],
                        days_s,
                        data.get("zone_name", ""),
                        data.get("mode", "mood"),
                        data.get("target", "jazz_night"),
                        int(data.get("start_vol", 12)),
                        int(data.get("end_vol", 35)),
                        int(data.get("fade_sec", 45)),
                        data.get("label", "音乐闹钟"),
                        int(data["id"]),
                    ),
                )
                return int(data["id"])
            else:
                cur = c.execute(
                    """INSERT INTO alarms(enabled, time_hhmm, days_json, zone_name, mode, target, start_vol, end_vol, fade_sec, label)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        1 if data.get("enabled", True) else 0,
                        data["time_hhmm"],
                        days_s,
                        data.get("zone_name", ""),
                        data.get("mode", "mood"),
                        data.get("target", "jazz_night"),
                        int(data.get("start_vol", 12)),
                        int(data.get("end_vol", 35)),
                        int(data.get("fade_sec", 45)),
                        data.get("label", "音乐闹钟"),
                    ),
                )
                return cur.lastrowid

    def delete_alarm(self, alarm_id: int):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM alarms WHERE id=?", (alarm_id,))

    def _is_mismatched_lrc_content(self, parsed: dict, title: str, artist: str) -> bool:
        """Reject hijacked/poisoned online lyrics whose header names a completely different artist (e.g. Bellefire - Damn)."""
        na_want = norm_key(re.split(r"\s*[/,&、]\s*", artist or "")[0])
        if not na_want:
            return False
        for ln in (parsed.get("lines") or [])[:6]:
            txt = (ln.get("text") or "").strip()
            m = re.match(r"^([A-Za-z0-9 &'.\-]{2,40})\s+-\s+.+$", txt)
            if m:
                named_art = norm_key(m.group(1))
                if named_art and named_art != na_want and named_art not in na_want and na_want not in named_art:
                    return True
        return False

    def _fetch_online_lyrics_fallback(self, title: str, artist: str, album: str = ""):
        """Fast online fallback (LRCLIB <-> NetEase) with strict foreign-artist poison guard
        and live/same-album awareness so live recordings keep real timestamps when matched."""
        if not title:
            return None
        clean_t = re.sub(r"\([^)]*\)|\[[^\]]*\]|（[^）]*）", "", title).strip() or title
        clean_a = re.split(r"\s*[/,&、]\s*", artist or "")[0].strip()
        is_cjk = bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", f"{title}{artist}"))
        def rank(name, release):
            return (not _same_performance(title, album, name, release),
                    not same_recording_title(title, name), norm_key(album) != norm_key(release))

        def result(doc, source, name, release):
            doc["source"] = source
            return doc if _same_performance(title, album, name, release) else _plain(doc)

        def _try_lrclib():
            try:
                r = requests.get(
                    "https://lrclib.net/api/search",
                    params={"track_name": clean_t, "artist_name": clean_a} if clean_a else {"q": clean_t},
                    headers={"User-Agent": "RoonCompanion/2.0"},
                    timeout=4,
                ).json()
                if isinstance(r, list):
                    nt_want = norm_key(clean_t)
                    na_want = norm_key(clean_a)
                    def _lrc_rank(x):
                        return (*rank(x.get("trackName"), x.get("albumName")), not x.get("syncedLyrics"))
                    for it in sorted(r[:10], key=_lrc_rank):
                        tr_n = norm_key(it.get("trackName", ""))
                        ar_n = norm_key(it.get("artistName", ""))
                        if tr_n != nt_want or _index_title_differs(it.get("trackName"), title):
                            continue
                        if na_want and na_want != ar_n:
                            continue
                        raw = it.get("syncedLyrics") or it.get("plainLyrics") or ""
                        if raw:
                            p = parse_lrc(raw)
                            if p["lines"] and not self._is_mismatched_lrc_content(p, title, artist):
                                return result(p, "LRCLIB", it["trackName"], it.get("albumName"))
            except Exception:
                pass
            return None

        def _try_netease():
            try:
                q = f"{clean_t} {clean_a}".strip()
                r = requests.get(
                    "https://music.163.com/api/search/get",
                    params={"s": q, "type": 1, "limit": 8},
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
                    timeout=4,
                ).json()
                nt_want = norm_key(clean_t)
                na_want = norm_key(clean_a)
                songs = (r.get("result") or {}).get("songs") or []
                def _ne_rank(sg):
                    return rank(sg.get("name"), (sg.get("album") or {}).get("name"))
                for sg in sorted(songs, key=_ne_rank):
                    nt_c = norm_key(sg.get("name", ""))
                    al_raw = (sg.get("album") or {}).get("name", "")
                    s_arts = [norm_key(x.get("name", "")) for x in (sg.get("artists") or [])]
                    if nt_c != nt_want or _index_title_differs(sg.get("name"), title):
                        continue
                    if na_want and na_want not in s_arts:
                        continue
                    lr = requests.get(
                        "https://music.163.com/api/song/lyric",
                        params={"id": sg["id"], "lv": 1, "tv": 1},
                        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
                        timeout=4,
                    ).json()
                    lrc = ((lr.get("lrc") or {}).get("lyric") or "").strip()
                    tlrc = ((lr.get("tlyric") or {}).get("lyric") or "").strip()
                    if lrc:
                        p = parse_lrc(lrc)
                        if p["lines"] and not self._is_mismatched_lrc_content(p, title, artist):
                            if tlrc and p["synced"]:
                                tp = parse_lrc(tlrc)
                                tmap = {round(x["t"], 1): x["text"] for x in tp["lines"] if x.get("t") is not None}
                                for ln in p["lines"]:
                                    tr = tmap.get(round(ln["t"], 1))
                                    if tr and not ln.get("trans") and tr != ln["text"]:
                                        ln["trans"] = tr
                            return result(p, "NetEase", sg["name"], al_raw)
            except Exception:
                pass
            return None

        mode = "auto"
        try:
            if callable(self.settings_getter):
                s = self.settings_getter() or {}
                mode = str(((s.get("online") or {}).get("lyrics_fallback")) or "auto").strip().lower()
        except Exception:
            mode = "auto"
        if mode == "off":
            return None
        if mode == "lrclib_only":
            return _try_lrclib()
        if mode == "netease_only":
            return _try_netease()
        if not is_cjk:
            return _try_lrclib() or _try_netease()
        return _try_netease() or _try_lrclib()

    def clear_lyrics_cache(self) -> int:
        """Delete cached lyrics entries so tracks re-fetch on next playback."""
        with self._lock, closing(self._conn()) as c:
            with c:
                cur = c.execute("DELETE FROM track_lyrics_cache")
                return int(cur.rowcount or 0)

    # --- Synced Lyrics Lookup ---
    def find_lyrics(self, title: str, artist: str = "", album: str = ""):
        if self.lyric_editor:
            return self.lyric_editor.enrich((title, artist, album))
        return self._find_original_lyrics(title, artist, album)

    def _lyrics_cache_key(self, title, artist, album):
        return json.dumps([unicodedata.normalize("NFKC", x or "").strip().casefold()
                           for x in (title, artist, album)], ensure_ascii=False, separators=(",", ":"))

    def clear_recording_lyrics_cache(self, title, artist, album):
        with self._lock, closing(self._conn()) as c, c:
            c.execute("DELETE FROM track_lyrics_cache WHERE cache_key IN (?, ?)", (
                self._lyrics_cache_key(title, artist, album),
                "|".join(map(norm_key, (title, artist, album))),
            ))

    def _find_original_lyrics(self, title: str, artist: str = "", album: str = ""):
        nt = norm_key(strip_track_prefix(title))
        na, nal = norm_key(artist), norm_key(album)
        if not nt:
            return {"synced": False, "lines": [], "source": None}
        ck = self._lyrics_cache_key(title, artist, album)
        legacy = f"{nt}|{na}|{nal}"

        def permitted(path):
            if not self.music_root:
                return True
            try:
                return Path(path).resolve().is_relative_to(Path(self.music_root).resolve())
            except (OSError, RuntimeError):
                return False

        cached_online = None
        # Earlier caches could point at a different take even with an exact cache key.
        try:
            query = "SELECT * FROM track_lyrics_cache WHERE cache_key=?"
            with self._lock, closing(self._conn()) as c, c:
                crow = c.execute(query, (ck,)).fetchone()
                old = c.execute(query, (legacy,)).fetchone() if crow is None else None
                cached = crow or old
                indexed = c.execute(
                    "SELECT title, norm_artist, album FROM tracks_index WHERE path=?",
                    (cached["file_path"],),
                ).fetchone() if cached and cached["file_path"] else None
            if crow and not crow["file_path"] and crow["source"] in {"LRCLIB", "NetEase"}:
                # Only use provider results produced by version-aware matching, after local files.
                lines = json.loads(crow["lines_json"])
                if lines:
                    cached_online = {"synced": bool(crow["synced"]), "lines": lines, "source": crow["source"]}
            verified = False
            if indexed and "在线" not in (cached["source"] or ""):
                # A stale index and a stale cache may agree with each other but not the file.
                try:
                    path = cached["file_path"]
                    if permitted(path) and (old or float(_lyric_stamp(path)) == cached["file_mtime"]):
                        tagged, credit, release = audio_identity(path)
                        verified = (
                            (not na or (norm_key(credit) or indexed["norm_artist"]) == na)
                            and _same_performance(title, album, tagged or indexed["title"], release or indexed["album"])
                        )
                except (OSError, mutagen.MutagenError, ValueError):
                    pass
            if old:
                path = old["file_path"]
                verified = bool(verified and na and nal)
                if verified:
                    try:
                        verified = parse_lrc(extract_lyrics_from_file(path))["lines"] == json.loads(old["lines_json"])
                    except (OSError, ValueError):
                        verified = False
                with self._lock, closing(self._conn()) as c, c:
                    removed = c.execute("DELETE FROM track_lyrics_cache WHERE cache_key=? AND updated_at IS ?",
                                        (legacy, old["updated_at"])).rowcount
                    if verified and removed:
                        c.execute(
                            """INSERT OR IGNORE INTO track_lyrics_cache
                               (cache_key, synced, source, lines_json, file_path, file_mtime, updated_at)
                               VALUES (?,?,?,?,?,?,?)""",
                            (ck, old["synced"], old["source"], old["lines_json"], path,
                             old["file_mtime"], old["updated_at"]),
                        )
                        crow = c.execute(query, (ck,)).fetchone()
            if crow and verified:
                lines_loaded = json.loads(crow["lines_json"] or "[]")
                if lines_loaded:
                    return {"synced": bool(crow["synced"]), "lines": lines_loaded, "source": crow["source"]}
        except Exception:
            pass

        def _cache_valid_result(res_dict: dict, fp_src: str = ""):
            if not res_dict or not res_dict.get("lines"):
                return
            try:
                mt = _lyric_stamp(fp_src) if fp_src else 0.0
                with self._lock, closing(self._conn()) as c, c:
                    c.execute(
                        """INSERT OR REPLACE INTO track_lyrics_cache
                           (cache_key, synced, source, lines_json, file_path, file_mtime, updated_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (
                            ck,
                            1 if res_dict.get("synced") else 0,
                            res_dict.get("source") or "",
                            json.dumps(res_dict["lines"], ensure_ascii=False),
                            fp_src or "",
                            mt,
                            int(time.time()),
                        ),
                    )
            except Exception:
                pass

        with self._lock, closing(self._conn()) as c:
            rows = c.execute(
                """SELECT path, title, artist, album FROM tracks_index
                   WHERE norm_title IN (?, ?) ORDER BY norm_album=? DESC, norm_artist=? DESC""",
                (nt, norm_key(title), nal, na),
            ).fetchall()
            if not rows and nal:
                rows = c.execute(
                    "SELECT path, title, artist, album FROM tracks_index WHERE norm_album=? LIMIT 40",
                    (nal,),
                ).fetchall()

        def rank(row):
            return (not same_recording_title(row["title"], title), norm_key(row["album"]) != nal,
                    norm_key(row["artist"]) != na, _fold(row["title"]) != _fold(title))

        fallback = None
        for row in sorted(rows, key=rank):
            path = row["path"]
            if not path or not permitted(path) or not os.path.isfile(path):
                continue
            try:
                tagged, credit, release = audio_identity(path)
            except OSError:
                continue
            except (mutagen.MutagenError, ValueError):
                tagged = credit = release = ""
            actual = tagged or row["title"]
            if norm_key(strip_track_prefix(actual)) != nt:
                continue
            if na and norm_key(credit or row["artist"]) != na:
                continue
            if _index_title_differs(actual, title):
                continue
            doc = parse_lrc(extract_lyrics_from_file(path))
            if not doc["lines"]:
                continue
            doc["source"] = os.path.basename(path)
            if _same_performance(title, album, actual, release or row["album"]):
                _cache_valid_result(doc, path)
                return doc
            if fallback is None:
                fallback = _plain(doc)

        if cached_online:
            return cached_online
        online = self._fetch_online_lyrics_fallback(title, artist, album)
        if online:
            _cache_valid_result(online)
            return online
        if fallback:
            return fallback
        return {"synced": False, "lines": [], "source": None}

    def search_indexed_tracks(self, q: str, limit: int = 20):
        nq = norm_key(q)
        if not nq:
            return []
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT title, artist, album, genre FROM tracks_index
                   WHERE norm_title LIKE ? OR norm_artist LIKE ? OR norm_album LIKE ?
                   LIMIT ?""",
                (f"%{nq}%", f"%{nq}%", f"%{nq}%", limit),
            ).fetchall()
            return [dict(r) for r in rows]
    def search_indexed_tracks_ranked(self, terms: list, limit: int = 50):
        """Tiered omnibox track search across all indexed NAS tracks: exact -> prefix -> substring,
        ensuring exact matches are NEVER dropped before ranking."""
        nqs = []
        for t in (terms or []):
            nt = norm_key(t)
            if nt and nt not in nqs:
                nqs.append(nt)
        if not nqs:
            return []
        active_nqs = nqs[:6]
        rows = []
        with self._lock, closing(self._conn()) as c:
            # Tier 1: exact norm_title matches (guaranteed inclusion before any substring cap)
            ph = ",".join("?" for _ in active_nqs)
            rows.extend(c.execute(
                f"SELECT title, artist, album, genre, norm_title, norm_artist, norm_album, path, duration_sec "
                f"FROM tracks_index WHERE norm_title IN ({ph}) LIMIT 120",
                active_nqs,
            ).fetchall())
            # Tier 2: prefix title matches
            pref_conds = " OR ".join("norm_title LIKE ?" for _ in active_nqs)
            rows.extend(c.execute(
                f"SELECT title, artist, album, genre, norm_title, norm_artist, norm_album, path, duration_sec "
                f"FROM tracks_index WHERE {pref_conds} LIMIT 160",
                [f"{nq}%" for nq in active_nqs],
            ).fetchall())
            # Tier 3: broad title / artist / album substring matches
            conds = []
            params = []
            for nq in active_nqs:
                like = f"%{nq}%"
                conds.append("(norm_title LIKE ? OR norm_artist LIKE ? OR norm_album LIKE ?)")
                params.extend([like, like, like])
            rows.extend(c.execute(
                "SELECT title, artist, album, genre, norm_title, norm_artist, norm_album "
                "FROM tracks_index WHERE " + " OR ".join(conds) + " LIMIT 260",
                params,
            ).fetchall())
        scored = []
        seen = set()
        for r in rows:
            nt, na, nal = r["norm_title"] or "", r["norm_artist"] or "", r["norm_album"] or ""
            dk = (nt, na, nal)
            if dk in seen:
                continue
            seen.add(dk)
            sc = 0
            for idx, nq in enumerate(nqs):
                boost = 10 if idx == 0 else 0
                if nt == nq:
                    sc = max(sc, 100 + boost)
                elif nt.startswith(nq):
                    sc = max(sc, 82 + boost)
                elif nq in nt:
                    sc = max(sc, 65 + boost)
                elif na == nq:
                    sc = max(sc, 45 + boost)
                elif nq in na:
                    sc = max(sc, 35 + boost)
                elif nq in nal:
                    sc = max(sc, 25 + boost)
            if sc > 0:
                scored.append((
                    sc,
                    len(r["title"] or ""),
                    r["title"] or "",
                    r["artist"] or "",
                    {
                        "title": r["title"] or "",
                        "artist": r["artist"] or "",
                        "album": r["album"] or "",
                        "genre": r["genre"] or "",
                    },
                ))
        scored.sort(key=lambda x: (-x[0], x[1], x[2], x[3]))
        return [x[4] for x in scored[:limit]]

    def rebuild_index_background(self, force: bool = False):
        if (not force and self.get_setting("tracks_index_complete", False) and self.indexed_count > 20000
                and self.get_setting("tracks_index_schema", 0) == 2):
            return
        with self._lock:
            if self.indexing:
                return
            self.indexing = True

        def _parse_path_row(fp: str, zone_name: str):
            """Ultra-fast zero-file-open metadata derivation from local folder structure."""
            base_z = os.path.join(self.music_root, zone_name) if zone_name != "." else self.music_root
            rel = os.path.relpath(fp, base_z)
            parts = [unicodedata.normalize("NFC", p) for p in rel.split(os.sep)]
            fn = os.path.splitext(parts[-1])[0]
            # Strip leading track/disc numbers like '01 - ', '1-03. ', '04 '
            tit = re.sub(r"^(?:\d{1,2}[-.]\s*)?\d{1,3}\s*[-._)]*\s*", "", fn).strip() or fn
            dirs = parts[:-1]
            # Strip disc subfolder (CD 1, Disc 02, etc.)
            if dirs and re.match(r"^(?:cd|disc|disk|vol\.?)\s*\d+", dirs[-1], re.I):
                dirs = dirs[:-1]
            alb = dirs[-1] if dirs else (zone_name if zone_name in SINGLE_ALBUMS else "")
            art = dirs[-2] if len(dirs) >= 2 else ""
            # Handle 'Artist - Title' filename pattern if artist missing
            if (not art or alb in SINGLE_ALBUMS) and " - " in tit:
                p0, p1 = tit.split(" - ", 1)
                art, tit = p0.strip(), p1.strip()
            elif art and " - " in tit and norm_key(tit.split(" - ", 1)[0]) == norm_key(art):
                tit = tit.split(" - ", 1)[1].strip()
            # Handle 'Artist - Album' single-level folder
            if not art and " - " in alb:
                p0, p1 = alb.split(" - ", 1)
                art, alb = p0.strip(), p1.strip()
            return (norm_key(tit), norm_key(art), norm_key(alb), tit, art, alb, zone_name, fp)

        def store_rows(batch):
            with self._lock, closing(self._conn()) as c, c:
                c.executemany(
                    """INSERT INTO tracks_index
                       (norm_title, norm_artist, norm_album, title, artist, album, genre, path)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(path) DO UPDATE SET
                        norm_title=excluded.norm_title, norm_artist=excluded.norm_artist,
                        norm_album=excluded.norm_album, title=excluded.title, artist=excluded.artist,
                        album=excluded.album, genre=excluded.genre,
                        duration_sec=CASE WHEN title=excluded.title AND artist=excluded.artist
                            AND album=excluded.album THEN duration_sec ELSE 0 END""",
                    batch,
                )
            batch.clear()

        def _worker():
            t0 = time.time()
            try:
                root_dir = self.music_root
                if not root_dir or not os.path.isdir(root_dir):
                    return
                scan_zones = self.zones or ["."]
                batch = []
                total = 0
                for z in scan_zones:
                    zp = os.path.join(root_dir, z) if z != "." else root_dir
                    if not os.path.isdir(zp):
                        continue
                    for dp, dns, fns in os.walk(zp):
                        dns[:] = [d for d in dns if not d.startswith(".")]
                        for f in fns:
                            if f.startswith("."):
                                continue
                            ext = os.path.splitext(f)[1].lower()
                            if ext not in AUDIO_EXTS:
                                continue
                            batch.append(_parse_path_row(os.path.join(dp, f), z))
                            if len(batch) >= 500:
                                total += len(batch)
                                store_rows(batch)
                                self.indexed_count = total
                if batch:
                    store_rows(batch)
                with self._lock, closing(self._conn()) as c:
                    self.indexed_count = c.execute("SELECT COUNT(*) AS n FROM tracks_index").fetchone()["n"]
                self.set_setting("tracks_index_schema", 2)
                self.set_setting("tracks_index_complete", True)
                print(f"[CompanionDB] Fast NAS index complete: {self.indexed_count} tracks in {time.time()-t0:.1f}s", flush=True)
            except Exception as e:
                print(f"[CompanionDB] rebuild_index error: {e}", flush=True)
            finally:
                with self._lock:
                    self.indexing = False

        threading.Thread(target=_worker, daemon=True).start()

    # --- Work / Track Position Bookmarks (B1) ---
    def list_bookmarks(self, limit: int = 40):
        with self._lock, closing(self._conn()) as c:
            rows = c.execute(
                "SELECT * FROM bookmarks ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(int(limit or 40), 200)),),
            ).fetchall()
            return [dict(r) for r in rows]
    def get_bookmark(self, bm_id: int):
        with self._lock, closing(self._conn()) as c:
            row = c.execute("SELECT * FROM bookmarks WHERE id=?", (int(bm_id),)).fetchone()
            return dict(row) if row else None

    def add_bookmark(self, data: dict):
        title = str(data.get("title") or "").strip()
        if not title:
            return None
        now = int(time.time())
        with self._lock, closing(self._conn()) as c:
            with c:
                cur = c.execute(
                    """INSERT INTO bookmarks
                       (title, artist, album, work_hint, position_sec, duration_sec, note, image_key, zone_name, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        title[:240],
                        str(data.get("artist") or "").strip()[:240],
                        str(data.get("album") or "").strip()[:240],
                        str(data.get("work_hint") or "").strip()[:240],
                        max(0, int(float(data.get("position_sec") or 0))),
                        max(0, int(float(data.get("duration_sec") or 0))),
                        str(data.get("note") or "").strip()[:240],
                        str(data.get("image_key") or "").strip()[:240],
                        str(data.get("zone_name") or "").strip()[:120],
                        now,
                    ),
                )
                bm_id = cur.lastrowid
                row = c.execute("SELECT * FROM bookmarks WHERE id=?", (bm_id,)).fetchone()
                return dict(row) if row else None

    def delete_bookmark(self, bm_id: int):
        with self._lock, closing(self._conn()) as c:
            with c:
                c.execute("DELETE FROM bookmarks WHERE id=?", (int(bm_id),))

    # --- Reusable Library Filter Bookmarks (B2) ---
    def list_filter_bookmarks(self):
        with self._lock, closing(self._conn()) as c:
            rows = c.execute("SELECT * FROM filter_bookmarks ORDER BY id ASC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["criteria"] = json.loads(d.pop("criteria_json"))
                except Exception:
                    d["criteria"] = {}
                out.append(d)
            return out

    def add_filter_bookmark(self, name: str, criteria: dict):
        clean_name = str(name or "").strip()[:60]
        if not clean_name:
            return None
        crit = criteria if isinstance(criteria, dict) else {}
        now = int(time.time())
        with self._lock, closing(self._conn()) as c:
            with c:
                cur = c.execute(
                    "INSERT INTO filter_bookmarks(name, criteria_json, created_at) VALUES(?,?,?)",
                    (clean_name, json.dumps(crit, ensure_ascii=False), now),
                )
                return {"id": cur.lastrowid, "name": clean_name, "criteria": crit, "created_at": now}

    def delete_filter_bookmark(self, fb_id: int):
        with self._lock, closing(self._conn()) as c:
            with c:
                c.execute("DELETE FROM filter_bookmarks WHERE id=?", (int(fb_id),))

    # --- Cross-device Listen Later ---
    def list_wantlist(self, limit: int = 200) -> list[dict]:
        with self._lock, closing(self._conn()) as c:
            rows = c.execute(
                "SELECT * FROM wantlist ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(int(limit or 200), 500)),),
            ).fetchall()
            return [dict(r) for r in rows]
    @staticmethod
    def _safe_http_url(raw: str) -> str:
        s = str(raw or "").strip()[:500]
        if not s:
            return ""
        low = s.lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            return ""
        return s

    def add_wantlist_item(self, data: dict) -> dict | None:
        title = str(data.get("title") or data.get("album") or "").strip()[:240]
        if not title:
            return None
        kind = "song" if str(data.get("kind") or "").strip().lower() == "song" else "album"
        artist = str(data.get("artist") or "").strip()[:240]
        album = str(data.get("album") or (title if kind == "album" else "")).strip()[:240]
        cover_url = self._safe_http_url(data.get("cover_url") or "")
        provider = str(data.get("provider") or "").strip().lower()[:40]
        external_id = str(data.get("external_id") or data.get("id") or "").strip()[:120]
        album_id = str(data.get("album_id") or (external_id if kind == "album" else "")).strip()[:120]
        web_url = self._safe_http_url(data.get("web_url") or "")
        album_web_url = self._safe_http_url(data.get("album_web_url") or (web_url if kind == "album" else ""))
        source_note = str(data.get("source_note") or "").strip()[:240]
        album_artist, image_key, release_key = (
            str(data.get(field) or "").strip()[:256]
            for field in ("album_artist", "image_key", "release_key")
        )
        size = data.get("size")
        size = size if type(size) is int and 0 < size < 100000 else 0
        # Keep version terms for new pins, retaining pre-migration keys on exact resaves.
        label = album if kind == "album" else title
        key_base = "".join(c for c in unicodedata.normalize("NFKD", _fold(label)) if c.isalnum())
        want_key = f"{kind}|{norm_key(artist)}|{key_base}"
        now = int(time.time())
        with self._lock, closing(self._conn()) as c:
            with c:
                legacy = f"{kind}|{norm_key(artist)}|{norm_key(label)}"
                if legacy != want_key:
                    previous = c.execute("SELECT title,album FROM wantlist WHERE want_key=?", (legacy,)).fetchone()
                    if previous and _fold(previous["album" if kind == "album" else "title"]) == _fold(label):
                        want_key = legacy
                c.execute(
                    """INSERT INTO wantlist
                       (want_key, kind, title, artist, album, cover_url, provider,
                        external_id, album_id, web_url, album_web_url, source_note, created_at,
                        album_artist, image_key, release_key, size)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(want_key) DO UPDATE SET
                         title=excluded.title,
                         size=COALESCE(NULLIF(excluded.size,0),wantlist.size),
                         album_artist=COALESCE(NULLIF(excluded.album_artist,''),wantlist.album_artist),
                         image_key=CASE
                            WHEN excluded.image_key<>'' THEN excluded.image_key
                            WHEN excluded.release_key<>'' AND excluded.release_key<>wantlist.release_key THEN ''
                            ELSE wantlist.image_key END,
                         release_key=CASE
                            WHEN excluded.release_key<>'' THEN excluded.release_key
                            WHEN excluded.image_key<>'' AND excluded.image_key<>wantlist.image_key THEN ''
                            WHEN excluded.album_artist<>'' AND excluded.album_artist<>wantlist.album_artist THEN ''
                            ELSE wantlist.release_key END,
                         artist=CASE WHEN excluded.artist<>'' THEN excluded.artist ELSE wantlist.artist END,
                         album=CASE WHEN excluded.album<>'' THEN excluded.album ELSE wantlist.album END,
                         cover_url=CASE WHEN excluded.cover_url<>'' THEN excluded.cover_url ELSE wantlist.cover_url END,
                         provider=CASE WHEN excluded.provider<>'' THEN excluded.provider ELSE wantlist.provider END,
                         external_id=CASE WHEN excluded.external_id<>'' THEN excluded.external_id ELSE wantlist.external_id END,
                         album_id=CASE WHEN excluded.album_id<>'' THEN excluded.album_id ELSE wantlist.album_id END,
                         web_url=CASE WHEN excluded.web_url<>'' THEN excluded.web_url ELSE wantlist.web_url END,
                         album_web_url=CASE WHEN excluded.album_web_url<>'' THEN excluded.album_web_url ELSE wantlist.album_web_url END,
                         source_note=CASE WHEN excluded.source_note<>'' THEN excluded.source_note ELSE wantlist.source_note END,
                         created_at=excluded.created_at""",
                    (
                        want_key,
                        kind,
                        title,
                        artist,
                        album,
                        cover_url,
                        provider,
                        external_id,
                        album_id,
                        web_url,
                        album_web_url,
                        source_note,
                        now, album_artist, image_key, release_key, size,
                    ),
                )
                row = c.execute("SELECT * FROM wantlist WHERE want_key=?", (want_key,)).fetchone()
                return dict(row) if row else None

    def delete_wantlist_item(self, item_id: int) -> None:
        with self._lock, closing(self._conn()) as c:
            with c:
                c.execute("DELETE FROM wantlist WHERE id=?", (int(item_id),))
