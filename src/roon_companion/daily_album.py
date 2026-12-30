"""
Daily Album Editorial Pick Engine ("今日一碟 · 每日好专辑导赏")
==============================================================
Selects one standout album per day from the user's offline Roon music library
(with cross-genre diversity, audiophile Hi-Res preference, and 180-day anti-repeat)
and builds a magazine-grade editorial guide combining:
  1. Local audio forensics (Hi-Res bit/sample rate, duration, embedded producer/credits, tracklist)
  2. Public album liner notes + track popularity rankings
  3. Wikipedia real album background, recording stories & critical legacy
  4. Persistent local cache inside state_dir
"""
import datetime
import hashlib
import json
import os
import random
import re
import threading
import time
import unicodedata
import urllib.parse
from collections import Counter

import requests
from mutagen import File as MFile

from .bridge import BrowseAmbiguity
from .recording import _cached_release_row, _recording_title_key, match_display_track

AUDIO_EXTS = {".flac", ".m4a", ".mp3", ".dsf", ".wav", ".alac"}

WIKI_HEADERS = {"User-Agent": "RoonCompanionEditorial/2.0 (personal offline music library)"}
NE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Referer": "https://music.163.com/",
}

WEEKDAYS_ZH = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

# Day-of-week thematic rotation to guarantee diverse musical journeys across the week
DAY_THEMES = [
    ("经典摇滚与传世唱片", {"Classic Rock", "Rock", "Progressive Rock", "Blues Rock", "Hard Rock"}),
    ("爵士微醺与即兴美学", {"Jazz", "Vocal Jazz", "Jazz Fusion"}),
    ("华语经典与东方诗意", {"Mandopop", "Cantopop", "J-Pop", "J-Rock"}),
    ("灵魂律动与黄金人声", {"Soul", "R&B", "Funk", "Vocal", "Reggae", "Hip-Hop"}),
    ("民谣叙事与独立之声", {"Folk", "Folk Rock", "Singer/Songwriter", "Indie Rock", "Alternative Rock", "BritPop", "Country"}),
    ("古典殿堂与电影配乐", {"Classical", "Chamber music", "Orchestral", "Symphony", "Concerto", "Soundtrack", "Electronic", "New Age"}),
    ("发烧母带与高解析精选", set()),  # Sunday: prioritize Hi-Res 24-bit/96kHz+ audiophile masterpieces across all genres!
]

GENRE_ZH = {
    "Classical": "古典", "Jazz": "爵士", "Soundtrack": "原声配乐", "Pop": "流行",
    "Rock": "摇滚", "Folk": "民谣", "Blues": "布鲁斯", "Soul": "灵魂乐",
    "R&B": "节奏布鲁斯", "Funk": "放克", "Hip-Hop": "嘻哈", "Electronic": "电子",
    "Metal": "金属", "Country": "乡村", "Reggae": "雷鬼", "World": "世界音乐",
    "New Age": "新世纪", "Vocal": "发烧人声", "Instrumental": "纯器乐",
    "Singer/Songwriter": "唱作人", "Mandopop": "国语流行", "Cantopop": "粤语流行",
    "J-Pop": "日系流行", "J-Rock": "日系摇滚", "Alternative Rock": "另类摇滚",
    "Indie Rock": "独立摇滚", "Classic Rock": "经典摇滚", "Hard Rock": "硬摇滚",
    "Blues Rock": "布鲁斯摇滚", "BritPop": "英伦摇滚", "Progressive Rock": "前卫摇滚",
    "Folk Rock": "民谣摇滚", "Video Game Music": "游戏原声", "Vocal Jazz": "人声爵士",
    "Jazz Fusion": "融合爵士", "Symphony": "交响乐", "Orchestral": "管弦乐",
    "Concerto": "协奏曲", "Opera": "歌剧", "Chamber music": "室内乐", "Choral": "合唱",
}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s or "").lower())
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|（[^）]*）|【[^】]*】", "", s)
    return re.sub(r"[\W_]+", "", s)


def _clean_album_title(s: str) -> str:
    s = re.sub(r"\s*[\(\[（【][^)\]）】]*(?:remaster|deluxe|anniversary|edition|master|mono|stereo|mix|192khz|96khz|24b|flac|hires|hi-res|sacd|live at|version)[^)\]）】]*[\)\]）】]", "", s or "", flags=re.I)
    s = re.sub(r"\s*\[\d{4}\]\s*$", "", s).strip()
    return s or (s or "")


def _fmt_dur_zh(total_sec: float) -> str:
    sec = max(0, int(round(total_sec or 0)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m}分"
    return f"{m}分{s:02d}秒"


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec or 0)))
    return f"{s // 60}:{s % 60:02d}"


def _gtx_translate(text: str) -> str:
    """Translate English editorial paragraphs to natural Simplified Chinese."""
    text = (text or "").strip()
    if not text:
        return ""
    # Split by paragraphs <= 1500 chars each
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    out = []
    for p in paras[:6]:
        p = p[:1500]
        try:
            r = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": p},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8,
            )
            if r.status_code == 200:
                d = r.json()
                tr = "".join(seg[0] for seg in (d[0] or []) if seg and seg[0]).strip()
                if tr:
                    out.append(tr)
                    continue
        except Exception:
            pass
        out.append(p)
    # Also fix any stray English "Drowned in Sound" literal machine-translation quirks
    out_text = "\n\n".join(out)
    out_text = out_text.replace("淹没在声音中", "《Drowned in Sound》乐评")
    return out_text


