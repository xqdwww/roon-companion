import hashlib
import json
import math
import os
import random
import re
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from .file_transactions import atomic_json
from .lyrics_db import T2S
from .recording import _cached_release_row, _recording_title_key

LOSSLESS_EXTS = {".flac", ".wav", ".aiff", ".aif", ".alac", ".dsf", ".dff", ".ape", ".wv"}
LOSSY_EXTS = {".mp3", ".aac", ".opus", ".mp2"}


def album_directory(path):
    directory = os.path.dirname(path)
    if re.fullmatch(r"(?:cd|disc|disk|vol\.?)\s*\d+", os.path.basename(directory), re.I):
        return os.path.dirname(directory)
    return directory


def album_lossless(paths):
    formats = set()
    for path in paths:
        ext = Path(path).suffix.lower()
        if ext == ".m4a":
            try:
                codec = MP4(path).info.codec
                ext = ".alac" if codec == "alac" else ".aac" if codec.startswith("mp4a") else ext
            except (OSError, ValueError):
                pass
        formats.add(ext)
    if formats and formats <= LOSSLESS_EXTS:
        return "lossless", True
    if formats & LOSSY_EXTS:
        return ("mixed" if formats & LOSSLESS_EXTS else "lossy"), False
    return "unknown", None


# Fine-grained affinity graph across the 41 canonical Roon genres (symmetric weights 0..1)
GENRE_AFFINITY_PAIRS = [
    ("Mandopop", "Cantopop", 0.85),
    ("Mandopop", "Pop", 0.45),
    ("Cantopop", "Pop", 0.45),
    ("Mandopop", "Folk", 0.40),
    ("J-Pop", "J-Rock", 0.80),
    ("J-Pop", "Pop", 0.35),
    ("J-Rock", "Alternative Rock", 0.55),
    ("J-Rock", "Rock", 0.50),
    ("Rock", "Classic Rock", 0.85),
    ("Rock", "Alternative Rock", 0.78),
    ("Rock", "Indie Rock", 0.72),
    ("Rock", "BritPop", 0.75),
    ("Rock", "Hard Rock", 0.72),
    ("Rock", "Progressive Rock", 0.70),
    ("Rock", "Folk Rock", 0.75),
    ("Rock", "Blues Rock", 0.78),
    ("Alternative Rock", "Indie Rock", 0.88),
    ("Alternative Rock", "BritPop", 0.85),
    ("Indie Rock", "BritPop", 0.82),
    ("Classic Rock", "Hard Rock", 0.80),
    ("Classic Rock", "Blues Rock", 0.82),
    ("Classic Rock", "Progressive Rock", 0.78),
    ("Classic Rock", "Folk Rock", 0.75),
    ("Hard Rock", "Metal", 0.72),
    ("Progressive Rock", "Metal", 0.50),
    ("Folk", "Folk Rock", 0.85),
    ("Folk", "Singer/Songwriter", 0.88),
    ("Folk", "Country", 0.65),
    ("Folk", "Blues", 0.60),
    ("Folk", "New Age", 0.45),
    ("Singer/Songwriter", "Pop", 0.55),
    ("Singer/Songwriter", "Vocal", 0.65),
    ("Blues", "Blues Rock", 0.85),
    ("Blues", "Soul", 0.65),
    ("Blues", "Jazz", 0.55),
    ("Soul", "R&B", 0.88),
    ("Soul", "Funk", 0.85),
    ("R&B", "Funk", 0.78),
    ("R&B", "Hip-Hop", 0.68),
    ("Funk", "Hip-Hop", 0.55),
    ("Funk", "Jazz Fusion", 0.65),
    ("Electronic", "Pop", 0.45),
    ("Electronic", "New Age", 0.50),
    ("Electronic", "Alternative Rock", 0.45),
    ("Jazz", "Vocal Jazz", 0.88),
    ("Jazz", "Jazz Fusion", 0.78),
    ("Vocal Jazz", "Vocal", 0.72),
    ("New Age", "Instrumental", 0.88),
    ("New Age", "Soundtrack", 0.55),
    ("Instrumental", "Soundtrack", 0.55),
    ("Soundtrack", "Video Game Music", 0.78),
    ("Classical", "Symphony", 0.85),
    ("Classical", "Concerto", 0.85),
    ("Classical", "Chamber music", 0.85),
    ("Classical", "Orchestral", 0.85),
    ("Classical", "Choral", 0.75),
    ("Classical", "Opera", 0.72),
    ("Symphony", "Orchestral", 0.92),
    ("Symphony", "Concerto", 0.82),
    ("Concerto", "Orchestral", 0.82),
    ("Chamber music", "Concerto", 0.55),
    ("Choral", "Opera", 0.75),
]

