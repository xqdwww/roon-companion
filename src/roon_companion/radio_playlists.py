import json
import os
import random
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Lock

from .favorites import RADIO_FILENAME, favorite_paths, library_partitions, relative_track
from .file_transactions import atomic_json, edit_library_file
from .lyrics_db import SINGLE_ALBUMS, T2S, norm_key
from .smart_radio import LIVE_PAT as LIVE_PAT
from .smart_radio import classify_radio_tracks, usable_radio_title

STREAM_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".alac", ".aac", ".aiff", ".ogg"}

def publish_playlist(music_root, state_dir, path, lines):
    content = ("\n".join(lines) + "\n").encode("utf-8")
    if any("\r" in line or "\n" in line for line in lines):
        raise ValueError("Playlist paths cannot contain line breaks")

    def write(stage):
        stage.truncate(0)
        stage.write(content)

    return edit_library_file(music_root, state_dir, path, write)


# Each playlist uses relative paths in one configured library partition.
NATIVE_STATIONS = [
    {
        "id": "favorites",
        "filename": RADIO_FILENAME,
        "zone": "",
        "strategy": "favorites",
        "target_tracks": 60,
        "genres": None,
        "desc": "从收藏中轮换精选 60 首，优先播放上一轮未入选的曲目",
    },
    # --- A. 4 Smart Algorithmic Dimensions (Hits / Deep Cuts / New Arrivals / Live) ---
    {
        "id": "hits",
        "filename": "01 🔥 殿堂金曲 · 最火代表作.m3u8",
        "zone": "Library",
        "strategy": "hits",
        "target_tracks": 65,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": None,
        "desc": "多源联网高分传世代表作（Deezer+网易云热评+Apple Music），欧美/华语/日系三语 1/3 均分，全风格通吃",
    },
    {
        "id": "deep_cuts",
        "filename": "02 💎 冷门遗珠 · 深度挖掘.m3u8",
        "zone": "Library",
        "strategy": "deep_cuts",
        "target_tracks": 65,
        "max_per_album": 1,
        "max_per_artist": 2,
        "genres": None,
        "desc": "70% 小众宝藏艺人 + 30% 大牌真·沧海遗珠（逐首联网单曲直搜实测，大牌曲严控真实评论 < 500，零精选/Live/Remix/乱码）",
    },
    {
        "id": "new_arrivals",
        "filename": "03 ✨ 新碟速递 · 最近入库.m3u8",
        "zone": "Library",
        "strategy": "new_arrivals",
        "target_albums": 15,
        "max_per_album": 4,
        "max_albums_per_artist": 2,
        "genres": None,
        "desc": "严格按真实加入曲库时间倒序（不受改歌词/换封面时间干扰），剔除纯音/Demo附赠轨",
    },
    {
        "id": "live",
        "filename": "04 🎤 沉浸现场 · 演唱会 Live.m3u8",
        "zone": "Library",
        "strategy": "live",
        "target_tracks": 60,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": None,
        "desc": "精选高口碑无损现场/演唱会精华曲目（剔除 Opening/MC/掌声过场，三语均衡）",
    },
    # --- B. 7 Curated Genre DNA Stations (100% of your 41 canonical genres, zero overlap) ---
    {
        "id": "chinese",
        "filename": "05 🎙️ 华语流行 · 粤语黄金年代.m3u8",
        "zone": "Library",
        "strategy": "genre_mix",
        "target_tracks": 65,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": ["Mandopop", "Cantopop"],
        "lang_filter": "zh",
        "fresh_boost": True,
        "desc": "纯正华语流行/粤语/民谣/摇滚（剔除蒙古长调与纯器乐，口碑加权 + 每周防重复轮换）",
    },
    {
        "id": "japan",
        "filename": "06 🌸 日系神专 · 东京都市.m3u8",
        "zone": "Library",
        "strategy": "genre_mix",
        "target_tracks": 65,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": ["J-Pop", "J-Rock"],
        "lang_filter": "ja",
        "fresh_boost": True,
        "desc": "全系日本音乐（含椎名林檎/宇多田光/Spitz/米津玄师/坂本龙一/琉球民谣等，口碑加权 + 每周轮换）",
    },
    {
        "id": "western",
        "filename": "07 🎸 欧美经典摇滚 · 民谣与流行.m3u8",
        "zone": "Library",
        "strategy": "genre_mix",
        "target_tracks": 65,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": [
            "Rock", "Classic Rock", "Alternative Rock", "Indie Rock", "BritPop",
            "Hard Rock", "Progressive Rock", "Metal", "Folk", "Folk Rock",
            "Blues", "Blues Rock", "Pop", "Singer/Songwriter", "Country", "Vocal", "World", "Reggae",
        ],
        "exclude_langs": ["zh", "ja"],
        "exclude_groove": True,
        "fresh_boost": True,
        "desc": "欧美摇滚/民谣/蓝调/流行/金属（与 08 律动零重叠，口碑加权 + 每周轮换）",
    },
    {
        "id": "groove",
        "filename": "08 🎧 节奏律动 · 嘻哈灵魂电子.m3u8",
        "zone": "Library",
        "strategy": "groove",
        "target_tracks": 60,
        "max_per_album": 2,
        "max_per_artist": 2,
        "genres": ["Hip-Hop", "R&B", "Soul", "Funk", "Electronic"],
        "fresh_boost": True,
        "desc": "纯正 Hip-Hop/R&B/Soul/Funk/Electronic（严格主风格锁定，绝不混入民谣与抒情摇滚）",
    },
    {
        "id": "jazz",
        "filename": "09 🎷 深夜微醺爵士电台.m3u8",
        "zone": "Jazz",
        "strategy": "genre_mix",
        "target_tracks": 60,
        "max_per_album": 2,
        "genres": None,
        "fresh_boost": True,
        "desc": "爵士专辑精选（新入库爵士专辑优先编排 + 防重复每周轮换）",
    },
    {
        "id": "classical",
        "filename": "10 🎻 沉浸古典音乐厅.m3u8",
        "zone": "Classical",
        "strategy": "full_albums",
        "target_albums": 6,
        "genres": None,
        "fresh_boost": True,
        "desc": "古典专辑精选，每周抽 6 张完整专辑严格按乐章顺序排曲（不重复轮换）",
    },
    {
        "id": "ost",
        "filename": "11 🎬 电影与游戏原声漫游.m3u8",
        "zone": "Soundtrack",
        "strategy": "genre_mix",
        "target_tracks": 60,
        "max_per_album": 2,
        "genres": None,
        "fresh_boost": True,
        "desc": "影视与游戏原声精选（每周防重复轮换）",
    },
    {
        "id": "lights_out",
        "filename": "Lights Out.m3u8",
        "zone": "multi",
        "strategy": "lights_out",
        "genres": None,
        "desc": "按自选歌单顺序跨分区播放",
    },
]