def _scan_album_dir_forensics(album_dir: str, db=None) -> dict:
    """Fast album forensics: inspects local SQLite tracks_index + at most 1-2 NAS audio files for Hi-Res spec & credits."""
    info = {
        "format": "FLAC",
        "bits": 16,
        "sample_rate_khz": 44.1,
        "is_hires": False,
        "badge": "无损音质",
        "track_count": 0,
        "total_sec": 0.0,
        "duration_str": "",
        "cover_path": None,
        "tracks": [],
        "credits": {"label": "", "producers": [], "engineers": [], "musicians": []},
    }
    if not album_dir:
        return info

    # Fast local SQLite lookup for track paths & titles (zero SMB directory walk!)
    audio_files = []
    if db is not None:
        try:
            prefix = album_dir.rstrip("/") + "/"
            with db._lock, db._conn() as c:
                rows = c.execute(
                    "SELECT path, title FROM tracks_index WHERE path LIKE ? ORDER BY path ASC",
                    (prefix + "%",),
                ).fetchall()
            audio_files = [(r["path"], r["title"]) for r in rows]
        except Exception:
            pass

    if not audio_files and os.path.isdir(album_dir):
        for dp, dns, fns in os.walk(album_dir):
            dns[:] = sorted(d for d in dns if not d.startswith("."))
            for f in sorted(fns):
                if f.startswith("."):
                    continue
                if os.path.splitext(f)[1].lower() in AUDIO_EXTS:
                    fp = os.path.join(dp, f)
                    bn = os.path.splitext(f)[0]
                    tit = re.sub(r"^(?:\d{1,2}[-.]\s*)?\d{1,3}\s*[-._)]*\s*", "", bn).strip() or bn
                    audio_files.append((fp, tit))

    # Locate folder cover.jpg (1 fast check)
    for fn in ("cover.jpg", "Cover.jpg", "folder.jpg", "Folder.jpg", "cover.png"):
        cp = os.path.join(album_dir, fn)
        if os.path.isfile(cp):
            info["cover_path"] = cp
            break

    info["track_count"] = len(audio_files)
    if not audio_files:
        return info

    producers, engineers, musicians = Counter(), Counter(), Counter()
    label = ""
    max_sr = 0
    max_bits = 0
    fmt_name = ""
    sample_dur = 0.0

    # Open ONLY up to 2 audio files on SMB to read Hi-Res bit/sample rate & studio credits!
    for fp, _ in audio_files[:2]:
        ext = os.path.splitext(fp)[1].lower()
        try:
            mf = MFile(fp)
            if not mf:
                continue
            dur = float(getattr(mf.info, "length", 0) or 0)
            if dur > 0 and not sample_dur:
                sample_dur = dur
            sr = int(getattr(mf.info, "sample_rate", 0) or 0)
            bits = int(getattr(mf.info, "bits_per_sample", 0) or 0)
            if sr > max_sr:
                max_sr = sr
            if bits > max_bits:
                max_bits = bits
            if not fmt_name:
                fmt_name = "DSD" if ext == ".dsf" else ext.lstrip(".").upper()
            if ext == ".flac":
                for p in (mf.get("producer") or []) + (mf.get("co-producer") or []):
                    if p and len(p) < 40:
                        producers[p.strip()] += 1
                for eng in (mf.get("recording engineer") or []) + (mf.get("mixing engineer") or []) + (mf.get("mastering engineer") or []) + (mf.get("engineer") or []):
                    if eng and len(eng) < 40:
                        engineers[eng.strip()] += 1
                for role in ("piano", "guitar", "electric guitar", "saxophone", "tenor saxophone", "trumpet", "drums", "bass", "double bass", "cello", "violin"):
                    for mname in (mf.get(role) or []):
                        if mname and len(mname) < 40:
                            musicians[f"{mname.strip()} ({role})"] += 1
                if not label:
                    lbl = (mf.get("organization") or mf.get("label") or mf.get("copyright") or [""])[0]
                    if lbl:
                        label = re.sub(r"^[©℗\s\d]+", "", str(lbl)).strip()[:48]
        except Exception:
            continue

    tracks = []
    for idx, (fp, tit) in enumerate(audio_files[:40], 1):
        tracks.append({"no": idx, "title": unicodedata.normalize("NFC", tit or os.path.splitext(os.path.basename(fp))[0]), "duration": 0.0, "dur_str": ""})

    sr_khz = round(max_sr / 1000.0, 1) if max_sr else 44.1
    if fmt_name == "DSD":
        is_hires = True
        badge = f"DSD64 · {sr_khz/1000:.2f}MHz" if sr_khz > 1000 else "DSD 母带"
    elif max_bits >= 24 or sr_khz >= 88.2:
        is_hires = True
        sr_disp = int(sr_khz) if sr_khz == int(sr_khz) else sr_khz
        badge = f"Hi-Res {max_bits}-bit / {sr_disp}kHz {fmt_name}"
    elif fmt_name in ("FLAC", "ALAC", "WAV"):
        is_hires = False
        badge = f"CD 无损 {max_bits or 16}-bit / {int(sr_khz) if sr_khz==int(sr_khz) else sr_khz}kHz {fmt_name}"
    else:
        is_hires = False
        badge = f"{fmt_name or '无损'} 音频"

    est_total = sample_dur * len(audio_files) if sample_dur else 0.0
    info["format"] = fmt_name or "FLAC"
    info["bits"] = max_bits or 16
    info["sample_rate_khz"] = sr_khz
    info["is_hires"] = is_hires
    info["badge"] = badge
    info["total_sec"] = round(est_total, 1)
    info["duration_str"] = _fmt_dur_zh(est_total) if est_total else ""
    info["tracks"] = tracks
    info["credits"] = {
        "label": label,
        "producers": [k for k, _ in producers.most_common(4)],
        "engineers": [k for k, _ in engineers.most_common(4)],
        "musicians": [k for k, _ in musicians.most_common(6)],
    }
    return info