# Jarring vibe clashes to actively penalize
CLASH_PAIRS = {
    frozenset(("Metal", "New Age")),
    frozenset(("Metal", "Folk")),
    frozenset(("Metal", "Vocal Jazz")),
    frozenset(("Metal", "Mandopop")),
    frozenset(("Metal", "Cantopop")),
    frozenset(("Hard Rock", "New Age")),
    frozenset(("Hip-Hop", "Folk")),
    frozenset(("Hip-Hop", "New Age")),
    frozenset(("Hip-Hop", "Classical")),
    frozenset(("Hip-Hop", "Country")),
    frozenset(("Opera", "Rock")),
    frozenset(("Opera", "Hip-Hop")),
}

# Classical era/temperament clusters so Baroque stays with Baroque, Romantic Piano stays with Romantic Piano
CLASSICAL_ERA_GROUPS = {
    "baroque": ["巴赫", "bach", "亨德尔", "handel", "维瓦尔第", "vivaldi", "斯卡拉蒂", "scarlatti", "拉莫", "rameau", "珀塞尔", "purcell", "泰勒曼", "telemann", "科雷利", "corelli", "蒙特威尔第"],
    "classical": ["莫扎特", "mozart", "海顿", "haydn", "贝多芬", "beethoven", "舒伯特", "schubert", "格鲁克", "博凯里尼"],
    "romantic_lyrical": ["肖邦", "chopin", "舒曼", "schumann", "李斯特", "liszt", "门德尔松", "mendelssohn", "勃拉姆斯", "brahms", "德彪西", "debussy", "拉威尔", "ravel", "福雷", "faure", "格里格", "grieg", "萨蒂", "satie", "圣桑", "拉赫玛尼诺夫", "rachmanin"],
    "romantic_epic": ["柴可夫斯基", "tchaikovsky", "马勒", "mahler", "布鲁克纳", "bruckner", "瓦格纳", "wagner", "德沃夏克", "dvorak", "柏辽兹", "西贝柳斯", "埃尔加", "理查施特劳斯", "strauss", "穆索尔斯基", "里姆斯基", "威尔第", "普契尼"],
    "modern_20c": ["斯特拉文斯基", "stravinsky", "肖斯塔科维奇", "shostakovich", "普罗科菲耶夫", "prokofiev", "巴托克", "bartok", "勋伯格", "梅西安", "格什温", "皮亚佐拉", "piazzolla", "帕特", "part", "霍尔斯特", "holst", "科普兰"],
}

LIVE_PAT = re.compile(r"(?<![a-z])(?:live|concert|unplugged|neujahrskonzert|mtv|rock montreal|new year.s concert)(?![a-z])|演唱会|演唱會|音乐会|音樂會|现场|現場|巡回", re.I)
KANA_PAT = re.compile(r"[\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fd-\u30ff\uff66-\uff9d]")
CJK_PAT = re.compile(r"[\u4e00-\u9fff]")
YEAR_PAT = re.compile(r"(?:19[2-9]\d|20[0-2]\d)")

def _build_affinity_map():
    m = {}
    for a, b, w in GENRE_AFFINITY_PAIRS:
        al, bl = a.lower(), b.lower()
        m[(al, bl)] = w
        m[(bl, al)] = w
    return m