BEST_PAT = re.compile(r"\b(?:best|greatest|hits|essentials?|anthology|collection|ultimate|singles|platinum|gold|classic)\b|精选|金曲|全纪录|全记录|珍藏|精选集|精選", re.I)
NEW_DAYS_SEC = 45 * 86400


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", _nfc(s).lower()).translate(T2S)
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
    # Strip trailing year/format tags like [1998], (2004), [FLAC 24], (Deluxe Edition) so folder matches Roon title 1:1
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）", "", s)
    return re.sub(r"[\W_]+", "", s)

def _natural_sort_key(path: str):
    parts = re.split(r"(\d+)", _nfc(path).lower())
    return [int(p) if p.isdigit() else p for p in parts]

def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except Exception:
        return 0.0

class NativeRadioManager:
    def __init__(self, db, bridge, music_root: str = "", state_dir: str = ""):
        self.db = db
        self.bridge = bridge
        self.lights_out_playlist = getattr(getattr(bridge, "config", None), "lights_out_playlist", None)
        self.music_root = str(music_root or getattr(db, "music_root", "") or "")
        self.state_dir = str(state_dir or os.path.dirname(db.db_path))
        data_dir = os.path.dirname(db.db_path)
        self.cache_path = os.path.join(data_dir, "roon_genre_albums.json")
        self.history_path = os.path.join(data_dir, "playlist_rotation_history.json")
        self.profiles_path = os.path.join(data_dir, "album_profiles.json")
        self.signatures_path = os.path.join(data_dir, "playlist_signatures.json")
        self.scores_path = os.path.join(data_dir, "track_scores.json")
        self.first_seen_path = os.path.join(data_dir, "album_first_seen.json")
        self.genre_to_albums = self._load_cache()   # canonical genre -> [norm_album_title]
        self.album_to_genres = {}                   # norm_album_title -> [genres]
        self.rotation_history = self._load_history()  # station_id -> [recent track/album keys oldest..newest]
        self.playlist_signatures = self._load_signatures()
        self._refresh_lock = Lock()
        self._rebuild_reverse_map()

    def _load_signatures(self) -> dict:
        try:
            if os.path.isfile(self.signatures_path):
                return json.load(open(self.signatures_path, encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_signatures(self):
        try:
            atomic_json(Path(self.signatures_path), self.playlist_signatures)
        except Exception:
            pass

    def _load_history(self) -> dict:
        try:
            if os.path.isfile(self.history_path):
                return json.load(open(self.history_path, encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_history(self):
        try:
            atomic_json(Path(self.history_path), self.rotation_history)
        except Exception:
            pass

    def _load_profiles_by_dir(self) -> dict:
        """Load audited audio-tag & language profiles (dir -> profile) built by SmartRadioEngine."""
        try:
            if os.path.isfile(self.profiles_path):
                raw = json.load(open(self.profiles_path, encoding="utf-8"))
                vals = raw.values() if isinstance(raw, dict) else raw
                return {p["dir"]: p for p in vals if isinstance(p, dict) and p.get("dir")}
        except Exception:
            pass
        return {}

    def _load_cache(self) -> dict:
        try:
            if os.path.isfile(self.cache_path):
                return json.load(open(self.cache_path, encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_cache(self):
        try:
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self.genre_to_albums, f, ensure_ascii=False)
        except Exception:
            pass

    def _rebuild_reverse_map(self):
        m = {}
        for g, albs in self.genre_to_albums.items():
            for na in albs:
                m.setdefault(na, []).append(g)
        self.album_to_genres = m

    def sync_roon_genres(self, genres_needed=None, force=False):
        """Fetch album lists for genres directly from Roon Core over localhost (case-insensitive!)."""
        if not getattr(self.bridge, "connected", False) or not hasattr(self.bridge, "get_genre_albums"):
            return
        # Map lowercase -> exact Roon canonical genre name (e.g. britpop -> BritPop)
        live_map = {
            g["title"].lower(): g["title"] for g in (getattr(self.bridge, "genres_cache", []) or []) if g.get("title")
        }
        if genres_needed:
            targets = []
            for g in genres_needed:
                canon = live_map.get(g.lower(), g)
                if canon not in targets:
                    targets.append(canon)
        else:
            targets = list(live_map.values())

        updated = False
        for g in targets:
            if not force and self.genre_to_albums.get(g):
                continue
            albs = self.bridge.get_genre_albums(g)
            if albs:
                self.genre_to_albums[g] = [_norm(a["title"]) for a in albs if a.get("title")]
                updated = True
        if updated:
            self._save_cache()
            self._rebuild_reverse_map()

    def get_genres_for_album(self, album_title: str) -> list:
        na = _norm(album_title)
        if not na:
            return []
        if not self.album_to_genres and self.bridge and self.bridge.connected:
            self.sync_roon_genres()
        if na in self.album_to_genres:
            return self.album_to_genres[na]
        for k, gs in self.album_to_genres.items():
            if len(k) >= 3 and (na in k or k in na):
                return gs
        return []

    def _load_zone_albums_from_sqlite(self, zone_name: str, with_mtime: bool = False, tracks=None):
        """Instant album grouping from local SQLite tracks_index."""
        with self.db._lock, self.db._conn() as c:
            rows = c.execute(
                "SELECT album, artist, path, title, duration_sec FROM tracks_index WHERE genre=?",
                (zone_name,),
            ).fetchall()
        album_map = {}
        for r in rows:
            if not usable_radio_title(r["title"]):
                continue
            fp = r["path"]
            dp = os.path.dirname(fp)
            base = os.path.basename(dp)
            if re.match(r"^(?:cd|disc|disk|vol\.?)\s*\d+", base, re.I):
                alb_dir = os.path.dirname(dp)
            else:
                alb_dir = dp
            entry = album_map.get(alb_dir)
            if not entry:
                alb_name = _nfc(r["album"] or os.path.basename(alb_dir))
                entry = {
                    "dir": alb_dir,
                    "album": alb_name,
                    "norm_album": _norm(alb_name),
                    "norm_dir": _norm(os.path.basename(alb_dir)),
                    "artist": _nfc(r["artist"] or ""),
                    "norm_artist": _norm(r["artist"] or ""),
                    "files": [],
                    "mtime": 0.0,
                }
                album_map[alb_dir] = entry
            entry["files"].append(fp)
            if tracks is not None:
                tracks[fp] = {"zone": zone_name, "duration_sec": r["duration_sec"], "alb_dir": alb_dir, "title": r["title"],
                              "artist": r["artist"], "album": r["album"]}

        out = list(album_map.values())
        for a in out:
            a["files"].sort(key=_natural_sort_key)
        if with_mtime and out:
            def _get_mt(a):
                return max(_safe_mtime(a["dir"]), _safe_mtime(a["files"][0]))
            with ThreadPoolExecutor(max_workers=24) as ex:
                for a, mt in zip(out, ex.map(_get_mt, out)):
                    a["mtime"] = mt
        return out

    def _filter_by_station(self, albums: list, st: dict, profiles_by_dir: dict) -> list:
        """Precisely filter albums using audited audio tags + language lock from album_profiles.json first."""
        genres = st.get("genres")
        lang_filter = st.get("lang_filter")
        exclude_langs = set(st.get("exclude_langs") or [])
        if not genres and not lang_filter and not exclude_langs:
            return albums

        wanted_g = {g.lower() for g in (genres or [])}
        # Also keep Roon genre fallback for albums not yet profiled
        self.sync_roon_genres(genres_needed=genres) if genres else None
        lower_lookup = {k.lower(): v for k, v in self.genre_to_albums.items()}
        wanted_norms = set()
        for g in (genres or []):
            wanted_norms.update(lower_lookup.get(g.lower(), []))

        hits = []
        for a in albums:
            prof = profiles_by_dir.get(a["dir"])
            if prof:
                plang = prof.get("lang") or ""
                pgenres = {g.lower() for g in (prof.get("genres") or [])}
                if exclude_langs and plang in exclude_langs:
                    continue
                if lang_filter:
                    if plang == lang_filter or (wanted_g and (pgenres & wanted_g)):
                        # Prevent Japanese artist tagged as generic Pop from sneaking into zh, and vice versa
                        if lang_filter == "zh" and plang == "ja":
                            continue
                        if lang_filter == "ja" and plang == "zh":
                            continue
                        hits.append(a)
                    continue
                if wanted_g:
                    if pgenres & wanted_g:
                        hits.append(a)
                    continue
                hits.append(a)
                continue

            # Fallback if album isn't in album_profiles.json yet
            if not wanted_norms:
                hits.append(a)
                continue
            na, nd = a["norm_album"], a["norm_dir"]
            nd_tail = _norm(os.path.basename(a["dir"]).split(" - ", 1)[-1]) if " - " in os.path.basename(a["dir"]) else nd
            if na in wanted_norms or nd in wanted_norms or nd_tail in wanted_norms:
                hits.append(a)
                continue
            if any((len(w) >= 6 and (w in na or w in nd or (len(na) >= 6 and na in w))) for w in wanted_norms):
                hits.append(a)
        return hits

    def _filter_by_genres(self, albums: list, genres: list) -> list:
        return self._filter_by_station(albums, {"genres": genres}, self._load_profiles_by_dir())

    def _pick_tracks_diverse(self, pool: list, target: int, max_per_album: int = 2,
                             front_bias: bool = False, deep_bias: bool = False,
                             fresh_first: list = None, cooldown_files: set = None):
        """
        Anti-repeat diverse track picker:
          Pass 1: Strictly prefer tracks NOT in cooldown_files (fresh unfeatured songs!).
          Pass 2: Only if Pass 1 couldn't fill target (pool fully cycled), allow cooldown tracks as fallback.
        """
        chosen = []
        chosen_set = set()
        cd = cooldown_files or set()

        def pick_from_album(a, allow_cooldown=False):
            fs = [f for f in a["files"] if f not in chosen_set and (allow_cooldown or f not in cd)]
            if not fs:
                return None
            if front_bias and len(a["files"]) >= 5:
                front_all = set(a["files"][:max(4, len(a["files"]) // 2)])
                front = [f for f in fs if f in front_all]
                if front:
                    return random.choice(front)
            elif deep_bias and len(a["files"]) >= 6:
                back_all = set(a["files"][4:])
                back = [f for f in fs if f in back_all]
                if back:
                    return random.choice(back)
            return random.choice(fs)

        # Pass 1 (fresh only), then Pass 2 (cooldown fallback if needed to hit target)
        for allow_cd in (False, True):
            if len(chosen) >= target:
                break
            # Reserve ~25% of slots for newly imported albums on Pass 1
            if not allow_cd and fresh_first:
                fresh_quota = min(max(8, target // 4), len(fresh_first) * max_per_album)
                fpool = list(fresh_first)
                random.shuffle(fpool)
                for _ in range(max_per_album):
                    for a in fpool:
                        if len(chosen) >= fresh_quota:
                            break
                        f = pick_from_album(a, allow_cooldown=False)
                        if f:
                            chosen.append(f)
                            chosen_set.add(f)

            main_pool = list(pool)
            random.shuffle(main_pool)
            for _ in range(max_per_album):
                for a in main_pool:
                    if len(chosen) >= target:
                        break
                    f = pick_from_album(a, allow_cooldown=allow_cd)
                    if f:
                        chosen.append(f)
                        chosen_set.add(f)
                if len(chosen) >= target:
                    break

        random.shuffle(chosen)
        return chosen

    def library_partitions(self) -> dict[str, Path]:
        return library_partitions(self.music_root, self.db.zones)

    @staticmethod
    def _zone_for_station(station: dict, partitions: dict[str, Path]) -> str:
        aliases = {"Library": {"library"}, "Classical": {"classical", "古典"},
                   "Jazz": {"jazz", "爵士"}, "Soundtrack": {"soundtrack", "原声"}}
        role = station["zone"]
        for zone in partitions:
            if zone.casefold() in aliases.get(role, ()):
                return zone
        if role == "Library":
            specialty = aliases["Classical"] | aliases["Jazz"] | aliases["Soundtrack"]
            return next((z for z in partitions if z.casefold() not in specialty), "")
        return ""

    def lights_out_entries(self):
        """One ordered, read-only M3U8 across watched partitions, with no public file paths."""
        playlist = self.lights_out_playlist
        partitions = self.library_partitions()
        if not playlist or not partitions:
            return []
        try:
            lines = playlist.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            return []
        entries = []
        with closing(self.db._conn()) as conn:
            for line in lines:
                name = line.strip()
                if not name or name.startswith("#") or Path(name).is_absolute() or ".." in Path(name).parts:
                    continue
                path = Path(self.music_root).resolve() / name
                if path.suffix.lower() not in STREAM_AUDIO_EXTS:
                    continue
                if not any(relative_track(path, root) for root in partitions.values()):
                    continue
                row = conn.execute(
                    "SELECT path, title, artist, album, genre AS zone FROM tracks_index WHERE path=?",
                    (str(path),),
                ).fetchone()
                if row and row["album"] and usable_radio_title(row["title"]):
                    entries.append(dict(row))
        return entries

    def station_location(self, station: dict) -> tuple[str, Path | None]:
        partitions = self.library_partitions()
        if station["strategy"] == "favorites":
            zone = self.playlist_signatures.get(station["id"], {}).get("zone", "")
        else:
            zone = self._zone_for_station(station, partitions)
        root = partitions.get(zone)
        return zone, root / station["filename"] if root is not None else None

    def _rotate_favorites(self, station: dict, partitions: dict[str, Path]) -> dict | None:
        pools = favorite_paths(self.db, partitions)
        sid = station["id"]
        target = station["target_tracks"]
        previous = self.rotation_history.get(sid, [])
        cooldown = set(previous)
        fresh = {zone: [p for p in paths if str(p) not in cooldown] for zone, paths in pools.items()}
        candidates = [zone for zone, paths in pools.items() if paths]
        old_zone, old_path = self.station_location(station)

        if not candidates:
            if old_path and old_path.is_file():
                edit_library_file(self.music_root, self.state_dir, old_path, None)
            self.playlist_signatures.pop(sid, None)
            self._save_signatures()
            return None

        zone = max(candidates, key=lambda z: (min(target, len(fresh[z])), min(target, len(pools[z])), z == old_zone))
        chosen = random.sample(fresh[zone], min(target, len(fresh[zone])))
        fresh_count = len(chosen)
        if fresh_count < target:
            pool = {str(p): p for p in pools[zone]}
            chosen.extend([pool[p] for p in previous if p in pool][:target - fresh_count])
        random.shuffle(chosen)
        root = partitions[zone]
        path = root / station["filename"]
        lines = [relative_track(track, root) for track in chosen]
        if any(line is None for line in lines):
            raise ValueError("A favorites track is no longer available in this library partition")
        publish_playlist(self.music_root, self.state_dir, path, ["#EXTM3U", *lines])
        if old_path and old_path != path and old_path.is_file():
            edit_library_file(self.music_root, self.state_dir, old_path, None)

        chosen_paths = {str(p) for p in chosen}
        available = {str(p) for pool in pools.values() for p in pool}
        self.rotation_history[sid] = [p for p in previous if p in available - chosen_paths] + [str(p) for p in chosen]
        # Favorites use the playback route's shuffle setting, so no random-start signature is needed.
        self.playlist_signatures[sid] = {"zone": zone, "track_count": len(lines)}
        self._save_history()
        self._save_signatures()
        return {
            "id": sid, "name": path.stem, "zone": zone, "tracks": len(lines),
            "matched_albums": len({p.parent for p in pools[zone]}),
            "fresh_pct": round(100 * fresh_count / len(lines)), "path": str(path),
        }

    def full_sync_and_refresh(self) -> dict:
        """Full new-album-aware pipeline: refresh Roon cache + re-scan local paths + rebuild M3U8 playlists."""
        if getattr(self.bridge, "connected", False) and hasattr(self.bridge, "refresh_library_cache"):
            self.bridge.refresh_library_cache()
        self._quick_scan_new_nas_files()
        return self.generate_all_playlists(force_genre_sync=False)

    def _quick_scan_new_nas_files(self) -> int:
        """20-thread fast incremental scan with per-zone mount/error isolation:
        only zones that scan cleanly with > 0 live files may prune deleted rows."""
        if not bool(self.music_root and os.path.isdir(self.music_root)):
            return 0
        partitions = self.library_partitions()
        AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".dsf", ".wav", ".alac", ".aac"}
        with self.db._lock, self.db._conn() as c:
            existing_rows = c.execute("SELECT path, genre FROM tracks_index").fetchall()
        existing = {r[0] for r in existing_rows}
        existing_by_zone: dict[str, set[str]] = {z: set() for z in partitions}
        for p, z in existing_rows:
            if z in existing_by_zone:
                existing_by_zone[z].add(p)
            else:
                for az in partitions:
                    if p.startswith(os.path.join(self.music_root, az) + os.sep):
                        existing_by_zone[az].add(p)
                        break

        # Build list of (zone_name, zone_root, top_entry_path) for parallel walk
        tasks = []
        zone_scan_ok = {z: False for z in partitions}
        for z in partitions:
            zp = str(partitions[z])
            try:
                z_tasks = []
                for entry in os.scandir(zp):
                    if entry.name.startswith((".", "_")):
                        continue
                    if entry.is_dir(follow_symlinks=False) and Path(entry.path) not in partitions.values():
                        z_tasks.append((z, zp, entry.path))
                tasks.extend(z_tasks)
                tasks.append((z, zp, zp))
                zone_scan_ok[z] = True
            except Exception as e:
                print(f"[NativeRadio] zone scandir error ({z}): {e}", flush=True)
                zone_scan_ok[z] = False

        def _walk_one(item):
            z, zp, root_p = item
            found = []
            seen = []
            had_error = False
            def _on_err(_err):
                nonlocal had_error
                had_error = True
            for dp, dns, fns in os.walk(root_p, onerror=_on_err):
                dns[:] = [
                    d for d in dns
                    if root_p != zp and not d.startswith((".", "_"))
                    and Path(dp, d) not in partitions.values()
                ]
                for f in fns:
                    if f.startswith(".") or os.path.splitext(f)[1].lower() not in AUDIO_EXTS:
                        continue
                    fp = os.path.join(dp, f)
                    if os.path.islink(fp) or not os.path.isfile(fp):
                        continue
                    seen.append(fp)
                    if fp in existing:
                        continue
                    rel = os.path.relpath(fp, zp)
                    parts = [_nfc(p) for p in rel.split(os.sep)]
                    fn = os.path.splitext(parts[-1])[0]
                    tit = re.sub(r"^(?:\d{1,2}[-.]\s*)?\d{1,3}\s*[-._)]*\s*", "", fn).strip() or fn
                    dirs = parts[:-1]
                    if dirs and re.match(r"^(?:cd|disc|disk|vol\.?)\s*\d+", dirs[-1], re.I):
                        dirs = dirs[:-1]
                    alb = dirs[-1] if len(dirs) >= 1 else ""
                    art = dirs[-2] if len(dirs) >= 2 else ""
                    if not art and " - " in alb:
                        art, alb = [x.strip() for x in alb.split(" - ", 1)]
                    found.append((norm_key(tit), norm_key(art), norm_key(alb), tit, art, alb, z, fp))
            return z, found, seen, had_error

        new_rows = []
        live_by_zone: dict[str, set[str]] = {z: set() for z in partitions}
        with ThreadPoolExecutor(max_workers=20) as ex:
            for z, chunk, seen, had_err in ex.map(_walk_one, tasks):
                if had_err:
                    zone_scan_ok[z] = False
                if chunk:
                    new_rows.extend(chunk)
                if seen:
                    live_by_zone[z].update(seen)

        # Per-zone safety guard: prune dead rows ONLY inside zones that scanned cleanly with > 0 live files!
        dead_paths = []
        for z in partitions:
            if zone_scan_ok[z] and len(live_by_zone[z]) > 0:
                dead_paths.extend(existing_by_zone[z] - live_by_zone[z])

        if new_rows or dead_paths:
            with self.db._lock, self.db._conn() as c:
                if dead_paths:
                    c.executemany("DELETE FROM tracks_index WHERE path=?", [(p,) for p in dead_paths])
                if new_rows:
                    c.executemany(
                        """INSERT OR REPLACE INTO tracks_index
                           (norm_title, norm_artist, norm_album, title, artist, album, genre, path)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        new_rows,
                    )
                self.db.indexed_count = c.execute("SELECT COUNT(*) AS n FROM tracks_index").fetchone()["n"]
            print(f"[NativeRadio] NAS sync: +{len(new_rows)} new, -{len(dead_paths)} removed (total indexed: {self.db.indexed_count})", flush=True)
        return len(new_rows) + len(dead_paths)

    def generate_all_playlists(self, force_genre_sync: bool = False) -> dict:
        with self._refresh_lock:
            return self._generate_all_playlists(force_genre_sync)

    def _generate_all_playlists(self, force_genre_sync: bool) -> dict:
        """Generate native M3U8 playlists under configured library partitions."""
        if not bool(self.music_root and os.path.isdir(self.music_root)):
            return {"ok": False, "error": "NAS 未挂载"}
        t0 = time.time()

        needed_g = []
        for st in NATIVE_STATIONS:
            if st["genres"]:
                needed_g.extend(st["genres"])
        self.sync_roon_genres(genres_needed=needed_g, force=force_genre_sync)

        partitions = self.library_partitions()
        main_zone = self._zone_for_station({"zone": "Library"}, partitions)
        track_scores = {}
        zone_cache = {
            z: self._load_zone_albums_from_sqlite(z, with_mtime=True, tracks=track_scores)
            for z in partitions
        }

        now = time.time()
        stats = self.db.get_stats()
        recent_albums = {_norm(r.get("album") or "") for r in stats.get("recent", [])}

        # Artist album count in the main library distinguishes established artists from hidden gems.
        artist_alb_cnt = {}
        for a in zone_cache.get(main_zone, []):
            if a["norm_artist"]:
                artist_alb_cnt[a["norm_artist"]] = artist_alb_cnt.get(a["norm_artist"], 0) + 1

        profiles_by_dir = self._load_profiles_by_dir()
        # Scores are optional. Match them to the current index before applying station filters.
        try:
            with open(self.scores_path, encoding="utf-8") as stream:
                scores = json.load(stream)
        except (OSError, ValueError):
            scores = {}
        for fp, track in track_scores.items():
            saved = scores.get(fp) if isinstance(scores, dict) else None
            if isinstance(saved, dict) and all(
                not saved.get(k) or saved[k] == track[k] for k in ("title", "album", "artist")
            ):
                track = track_scores[fp] = {**saved, **track}
            track["norm_artist"] = _norm(track["artist"])
            track["norm_title"] = _norm(track["title"])
            track["is_danqu"] = track["album"] in SINGLE_ALBUMS
            genres = self.album_to_genres.get(_norm(track["album"]))
            if genres:
                track["genres"] = genres
        album_first_seen = {}
        if os.path.isfile(self.first_seen_path):
            try:
                album_first_seen = json.load(open(self.first_seen_path, encoding="utf-8"))
            except Exception:
                album_first_seen = {}

        def _pick_from_scored(cands: list, target: int, score_key: str = "fame_score",
                              max_per_artist: int = 2, max_per_album: int = 2,
                              cooldown_files: set = None, dedup_songs: bool = True,
                              weighted: bool = True, already_picked: list = None,
                              steep: bool = False):
            """Data-driven picker with artist/album caps (respecting already_picked!), song-title dedup, anti-repeat cooldown & score weighting."""
            cd = cooldown_files or set()
            chosen = []
            chosen_set = set(already_picked or [])
            art_cnt = {}
            alb_cnt = {}
            song_keys = set()
            for pfp in (already_picked or []):
                pm = track_scores.get(pfp) or {}
                pna = pm.get("norm_artist") or _norm(pm.get("artist", ""))
                pad = pm.get("alb_dir") or os.path.dirname(pfp)
                if pna:
                    art_cnt[pna] = art_cnt.get(pna, 0) + 1
                alb_cnt[pad] = alb_cnt.get(pad, 0) + 1
                song_keys.add((pna, pm.get("norm_title") or _norm(pm.get("title", ""))))

            # Pre-deduplicate same (norm_artist, norm_title) keeping highest score + lossless
            if dedup_songs:
                best_by_song = {}
                for fp, meta in cands:
                    sk = (meta.get("norm_artist") or _norm(meta.get("artist", "")),
                          meta.get("norm_title") or _norm(meta.get("title", "")))
                    sc = float(meta.get(score_key) or 0) + (1.5 if meta.get("is_lossless") else 0.0)
                    prev = best_by_song.get(sk)
                    if not prev or sc > prev[0]:
                        best_by_song[sk] = (sc, fp, meta)
                deduped = [(fp, meta) for _, fp, meta in best_by_song.values()]
            else:
                deduped = list(cands)

            for allow_cd in (False, True):
                if len(chosen) >= target:
                    break
                avail = [(fp, meta) for fp, meta in deduped if fp not in chosen_set and (allow_cd or fp not in cd)]
                if not avail:
                    continue
                if weighted:
                    if steep:
                        # Steep crown-jewel preference for 01 殿堂金曲: #1-#3 iconic masterpieces dominate!
                        avail.sort(key=lambda item: ((max(1.0, float(item[1].get(score_key) or 60.0) - 58.0)) ** 2.6) * (0.25 + 0.75 * random.random()), reverse=True)
                    else:
                        avail.sort(key=lambda item: (float(item[1].get(score_key) or 30.0) + 15.0) * (random.random() ** 0.55), reverse=True)
                else:
                    random.shuffle(avail)
                for fp, meta in avail:
                    if len(chosen) >= target:
                        break
                    na = meta.get("norm_artist") or _norm(meta.get("artist", ""))
                    ad = meta.get("alb_dir") or os.path.dirname(fp)
                    sk = (na, meta.get("norm_title") or _norm(meta.get("title", "")))
                    if na and max_per_artist > 0 and art_cnt.get(na, 0) >= max_per_artist:
                        continue
                    if max_per_album > 0 and alb_cnt.get(ad, 0) >= max_per_album:
                        continue
                    if dedup_songs and sk in song_keys:
                        continue
                    chosen.append(fp)
                    chosen_set.add(fp)
                    if na:
                        art_cnt[na] = art_cnt.get(na, 0) + 1
                    alb_cnt[ad] = alb_cnt.get(ad, 0) + 1
                    song_keys.add(sk)
            return chosen

        classify_radio_tracks(track_scores, profiles_by_dir)
        for row in track_scores.values():
            if (row["is_live"] or row["is_remix_bonus"] or row["is_non_vocal"]
                    or row["lang"] not in {"en", "ja", "zh"}):
                row["gem_tier"] = ""

        summary = []
        try:
            favorites = self._rotate_favorites(NATIVE_STATIONS[0], partitions)
            if favorites:
                summary.append(favorites)
        except (OSError, ValueError):
            return {"ok": False, "error": "Favorites playlist could not be saved", "stations": summary}

        new_history = dict(self.rotation_history)
        for st in NATIVE_STATIONS[1:]:
            sid = st["id"]
            if sid == "lights_out":
                entries = self.lights_out_entries()
                if entries:
                    summary.append({"id": sid, "name": "Lights Out", "zone": "multi", "tracks": len(entries)})
                continue
            z = self._zone_for_station(st, partitions)
            if not z:
                continue
            zroot = str(partitions[z])
            all_z = list(zone_cache.get(z, []))
            strat = st["strategy"]
            chosen_files = []
            chosen_album_dirs = []
            matched_cnt = len(all_z)
            pool_track_count = sum(len(a["files"]) for a in all_z)
            prev_hist = list(self.rotation_history.get(sid, []))
            cooldown_set = set(prev_hist)
            max_art = st.get("max_per_artist", 2)
            max_alb = st.get("max_per_album", 2)

            if strat == "hits":
                # Balanced 1/3 Western + 1/3 Chinese/Canto + 1/3 Japanese Hall of Fame Anthems (all genres!)
                # STRICT SIGNATURE-HIT GATE: MUST be artist's real Top 10 online (best_rank <= 10) AND Top 5 owned song!
                mf_scores = [
                    (fp, m) for fp, m in track_scores.items()
                    if m.get("zone") == z
                    and not m.get("is_junk") and not m.get("is_hits_excluded")
                    and not m.get("is_live") and not m.get("is_non_vocal")
                    and not m.get("is_garbled") and not m.get("is_remix_bonus")
                    and not m.get("has_studio_dup")
                    and int(m.get("best_rank") or 999) <= 10
                    and int(m.get("artist_owned_rank") or 999) <= 5
                ]
                quotas = [("en", 22, 78.0), ("zh", 22, 76.0), ("ja", 21, 70.0)]
                picked = []
                matched_dirs = set()
                for lg, qn, min_sc in quotas:
                    lg_pool = [(fp, m) for fp, m in mf_scores if m.get("lang") == lg and float(m.get("fame_score") or 0) >= min_sc]
                    lg_pool.sort(key=lambda x: -float(x[1].get("fame_score") or 0))
                    top_pool = lg_pool[:max(qn * 5, 110)]
                    for _, m in top_pool:
                        matched_dirs.add(m.get("alb_dir"))
                    part = _pick_from_scored(
                        top_pool, qn, score_key="fame_score",
                        max_per_artist=max_art, max_per_album=max_alb,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True,
                        already_picked=picked, steep=True,
                    )
                    picked.extend(part)
                matched_cnt = len(matched_dirs)
                pool_track_count = len(mf_scores)
                chosen_files = picked
                random.shuffle(chosen_files)

            elif strat == "deep_cuts":
                # 70% Verified Indie/Boutique Artists (45 tracks) + 30% Online-Verified Major-Artist Deep Cuts (20 tracks, <500 comments!)
                indie_pool = [(fp, m) for fp, m in track_scores.items()
                              if m.get("zone") == z and not m.get("is_junk") and not m.get("is_garbled")
                              and m.get("gem_tier") == "indie" and float(m.get("gem_score") or 0) >= 60.0]
                deep_pool = [(fp, m) for fp, m in track_scores.items()
                             if m.get("zone") == z and not m.get("is_junk") and not m.get("is_garbled")
                             and m.get("gem_tier") == "deep_cut" and float(m.get("gem_score") or 0) >= 60.0]
                picked = []
                # 1) 70% Indie/Niche Gems (45 tracks: en 23 + zh 11 + ja 11, fallback respects max_per_artist/album!)
                for lg, qn in [("en", 23), ("zh", 11), ("ja", 11)]:
                    lg_pool = [(fp, m) for fp, m in indie_pool if m.get("lang") == lg]
                    part = _pick_from_scored(
                        lg_pool, qn, score_key="gem_score",
                        max_per_artist=2, max_per_album=1,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked,
                    )
                    picked.extend(part)
                if len(picked) < 45:
                    extra = _pick_from_scored(
                        indie_pool, 45 - len(picked), score_key="gem_score",
                        max_per_artist=2, max_per_album=1,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked,
                    )
                    picked.extend(extra)
                # 2) 30% Online-Verified Major-Artist Deep Cuts (20 tracks: en 8 + zh 6 + ja 6, max 1 track per major artist!)
                deep_picked = []
                for lg, qn in [("en", 8), ("zh", 6), ("ja", 6)]:
                    lg_pool = [(fp, m) for fp, m in deep_pool if m.get("lang") == lg]
                    part = _pick_from_scored(
                        lg_pool, qn, score_key="gem_score",
                        max_per_artist=1, max_per_album=1,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked + deep_picked,
                    )
                    deep_picked.extend(part)
                if len(deep_picked) < 20:
                    extra_d = _pick_from_scored(
                        deep_pool, 20 - len(deep_picked), score_key="gem_score",
                        max_per_artist=1, max_per_album=1,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked + deep_picked,
                    )
                    deep_picked.extend(extra_d)
                picked.extend(deep_picked)
                matched_cnt = len({m.get("alb_dir") for _, m in (indie_pool + deep_pool)})
                pool_track_count = len(indie_pool) + len(deep_pool)
                chosen_files = picked
                random.shuffle(chosen_files)

            elif strat == "new_arrivals":
                # Strictly sorted by immutable album_first_seen (strip trailing spaces so folders match 100%!), capped max 2 albums/artist!
                def _added_ts(a):
                    return album_first_seen.get(_nfc(a["dir"]).strip(), 0)
                non_danqu = [a for a in all_z if os.path.basename(a["dir"]).strip() != "单曲"]
                sorted_new = sorted(non_danqu, key=_added_ts, reverse=True)
                picks = []
                art_alb_seen = {}
                max_alb_per_art = st.get("max_albums_per_artist", 2)
                for a in sorted_new:
                    if len(picks) >= st.get("target_albums", 15):
                        break
                    na = a["norm_artist"]
                    if na and art_alb_seen.get(na, 0) >= max_alb_per_art:
                        continue
                    picks.append(a)
                    if na:
                        art_alb_seen[na] = art_alb_seen.get(na, 0) + 1
                matched_cnt = len(picks)
                cap = st.get("max_per_album", 4)
                seen_new_songs = set()
                for a in picks:
                    # Exclude junk & garbled tracks, dedup songs across albums (e.g. Spitz Live vs Studio), prefer highest-scored tracks!
                    clean_fs = [
                        f for f in a["files"]
                        if not (track_scores.get(f) or {}).get("is_junk")
                        and not (track_scores.get(f) or {}).get("is_garbled")
                        and not (track_scores.get(f) or {}).get("is_remix_bonus")
                        and not (track_scores.get(f) or {}).get("is_non_vocal")
                    ]
                    fs = clean_fs
                    fs.sort(key=lambda f: -float((track_scores.get(f) or {}).get("fame_score") or 0))
                    take = []
                    for pass_cd in (False, True):
                        for f in fs:
                            if len(take) >= cap:
                                break
                            if f in take or (not pass_cd and f in cooldown_set):
                                continue
                            m = track_scores.get(f) or {}
                            sk = (m.get("norm_artist", ""), m.get("norm_title", ""))
                            if sk[1] and sk in seen_new_songs:
                                continue
                            take.append(f)
                            if sk[1]:
                                seen_new_songs.add(sk)
                    chosen_files.extend(take)

            elif strat == "live":
                live_pool = [
                    (fp, m) for fp, m in track_scores.items()
                    if m.get("zone") == z and m.get("is_live")
                    and not m.get("is_junk") and not m.get("is_garbled")
                    and (m.get("live_score") is None or float(m["live_score"]) >= 58.0)
                ]
                matched_cnt = len({m.get("alb_dir") for _, m in live_pool})
                pool_track_count = len(live_pool)
                quotas = [("en", 24), ("zh", 20), ("ja", 16)]
                picked = []
                for lg, qn in quotas:
                    lg_pool = [(fp, m) for fp, m in live_pool if m.get("lang") == lg]
                    part = _pick_from_scored(
                        lg_pool, qn, score_key="live_score",
                        max_per_artist=max_art, max_per_album=max_alb,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked,
                    )
                    picked.extend(part)
                if len(picked) < st["target_tracks"]:
                    rem = _pick_from_scored(
                        live_pool, st["target_tracks"] - len(picked), score_key="live_score",
                        max_per_artist=max_art, max_per_album=max_alb,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True, already_picked=picked,
                    )
                    picked.extend(rem)
                chosen_files = picked
                random.shuffle(chosen_files)

            elif strat == "groove":
                g_pool = [
                    (fp, m) for fp, m in track_scores.items()
                    if m.get("zone") == z and m.get("is_groove") and not m.get("is_live")
                    and not m.get("is_junk") and not m.get("is_garbled")
                    and not m.get("has_studio_dup")
                ]
                matched_cnt = len({m.get("alb_dir") for _, m in g_pool})
                pool_track_count = len(g_pool)
                chosen_files = _pick_from_scored(
                    g_pool, st.get("target_tracks", 60), score_key="fame_score",
                    max_per_artist=max_art, max_per_album=max_alb,
                    cooldown_files=cooldown_set, dedup_songs=True, weighted=True,
                )
                random.shuffle(chosen_files)

            elif strat == "full_albums":
                pool = self._filter_by_station(all_z, st, profiles_by_dir)
                matched_cnt = len(pool)
                CLASSICAL_SKIP_RE = re.compile(r"\b(?:applause|spoken|commentary|interview|tuning|announcement|introduction\s+by)\b|掌[声聲]|致[词詞]|[开開][场場]白", re.I)
                if pool:
                    # Anti-repeat at whole-album level so classical rotations don't repeat albums for ~20+ rounds!
                    fresh_pool = [a for a in pool if a["dir"] not in cooldown_set and a["norm_album"] not in recent_albums]
                    recent_new = [a for a in fresh_pool if (now - album_first_seen.get(_nfc(a["dir"]).strip(), 0)) < NEW_DAYS_SEC]
                    picks = []
                    if recent_new:
                        picks.extend(random.sample(recent_new, min(2, len(recent_new))))
                    rem_fresh = [a for a in fresh_pool if a not in picks]
                    need = max(0, st.get("target_albums", 6) - len(picks))
                    if rem_fresh and need > 0:
                        picks.extend(random.sample(rem_fresh, min(need, len(rem_fresh))))
                    # Fallback if whole pool cycled
                    need = max(0, st.get("target_albums", 6) - len(picks))
                    if need > 0:
                        rem_all = [a for a in pool if a not in picks]
                        if rem_all:
                            picks.extend(random.sample(rem_all, min(need, len(rem_all))))
                    for a in picks:
                        chosen_album_dirs.append(a["dir"])
                        clean_cl = [f for f in a["files"] if not CLASSICAL_SKIP_RE.search(os.path.basename(f))]
                        chosen_files.extend(f for f in clean_cl if not
                                            CLASSICAL_SKIP_RE.search(track_scores[f]["title"]))

            else:  # genre_mix (05 华语, 06 日系, 07 欧美, 09 爵士, 11 原声) — score-weighted & strictly guarded!
                if z == main_zone:
                    lg_want = st.get("lang_filter")
                    ex_groove = bool(st.get("exclude_groove"))
                    cands = []
                    for fp, m in track_scores.items():
                        if m.get("zone") != z or m.get("is_junk") or m.get("is_garbled") or m.get("is_danqu") or m.get("has_studio_dup") or m.get("is_remix_bonus"):
                            continue
                        if lg_want == "zh":
                            # Pure Mandopop/Cantopop/Chinese folk/rock (excludes Mongolian long-song & solo guqin/piano)
                            if m.get("lang") != "zh" or m.get("is_non_vocal"):
                                continue
                        elif lg_want == "ja":
                            # Full Japanese scope (keeps 坂本龍一, 琉球的哀華, 岸部眞明, 吉田兄弟, vocal J-Pop/J-Rock!)
                            if m.get("lang") != "ja":
                                continue
                        else:
                            if m.get("lang") != "en" or m.get("is_non_vocal"):
                                continue
                            if ex_groove and m.get("is_groove"):
                                continue
                        cands.append((fp, m))
                    matched_cnt = len({m.get("alb_dir") for _, m in cands})
                    pool_track_count = len(cands)
                    chosen_files = _pick_from_scored(
                        cands, st.get("target_tracks", 65), score_key="fame_score",
                        max_per_artist=max_art, max_per_album=max_alb,
                        cooldown_files=cooldown_set, dedup_songs=True, weighted=True,
                    )
                    random.shuffle(chosen_files)
                elif sid in {"jazz", "ost"}:
                    cands = [(fp, m) for fp, m in track_scores.items() if m.get("zone") == z and not m.get("is_junk") and not m.get("is_garbled")]
                    matched_cnt = len({m.get("alb_dir") for _, m in cands})
                    pool_track_count = len(cands)
                    chosen_files = _pick_from_scored(
                        cands, st.get("target_tracks", 60), score_key="fame_score",
                        max_per_artist=(2 if sid == "jazz" else 0), max_per_album=max_alb,
                        cooldown_files=cooldown_set, dedup_songs=(sid == "jazz"), weighted=(sid == "jazz"),
                    )
                    random.shuffle(chosen_files)
                else:
                    pool = self._filter_by_station(all_z, st, profiles_by_dir)
                    matched_cnt = len(pool)
                    pool_track_count = sum(len(a["files"]) for a in pool)
                    fresh = [a for a in pool if (now - a["mtime"]) < NEW_DAYS_SEC] if st.get("fresh_boost") else []
                    chosen_files = self._pick_tracks_diverse(
                        pool,
                        st.get("target_tracks", 60),
                        max_per_album=max_alb,
                        fresh_first=fresh,
                        cooldown_files=cooldown_set,
                    )

            relative_paths = {
                fp: relative_track(Path(fp), Path(zroot)) for fp in chosen_files
            }
            chosen_files = [fp for fp in chosen_files if relative_paths[fp] is not None]
            if not chosen_files:
                continue

            # Update anti-repeat rotation ledger (retain ~5 recent weekly rounds, capped at 75% of pool!)
            if strat == "full_albums":
                new_ratio = round(sum(1 for d in chosen_album_dirs if d not in cooldown_set) / max(1, len(chosen_album_dirs)) * 100)
                hist_cap = max(len(chosen_album_dirs) * 3, int(matched_cnt * 0.75))
                merged = [d for d in prev_hist if d not in set(chosen_album_dirs)] + chosen_album_dirs
                new_history[sid] = merged[-hist_cap:]
            else:
                new_ratio = round(sum(1 for f in chosen_files if f not in cooldown_set) / max(1, len(chosen_files)) * 100)
                total_pool_tracks = max(len(chosen_files), pool_track_count)
                hist_cap = min(max(len(chosen_files) * 5, 320), max(len(chosen_files), int(total_pool_tracks * 0.75)))
                cset = set(chosen_files)
                merged = [f for f in prev_hist if f not in cset] + chosen_files
                new_history[sid] = merged[-hist_cap:]

            m3u_path = os.path.join(zroot, st["filename"])
            lines = ["#EXTM3U", *(relative_paths[fp] for fp in chosen_files)]
            try:
                publish_playlist(self.music_root, self.state_dir, Path(m3u_path), lines)
            except (OSError, ValueError):
                return {"ok": False, "error": "Playlist could not be saved", "stations": summary}
            summary.append({
                "id": st["id"],
                "name": os.path.splitext(st["filename"])[0],
                "zone": z,
                "tracks": len(chosen_files),
                "matched_albums": matched_cnt,
                "fresh_pct": new_ratio,
                "path": m3u_path,
            })

        self.rotation_history = new_history
        self._save_signatures()
        self._save_history()
        result = {
            "ok": True,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "generated_ts": int(time.time()),
            "elapsed_sec": round(time.time() - t0, 2),
            "stations": summary,
        }
        self.db.set_setting("last_m3u_refresh", result)
        self.db.set_setting("last_m3u_refresh_ts", result["generated_ts"])
        print(f"[NativeRadio] Refreshed {len(summary)} tailored M3U8 radio playlists ({sum(x['tracks'] for x in summary)} tracks) in {result['elapsed_sec']}s", flush=True)
        return result

    def pick_stream_tracks(self, station_id: str) -> list:
        """Build a local stream queue from a generated station or the full library."""
        if station_id == "lights_out":
            return [entry["path"] for entry in self.lights_out_entries()]
        if station_id == "all":
            all_files = []
            for z in self.library_partitions():
                for a in self._load_zone_albums_from_sqlite(z):
                    all_files.extend(a["files"])
            random.shuffle(all_files)
            return all_files

        st = next((s for s in NATIVE_STATIONS if s["id"] == station_id), None)
        if not st:
            return []
        zone, m3u_path = self.station_location(st)
        if m3u_path is None:
            return []
        zroot = m3u_path.parent
        if m3u_path.is_file():
            files = []
            with open(m3u_path, encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    s = ln.strip()
                    if not s or s.startswith("#") or os.path.isabs(s):
                        continue
                    cand = os.path.realpath(os.path.join(zroot, s))
                    if (
                        relative_track(Path(cand), zroot) is not None
                        and os.path.splitext(cand)[1].lower() in STREAM_AUDIO_EXTS
                    ):
                        files.append(cand)
            return files
        return []