def _fetch_netease_album_editorial(album: str, artist: str) -> dict:
    """Fetch official Chinese album description, label, and track popularity from NetEase."""
    out = {"description": "", "company": "", "pop_tracks": {}}
    clean_alb = _clean_album_title(album)
    q = f"{clean_alb} {artist}".strip()
    try:
        r = requests.post(
            "https://music.163.com/api/search/get",
            data={"s": q, "type": 10, "limit": 6},
            headers=NE_HEADERS,
            timeout=6,
        )
        albs = ((r.json().get("result") or {}).get("albums")) or [] if r.status_code == 200 else []
    except Exception:
        return out

    na = _norm(clean_alb)
    nart = _norm(artist)
    best_id = None
    for a in albs:
        ca = _norm(_clean_album_title(a.get("name", "")))
        cart = _norm((a.get("artist") or {}).get("name", ""))
        if not ca:
            continue
        title_ok = (na == ca) or (len(na) >= 4 and len(ca) >= 4 and (na in ca or ca in na))
        art_ok = (not nart) or (not cart) or (nart in cart or cart in nart)
        if title_ok and art_ok:
            best_id = a["id"]
            break
    if not best_id:
        return out

    try:
        ar = requests.get(f"https://music.163.com/api/v1/album/{best_id}", headers=NE_HEADERS, timeout=7).json()
        alb_obj = ar.get("album") or {}
        desc = (alb_obj.get("description") or "").strip()
        if desc and len(desc) >= 30:
            out["description"] = desc
        out["company"] = (alb_obj.get("company") or "").strip()
        for sg in (ar.get("songs") or []):
            nm = _norm(sg.get("name", ""))
            if nm:
                out["pop_tracks"][nm] = int(sg.get("pop") or 0)
    except Exception:
        pass
    return out


def _fetch_wiki_album_article(album: str, artist: str, year: int) -> dict:
    """Fetch real Wikipedia album article (zh preferred, en translated cleanly to Chinese)."""
    clean_alb = _clean_album_title(album)
    result = {"lang": "", "title": "", "lead": "", "sections": {}}

    def query_wiki(lang: str, queries: list):
        api = f"https://{lang}.wikipedia.org/w/api.php"
        for q in queries:
            try:
                r = requests.get(
                    api,
                    params={
                        "action": "query", "list": "search", "srsearch": q,
                        "srlimit": 4, "format": "json", "utf8": 1,
                    },
                    headers=WIKI_HEADERS,
                    timeout=6,
                )
                hits = ((r.json().get("query") or {}).get("search")) or [] if r.status_code == 200 else []
            except Exception:
                continue
            na = _norm(clean_alb)
            for h in hits:
                ht = h.get("title", "")
                snip = (h.get("snippet") or "").lower()
                # Verify it's actually about this album (not an unrelated movie/word)
                nh = _norm(ht)
                if not nh:
                    continue
                if na not in nh and nh not in na:
                    continue
                if lang == "en":
                    if not any(w in (ht.lower() + " " + snip) for w in ("album", "record", "studio", "soundtrack", "live", artist.lower().split()[0] if artist else "")):
                        continue
                else:
                    if not any(w in (ht + " " + snip) for w in ("专辑", "專輯", "唱片", "原声", "音樂", "音乐", artist[:2] if artist else "")):
                        continue
                # Fetch plain-text extract with section headings!
                try:
                    er = requests.get(
                        api,
                        params={
                            "action": "query", "prop": "extracts", "explaintext": 1,
                            "titles": ht, "redirects": 1, "format": "json", "utf8": 1,
                        },
                        headers=WIKI_HEADERS,
                        timeout=7,
                    ).json()
                    pages = (er.get("query") or {}).get("pages") or {}
                    page = next(iter(pages.values()), {})
                    ext = (page.get("extract") or "").strip()
                    if len(ext) >= 180:
                        return ht, ext
                except Exception:
                    continue
        return None, None

    # Try Chinese Wikipedia first for CJK albums, or try both!
    is_cjk = bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", f"{clean_alb} {artist}"))
    ht, ext, found_lang = None, None, ""
    if is_cjk:
        ht, ext = query_wiki("zh", [f"{clean_alb} {artist} 专辑", f"{clean_alb} 专辑"])
        if ext:
            found_lang = "zh"
    if not ext:
        en_q = [f'"{clean_alb}" "{artist}" album', f"{clean_alb} {artist} album"]
        if year:
            en_q.append(f"{clean_alb} {year} album")
        ht, ext = query_wiki("en", en_q)
        if ext:
            found_lang = "en"
    if not ext and not is_cjk:
        ht, ext = query_wiki("zh", [f"{clean_alb} {artist}", f"{clean_alb} 专辑"])
        if ext:
            found_lang = "zh"

    if not ext:
        return result

    # Split Wikipedia extract into lead + named sections (== Heading ==)
    parts = re.split(r"\n==+\s*([^=\n]+?)\s*==+\n", ext)
    lead = parts[0].strip()
    secs = {}
    for i in range(1, len(parts) - 1, 2):
        hname = parts[i].strip()
        body = parts[i + 1].strip()
        if body and len(body) >= 80:
            secs[hname] = body

    result["lang"] = found_lang
    result["title"] = ht or ""
    result["lead"] = lead[:1200]
    result["sections"] = secs
    return result