AFFINITY_MAP = _build_affinity_map()
CLASH_LOWER = {frozenset((x.lower() for x in pair)) for pair in CLASH_PAIRS}

def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", _nfc(s).lower()).translate(T2S)
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）", "", s)
    return re.sub(r"[\W_]+", "", s)

def _read_album_year_composer(fp: str):
    """Fast read of DATE, COMPOSER, GENRE from 1 representative file per album."""
    ext = os.path.splitext(fp)[1].lower()
    year = None
    composer = ""
    genres = []
    try:
        if ext == ".flac":
            m = FLAC(fp)
            dv = (m.get("date") or m.get("year") or [""])[0]
            composer = (m.get("composer") or [""])[0]
            genres = list(m.get("genre") or [])
        elif ext == ".m4a":
            m = MP4(fp)
            t = m.tags or {}
            dv = str((t.get("\xa9day") or [""])[0])
            composer = str((t.get("\xa9wrt") or [""])[0])
            genres = [str(x) for x in (t.get("\xa9gen") or [])]
        elif ext == ".mp3":
            t = ID3(fp)
            dv = str(t.get("TDRC") or t.get("TYER") or "")
            composer = str(t.get("TCOM") or "")
            if t.get("TCON"):
                genres = [str(x) for x in t["TCON"].text]
        elif ext == ".dsf":
            m = DSF(fp)
            t = m.tags or {}
            dv = str(t.get("TDRC") or t.get("TYER") or "")
            composer = str(t.get("TCOM") or "")
            if t.get("TCON"):
                genres = [str(x) for x in t["TCON"].text]
        else:
            dv = ""
        ym = YEAR_PAT.search(str(dv))
        if ym:
            year = int(ym.group(0))
    except Exception:
        pass
    clean_g = []
    for g in genres:
        for p in re.split(r"[;]", str(g)):
            ps = p.strip()
            if ps and ps not in clean_g:
                clean_g.append(ps)
    return year, _nfc(composer.strip()), clean_g

def _detect_lang(artist: str, album: str, sample_title: str, genres: list, zone: str) -> str:
    gl = {g.lower() for g in genres}
    if (zone or "").casefold() in {"古典", "classical"}:
        return "classical"
    if isinstance(sample_title, list):
        sample_title = " ".join(sample_title)
    txt = f"{artist} {album} {sample_title}"
    tl = txt.lower()
    # Known Japanese artists written in Kanji/Romaji (check BEFORE generic CJK / mis-tagged Mandopop!)
    ja_known = (
        "椎名林檎", "東京事変", "东京事变", "久石让", "久石譲", "坂本龙一", "坂本龍一",
        "宇多田光", "滨崎步", "尾崎丰", "尾崎豊", "夏川里美", "福山雅治", "安全地带",
        "玉置浩二", "中岛美雪", "秋川雅史", "鬼太鼓座", "吉田兄弟", "yoshida brothers",
        "松本孝弘", "tak matsumoto", "amazarashi",
        "spitz", "radwimps", "one ok rock", "southern all stars", "x japan", "l'arc",
        "bump of chicken", "aimyon", "yoasobi", "king gnu", "kenshi yonezu",
        "米津玄师", "藤井风", "山下达郎", "竹内玛莉亚",
    )
    if KANA_PAT.search(sample_title):
        return "ja"
    if gl & {"mandopop", "cantopop"} and not gl & {"j-pop", "j-rock"} and not KANA_PAT.search(artist):
        return "zh"
    if KANA_PAT.search(txt) or any(k in tl for k in ja_known) or artist.strip() == "太鼓":
        return "ja"
    if "j-pop" in gl or "j-rock" in gl:
        return "ja"
    if "world" in gl:
        return "other"
    if "instrumental" in gl or "new age" in gl:
        return "inst"
    if CJK_PAT.search(f"{artist} {sample_title} {album}"):
        return "zh"
    return "west"

