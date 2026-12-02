"""
Dynamic Music Taste Trend Analyzer & Out-of-Library Album Recommender
=====================================================================
Periodically analyzes listening momentum across:
  1. Roon Companion play_history (recent window vs baseline + time-of-day clock)
  2. Local Roon library acquisition velocity (album_first_seen.json + album_profiles.json)
  3. Roon Favorites / "最爱" playlist or tag (when populated)

Synthesizes human-readable analytical conclusions ("品味动向结论") and discovers
genuinely NEW albums NOT already owned in the user's Roon library.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import unicodedata
from collections import Counter

import requests

from .daily_album import GENRE_ZH
from .smart_radio import _detect_lang, _norm, album_directory

LANG_ZH = {
    "west": "欧美",
    "en": "欧美",
    "zh": "华语",
    "ja": "日系",
    "classical": "古典",
    "inst": "纯器乐 / 原声",
}

# Fallback peer-artist seeds grouped by sonic neighborhood in case external APIs return narrow results
NEIGHBORHOOD_PEERS = {
    "country_americana": ["Gillian Welch", "Jason Isbell", "Sturgill Simpson", "Sarah Jarosz", "Brandi Carlile", "Tyler Childers", "Patty Griffin"],
    "mandopop_indie": ["草东没有派对", "落日飞车", "安溥", "万芳", "陈绮贞", "陈奕迅", "林忆莲", "腰乐队", "寸铁", "窦唯"],
    "cantopop": ["达明一派", "麦浚龙", "谢安琪", "卢冠廷", "黄耀明", "杨千嬅"],
    "ja_music": ["羊文学", "青叶市子", "宇多田光", "椎名林檎", "坂本龙一", "藤井风", "鱼韵", "折坂悠太"],
    "ost_atmospheric": ["Ryuichi Sakamoto", "Max Richter", "Jóhann Jóhannsson", "Joe Hisaishi", "Gustavo Santaolalla", "Ólafur Arnalds"],
    "alt_folk_dream": ["Cocteau Twins", "Mazzy Star", "This Mortal Coil", "Dead Can Dance", "Agnes Obel", "Vashti Bunyan", "Nick Drake"],
    "soul_funk": ["Curtis Mayfield", "Stevie Wonder", "D'Angelo", "Marvin Gaye", "Hiatus Kaiyote", "Anderson .Paak"],
    "jazz": ["Bill Evans", "Chet Baker", "Keith Jarrett", "Brad Mehldau", "Kamasi Washington", "Nubya Garcia"],
    "classical": ["Martha Argerich", "Glenn Gould", "Hilary Hahn", "Murray Perahia", "Krystian Zimerman", "Daniil Trifonov"],
}


def _strip_parens(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s or ""))
    s = re.sub(r"\s*[\(\[（【][^)\]）】]*(?:remaster|deluxe|edition|live|ost|soundtrack|version|anniversary|mono|stereo|\d{4})[^)\]）】]*[\)\]）】]", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def _core_norm(s: str) -> str:
    return _norm(_strip_parens(s))


def _bucket_hour(ts: float) -> str:
    hr = datetime.datetime.fromtimestamp(ts).hour
    if 6 <= hr < 12:
        return "晨间 (06-12)"
    if 12 <= hr < 18:
        return "午后 (12-18)"
    if 18 <= hr < 23:
        return "晚间 (18-23)"
    return "深夜 (23-06)"


def read_netease_local_snapshot() -> dict:
    """Safely read NetEase local playlists & recent history read-only without touching locks."""
    out = {
        "available": False,
        "liked_playlist_name": "",
        "liked_playlist_id": "",
        "liked_total": 0,
        "liked_tracks": [],
        "history_tracks": [],
        "error": "",
    }
    return out


class TasteAnalyzerEngine:
    """Computes dynamic listening taste trends and curates out-of-library album recommendations."""

    def __init__(self, db, bridge, smart_radio, state_dir: str = ""):
        self.db = db
        self.bridge = bridge
        self.smart_radio = smart_radio
        self.settings_getter = None
        self._lock = threading.Condition()
        self._refreshing = False
        self._state_dir = str(state_dir or os.path.dirname(db.db_path))
        os.makedirs(self._state_dir, exist_ok=True)
        self.report_path = os.path.join(self._state_dir, "taste_report.json")
        self.first_seen_path = os.path.join(self._state_dir, "album_first_seen.json")
        self._state = self._load_state()
        self.interval_hours = self._load_interval()

    def _load_interval(self) -> int:
        try:
            v = int(self.db.get_setting("taste_interval_hours", 72))
            return max(12, min(720, v))
        except Exception:
            return 72

    def _load_state(self) -> dict:
        if os.path.isfile(self.report_path):
            try:
                with open(self.report_path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {
            "last_analyzed_ts": 0,
            "snapshot_prev": {},
            "dismissed_keys": [],
            "report": None,
        }

    def _save_state(self, state: dict):
        os.makedirs(self._state_dir, exist_ok=True)
        tmp = self.report_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.report_path)

    def set_interval_hours(self, hours: int) -> int:
        h = max(12, min(720, int(hours)))
        self.interval_hours = h
        self.db.set_setting("taste_interval_hours", h)
        return h

    def _build_owned_index(self) -> dict:
        """Compile comprehensive normalized ownership sets so owned albums NEVER appear in recommendations."""
        owned_album_norms = set()
        owned_pair_norms = set()
        owned_artist_norms = set()

        for a in (self.bridge.albums_cache or []):
            t = a.get("title") or ""
            ar = a.get("subtitle") or ""
            nt, cnt = _norm(t), _core_norm(t)
            nar = _norm(ar)
            if nt:
                owned_album_norms.add(nt)
            if cnt:
                owned_album_norms.add(cnt)
            if nar:
                owned_artist_norms.add(nar)
            if nar and cnt:
                owned_pair_norms.add((nar, cnt))

        for _, p in (self.smart_radio.profiles or {}).items():
            t = p.get("roon_title") or ""
            ar = p.get("artist") or ""
            nt, cnt = _norm(t), _core_norm(t)
            nar = _norm(ar)
            if nt:
                owned_album_norms.add(nt)
            if cnt:
                owned_album_norms.add(cnt)
            if nar:
                owned_artist_norms.add(nar)
            if nar and cnt:
                owned_pair_norms.add((nar, cnt))

        try:
            with self.db._lock, self.db._conn() as c:
                rows = c.execute("SELECT DISTINCT norm_artist, norm_album, album, artist FROM tracks_index").fetchall()
            for r in rows:
                cnt = _core_norm(r["album"])
                nar = _norm(r["artist"])
                if r["norm_album"]:
                    owned_album_norms.add(r["norm_album"])
                if cnt:
                    owned_album_norms.add(cnt)
                if r["norm_artist"]:
                    owned_artist_norms.add(r["norm_artist"])
                if nar and cnt:
                    owned_pair_norms.add((nar, cnt))
        except Exception:
            pass

        return {
            "albums": owned_album_norms,
            "pairs": owned_pair_norms,
            "artists": owned_artist_norms,
        }

    def _is_owned(self, artist: str, album: str, owned: dict) -> bool:
        na, nc = _norm(album), _core_norm(album)
        nar = _norm(artist)
        if not nc:
            return True
        if na in owned["albums"] or nc in owned["albums"]:
            # If short common word like "Red" / "Live", require artist match or exact album length >= 7
            if len(nc) >= 7 or (nar, nc) in owned["pairs"]:
                return True
        if (nar, nc) in owned["pairs"]:
            return True
        # Check substring containment for same artist (e.g. "Deluxe Edition")
        for oar, oalb in owned["pairs"]:
            if oar == nar and len(oalb) >= 4 and len(nc) >= 4 and (oalb in nc or nc in oalb):
                return True
        return False

    def _discover_out_of_library_albums(self, seeds: list[dict], owned: dict, limit: int = 8) -> list[dict]:
        """Discover real albums from Apple Music iTunes & Deezer Related Artists strictly outside Roon NAS."""
        dismissed = set(self._state.get("dismissed_keys") or [])
        recs = []
        seen_artists = set()
        seen_rec_keys = set()

        def try_add(artist: str, album: str, year: str, genre: str, cover: str, reason: str, seed_tag: str, track_cnt: int = 0, url: str = ""):
            if len(recs) >= limit:
                return
            if not artist or not album or re.search(r"\b(karaoke|tribute to|instrumental cover|8-bit|lullaby|essential|greatest hits|best of|anthology|collection)\b", album, re.I):
                return
            if re.search(r"\b(single|ep)\s*$", album, re.I) or (0 < track_cnt < 5):
                return
            rkey = f"{_norm(artist)}::{_core_norm(album)}"
            nar = _norm(artist)
            if rkey in dismissed or rkey in seen_rec_keys or nar in seen_artists:
                return
            if self._is_owned(artist, album, owned):
                return
            seen_artists.add(nar)
            seen_rec_keys.add(rkey)
            recs.append({
                "key": rkey,
                "artist": artist,
                "album": album,
                "year": str(year or "")[:4],
                "genre": genre or "",
                "cover_url": cover,
                "reason": reason,
                "seed_tag": seed_tag,
                "track_count": track_cnt,
                "search_query": f"{artist} {album}",
                "preview_url": url,
            })

        # Phase A: For each seed artist, explore diverse related artists -> studio albums (capped per seed!)
        per_seed_cap = max(1, min(2, limit // max(1, min(4, len(seeds)))))
        discovery_on = True
        pref_country = ""
        try:
            if callable(self.settings_getter):
                s = self.settings_getter() or {}
                discovery_on = bool((s.get("online") or {}).get("discovery_enabled", True))
                pref_country = str((s.get("music") or {}).get("country") or "").strip().lower()
        except Exception:
            pass
        if not discovery_on:
            return []

        for seed in seeds:
            if len(recs) >= limit:
                break
            seed_start_cnt = len(recs)
            s_art = seed["artist"]
            s_reason = seed["reason"]
            s_tag = seed["tag"]
            s_country = seed.get("country") or pref_country or "us"

            def _seed_done() -> bool:
                return len(recs) >= limit or (len(recs) - seed_start_cnt) >= per_seed_cap

            # 1) Another great album by the SAME favorite artist that user doesn't own yet (only 1 max)
            if seed.get("allow_same_artist") and s_art and not _seed_done():
                try:
                    ir = requests.get(
                        "https://itunes.apple.com/search",
                        params={"term": s_art, "entity": "album", "country": s_country, "limit": 8},
                        timeout=6,
                    ).json()
                    for a in ir.get("results", []):
                        if _norm(a.get("artistName", "")) != _norm(s_art) and s_art.lower() not in (a.get("artistName", "").lower()):
                            continue
                        cov = (a.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
                        try_add(
                            a.get("artistName", s_art),
                            a.get("collectionName", ""),
                            a.get("releaseDate", ""),
                            a.get("primaryGenreName", ""),
                            cov,
                            f"{s_reason}（同艺人你库中尚未收藏的代表作）",
                            s_tag,
                            int(a.get("trackCount") or 0),
                            a.get("collectionViewUrl", ""),
                        )
                        if _norm(s_art) in seen_artists or _seed_done():
                            break
                except Exception:
                    pass

            # 2) Deezer Related Artists -> Top Studio Albums
            if not _seed_done():
                try:
                    sr = requests.get("https://api.deezer.com/search/artist", params={"q": s_art, "limit": 2}, timeout=6).json()
                    hits = sr.get("data") or []
                    aid = hits[0].get("id") if (hits and (_norm(hits[0].get("name", "")) == _norm(s_art) or s_art.lower() in hits[0].get("name", "").lower())) else None
                    if aid:
                        rel = requests.get(f"https://api.deezer.com/artist/{aid}/related", params={"limit": 6}, timeout=6).json()
                        for ra in (rel.get("data") or []):
                            if _seed_done():
                                break
                            rname = ra.get("name") or ""
                            if not rname or _norm(rname) in seen_artists or _norm(rname) == _norm(s_art):
                                continue
                            rid = ra.get("id")
                            albs = requests.get(f"https://api.deezer.com/artist/{rid}/albums", params={"limit": 6}, timeout=6).json()
                            cand_albs = [x for x in (albs.get("data") or []) if x.get("record_type") in ("album", None)]
                            for alb in cand_albs:
                                title = alb.get("title") or ""
                                cov = alb.get("cover_xl") or alb.get("cover_big") or ""
                                yr = (alb.get("release_date") or "")[:4]
                                try_add(
                                    rname,
                                    title,
                                    yr,
                                    seed.get("genre_zh", "同脉络延伸"),
                                    cov,
                                    f"{s_reason} · 关联相近气质音乐人",
                                    s_tag,
                                    10,
                                    alb.get("link", ""),
                                )
                                if _norm(rname) in seen_artists or _seed_done():
                                    break
                except Exception:
                    pass

            # 3) If seed yielded < 1 album (e.g. CJK artist missing from Deezer), try neighborhood peer on iTunes!
            if len(recs) == seed_start_cnt and seed.get("neighborhood"):
                for peer in NEIGHBORHOOD_PEERS.get(seed["neighborhood"], []):
                    if _seed_done():
                        break
                    if _norm(peer) in seen_artists:
                        continue
                    try:
                        ir = requests.get(
                            "https://itunes.apple.com/search",
                            params={"term": peer, "entity": "album", "country": s_country, "limit": 5},
                            timeout=6,
                        ).json()
                        for a in ir.get("results", []):
                            if _norm(peer) not in _norm(a.get("artistName", "")):
                                continue
                            cov = (a.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
                            try_add(
                                a.get("artistName", peer),
                                a.get("collectionName", ""),
                                a.get("releaseDate", ""),
                                a.get("primaryGenreName", ""),
                                cov,
                                f"{s_reason} · 同审美脉络延伸推荐",
                                s_tag,
                                int(a.get("trackCount") or 0),
                                a.get("collectionViewUrl", ""),
                            )
                            if _norm(peer) in seen_artists or _seed_done():
                                break
                    except Exception:
                        pass

        # Phase B: Curated neighborhood fallback via iTunes Search if external related returned < limit
        if len(recs) < limit:
            buckets = list({s.get("neighborhood", "mandopop_indie") for s in seeds})
            if not buckets:
                buckets = ["country_americana", "mandopop_indie", "ost_atmospheric", "alt_folk_dream"]
            for bk in buckets:
                for peer in NEIGHBORHOOD_PEERS.get(bk, []):
                    if len(recs) >= limit:
                        break
                    if _norm(peer) in seen_artists:
                        continue
                    ctry = "jp" if bk == "ja_music" else ("cn" if bk in ("mandopop_indie", "cantopop") else "us")
                    try:
                        ir = requests.get(
                            "https://itunes.apple.com/search",
                            params={"term": peer, "entity": "album", "country": ctry, "limit": 5},
                            timeout=6,
                        ).json()
                        for a in ir.get("results", []):
                            cov = (a.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
                            try_add(
                                a.get("artistName", peer),
                                a.get("collectionName", ""),
                                a.get("releaseDate", ""),
                                a.get("primaryGenreName", ""),
                                cov,
                                f"根据你近期的「{bk.replace('_', ' ')}」听歌审美精准延伸",
                                "美学延伸",
                                int(a.get("trackCount") or 0),
                                a.get("collectionViewUrl", ""),
                            )
                            if _norm(peer) in seen_artists:
                                break
                    except Exception:
                        pass

        return recs[:limit]

    def analyze(self, force: bool = False) -> dict:
        """Compute full dynamic taste report; return cached unless stale or forced."""
        with self._lock:
            while self._refreshing:
                cached = self._state.get("report")
                if cached and not force:
                    return cached
                self._lock.wait()
            now = int(time.time())
            cached = self._state.get("report")
            last_ts = int(self._state.get("last_analyzed_ts") or 0)
            if not force and cached and (now - last_ts) < self.interval_hours * 3600:
                return cached
            self._refreshing = True

        try:
            # Ensure profiles exist if empty
            if not self.smart_radio.profiles:
                try:
                    self.smart_radio.build_profiles(force=False)
                except Exception:
                    pass

            # 1. Read ALL Roon play_history chronological rows
            with self.db._lock, self.db._conn() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT id, played_at, zone, title, artist, album, duration FROM play_history ORDER BY played_at ASC, id ASC"
                ).fetchall()]

                current_dirs = {
                    os.path.realpath(album_directory(row[0]))
                    for row in c.execute("SELECT path FROM tracks_index WHERE path IS NOT NULL AND path != ''")
                }

            def current_album_dir(path):
                return bool(path and os.path.realpath(path) in current_dirs and os.path.isdir(path))

            total_plays = len(rows)
            split_idx = max(0, total_plays - max(40, int(total_plays * 0.45))) if total_plays > 15 else 0
            baseline_rows = rows[:split_idx]
            recent_rows = rows[split_idx:] if total_plays > 0 else []

            recent_artists = Counter()
            recent_albums = Counter()
            base_artists = Counter()
            recent_genres = Counter()
            base_genres = Counter()
            recent_langs = Counter()
            recent_decades = Counter()
            clock_buckets = Counter()
            recent_album_artists = {}

            for r in baseline_rows:
                art = (r.get("artist") or "").strip()
                alb = (r.get("album") or "").strip()
                if art:
                    base_artists[art] += 1
                prof = self.smart_radio._find_profile(alb, art) if (alb or art) else {}
                for g in (prof.get("genres") or []):
                    base_genres[g] += 1

            for r in recent_rows:
                art = (r.get("artist") or "").strip()
                alb = (r.get("album") or "").strip()
                ts = float(r.get("played_at") or now)
                clock_buckets[_bucket_hour(ts)] += 1
                if art:
                    recent_artists[art] += 1
                if alb:
                    recent_albums[alb] += 1
                    recent_album_artists[alb] = art
                prof = self.smart_radio._find_profile(alb, art) if (alb or art) else {}
                lang = prof.get("lang") or _detect_lang(art, alb, r.get("title") or "", prof.get("genres") or [], prof.get("zone") or "")
                recent_langs[lang] += 1
                for g in (prof.get("genres") or []):
                    recent_genres[g] += 1
                yr = prof.get("year")
                if yr and 1920 <= int(yr) <= 2030:
                    recent_decades[f"{(int(yr) // 10) * 10}s"] += 1

            # Compute surged artists (recent share - baseline share)
            surged_artists = []
            r_tot = max(1, len(recent_rows))
            b_tot = max(1, len(baseline_rows))
            for art, cnt in recent_artists.most_common(12):
                r_share = cnt / r_tot
                b_share = base_artists.get(art, 0) / b_tot
                delta = r_share - b_share
                surged_artists.append({
                    "artist": art,
                    "recent_plays": cnt,
                    "baseline_plays": base_artists.get(art, 0),
                    "delta_pct": round(delta * 100, 1),
                })

            # 2. Recent NAS library acquisitions (last 14 days from album_first_seen.json)
            recent_imports = []
            if os.path.isfile(self.first_seen_path):
                try:
                    with open(self.first_seen_path, "r", encoding="utf-8") as f:
                        afs = json.load(f)
                    seen_dirs = set()
                    for path_k, ts_v in sorted(afs.items(), key=lambda x: x[1], reverse=True):
                        if not current_album_dir(path_k):
                            continue
                        if now - float(ts_v) <= 14 * 86400 and path_k not in seen_dirs:
                            seen_dirs.add(path_k)
                            relative = os.path.relpath(path_k, self.db.music_root) if self.db.music_root else path_k
                            parts = relative.strip("/").split("/")
                            # <music_root>/<zone>/<artist>/<album>
                            alb_name = parts[-1] if parts else path_k
                            art_name = parts[-2] if len(parts) >= 2 else ""
                            zone_name = parts[0] if len(parts) >= 3 else ""
                            if art_name in ("单曲", "演奏家与乐团合集") and len(parts) >= 3:
                                art_name = parts[-2]
                            recent_imports.append({
                                "artist": art_name,
                                "album": re.sub(r"\s*\[\d{4}\]\s*$", "", alb_name),
                                "zone": zone_name,
                                "ts": int(ts_v),
                            })
                except Exception:
                    pass
            # Also include latest album_profiles dirs sorted by dir mtime if FIRST_SEEN lags
            prof_by_ctime = []
            for p in (self.smart_radio.profiles or {}).values():
                d = p.get("dir")
                if current_album_dir(d):
                    try:
                        mt = os.path.getmtime(d)
                        if now - mt <= 7 * 86400:
                            prof_by_ctime.append((mt, p))
                    except Exception:
                        pass
            prof_by_ctime.sort(key=lambda x: x[0], reverse=True)
            imp_norms = {_core_norm(x["album"]) for x in recent_imports}
            for mt, p in prof_by_ctime[:12]:
                cn = _core_norm(p.get("roon_title", ""))
                if cn and cn not in imp_norms:
                    imp_norms.add(cn)
                    recent_imports.insert(0, {
                        "artist": p.get("artist", ""),
                        "album": p.get("roon_title", ""),
                        "zone": p.get("zone", ""),
                        "ts": int(mt),
                    })
            recent_imports.sort(key=lambda x: x.get("ts", 0), reverse=True)
            recent_imports = recent_imports[:12]

            # 3. NetEase Local Liked ("红心") + Recent History snapshot & diff against prev_snapshot
            ne_snap = read_netease_local_snapshot()
            prev_snap = self._state.get("snapshot_prev") or {}
            prev_liked_ids = set(prev_snap.get("liked_ids") or [])
            cur_liked_ids = [t["id"] for t in ne_snap.get("liked_tracks", [])]
            if prev_liked_ids:
                new_liked_tracks = [t for t in ne_snap.get("liked_tracks", []) if t["id"] not in prev_liked_ids]
            else:
                # Baseline cold start: treat top 12 newest tracks in playlistTrackIds as recent hearted
                new_liked_tracks = ne_snap.get("liked_tracks", [])[:12]

            # All-time Roon play counts (tracks & artists across full play_history)
            all_artists = Counter()
            all_tracks = Counter()
            for r in rows:
                art = (r.get("artist") or "").strip()
                tit = (r.get("title") or "").strip()
                if art:
                    all_artists[art] += 1
                if tit:
                    all_tracks[(tit, art)] += 1

            # Roon Favorites: Companion ❤️ hearts + Roon "最爱" / "Favorites" playlist tracks
            roon_fav_tracks = []
            seen_rf = set()
            try:
                for fv in (self.db.list_favorites(200) or []):
                    fk = (_norm(fv.get("title", "")), _norm(fv.get("artist", "")))
                    if fk[0] and fk not in seen_rf:
                        seen_rf.add(fk)
                        roon_fav_tracks.append({
                            "title": fv.get("title", ""),
                            "artist": fv.get("artist", ""),
                            "album": fv.get("album", ""),
                            "source": "companion",
                        })
            except Exception:
                pass
            try:
                for pname in ("最爱", "Favorites", "00 ❤️ 伴侣红心收藏"):
                    for pt in (self.bridge.get_playlist_tracks(pname, limit=250) or []):
                        fk = (_norm(pt.get("title", "")), _norm(pt.get("artist", "")))
                        if fk[0] and fk not in seen_rf:
                            seen_rf.add(fk)
                            roon_fav_tracks.append({
                                "title": pt.get("title", ""),
                                "artist": pt.get("artist", ""),
                                "album": "",
                                "source": "roon_playlist",
                            })
                for tname in ("最爱", "Favorites"):
                    for tt in (self.bridge.get_tag_items(tname, limit=250) or []):
                        fk = (_norm(tt.get("title", "")), _norm(tt.get("artist", "")))
                        if fk[0] and fk not in seen_rf:
                            seen_rf.add(fk)
                            roon_fav_tracks.append({
                                "title": tt.get("title", ""),
                                "artist": tt.get("artist", ""),
                                "album": "",
                                "source": "roon_tag",
                            })
            except Exception:
                pass
            roon_fav_count = len(roon_fav_tracks)

            # Weight Roon favorites into recent genre/lang/artist signals (2x weight)
            preference_scores = recent_artists.copy()
            for fv in roon_fav_tracks[:60]:
                art = (fv.get("artist") or "").strip()
                alb = (fv.get("album") or "").strip()
                if art:
                    preference_scores[art] += 2
                prof = self.smart_radio._find_profile(alb, art) if (alb or art) else {}
                lang = prof.get("lang") or _detect_lang(art, alb, fv.get("title") or "", prof.get("genres") or [], prof.get("zone") or "")
                if lang:
                    recent_langs[lang] += 2
                for g in (prof.get("genres") or []):
                    recent_genres[g] += 2

            # Recompute surged/top artists after fusing Roon hearts & total play counts
            surged_artists = []
            r_tot = max(1, len(recent_rows))
            b_tot = max(1, len(baseline_rows))
            for art, score in preference_scores.most_common(12):
                cnt = recent_artists[art]
                r_share = cnt / r_tot
                b_share = base_artists.get(art, 0) / b_tot
                surged_artists.append({
                    "artist": art,
                    "recent_plays": cnt,
                    "total_plays": all_artists.get(art, cnt),
                    "preference_score": score,
                    "baseline_plays": base_artists.get(art, 0),
                    "delta_pct": round((r_share - b_share) * 100, 1),
                })

            # Identify NetEase liked tracks NOT YET in Roon NAS library!
            owned = self._build_owned_index()
            ne_liked_unowned = []
            try:
                with self.db._lock, self.db._conn() as c:
                    owned_titles = set()
                    for r in c.execute("SELECT DISTINCT title FROM tracks_index").fetchall():
                        nt1, nt2 = _norm(r[0]), _core_norm(r[0])
                        if nt1:
                            owned_titles.add(nt1)
                        if nt2:
                            owned_titles.add(nt2)
            except Exception:
                owned_titles = set()
            for t in ne_snap.get("liked_tracks", [])[:80]:
                nt, nc = _norm(t.get("title", "")), _core_norm(t.get("title", ""))
                if (nt or nc) and nt not in owned_titles and nc not in owned_titles and not self._is_owned(t.get("artist", ""), t.get("album", ""), owned):
                    ne_liked_unowned.append({
                        "title": t["title"],
                        "artist": t["artist"],
                        "album": t["album"],
                    })
                    if len(ne_liked_unowned) >= 12:
                        break

            # 4. Synthesize concrete analytical insights ("品味动向结论")
            top_genres_list = []
            tot_g_hits = max(1, sum(recent_genres.values()))
            for g, cnt in recent_genres.most_common(6):
                top_genres_list.append({
                    "genre": g,
                    "genre_zh": GENRE_ZH.get(g, g),
                    "count": cnt,
                    "pct": round(cnt * 100 / tot_g_hits),
                })

            lang_dist = []
            tot_l_hits = max(1, sum(recent_langs.values()))
            for lcode, cnt in recent_langs.most_common():
                lang_dist.append({
                    "lang": lcode,
                    "label": LANG_ZH.get(lcode, lcode),
                    "pct": round(cnt * 100 / tot_l_hits),
                    "count": cnt,
                })

            top_clock = clock_buckets.most_common(1)[0] if clock_buckets else ("全天", 0)
            top_decades = [{"decade": k, "count": v} for k, v in recent_decades.most_common(4)]

            insights = []
            if recent_rows or all_artists:
                top_a_str = "、".join(f"{a}（{c}次）" for a, c in all_artists.most_common(3))
                top_tr = [f"《{t}》" for (t, _), c in all_tracks.most_common(2) if c >= 2]
                tr_hint = f"；单曲复播 {'、'.join(top_tr)}" if top_tr else ""
                insights.append({
                    "icon": "🔥",
                    "title": "高频曲目",
                    "body": f"Roon 累计 {total_plays} 播（近期 {len(recent_rows)} 播），常听 {top_a_str}{tr_hint}；主听时段为 {top_clock[0]}。",
                })
            if top_genres_list:
                g_names = " / ".join(f"{g['genre_zh']} {g['pct']}%" for g in top_genres_list[:3])
                l_names = "、".join(f"{lang['label']} {lang['pct']}%" for lang in lang_dist[:3])
                dec_txt = f"，年代集中在 {' / '.join(d['decade'] for d in top_decades[:2])}" if top_decades else ""
                insights.append({
                    "icon": "🧬",
                    "title": "声场动向",
                    "body": f"流派靠前：{g_names}；语种以 {l_names} 为主{dec_txt}。",
                })
            if roon_fav_tracks:
                rf_names = "、".join(
                    f"{t['artist']}《{t['title']}》" if t.get("artist") else f"《{t['title']}》"
                    for t in roon_fav_tracks[:3]
                )
                insights.append({
                    "icon": "♥",
                    "title": "Roon 红心",
                    "body": f"已收录 {roon_fav_count} 首 Roon 红心（含 {rf_names} 等），已按高权重纳入新碟推荐。",
                })
            if ne_snap["available"]:
                recent_ne_pool = new_liked_tracks if new_liked_tracks else ne_snap.get("liked_tracks", [])[:12]
                ne_names = "、".join(f"{t['artist']}《{t['title']}》" for t in recent_ne_pool[:3])
                delta_txt = f"新增 {len(new_liked_tracks)} 首，" if (prev_liked_ids and new_liked_tracks) else ""
                insights.append({
                    "icon": "❤️",
                    "title": "网易红心",
                    "body": f"共 {ne_snap['liked_total']} 首，{delta_txt}近期：{ne_names} 等" + (f"；前排有 {len(ne_liked_unowned)} 首未入库。" if ne_liked_unowned else "。"),
                })
            if recent_imports:
                imp_str = "、".join(f"{x['artist']}《{x['album']}》" for x in recent_imports[:3])
                insights.append({
                    "icon": "💿",
                    "title": "NAS 入库",
                    "body": f"近两周入库 {imp_str} 等 {len(recent_imports)} 张专辑。",
                })

            # Concise Apple-style taste tag summary
            lead_tags = [g["genre_zh"] for g in top_genres_list[:2]]
            if recent_imports and (any("Soundtrack" in str(g["genre"]) for g in top_genres_list) or any(x["zone"] == "原声" for x in recent_imports[:4])):
                if "电影原声" not in lead_tags:
                    lead_tags.append("电影原声")
            if not lead_tags:
                lead_tags = ["精选原声", "独立人声"]
            persona = " · ".join(lead_tags[:3])

            # 5. Build Out-of-Library Recommendation Seeds (grounded in REAL signals!)
            seeds = []
            seen_seed_a = set()
            # Seed 0: Roon Favorites (highest intent!)
            for rf in roon_fav_tracks[:6]:
                art = (rf.get("artist") or "").split("/")[0].strip()
                if not art or _norm(art) in seen_seed_a:
                    continue
                seen_seed_a.add(_norm(art))
                ctry = "jp" if re.search(r"[\u3040-\u30ff]", art + rf.get("title", "")) else ("cn" if re.search(r"[\u4e00-\u9fff]", art) else "us")
                bk = "ja_music" if ctry == "jp" else ("mandopop_indie" if ctry == "cn" else "country_americana")
                seeds.append({
                    "artist": art,
                    "reason": f"来自你在 Roon 红心的《{rf['title']}》",
                    "tag": "Roon 红心",
                    "country": ctry,
                    "neighborhood": bk,
                    "allow_same_artist": True,
                })
                if len(seeds) >= 2:
                    break
            # Seed 1 & 2: Top Roon artists by combined recent + total plays
            for sa in surged_artists[:4]:
                art = sa["artist"]
                clean_a = art.split("/")[0].strip()
                if not clean_a or "x 女声" in art or _norm(clean_a) in seen_seed_a:
                    continue
                seen_seed_a.add(_norm(clean_a))
                ctry = "jp" if re.search(r"[\u3040-\u30ff]", art) else ("cn" if re.search(r"[\u4e00-\u9fff]", art) else "us")
                bk = "ja_music" if ctry == "jp" else ("mandopop_indie" if ctry == "cn" else "country_americana")
                seeds.append({
                    "artist": clean_a,
                    "reason": f"Roon 播放 {sa.get('total_plays', sa['recent_plays'])} 次（{clean_a}）",
                    "tag": "Roon 高频",
                    "country": ctry,
                    "neighborhood": bk,
                    "allow_same_artist": True,
                })
                if len(seeds) >= 4:
                    break
            # Seed 3 & 4: Recent NetEase liked artists
            for nl in (new_liked_tracks if new_liked_tracks else ne_snap.get("liked_tracks", [])[:12])[:8]:
                art = (nl.get("artists") or [nl.get("artist", "")])[0].split("/")[0].strip()
                if not art or _norm(art) in seen_seed_a:
                    continue
                seen_seed_a.add(_norm(art))
                ctry = "jp" if re.search(r"[\u3040-\u30ff]", art + nl.get("title", "")) else ("cn" if re.search(r"[\u4e00-\u9fff]", art) else "us")
                bk = "ja_music" if ctry == "jp" else ("cantopop" if "陈" in art or "古巨基" in art else ("mandopop_indie" if ctry == "cn" else "alt_folk_dream"))
                seeds.append({
                    "artist": art,
                    "reason": f"来自网易云红心《{nl['title']}》",
                    "tag": "网易红心",
                    "country": ctry,
                    "neighborhood": bk,
                    "allow_same_artist": True,
                })
                if len(seeds) >= 6:
                    break
            # Seed 5 & 6: Recent NAS imports (October Project / Zbigniew Preisner / 岩崎太整 etc.)
            for ri in recent_imports[:4]:
                art = (ri.get("artist") or "").strip()
                if not art or _norm(art) in seen_seed_a or art in ("单曲",):
                    continue
                seen_seed_a.add(_norm(art))
                ctry = "jp" if re.search(r"[\u3040-\u30ff]", art) else ("cn" if re.search(r"[\u4e00-\u9fff]", art) else "us")
                bk = "ost_atmospheric" if ri.get("zone") == "原声" else ("ja_music" if ctry == "jp" else "alt_folk_dream")
                seeds.append({
                    "artist": art,
                    "reason": f"顺着你刚入库的《{ri['album']}》继续深挖",
                    "tag": "新碟品味拓展",
                    "country": ctry,
                    "neighborhood": bk,
                    "allow_same_artist": False,
                })

            recommendations = self._discover_out_of_library_albums(seeds, owned, limit=8) if seeds else []

            prev_play_id = int(prev_snap.get("max_play_id") or 0)
            cur_max_play_id = rows[-1]["id"] if rows else 0
            new_plays_delta = max(0, sum(1 for r in rows if r["id"] > prev_play_id)) if prev_play_id else len(recent_rows)

            report = {
                "ok": True,
                "analyzed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "analyzed_ts": now,
                "interval_hours": self.interval_hours,
                "next_auto_ts": now + self.interval_hours * 3600,
                "persona": persona,
                "summary_metrics": {
                    "total_roon_plays": total_plays,
                    "window_plays": len(recent_rows),
                    "new_plays_since_last": new_plays_delta,
                    "netease_liked_total": ne_snap.get("liked_total", 0),
                    "new_liked_count": len(new_liked_tracks),
                    "roon_favorites_count": roon_fav_count,
                    "recent_imports_count": len(recent_imports),
                },
                "insights": insights,
                "top_genres": top_genres_list,
                "lang_dist": lang_dist,
                "surged_artists": surged_artists[:6],
                "top_decades": top_decades,
                "peak_clock": top_clock[0],
                "recent_netease_likes": (new_liked_tracks if new_liked_tracks else ne_snap.get("liked_tracks", [])[:12])[:8],
                "netease_liked_unowned": ne_liked_unowned[:8],
                "recent_imports": recent_imports[:6],
                "recommendations": recommendations,
            }

            with self._lock:
                state = {
                    **self._state,
                    "last_analyzed_ts": now,
                    "snapshot_prev": {"max_play_id": cur_max_play_id, "liked_ids": cur_liked_ids, "ts": now},
                    "report": report,
                }
                self._save_state(state)
                self._state = state
            return report
        finally:
            with self._lock:
                self._refreshing = False
                self._lock.notify_all()

    def dismiss_recommendation(self, rec_key: str) -> dict:
        if rec_key:
            with self._lock:
                self._lock.wait_for(lambda: not self._refreshing)
                d = list(self._state.get("dismissed_keys") or [])
                if rec_key not in d:
                    d.append(rec_key)
                    state = {**self._state, "dismissed_keys": d[-200:]}
                    self._save_state(state)
                    self._state = state
        return self.analyze(force=True)