def _trim_paragraphs(text: str, max_chars: int = 420) -> str:
    paras = [p.strip() for p in re.split(r"\n+", text or "") if len(p.strip()) >= 25]
    out = []
    tot = 0
    for p in paras:
        if tot + len(p) > max_chars and out:
            break
        out.append(p)
        tot += len(p)
    res = "\n\n".join(out)
    if len(res) > max_chars + 120:
        cut = res[:max_chars + 80]
        m = re.search(r"[。！？.!?][^。！？.!?]*$", cut)
        res = cut[:m.start() + 1] if m and m.start() > max_chars // 2 else cut + "…"
    return res


def _build_listening_tip(genres: list, is_live: bool, is_hires: bool, badge: str) -> str:
    gset = set(genres or [])
    if is_live:
        scene = "适合傍晚或周末放空时将音量微调偏大（32–42），闭上眼感受舞台纵深、观众呼吸与即兴火花。"
    elif gset & {"Jazz", "Vocal Jazz", "Jazz Fusion"}:
        scene = "最适合夜深人静、留一盏暖色台灯，音量 24–34，细品贝斯拨弦的弹性、铜管空气感与松弛摇摆。"
    elif gset & {"Classical", "Chamber music", "Orchestral", "Symphony", "Concerto"}:
        scene = "建议留出一段不被打扰的完整时间从第一乐章听到终曲，注意动态起伏与厅堂残响层次。"
    elif gset & {"Soul", "R&B", "Funk", "Hip-Hop", "Reggae"}:
        scene = "非常适合午后提神或下班回家卸下疲惫，低频律动与饱满人声会让整个房间瞬间活起来。"
    elif gset & {"Folk", "Folk Rock", "Singer/Songwriter", "Indie Rock"}:
        scene = "适合清晨咖啡或雨夜独处，把注意力交给木吉他泛音与人声细节，配副屏双语歌词细读更有味道。"
    elif gset & {"Classic Rock", "Progressive Rock", "Alternative Rock", "Hard Rock", "Metal"}:
        scene = "推荐不要随机打乱，按唱片原本曲序从头听到尾，感受专辑首尾呼应的情绪张力与编曲递进。"
    else:
        scene = "适合整张连播，让情绪随唱片原本的起承转合自然展开。"
    if is_hires:
        scene += f" 本地收藏为 {badge} 高解析母带，乐器结像与微动态尤为出彩。"
    return scene