def usable_radio_title(title):
    text = (title or "").strip()
    if not text or re.search(r"(?:^|[-–—]\s*)track\s*0*\d+$|[\x80-\x9f\ufffd]", text, re.I):
        return False
    if re.search(r"(?:Ã.|Â.|â€.){2,}|(?:[\u00a1-\u00ff]{4,})", text):
        return False
    # A run of misdecoded bytes is distinct from accents in a Latin title.
    return not re.fullmatch(r"[\u00a0-\u00ff\s]{2,}", text)


def classify_radio_tracks(scores, profiles):
    """Refresh classification from current tags before applying station filters."""
    languages = defaultdict(set)
    kana_albums = {(row.get("alb_dir"), row.get("album"), row.get("artist"))
                   for row in scores.values() if not row.get("is_danqu") and row.get("album")
                   and KANA_PAT.search(row.get("title") or "")}
    for row in scores.values():
        album = row.get("album") or ""
        artist = row.get("artist") or ""
        title = row.get("title") or ""
        profile = profiles.get(row.get("alb_dir"), {})
        genres = profile.get("genres") or row.get("genres") or []
        if isinstance(genres, str):
            genres = genres.split(";")
        tags = {genre.strip().casefold() for genre in genres}
        kana_album = (row.get("alb_dir"), row.get("album"), artist) in kana_albums
        lang = _detect_lang(artist, album, title, genres, row.get("zone") or "")
        if lang == "west" and kana_album:
            lang = "ja"
        if (lang == "ja" and kana_album and not KANA_PAT.search(title)
                and re.search(r"国语|國語|粤语|粵語|中文版", title)):
            lang = "zh"
        if lang == "west" and not tags:
            lang = profile.get("lang") or row.get("lang") or ""
        if lang in {"zh", "ja"} and artist:
            languages[artist].add(lang)
        row["lang"] = "en" if lang == "west" else lang
        row["is_garbled"] = not usable_radio_title(title)
        row["is_non_vocal"] = bool(tags & {"instrumental", "new age", "classical", "ambient"})
        rhythm = tags & {"funk", "r&b", "soul", "hip-hop", "hip hop", "electronic", "dance", "disco"}
        excluded = tags & {"folk", "acoustic", "soundtrack", "alternative rock", "classical",
                           "ambient", "new age", "chamber music", "orchestral"}
        row["is_groove"] = bool(rhythm and not excluded and
                                ("instrumental" not in tags or tags & {"hip-hop", "hip hop"}))
        row["is_live"] = bool(LIVE_PAT.search(f"{title} {album}"))
        row["is_remix_bonus"] = bool(re.search(r"\b(?:remix|bonus)\b|混音", title, re.I))
        duration = row.get("duration_sec") or 0
        row["is_junk"] = bool((0 < duration < 45)
                              or re.fullmatch(r"(?:MC|applause|spoken|demo|掌[声聲]|致[词詞])\s*\d*", title, re.I))
    for row in scores.values():
        evidence = languages.get(row.get("artist"))
        if row["lang"] in {"en", ""} and evidence == {"ja"}:
            row["lang"] = "ja"


def _detect_classical_era(artist: str, album: str, composer: str, rel_dir: str) -> str:
    blob = f"{artist} {album} {composer} {rel_dir}".lower()
    for era, kws in CLASSICAL_ERA_GROUPS.items():
        if any(k in blob for k in kws):
            return era
    return "general"

class SmartRadioEngine:
    """
    6-Dimension Audiophile Offline Roon Radio Engine:
      1. Acoustic Zone Continuity (Classical / Jazz / OST / Main)
      2. Language & Cultural Sphere Lock (zh / ja / west / inst / classical)
      3. 41-Genre Jaccard + Handcrafted Vibe Affinity + Clash Penalty
      4. Original Release Decade Proximity
      5. Classical Era & Ensemble Scale (Solo/Chamber vs Symphony/Orchestral)
      6. Live Concert Feel + Artist Cooldown + Novelty + Softmax Sampling
    """
    def __init__(self, db, bridge, radio_mgr, music_root: str = "", state_dir: str = ""):
        self.db = db
        self.bridge = bridge
        self.radio_mgr = radio_mgr
        self.music_root = str(music_root or getattr(db, "music_root", "") or "")
        base_dir = str(state_dir or os.path.dirname(db.db_path) or ".")
        self.profile_path = os.path.join(base_dir, "album_profiles.json")
        self.profiles = self._load_profiles()  # norm_album -> profile dict
        self._build_lock = Lock()

    @property
    def needs_profile_refresh(self):
        return not self.profiles or any(
            p.get("schema_version") != 2 or not {"image_key", "lossless_status", "roon_album", "first_seen"} <= p.keys()
            for p in self.profiles.values()
        )

    def refresh_outdated_profiles(self):
        if self.needs_profile_refresh:
            self.build_profiles()

    def _load_profiles(self) -> dict:
        try:
            with open(self.profile_path, encoding="utf-8") as stream:
                profiles = json.load(stream)
            if isinstance(profiles, dict):
                return {key: value for key, value in profiles.items() if isinstance(value, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def build_profiles(self, force: bool = False) -> dict:
        """Build or update album profiles from the indexed tracks."""
        if not self._build_lock.acquire(blocking=False):
            return {"ok": False, "busy": True}
        t0 = time.time()
        try:
            # Map Roon live albums cache by normalized title for exact Roon playback titles!
            roon_by_norm = defaultdict(list)
            for a in (self.bridge.albums_cache or []):
                na = _norm(a["title"])
                if na:
                    roon_by_norm[na].append(a)

            # Group SQLite tracks by album dir
            with self.db._lock, self.db._conn() as c:
                rows = c.execute("SELECT title, artist, album, genre, path FROM tracks_index").fetchall()

            if not rows and self.needs_profile_refresh:
                return {"ok": False, "message": "Library index is not ready"}

            alb_dirs = {}
            for r in rows:
                fp = r["path"]
                zone = r["genre"] or "Library"
                if not fp:
                    continue
                alb_dir = album_directory(fp)
                if alb_dir not in alb_dirs:
                    alb_dirs[alb_dir] = {
                        "zone": zone,
                        "dir": alb_dir,
                        "album": _nfc(r["album"] or os.path.basename(alb_dir)),
                        "artist": _nfc(r["artist"] or ""),
                        "sample_title": _nfc(r["title"] or ""),
                        "sample_fp": fp,
                        "paths": [],
                    }
                alb_dirs[alb_dir]["paths"].append(fp)

            # Determine which albums need tag reads (incremental: only new or missing year!)
            need_read = []
            used_keys = set()
            for alb_dir, info in alb_dirs.items():
                na = _norm(info["album"])
                nd = _norm(os.path.basename(alb_dir))
                nd_tail = _norm(os.path.basename(alb_dir).split(" - ", 1)[-1]) if " - " in os.path.basename(alb_dir) else nd
                matches = roon_by_norm.get(na) or roon_by_norm.get(nd) or roon_by_norm.get(nd_tail) or []
                matches = [a for a in matches if _recording_title_key(a["title"]) in {
                    _recording_title_key(info["album"]), _recording_title_key(os.path.basename(alb_dir)),
                }]
                matching_credit = [a for a in matches if _norm(a.get("subtitle")) == _norm(info["artist"])]
                if info["artist"] and any(a.get("subtitle") for a in matches):
                    matches = matching_credit
                release = _cached_release_row(matches[0]) if len(matches) == 1 else {}
                info["roon_title"] = release.get("title") or info["album"]
                info["roon_artist"] = release.get("subtitle") or info["artist"]
                info["release"] = release
                key = _norm(info["roon_title"])
                if key in used_keys:
                    key += ":" + hashlib.sha256(os.fsencode(alb_dir)).hexdigest()[:16]
                used_keys.add(key)
                info["key"] = key
                existing = self.profiles.get(key)
                if (force or not existing or existing.get("dir") != alb_dir or not existing.get("genres")
                        or existing.get("track_count") != len(info["paths"])):
                    need_read.append(info)

            if need_read:
                def _job(info):
                    yr, comp, tag_g = _read_album_year_composer(info["sample_fp"])
                    if not yr:
                        ym = YEAR_PAT.search(os.path.basename(info["dir"]))
                        if ym:
                            yr = int(ym.group(0))
                    return info["key"], yr, comp, tag_g

                with ThreadPoolExecutor(max_workers=20) as ex:
                    meta_res = {k: (yr, comp, tg) for k, yr, comp, tg in ex.map(_job, need_read)}
            else:
                meta_res = {}

            first_seen_by_dir = {p.get("dir"): p.get("first_seen") for p in self.profiles.values()}
            new_profiles = {}
            for alb_dir, info in alb_dirs.items():
                key = info["key"]
                if not key:
                    continue
                if key in meta_res:
                    yr, comp, tag_g = meta_res[key]
                elif key in self.profiles:
                    old = self.profiles[key]
                    yr, comp, tag_g = old.get("year"), old.get("composer", ""), old.get("genres", [])
                else:
                    yr, comp, tag_g = None, "", []

                # Prefer file tags to inferred genres.
                rg = self.radio_mgr.get_genres_for_album(info["roon_title"]) if (not tag_g and self.radio_mgr) else []
                genres = list(dict.fromkeys((tag_g or []) + (rg or [])))[:4]
                if not genres:
                    if info["zone"] == "爵士":
                        genres = ["Jazz"]
                    elif info["zone"] == "古典":
                        genres = ["Classical"]
                    elif info["zone"] == "原声":
                        genres = ["Soundtrack"]
                elif info["zone"] == "古典":
                    # Never let non-classical pop/rock bleed into classical albums
                    genres = [g for g in genres if g.lower() in ("classical", "symphony", "concerto", "chamber music", "orchestral", "opera", "choral", "instrumental", "new age", "soundtrack")] or ["Classical"]
                elif info["zone"] == "爵士":
                    genres = [g for g in genres if g.lower() in ("jazz", "vocal jazz", "jazz fusion", "blues", "soul", "funk", "instrumental", "vocal", "pop", "world")] or ["Jazz"]

                lang = _detect_lang(info["roon_artist"], info["roon_title"], info["sample_title"], genres, info["zone"])
                is_live = bool(LIVE_PAT.search(info["roon_title"]) or LIVE_PAT.search(os.path.basename(alb_dir)))
                c_era = _detect_classical_era(info["roon_artist"], info["roon_title"], comp, alb_dir) if info["zone"] == "古典" else ""

                status, lossless = album_lossless(info["paths"])
                first_seen = first_seen_by_dir.get(alb_dir)
                if not first_seen:
                    try:
                        first_seen = getattr(os.stat(alb_dir), "st_birthtime", t0)
                    except OSError:
                        first_seen = t0
                release = info["release"]
                new_profiles[key] = {
                    "schema_version": 2,
                    "lossless_status": status,
                    "lossless": lossless,
                    "roon_album": info["roon_title"],
                    "album_artist": release.get("subtitle", ""),
                    "image_key": release.get("image_key", ""),
                    "release_key": release.get("release_key", ""),
                    "key": key,
                    "roon_title": info["roon_title"],
                    "artist": info["roon_artist"],
                    "norm_artist": _norm(info["roon_artist"]),
                    "zone": info["zone"],
                    "genres": genres,
                    "lang": lang,
                    "year": yr,
                    "is_live": is_live,
                    "composer": comp,
                    "classical_era": c_era,
                    "track_count": len(info["paths"]),
                    "first_seen": first_seen,
                    "dir": alb_dir,
                }

            atomic_json(Path(self.profile_path), new_profiles)
            self.profiles = new_profiles
            elapsed = round(time.time() - t0, 2)
            print(f"[SmartRadio] Profiles ready: {len(self.profiles)} albums (read {len(need_read)} new) in {elapsed}s", flush=True)
            return {"ok": True, "count": len(self.profiles), "read_new": len(need_read), "elapsed_sec": elapsed}
        finally:
            self._build_lock.release()

    def _find_profile(self, album_title: str, artist: str = "") -> dict:
        na = _norm(album_title)
        nart = _norm(artist)
        if na:
            hit = self.profiles.get(na)
            if hit and (not nart or hit.get("norm_artist") == nart):
                return hit
            if nart:
                choices = [p for k, p in self.profiles.items() if k.startswith(na + ":")
                           and p.get("norm_artist") == nart]
                if len(choices) == 1:
                    return choices[0]
        # Synthesize fallback profile from live info
        rg = self.radio_mgr.get_genres_for_album(album_title) if self.radio_mgr else []
        zone = "古典" if any(g.lower() in ("classical", "symphony", "concerto", "chamber music", "orchestral", "opera", "choral") for g in rg) else \
               "爵士" if any("jazz" in g.lower() for g in rg) else \
               "原声" if any(g.lower() in ("soundtrack", "video game music") for g in rg) else "Library"
        return {
            "key": na,
            "roon_title": album_title,
            "artist": artist,
            "norm_artist": nart,
            "zone": zone,
            "genres": rg,
            "lang": _detect_lang(artist, album_title, "", rg, zone),
            "year": None,
            "is_live": bool(LIVE_PAT.search(album_title or "")),
            "composer": "",
            "classical_era": _detect_classical_era(artist, album_title, "", "") if zone == "古典" else "",
        }

    def score_candidate(self, seed: dict, cand: dict, recent_albums: set, recent_artists: set) -> tuple:
        """Compute interpretable multi-dimensional audiophile taste score."""
        score = 0.0
        reasons = []

        # 1. Acoustic Zone Lock (strong continuity)
        if seed["zone"] == cand["zone"]:
            score += 30.0
        else:
            # Allow subtle bridge between Jazz <-> Vocal/Blues or OST <-> Classical/NewAge, heavily penalize jarring jumps
            zpair = {seed["zone"], cand["zone"]}
            if zpair == {"原声", "古典"} or zpair == {"爵士", "Library"}:
                score -= 18.0
            else:
                score -= 55.0

        # 2. Language & Cultural Sphere Lock (critical for zh/ja/west coherence!)
        if seed["lang"] == cand["lang"]:
            score += 36.0
            if seed["lang"] in ("zh", "ja"):
                reasons.append("同语种")
        else:
            lpair = {seed["lang"], cand["lang"]}
            if "inst" in lpair or "classical" in lpair:
                score -= 8.0
            elif lpair == {"zh", "ja"}:
                score -= 12.0  # East Asian bridge gentler than zh -> metal
            else:
                score -= 28.0

        # 3. 41-Genre Exact Overlap + Affinity Matrix + Clash Penalty
        sg = [g.lower() for g in (seed.get("genres") or [])]
        cg = [g.lower() for g in (cand.get("genres") or [])]
        if sg and cg:
            s_set, c_set = set(sg), set(cg)
            inter = s_set & c_set
            union = s_set | c_set
            jaccard = len(inter) / len(union)
            if inter:
                g_pts = 22.0 + 18.0 * jaccard
                score += g_pts
                reasons.append(f"同流派({', '.join(list(inter)[:2])})")
            else:
                best_aff = max((AFFINITY_MAP.get((a, b), 0.0) for a in sg for b in cg), default=0.0)
                if best_aff > 0:
                    score += 24.0 * best_aff
                    reasons.append("近邻风格")
            # Clash check
            if any(frozenset((a, b)) in CLASH_LOWER for a in sg for b in cg):
                score -= 32.0

        # 4. Original Release Era / Decade Proximity
        sy, cy = seed.get("year"), cand.get("year")
        if sy and cy:
            dy = abs(sy - cy)
            if dy <= 5:
                score += 16.0
                reasons.append("同年代")
            elif dy <= 11:
                score += 11.0
                reasons.append("相近年代")
            elif dy <= 18:
                score += 5.0
            elif dy >= 35 and seed["zone"] != "古典":
                score -= 6.0

        # 5. Classical Era & Ensemble Scale (Solo/Chamber vs Large Orchestral)
        if seed["zone"] == "古典" and cand["zone"] == "古典":
            if seed.get("classical_era") and seed["classical_era"] != "general" and seed["classical_era"] == cand.get("classical_era"):
                score += 20.0
                reasons.append(f"同古典时期({seed['classical_era']})")
            small_g = {"chamber music", "instrumental"}
            large_g = {"symphony", "orchestral", "opera", "choral"}
            s_small = bool(set(sg) & small_g)
            c_small = bool(set(cg) & small_g)
            s_large = bool(set(sg) & large_g)
            c_large = bool(set(cg) & large_g)
            if (s_small and c_small) or (s_large and c_large):
                score += 10.0
                reasons.append("同编制")

        # 6. Live Concert Energy Continuity
        if seed.get("is_live") and cand.get("is_live"):
            score += 11.0
            reasons.append("同现场感")

        # 7. Artist Cooldown & Novelty
        if cand["norm_artist"] and cand["norm_artist"] == seed.get("norm_artist"):
            score -= 22.0  # avoid back-to-back same artist
        elif cand["norm_artist"] and cand["norm_artist"] in recent_artists:
            score -= 10.0
        if cand["key"] in recent_albums:
            score -= 30.0
        else:
            score += 4.0  # gentle novelty boost

        return round(score, 1), reasons

    def recommend_next(self, current_album: str, current_artist: str = "", played_titles: list = None, top_k: int = 12):
        """Return (best_pick_dict, top_candidates_list) using softmax-weighted top-K sampling."""
        if not self.profiles:
            self.build_profiles(force=False)
        if not self.profiles:
            return None, []

        seed = self._find_profile(current_album, current_artist)
        played_norms = {_norm(t) for t in (played_titles or [])}
        played_norms.add(seed["key"])

        # Recent play history for novelty awareness
        stats = self.db.get_stats()
        recent_albums = {_norm(r.get("album") or "") for r in stats.get("recent", [])[:25]}
        recent_artists = {_norm(r.get("artist") or "") for r in stats.get("recent", [])[:8]}

        # Only consider albums that actually exist in Roon's live albums_cache!
        live_titles = {_norm(a["title"]): a for a in (self.bridge.albums_cache or [])}

        scored = []
        for k, cand in self.profiles.items():
            if k in played_norms:
                continue
            if live_titles and k not in live_titles:
                continue
            sc, reasons = self.score_candidate(seed, cand, recent_albums, recent_artists)
            scored.append((sc, reasons, cand))

        if not scored:
            return None, []

        scored.sort(key=lambda x: x[0], reverse=True)
        # Enforce artist diversity in Top-K candidate pool (max 1 album per artist so recommendations span diverse peers!)
        pool = []
        seen_artists = set()
        for item in scored:
            na = item[2].get("norm_artist") or item[2]["key"]
            if na in seen_artists:
                continue
            seen_artists.add(na)
            pool.append(item)
            if len(pool) >= max(1, top_k):
                break
        if not pool:
            pool = scored[:max(1, top_k)]

        # Softmax temperature sampling over Top-K so picks stay consistently on-vibe yet fresh every time!
        max_sc = pool[0][0]
        temp = 10.0
        weights = [math.exp((x[0] - max_sc) / temp) for x in pool]
        pick_sc, pick_reasons, pick_cand = random.choices(pool, weights=weights, k=1)[0]

        def fmt(item):
            sc, rs, c = item
            return {
                "title": c["roon_title"],
                "artist": c["artist"],
                "zone": c["zone"],
                "lang": c["lang"],
                "year": c["year"],
                "genres": c["genres"],
                "score": sc,
                "reasons": rs,
            }

        return fmt((pick_sc, pick_reasons, pick_cand)), [fmt(x) for x in pool[:6]]