class DailyAlbumCurator:
    def __init__(self, db, bridge, smart_radio, state_dir: str = ""):
        self.db = db
        self.bridge = bridge
        self.smart_radio = smart_radio
        self.settings_getter = None
        self._lock = threading.Lock()
        self._state_dir = str(state_dir or os.path.dirname(db.db_path))
        os.makedirs(self._state_dir, exist_ok=True)
        self.notes_path = os.path.join(self._state_dir, "daily_album_notes.json")
        self.history_path = os.path.join(self._state_dir, "daily_album_history.json")
        self.notes_cache = self._load_json(self.notes_path, {})
        self.history = self._load_json(self.history_path, {})
        self._acclaim_by_album = self._load_acclaim_index()

    def _load_acclaim_index(self) -> dict:
        """Compute per-album acclaim bonus (0..35) from optional track_scores_cache.json."""
        out = {}
        sc_path = os.path.join(self._state_dir, "track_scores_cache.json")
        if not os.path.isfile(sc_path):
            return out
        try:
            raw = json.load(open(sc_path, encoding="utf-8"))
            tracks = raw.get("tracks") if isinstance(raw, dict) and "tracks" in raw else raw
            if not isinstance(tracks, dict):
                return out
            by_alb = {}
            for fp, rec in tracks.items():
                if not isinstance(rec, dict):
                    continue
                alb_dir = os.path.dirname(fp)
                if re.match(r"^(?:cd|disc|disk)\s*\d+", os.path.basename(alb_dir), re.I):
                    alb_dir = os.path.dirname(alb_dir)
                af = float(rec.get("artist_fame") or 0)
                th = float(rec.get("track_hit") or 0)
                cm = int(rec.get("ne_comments") or 0)
                sc = 0.45 * af + 0.55 * th + (12.0 if cm >= 10000 else (6.0 if cm >= 1000 else 0.0))
                by_alb.setdefault(alb_dir, []).append(sc)
            for adir, vals in by_alb.items():
                vals.sort(reverse=True)
                top3 = vals[:3]
                out[adir] = round(min(35.0, (sum(top3) / len(top3)) * 0.35), 2)
        except Exception:
            pass
        return out

    def _load_json(self, path: str, default):
        if os.path.isfile(path):
            try:
                return json.load(open(path, encoding="utf-8"))
            except Exception:
                pass
        return default

    def _save_json(self, path: str, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _get_candidate_albums(self) -> list:
        """Build enriched candidate list from smart_radio profiles + Roon bridge cache."""
        if not self.smart_radio.profiles:
            self.smart_radio.build_profiles(False)
        profs = self.smart_radio.profiles or {}
        # Map Roon albums_cache by normalized title for instant image_key & exact Roon play title
        roon_by_key = {}
        for a in (self.bridge.albums_cache or []):
            k = _norm(a.get("title", ""))
            if k:
                roon_by_key.setdefault(k, []).append(a)

        cands = []
        for k, p in profs.items():
            if not isinstance(p, dict):
                continue
            tc = int(p.get("track_count") or 0)
            alb = p.get("roon_title") or ""
            art = p.get("artist") or ""
            adir = p.get("dir") or ""
            if tc < 4 or not alb or not adir:
                continue
            if "单曲" in adir or "单曲" in alb or re.search(r"试音|发烧碟|精选集|greatest hits|best of|the best|top\s+\d+", alb, re.I):
                continue
            # Match Roon image_key & exact playable album title
            rk = _norm(alb)
            options = [r for r in roon_by_key.get(rk, [])
                       if _recording_title_key(r["title"]) == _recording_title_key(alb)
                       and (not art or _norm(r.get("subtitle")) == _norm(art))
                       and (not p.get("image_key") or r.get("image_key") == p["image_key"])]
            rmatch = options[0] if len(options) == 1 else None
            cands.append({
                "key": k,
                "album": rmatch["title"] if rmatch else alb,
                "display_album": alb,
                "artist": art or (rmatch.get("subtitle", "") if rmatch else ""),
                "year": int(p.get("year") or 0),
                "genres": p.get("genres") or [],
                "zone": p.get("zone") or "Library",
                "lang": p.get("lang") or "west",
                "is_live": bool(p.get("is_live")),
                "track_count": tc,
                "dir": adir,
                "image_key": rmatch.get("image_key") if rmatch else None,
            })
        return cands

    def _pick_album(self, date_str: str, exclude_keys: set = None, force_random: bool = False) -> dict:
        cands = self._get_candidate_albums()
        if not cands:
            return None
        exclude_keys = set(exclude_keys or set())

        # Determine day-of-week theme
        try:
            dt = datetime.date.fromisoformat(date_str)
            dow = dt.weekday()
        except Exception:
            dow = datetime.date.today().weekday()
        theme_name, theme_genres = DAY_THEMES[dow]

        # Avoid recently featured albums (last 180 entries)
        recent_keys = {v.get("key") for k, v in sorted(self.history.items())[-180:] if isinstance(v, dict)}
        recent_artists = {v.get("artist") for k, v in sorted(self.history.items())[-14:] if isinstance(v, dict)}
        avoid = recent_keys | exclude_keys

        # Check recently played albums from companion.db so we surface fresh gems!
        recently_played = set()
        try:
            st = self.db.get_stats()
            for r in (st.get("recent") or [])[:15]:
                recently_played.add(_norm(r.get("album", "")))
        except Exception:
            pass

        # Score candidates for today's theme
        rng = random.Random() if force_random else random.Random(int(hashlib.md5(f"roon-daily-{date_str}".encode()).hexdigest()[:12], 16))
        scored = []
        for c in cands:
            if c["key"] in avoid:
                continue
            sc = 0.0
            gset = set(c["genres"])
            # Theme match bonus
            if theme_genres and (gset & theme_genres):
                sc += 30.0
            elif not theme_genres:
                # Sunday audiophile showcase: bonus for iconic genres & full studio albums
                sc += 15.0
            # Prefer canonical studio/classic albums (6-22 tracks) over huge 50-track box sets
            if 6 <= c["track_count"] <= 22:
                sc += 12.0
            elif 4 <= c["track_count"] <= 35:
                sc += 6.0
            # Bonus if artist wasn't featured in last 2 weeks
            if c["artist"] not in recent_artists:
                sc += 10.0
            # Bonus if not played in last 15 plays
            if _norm(c["album"]) not in recently_played:
                sc += 6.0
            # Bonus if Roon image_key already indexed (guaranteed instant Roon play!)
            if c["image_key"]:
                sc += 14.0
            # Acclaim bonus from real multi-source Deezer/NetEase/iTunes ratings (favors iconic masterpieces!)
            sc += self._acclaim_by_album.get(c["dir"], 0.0)
            # Bonus for freshly imported Hi-Res albums (24-bit/96kHz+, DSD, SACD)
            if re.search(r"24|192|96|dsd|sacd", c["dir"], re.I):
                sc += 8.0
            # Controlled serendipity among top acclaimed pool
            sc += rng.uniform(0, 22.0)
            scored.append((sc, c))

        if not scored:
            scored = [(rng.random(), c) for c in cands if c["key"] not in exclude_keys] or [(rng.random(), c) for c in cands]
        scored.sort(key=lambda x: -x[0])

        # Among top 8 candidates, prefer one with Hi-Res hints on Sunday
        chosen = scored[0][1]
        if not theme_genres:
            for _, cand in scored[:8]:
                if re.search(r"24|192|96|dsd|sacd", cand["dir"], re.I):
                    chosen = cand
                    break
        chosen["theme_name"] = theme_name
        return chosen

    def _build_editorial_note(self, cand: dict) -> dict:
        """Build & cache the rich Chinese magazine editorial for an album."""
        ck = cand["key"]
        cached = self.notes_cache.get(ck)
        if cached and cached.get("sections") and cached.get("audio_spec"):
            # Refresh image_key/album if Roon indexed it since last cache
            if cand.get("image_key") and not cached.get("image_key"):
                cached["image_key"] = cand["image_key"]
            return cached

        online_on = True
        active_music_prov = "apple_music"
        try:
            if callable(self.settings_getter):
                s = self.settings_getter() or {}
                online_on = bool((s.get("online") or {}).get("editorial_enrichment", True))
                active_music_prov = str((s.get("music") or {}).get("provider") or "apple_music").strip().lower()
        except Exception:
            pass

        is_cjk_alb = bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", f"{cand['display_album']} {cand['artist']}"))
        want_ne = online_on and (active_music_prov == "netease" or is_cjk_alb)

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as ex:
            f_for = ex.submit(_scan_album_dir_forensics, cand["dir"], self.db)
            f_ne = ex.submit(_fetch_netease_album_editorial, cand["display_album"], cand["artist"]) if want_ne else None
            f_wk = ex.submit(_fetch_wiki_album_article, cand["display_album"], cand["artist"], cand["year"]) if online_on else None
            forensics = f_for.result()
            ne = f_ne.result() if f_ne is not None else {"description": "", "company": "", "sub_type": "", "cover_url": ""}
            wiki = f_wk.result() if f_wk is not None else {"lang": "", "title": "", "lead": "", "sections": {}}

        # Translate English Wikipedia/NetEase sections IN PARALLEL into fluent Chinese (15s -> ~2s!)
        wiki_lead_zh = ""
        wiki_bg_zh = ""
        wiki_style_zh = ""
        wiki_legacy_zh = ""
        ne_desc = ""
        sources_used = ["本地无损母带信息"]

        tr_jobs = {}
        if wiki.get("lead"):
            sources_used.insert(0, "Wikipedia 音乐档案")
            if wiki["lang"] == "zh":
                wiki_lead_zh = _trim_paragraphs(wiki["lead"], 420)
            else:
                tr_jobs["lead"] = _trim_paragraphs(wiki["lead"], 860)

            for hname, body in (wiki.get("sections") or {}).items():
                hl = hname.lower()
                if "bg" not in tr_jobs and not wiki_bg_zh and any(k in hl for k in ("background", "recording", "production", "composition", "背景", "制作", "錄製", "录制", "创作")):
                    raw_b = _trim_paragraphs(body, 720)
                    if wiki["lang"] == "zh":
                        wiki_bg_zh = raw_b
                    else:
                        tr_jobs["bg"] = raw_b
                elif "style" not in tr_jobs and not wiki_style_zh and any(k in hl for k in ("music", "style", "theme", "lyric", "sound", "风格", "風格", "曲风", "音乐")):
                    raw_s = _trim_paragraphs(body, 720)
                    if wiki["lang"] == "zh":
                        wiki_style_zh = raw_s
                    else:
                        tr_jobs["style"] = raw_s
                elif "legacy" not in tr_jobs and not wiki_legacy_zh and any(k in hl for k in ("reception", "legacy", "impact", "critical", "acclaim", "评价", "評價", "影响", "影響", "地位", "成就")):
                    raw_l = _trim_paragraphs(body, 720)
                    if wiki["lang"] == "zh":
                        wiki_legacy_zh = raw_l
                    else:
                        tr_jobs["legacy"] = raw_l

        if ne.get("description"):
            sources_used.insert(0, "网易云唱片档案")
            cjk_n = len(re.findall(r"[\u4e00-\u9fff]", ne["description"]))
            if cjk_n >= 20:
                ne_desc = _trim_paragraphs(ne["description"], 480)
            else:
                tr_jobs["ne"] = _trim_paragraphs(ne["description"], 820)

        if tr_jobs:
            with ThreadPoolExecutor(max_workers=len(tr_jobs)) as ex:
                fmap = {k: ex.submit(_gtx_translate, txt) for k, txt in tr_jobs.items()}
                tr_res = {k: f.result() for k, f in fmap.items()}
            if "lead" in tr_res:
                wiki_lead_zh = _trim_paragraphs(tr_res["lead"], 440)
            if "bg" in tr_res:
                wiki_bg_zh = _trim_paragraphs(tr_res["bg"], 420)
            if "style" in tr_res:
                wiki_style_zh = _trim_paragraphs(tr_res["style"], 420)
            if "legacy" in tr_res:
                wiki_legacy_zh = _trim_paragraphs(tr_res["legacy"], 420)
            if "ne" in tr_res:
                ne_desc = _trim_paragraphs(tr_res["ne"], 440)

        # Assemble structured Chinese editorial sections (always rich & distinct!)
        sections = []
        genres_zh = [GENRE_ZH.get(g, g) for g in (cand.get("genres") or [])]
        genre_str = " / ".join(genres_zh) if genres_zh else "精选唱片"
        yr_str = f"{cand['year']} 年" if cand.get("year") else ""

        # Section 1: 专辑导读与时代背景
        intro_text = wiki_lead_zh or ne_desc
        if not intro_text:
            intro_text = (
                f"《{cand['display_album']}》是 {cand['artist']} {('于 ' + yr_str + ' 推出的') if yr_str else '推出的'}"
                f"一张极具代表性的{genre_str}专辑，共收录 {forensics['track_count']} 首作品（总时长 {forensics['duration_str']}）。"
                f"整张唱片气质统一、结构完整，非常适合在你的本地 Hi-Fi 系统上以整专顺序静心聆听。"
            )
        sections.append({"icon": "🎼", "title": "专辑导读与创作背景", "body": intro_text})

        # Section 2: 制作幕后与听点解析
        prod_parts = []
        if wiki_style_zh:
            prod_parts.append(wiki_style_zh)
        if wiki_bg_zh and wiki_bg_zh != wiki_style_zh:
            prod_parts.append(wiki_bg_zh)
        if not prod_parts and ne_desc and ne_desc != intro_text:
            prod_parts.append(ne_desc)
        # Add real master / studio credits summary into section 2 only if we have rich narrative or rich studio personnel
        cred = forensics["credits"]
        label = ne.get("company") or cred.get("label") or ""
        if label:
            cred["label"] = label
        credit_bits = []
        if label:
            credit_bits.append(f"发行厂牌：{label}")
        if cred["producers"]:
            credit_bits.append(f"制作人：{'、'.join(cred['producers'][:3])}")
        if cred["engineers"]:
            credit_bits.append(f"录音/混音/母带：{'、'.join(cred['engineers'][:3])}")
        if cred["musicians"]:
            credit_bits.append(f"核心乐手：{'、'.join(cred['musicians'][:4])}")
        if credit_bits and (prod_parts or len(credit_bits) >= 2):
            prod_parts.append("【唱片制作班底】" + "；".join(credit_bits) + "。")
        if prod_parts and sum(len(x) for x in prod_parts) >= 45:
            sections.append({"icon": "🎛️", "title": "音乐风格与制作听点", "body": "\n\n".join(prod_parts[:3])})

        # Section 3: 历史评价与艺术地位 (when available)
        if wiki_legacy_zh:
            sections.append({"icon": "🏆", "title": "乐评口碑与历史地位", "body": wiki_legacy_zh})

        # Punchy 1-sentence editorial hook / tagline
        first_sent = re.split(r"[。！？\n]", intro_text)[0].strip()
        tagline = (first_sent[:68] + "…") if len(first_sent) > 70 else (first_sent + "。" if first_sent and not first_sent.endswith(("。", "！", "？")) else first_sent)

        # Pick Top 3-4 standout tracks (using NetEase popularity if matched, else opening + midpoint signature tracks)
        tracks = forensics["tracks"]
        pop_map = ne.get("pop_tracks") or {}
        scored_tr = []
        for tr in tracks:
            nt = _norm(tr["title"])
            pop = pop_map.get(nt, 0)
            if not pop and nt:
                for pk, pv in pop_map.items():
                    if len(pk) >= 4 and (pk in nt or nt in pk):
                        pop = pv
                        break
            # Skip tiny <45s skits/intros as highlight tracks (only when duration is known > 0)
            if 0 < tr["duration"] < 45:
                pop = -1
            scored_tr.append((pop, -tr["no"], tr))
        scored_tr.sort(key=lambda x: (-x[0], -x[1]))
        if scored_tr and scored_tr[0][0] > 0:
            highlights = [t for p, _, t in scored_tr[:4] if p > 0][:4]
        else:
            idxs = [0, min(2, len(tracks)-1), min(len(tracks)//2, len(tracks)-1)]
            seen_i = set()
            highlights = []
            for ii in idxs:
                if 0 <= ii < len(tracks) and ii not in seen_i and (tracks[ii]["duration"] == 0 or tracks[ii]["duration"] >= 45):
                    seen_i.add(ii)
                    highlights.append(tracks[ii])

        listening_tip = _build_listening_tip(cand.get("genres"), cand.get("is_live"), forensics["is_hires"], forensics["badge"])

        note = {
            "key": ck,
            "album": cand["album"],
            "display_album": cand["display_album"],
            "artist": cand["artist"],
            "year": cand["year"],
            "genres": cand["genres"],
            "genres_zh": genres_zh,
            "zone": cand["zone"],
            "is_live": cand["is_live"],
            "image_key": cand.get("image_key"),
            "cover_path": forensics.get("cover_path"),
            "audio_spec": {
                "format": forensics["format"],
                "bits": forensics["bits"],
                "sample_rate_khz": forensics["sample_rate_khz"],
                "is_hires": forensics["is_hires"],
                "badge": forensics["badge"],
                "duration_str": forensics["duration_str"],
                "track_count": forensics["track_count"],
            },
            "tagline": tagline,
            "sections": sections,
            "highlights": highlights,
            "listening_tip": listening_tip,
            "credits": forensics["credits"],
            "tracks": tracks[:40],
            "sources": sources_used,
            "generated_at": int(time.time()),
        }
        with self._lock:
            self.notes_cache[ck] = note
            self._save_json(self.notes_path, self.notes_cache)
        return note

    def _decorate_response(self, note: dict, date_str: str, theme_name: str, is_today: bool = True) -> dict:
        dt = datetime.date.fromisoformat(date_str)
        res = dict(note)
        res["date"] = date_str
        res["date_disp"] = f"{dt.year}.{dt.month:02d}.{dt.day:02d}"
        res["weekday"] = WEEKDAYS_ZH[dt.weekday()]
        res["theme_name"] = theme_name
        res["is_today"] = is_today
        res["issue_no"] = max(1, len(self.history))
        album = res.get("album") or res.get("display_album") or ""
        image = res.get("image_key") or ""
        album_artist = res.get("album_artist") or ""
        release_key = res.get("release_key") or ""
        matches = [
            row for row in self.bridge.albums_cache
            if _recording_title_key(row.get("title") or "") == _recording_title_key(album or "")
            and (not image or row.get("image_key") == image)
            and (not (album_artist or res.get("artist"))
                 or _norm(row.get("subtitle")) == _norm(album_artist or res["artist"]))
        ]
        if release_key:
            matches = [row for row in matches if _cached_release_row(row)["release_key"] == release_key]
        if len(matches) > 1 and res.get("artist"):
            matches = [row for row in matches if _norm(row.get("subtitle")) == _norm(res["artist"])]
        native = []
        recordings = getattr(self.bridge, "recordings", None)
        if len(matches) == 1:
            selected = _cached_release_row(matches[0])
            album, album_artist = selected["title"], selected["subtitle"]
            image, release_key = selected["image_key"], selected["release_key"]
            if recordings is not None:
                native = [dict(row, title=row["play_track"]) for row in recordings.by_release.get(release_key, ())
                          if row["album"] == album]
            elif (note.get("tracks") or note.get("highlights")) and hasattr(self.bridge, "get_release_tracks"):
                try:
                    native = self.bridge.get_release_tracks(None, album, album_artist, image, release_key)
                except BrowseAmbiguity:
                    pass
        res.update(album=album, album_artist=album_artist, image_key=image, release_key=release_key)
        if res.get("image_key"):
            res["cover_url"] = f"/api/cover/{urllib.parse.quote(res['image_key'])}?size=600"
        elif res.get("cover_path"):
            res["cover_url"] = f"/api/daily_album/cover/{urllib.parse.quote(res['key'])}"
        else:
            res["cover_url"] = ""
        for field in ("tracks", "highlights"):
            tracks = []
            for track in note.get(field, []):
                hit = match_display_track(track.get("play_track") or track.get("title"), native)
                if hit and track.get("track_variant") and hit.get("track_variant") != track["track_variant"]:
                    hit = None
                tracks.append({
                    **track, "album": album, "album_artist": album_artist, "image_key": image,
                    "release_key": release_key, "play_track": hit["title"] if hit else "",
                    "track_variant": hit.get("track_variant", "") if hit else "",
                    "duration_sec": (hit or {}).get("duration_sec") or track.get("duration_sec") or 0,
                    "playable": bool(hit), "unplayable_reason": "" if hit else "Roon track could not be uniquely identified",
                })
            res[field] = self.db.attach_tracks_meta(tracks, album_artist=album_artist)
        # Strip raw filesystem path from client JSON
        res.pop("cover_path", None)
        return res

    def get_today_pick(self, date_str: str = None) -> dict:
        date_str = date_str or datetime.date.today().isoformat()
        with self._lock:
            existing = self.history.get(date_str)
        if existing and existing.get("key"):
            note = self.notes_cache.get(existing["key"])
            if note and note.get("sections"):
                return self._decorate_response(note, date_str, existing.get("theme_name", "今日精选"), is_today=(date_str == datetime.date.today().isoformat()))

        cand = self._pick_album(date_str)
        if not cand:
            return {"ok": False, "error": "曲库索引尚未就绪"}
        note = self._build_editorial_note(cand)
        with self._lock:
            self.history[date_str] = {
                "key": cand["key"],
                "album": note["album"],
                "artist": note["artist"],
                "year": note["year"],
                "theme_name": cand.get("theme_name", "今日精选"),
                "badge": note["audio_spec"]["badge"],
                "image_key": note.get("image_key"),
            }
            self._save_json(self.history_path, self.history)
        return self._decorate_response(note, date_str, cand.get("theme_name", "今日精选"), is_today=(date_str == datetime.date.today().isoformat()))

    def reroll_pick(self, exclude_key: str = "", pin_today: bool = False) -> dict:
        today_str = datetime.date.today().isoformat()
        excl = {exclude_key} if exclude_key else set()
        if today_str in self.history and self.history[today_str].get("key"):
            excl.add(self.history[today_str]["key"])
        cand = self._pick_album(today_str, exclude_keys=excl, force_random=True)
        if not cand:
            return {"ok": False, "error": "暂无更多候选专辑"}
        note = self._build_editorial_note(cand)
        if pin_today:
            with self._lock:
                self.history[today_str] = {
                    "key": cand["key"],
                    "album": note["album"],
                    "artist": note["artist"],
                    "year": note["year"],
                    "theme_name": cand.get("theme_name", "今日精选"),
                    "badge": note["audio_spec"]["badge"],
                    "image_key": note.get("image_key"),
                }
                self._save_json(self.history_path, self.history)
        return self._decorate_response(note, today_str, cand.get("theme_name", "随缘导赏"), is_today=pin_today)

    def get_by_key(self, key: str) -> dict:
        note = self.notes_cache.get(key)
        if not note:
            return None
        # Find date in history if any
        d_str = datetime.date.today().isoformat()
        theme = "往期好碟"
        for kdate, val in self.history.items():
            if val.get("key") == key:
                d_str = kdate
                theme = val.get("theme_name", "往期好碟")
                break
        return self._decorate_response(note, d_str, theme, is_today=(d_str == datetime.date.today().isoformat()))

    def get_history_list(self, limit: int = 10) -> list:
        items = []
        for d_str in sorted(self.history.keys(), reverse=True)[:limit]:
            h = dict(self.history[d_str])
            h["date"] = d_str
            note = self.notes_cache.get(h["key"])
            if h.get("image_key"):
                h["cover_url"] = f"/api/cover/{urllib.parse.quote(h['image_key'])}?size=220"
            elif note and note.get("cover_path"):
                h["cover_url"] = f"/api/daily_album/cover/{urllib.parse.quote(h['key'])}"
            else:
                h["cover_url"] = ""
            items.append(h)
        return items

    def get_local_cover_bytes(self, key: str):
        note = self.notes_cache.get(key)
        cp = note.get("cover_path") if note else None
        if cp and os.path.isfile(cp):
            try:
                with open(cp, "rb") as f:
                    return f.read()
            except Exception:
                pass
        return None
