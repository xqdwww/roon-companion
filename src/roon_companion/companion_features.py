"""Audiophile Companion Features Engine (Specs/Booklets, 3-Step Trail,
Display Instrumental Cue, Weekly 3 Clues, Radio Preview & Filter Bookmarks).

Grounded strictly in user-configured music_root, local SQLite state, SmartRadio
profiles, and optional Concert Hall guides. Optional AI enrichment calls any
configured OpenAI-compatible endpoint (AI_BASE_URL / AI_API_KEY / AI_MODEL) and
falls back instantaneously to deterministic local rules when offline or unset.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import random
import re
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

import mutagen
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from .ai_client import call_ai
from .bridge import _release_identity, _release_key
from .config import Config
from .daily_album import GENRE_ZH
from .lyrics_db import norm_key
from .smart_radio import _norm

LOSSLESS_EXTS = {".flac", ".dsf", ".dff", ".wav", ".aiff", ".alac"}
BOOKLET_EXTS = {".pdf", ".txt", ".md", ".jpg", ".jpeg", ".png"}
SKIP_IMAGE_NAMES = {
    "cover.jpg",
    "cover.png",
    "folder.jpg",
    "folder.png",
    "front.jpg",
    "front.png",
    "albumart.jpg",
}

MOOD_RULES = {
    "jazz_night": {"genres": {"jazz", "vocal jazz", "jazz fusion", "blues"}},
    "classical_hall": {
        "genres": {"classical", "symphony", "concerto", "chamber music", "orchestral"}
    },
    "rain_healing": {
        "genres": {"folk", "new age", "singer/songwriter", "instrumental", "soundtrack"}
    },
    "rock_energy": {
        "genres": {
            "rock",
            "classic rock",
            "alternative rock",
            "indie rock",
            "britpop",
            "hard rock",
            "blues rock",
            "j-rock",
        }
    },
    "ost_cinema": {"genres": {"soundtrack", "video game music", "instrumental"}},
    "chinese_vocal": {"langs": {"zh", "ja"}, "genres": {"mandopop", "cantopop", "j-pop"}},
}


def _resolve_ai_cfg(cfg: Config | None, settings_mgr: Any = None) -> dict[str, Any]:
    if settings_mgr is not None:
        return settings_mgr.get_ai()
    if cfg is not None and (cfg.ai_base_url or (cfg.ai_provider and cfg.ai_provider != "none")):
        prov = (cfg.ai_provider or "").strip().lower()
        if not prov:
            prov = "openai_compat"
        return {
            "enabled": True,
            "provider": prov,
            "base_url": cfg.ai_base_url,
            "api_key": cfg.ai_api_key,
            "model": cfg.ai_model or "gpt-4o-mini",
            "timeout_sec": 12,
        }
    return {"enabled": False, "provider": "none"}


def is_ai_enabled(cfg: Config | None, settings_mgr: Any = None) -> bool:
    ai = _resolve_ai_cfg(cfg, settings_mgr)
    return bool(ai.get("enabled") and ai.get("provider") not in ("", "none"))


def call_openai_compat(
    cfg: Config | None,
    prompt: str,
    *,
    system: str = "",
    max_tokens: int = 420,
    timeout: int = 12,
    settings_mgr: Any = None,
) -> tuple[str, str]:
    """Call the active configured AI provider (OpenAI-compat, Anthropic, or Gemini).

    Returns (text, source) where source is 'ai' or 'local' (empty text).
    Never connects anywhere unless AI is explicitly configured and enabled.
    """
    ai_cfg = _resolve_ai_cfg(cfg, settings_mgr)
    if not ai_cfg.get("enabled") or ai_cfg.get("provider") in ("", "none"):
        return "", "local"
    res = call_ai(
        ai_cfg,
        prompt,
        system=system,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    if res.get("ok") and res.get("text"):
        return str(res["text"]), "ai"
    return "", "local"


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        obj = json.loads(s[a : b + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


class CompanionFeaturesEngine:
    def __init__(
        self,
        cfg: Config,
        db: Any,
        bridge: Any,
        smart_radio: Any,
        taste_analyzer: Any,
        hall_loader: Any = None,
        settings_mgr: Any = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.bridge = bridge
        self.smart_radio = smart_radio
        self.taste_analyzer = taste_analyzer
        self.hall_loader = hall_loader
        self.settings_mgr = settings_mgr
        self._lock = threading.Lock()
        self._booklet_tokens: dict[str, str] = {}
        self._cue_cache: dict[str, dict[str, Any]] = {}
        self._weekly_path = cfg.state_dir / "weekly_clues.json"
        self._trail_path = cfg.state_dir / "trail_cache.json"
        self._brief_path = cfg.state_dir / "ai_brief_cache.json"
        self._trail_cache: dict[str, dict[str, Any]] = self._load_json(self._trail_path)
        self._brief_cache: dict[str, dict[str, Any]] = self._load_json(self._brief_path)
        self._guides_cache: dict[str, Any] | None = None
        self._work_notes_cache: dict[str, Any] | None = None
        self._guides_loaded_at = 0.0

    @property
    def music_root(self) -> str:
        return str(self.cfg.music_root) if self.cfg.music_root else ""

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    @staticmethod
    def _save_json(path: Path, data: dict[str, Any]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

    def _roon_image_map(self) -> dict[str, str]:
        m: dict[str, str] = {}
        for a in getattr(self.bridge, "albums_cache", None) or []:
            na = _norm(a.get("title") or "")
            if na and a.get("image_key") and na not in m:
                m[na] = a["image_key"]
        return m

    def _roon_release_for_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Return only release metadata that can be safely carried to playback.

        Album profiles are keyed by normalized title for radio scoring, while a
        Roon library may contain several releases with that title.  Never pick
        the first artwork/version in that case: return shared artist metadata
        and the choices so the playback endpoint can fail closed with a useful
        response.
        """
        title = str(profile.get("roon_title") or profile.get("album") or "").strip()
        artist = str(profile.get("artist") or "").strip()
        fallback = {
            "artist": artist,
            "image_key": str(profile.get("image_key") or ""),
            "release_key": str(profile.get("release_key") or ""),
        }
        if not title:
            return fallback

        rows = [
            row
            for row in (getattr(self.bridge, "albums_cache", None) or [])
            if _norm(row.get("title") or "") == _norm(title)
        ]
        artist_norm = _norm(artist)
        artist_rows = [
            row
            for row in rows
            if artist_norm and _norm(row.get("subtitle") or row.get("artist") or "") == artist_norm
        ]
        if artist_rows:
            rows = artist_rows
        if not rows:
            return fallback

        descriptors: dict[str, dict[str, Any]] = {}
        descriptor_counts: dict[str, int] = {}
        for row in rows:
            identity = _release_identity(row)
            if not identity.get("title"):
                continue
            if "release_key" in row:
                release_key = str(row.get("release_key") or "")
            else:
                release_key = _release_key(identity)
            descriptor = {
                "title": identity.get("title") or title,
                "subtitle": identity.get("subtitle") or "",
                "artist": identity.get("subtitle") or "",
                "image_key": identity.get("image_key") or "",
                "year": identity.get("year") or None,
                "edition": identity.get("edition") or "",
                "release_key": release_key,
            }
            # An empty release key is an explicit indistinguishable-copy
            # marker.  Keep it as one group rather than regenerating a key.
            group_key = release_key or json.dumps(
                {k: descriptor[k] for k in ("title", "subtitle", "image_key", "year", "edition")},
                ensure_ascii=False,
                sort_keys=True,
            )
            descriptor_counts[group_key] = descriptor_counts.get(group_key, 0) + 1
            descriptors.setdefault(group_key, descriptor)
        for group_key, count in descriptor_counts.items():
            if count > 1:
                descriptors[group_key]["release_key"] = ""

        if not descriptors:
            return fallback
        if len(descriptors) == 1:
            chosen = dict(next(iter(descriptors.values())))
            return {
                "artist": chosen["artist"] or artist,
                "image_key": chosen["image_key"],
                "release_key": chosen["release_key"],
            }

        choices = list(descriptors.values())
        shared_artist = choices[0]["artist"] if all(
            x["artist"] == choices[0]["artist"] for x in choices
        ) else ""
        return {
            "artist": shared_artist or artist,
            "image_key": "",
            "release_key": "",
            "release_options": choices,
        }

    def _get_optional_guides(self) -> tuple[dict[str, Any], dict[str, Any]]:
        now = time.time()
        if self._guides_cache is not None and (now - self._guides_loaded_at) < 300:
            return self._guides_cache, self._work_notes_cache or {}
        guides: dict[str, Any] = {}
        work_notes: dict[str, Any] = {}
        if self.cfg.hall_guides and self.cfg.hall_guides.is_file():
            guides = self._load_json(self.cfg.hall_guides)
        if self.cfg.hall_work_notes and self.cfg.hall_work_notes.is_file():
            raw = self._load_json(self.cfg.hall_work_notes)
            if isinstance(raw.get("notes"), dict):
                work_notes = raw["notes"]
            else:
                work_notes = raw
        self._guides_cache = guides
        self._work_notes_cache = work_notes
        self._guides_loaded_at = now
        return guides, work_notes

    def _find_local_track_row(
        self, title: str, artist: str = "", album: str = ""
    ) -> dict[str, Any] | None:
        nt = norm_key(title)
        na = norm_key(artist)
        nal = norm_key(album)
        if not nt and not nal:
            return None
        with self.db._lock, closing(self.db._conn()) as c:
            rows = []
            if nt:
                rows = c.execute(
                    "SELECT title, artist, album, genre, path FROM tracks_index "
                    "WHERE norm_title=? LIMIT 50",
                    (nt,),
                ).fetchall()
                if not rows and len(nt) >= 3:
                    rows = c.execute(
                        "SELECT title, artist, album, genre, path FROM tracks_index "
                        "WHERE norm_title LIKE ? LIMIT 50",
                        (f"%{nt}%",),
                    ).fetchall()
            if not rows and nal:
                rows = c.execute(
                    "SELECT title, artist, album, genre, path FROM tracks_index "
                    "WHERE norm_album=? LIMIT 40",
                    (nal,),
                ).fetchall()
        best = None
        best_sc = -1
        for r in rows:
            p = r["path"] or ""
            if not p or not os.path.isfile(p):
                continue
            sc = 0
            rn_t = norm_key(r["title"] or "")
            rn_a = norm_key(r["artist"] or "")
            rn_al = norm_key(r["album"] or "")
            if nt and rn_t == nt:
                sc += 30
            elif nt and (nt in rn_t or rn_t in nt):
                sc += 14
            if nal and rn_al == nal:
                sc += 28
            elif nal and (nal in rn_al or rn_al in nal):
                sc += 14
            if na and rn_a and (na == rn_a or na in rn_a or rn_a in na):
                sc += 20
            if os.path.splitext(p)[1].lower() in LOSSLESS_EXTS:
                sc += 3
            if sc > best_sc:
                best_sc = sc
                best = dict(r)
        return best

    def _probe_track_file(self, fp: str) -> dict[str, Any]:
        ext = os.path.splitext(fp)[1].lower()
        info: dict[str, Any] = {
            "format": ext.lstrip(".").upper(),
            "codec": ext.lstrip(".").upper(),
            "lossless": ext in LOSSLESS_EXTS,
            "bits": None,
            "sample_rate": None,
            "bitrate_kbps": None,
            "channels": None,
            "duration_sec": None,
            "size_mb": round(os.path.getsize(fp) / (1024 * 1024), 2) if os.path.isfile(fp) else None,
            "disc": "",
            "track_no": "",
            "year": "",
            "composer": "",
            "label": "",
            "genres": [],
            "comment": "",
        }
        try:
            mf = mutagen.File(fp)
            if mf is not None and getattr(mf, "info", None) is not None:
                mi = mf.info
                info["duration_sec"] = round(float(getattr(mi, "length", 0) or 0), 1)
                sr = getattr(mi, "sample_rate", None)
                if sr:
                    info["sample_rate"] = int(sr)
                bits = getattr(mi, "bits_per_sample", None)
                if bits:
                    info["bits"] = int(bits)
                br = getattr(mi, "bitrate", None)
                if br:
                    info["bitrate_kbps"] = int(round(br / 1000.0))
                ch = getattr(mi, "channels", None)
                if ch:
                    info["channels"] = int(ch)
                if ext == ".dsf":
                    info["codec"] = "DSD"
                    info["bits"] = 1
                elif ext == ".m4a":
                    codec_s = str(getattr(mi, "codec", "") or "").lower()
                    if "alac" in codec_s:
                        info["codec"] = "ALAC"
                        info["lossless"] = True
                    else:
                        info["codec"] = "AAC"
                        info["lossless"] = False
            if ext == ".flac":
                m = FLAC(fp)
                info["disc"] = str((m.get("discnumber") or [""])[0])
                info["track_no"] = str((m.get("tracknumber") or [""])[0])
                info["year"] = str((m.get("date") or m.get("year") or [""])[0])[:10]
                info["composer"] = str((m.get("composer") or [""])[0])
                info["label"] = str(
                    (m.get("organization") or m.get("label") or m.get("publisher") or [""])[0]
                )
                info["genres"] = [str(g) for g in (m.get("genre") or [])]
                info["comment"] = str((m.get("comment") or m.get("description") or [""])[0])[:300]
            elif ext == ".m4a":
                m = MP4(fp)
                t = m.tags or {}
                if t.get("disk"):
                    d0 = t["disk"][0]
                    info["disc"] = (
                        f"{d0[0]}/{d0[1]}" if isinstance(d0, tuple) and d0[1] else str(d0[0] if isinstance(d0, tuple) else d0)
                    )
                if t.get("trkn"):
                    t0 = t["trkn"][0]
                    info["track_no"] = (
                        f"{t0[0]}/{t0[1]}" if isinstance(t0, tuple) and t0[1] else str(t0[0] if isinstance(t0, tuple) else t0)
                    )
                info["year"] = str((t.get("\xa9day") or [""])[0])[:10]
                info["composer"] = str((t.get("\xa9wrt") or [""])[0])
                info["genres"] = [str(g) for g in (t.get("\xa9gen") or [])]
                info["comment"] = str((t.get("\xa9cmt") or [""])[0])[:300]
            elif ext in (".mp3", ".dsf"):
                t = ID3(fp) if ext == ".mp3" else (DSF(fp).tags or {})
                info["disc"] = str(t.get("TPOS") or "")
                info["track_no"] = str(t.get("TRCK") or "")
                info["year"] = str(t.get("TDRC") or t.get("TYER") or "")[:10]
                info["composer"] = str(t.get("TCOM") or "")
                info["label"] = str(t.get("TPUB") or "")
                if t.get("TCON"):
                    info["genres"] = [str(g) for g in getattr(t["TCON"], "text", [])]
        except Exception:
            pass

        clean_g: list[str] = []
        for g in info["genres"]:
            for part in re.split(r"[;]", g):
                ps = part.strip()
                if ps and ps not in clean_g:
                    clean_g.append(ps)
        info["genres"] = clean_g

        parts = [info["codec"]]
        if info["bits"] and info["sample_rate"]:
            if info["codec"] == "DSD":
                dsd_n = round(info["sample_rate"] / 44100.0)
                parts.append(
                    f"DSD{dsd_n}"
                    if dsd_n in (64, 128, 256, 512)
                    else f"{round(info['sample_rate']/1_000_000.0, 2)}MHz"
                )
            else:
                khz = f"{info['sample_rate']/1000.0:.1f}".rstrip("0").rstrip(".")
                parts.append(f"{info['bits']}-bit / {khz}kHz")
        elif info["bitrate_kbps"]:
            parts.append(f"{info['bitrate_kbps']} kbps")
        info["spec_badge"] = " · ".join(parts)
        return info

    def _register_booklet(self, fp: str) -> str | None:
        if not self.music_root:
            return None
        real_root = os.path.realpath(self.music_root)
        real_fp = os.path.realpath(fp)
        if not real_fp.startswith(real_root + os.sep) or not os.path.isfile(real_fp):
            return None
        tok = hashlib.sha256(real_fp.encode("utf-8")).hexdigest()[:20]
        with self._lock:
            self._booklet_tokens[tok] = real_fp
        return tok

    def resolve_booklet_file(self, token: str) -> tuple[str, str, str] | None:
        if not self.music_root or not token or not re.fullmatch(r"[0-9a-f]{16,32}", token):
            return None
        with self._lock:
            real_fp = self._booklet_tokens.get(token)
        if not real_fp:
            return None
        real_root = os.path.realpath(self.music_root)
        if not real_fp.startswith(real_root + os.sep) or not os.path.isfile(real_fp):
            return None
        ext = os.path.splitext(real_fp)[1].lower()
        mime_map = {
            ".pdf": "application/pdf",
            ".txt": "text/plain; charset=utf-8",
            ".md": "text/plain; charset=utf-8",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
        }
        return real_fp, mime_map.get(ext, "application/octet-stream"), os.path.basename(real_fp)

    def _scan_album_booklets(self, track_fp: str) -> list[dict[str, Any]]:
        if not track_fp or not self.music_root:
            return []
        dp = os.path.dirname(track_fp)
        search_dirs = [dp]
        if re.match(r"^(?:cd|disc|disk|vol\.?)\s*\d+", os.path.basename(dp), re.I):
            search_dirs.append(os.path.dirname(dp))
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for d in search_dirs:
            if not os.path.isdir(d):
                continue
            try:
                entries = sorted(os.listdir(d))
            except OSError:
                continue
            for fn in entries:
                if fn.startswith("."):
                    continue
                low = fn.lower()
                ext = os.path.splitext(low)[1]
                if ext not in BOOKLET_EXTS or low in SKIP_IMAGE_NAMES:
                    continue
                if ext in (".jpg", ".jpeg", ".png") and not re.search(
                    r"booklet|liner|scan|back|inside|inlay|tray|cd|page|p\d", low
                ):
                    continue
                fp = os.path.join(d, fn)
                if not os.path.isfile(fp) or fp in seen:
                    continue
                seen.add(fp)
                tok = self._register_booklet(fp)
                if tok:
                    found.append(
                        {
                            "name": fn,
                            "kind": "PDF Booklet"
                            if ext == ".pdf"
                            else ("Liner Notes" if ext in (".txt", ".md") else "Scan"),
                            "size_kb": max(1, int(round(os.path.getsize(fp) / 1024.0))),
                            "url": f"/api/booklet/{tok}",
                        }
                    )
                if len(found) >= 8:
                    return found
        return found

    def get_track_specs(
        self, title: str, artist: str = "", album: str = "", zone_name: str = ""
    ) -> dict[str, Any]:
        row = self._find_local_track_row(title, artist, album)
        prof = self.smart_radio._find_profile(album, artist) if (self.smart_radio and album) else {}
        specs = None
        booklets: list[dict[str, Any]] = []
        zone = (prof.get("zone") if prof else "") or ""
        if row and row.get("path"):
            specs = self._probe_track_file(row["path"])
            booklets = self._scan_album_booklets(row["path"])
            zone = row.get("genre") or zone

        output_info = None
        try:
            st = self.bridge.get_full_state() if hasattr(self.bridge, "get_full_state") else self.bridge.state()
            for z in st.get("zones") or []:
                if (zone_name and z.get("name") == zone_name) or (
                    not zone_name and z.get("state") == "playing"
                ):
                    outs = z.get("outputs") or []
                    output_info = {
                        "zone_name": z.get("name") or "",
                        "outputs": [o.get("name") for o in outs if o.get("name")],
                        "note": "文件规格来自本地原始音轨；Roon 实际输出信号路径请以端点设置为准",
                    }
                    break
        except Exception:
            pass

        genres = (specs.get("genres") if specs else None) or (prof.get("genres") if prof else None) or []
        genres_zh = [f"{g} · {GENRE_ZH[g]}" if g in GENRE_ZH else g for g in genres]
        return {
            "ok": True,
            "found_local": bool(specs),
            "title": title,
            "artist": artist or (row.get("artist") if row else "") or (prof.get("artist") if prof else ""),
            "album": album or (row.get("album") if row else "") or (prof.get("roon_title") if prof else ""),
            "partition": zone,
            "year": (specs.get("year") if specs else "")
            or (str(prof.get("year")) if prof and prof.get("year") else ""),
            "composer": (specs.get("composer") if specs else "") or (prof.get("composer") if prof else ""),
            "label": specs.get("label") if specs else "",
            "genres": genres_zh,
            "file_specs": specs,
            "output_info": output_info,
            "booklets": booklets,
            "guide_note": None,
        }

    @staticmethod
    def _parse_subject_fields(title: str, artist: str, album: str) -> dict[str, Any]:
        """Cleanly separate live radio station labels from real Artist / Track / Album."""
        radio_re = re.compile(
            r"(radio paradise|linn\s*(?:jazz|classical|radio)|^fip\b|jazz24|somafm|bbc radio|radio swiss|classic fm|venice classic|kexp|tsf jazz|cinemix|my live radio|local roon fm|电台|原声配乐|独立摇滚|flac\s*stream|\d+kbps)",
            re.I,
        )
        raw_t = re.sub(
            r"\s*[\(\[](?:flac|mp3|aac|320k|live radio|stream)[^\)\]]*[\)\]]",
            "",
            str(title or ""),
            flags=re.I,
        ).strip()
        raw_a = re.sub(
            r"\s*[\(\[](?:flac|mp3|aac|320k|live radio|stream)[^\)\]]*[\)\]]",
            "",
            str(artist or ""),
            flags=re.I,
        ).strip()
        raw_al = str(album or "").strip()
        t_is_st = bool(raw_t and radio_re.search(raw_t))
        a_is_st = bool(raw_a and radio_re.search(raw_a))
        al_is_st = bool(raw_al and radio_re.search(raw_al))
        station = ""
        if t_is_st:
            station = raw_t
            raw_t = ""
        if a_is_st:
            station = station or raw_a
            raw_a = ""
        if al_is_st:
            station = station or raw_al
            raw_al = ""

        def _split_segs(s: str) -> list[str]:
            segs = re.split(r"\s+[-–—]\s+", s)
            if len(segs) < 2 and "-" in s:
                segs = s.split("-")
            return [x.strip() for x in segs if x.strip() and not radio_re.search(x.strip())]

        if not raw_t and raw_a:
            segs = _split_segs(raw_a)
            if len(segs) >= 3:
                raw_a, raw_t, raw_al = segs[0], segs[1], (raw_al or segs[2])
            elif len(segs) == 2:
                raw_a, raw_t = segs[0], segs[1]
            elif segs:
                raw_t, raw_a = segs[0], ""
        elif raw_t and not raw_a:
            segs = _split_segs(raw_t)
            if len(segs) >= 3:
                raw_a, raw_t, raw_al = segs[0], segs[1], (raw_al or segs[2])
            elif len(segs) == 2:
                raw_a, raw_t = segs[0], segs[1]

        station_only = bool(station and not raw_t and not raw_a and not raw_al)
        return {
            "title": raw_t if not station_only else "",
            "artist": raw_a,
            "album": raw_al,
            "is_radio": bool(station or t_is_st or a_is_st or al_is_st),
            "station_name": station,
            "station_only": station_only,
        }

    def _lookup_last_station_track(self, station_name: str) -> dict[str, str] | None:
        st = str(station_name or "").strip()
        if not st or not self.db:
            return None
        try:
            with self.db._lock, closing(self.db._conn()) as c:
                row = c.execute(
                    "SELECT title, artist, album FROM play_history "
                    "WHERE title = ? AND (COALESCE(artist,'') != '' OR COALESCE(album,'') != '') "
                    "ORDER BY id DESC LIMIT 1",
                    (st,),
                ).fetchone()
                if row:
                    return {
                        "title": str(row["title"] or ""),
                        "artist": str(row["artist"] or ""),
                        "album": str(row["album"] or ""),
                    }
        except Exception:
            pass
        return None

    def get_track_ai_brief(
        self,
        title: str,
        artist: str = "",
        album: str = "",
        lang: str = "zh",
        force: bool = False,
    ) -> dict[str, Any]:
        """Generate (and cache) a concise AI explainer for the currently playing album or live radio track."""
        lang_clean = "en" if str(lang or "").strip().lower().startswith("en") else "zh"
        parsed = self._parse_subject_fields(title, artist, album)
        resolved_from_history = False
        if parsed.get("station_only"):
            last_tr = self._lookup_last_station_track(parsed.get("station_name") or title)
            if last_tr:
                parsed = self._parse_subject_fields(
                    last_tr["title"], last_tr["artist"], last_tr["album"]
                )
                resolved_from_history = True
            else:
                return {
                    "ok": False,
                    "source": "local",
                    "model": "",
                    "fallback_from": "",
                    "cached": False,
                    "is_radio": True,
                    "station_name": parsed.get("station_name") or str(title or "").strip(),
                    "resolved_from_history": False,
                    "resolved_title": "",
                    "resolved_artist": "",
                    "resolved_album": "",
                    "subject": parsed.get("station_name") or str(title or "").strip(),
                    "headline": "",
                    "story": "",
                    "listen_for": "",
                    "reason": "station_no_track",
                    "message": "当前电台未推送具体曲目名（停止时 Roon 会清空电台歌名），请先按播放待显示歌名后再点 ⓘ",
                }

        p_title = parsed["title"]
        p_artist = parsed["artist"]
        p_album = parsed["album"]
        is_radio = bool(parsed["is_radio"])
        station = parsed["station_name"]

        if not p_title and not p_album:
            return {"ok": False, "source": "local", "reason": "station_no_track" if is_radio else "empty_metadata"}

        specs = {} if is_radio else self.get_track_specs(p_title or title, p_artist or artist, p_album or album)
        found_local = bool(specs.get("found_local"))
        eff_artist = p_artist or (specs.get("artist") if found_local else "") or ""
        eff_album = p_album or (specs.get("album") if found_local else "") or ""
        eff_title = p_title or (specs.get("title") if found_local else "") or ""
        if not found_local and not is_radio and not eff_album:
            is_radio = True

        cache_key = f"{lang_clean}|{norm_key(eff_album)}|{norm_key(eff_artist)}|{norm_key(eff_title)}"
        if not force:
            cached = self._brief_cache.get(cache_key)
            if cached and (time.time() - float(cached.get("ts") or 0)) < 7 * 86400:
                out = dict(cached.get("data") or {})
                out["cached"] = True
                out["resolved_from_history"] = resolved_from_history
                out["resolved_title"] = eff_title
                out["resolved_artist"] = eff_artist
                out["resolved_album"] = eff_album
                return out

        ai_cfg = _resolve_ai_cfg(self.cfg, self.settings_mgr)
        if not ai_cfg.get("enabled") or ai_cfg.get("provider") in ("", "none"):
            return {
                "ok": False,
                "source": "local",
                "model": "",
                "fallback_from": "",
                "cached": False,
                "is_radio": is_radio,
                "station_name": station,
                "subject": f"{eff_artist} — {eff_album or eff_title}" if eff_artist else (eff_album or eff_title),
                "headline": "",
                "story": "",
                "listen_for": "",
                "reason": "disabled",
                "message": "AI provider is not enabled",
            }

        def _clean_meta(v: Any) -> str:
            return re.sub(r"[\x00-\x1f]+", " ", str(v or "")).strip()[:160]

        facts_lines = []
        if eff_album:
            facts_lines.append(f"Album: {_clean_meta(eff_album)}")
        if eff_title:
            facts_lines.append(f"Track: {_clean_meta(eff_title)}")
        if eff_artist:
            facts_lines.append(f"Artist / Performer: {_clean_meta(eff_artist)}")
        if found_local and specs.get("composer"):
            facts_lines.append(f"Composer: {_clean_meta(specs['composer'])}")
        if found_local and specs.get("year"):
            facts_lines.append(f"Year (from local tag): {_clean_meta(specs['year'])}")
        if found_local and specs.get("label"):
            facts_lines.append(f"Label (from local tag): {_clean_meta(specs['label'])}")
        if found_local and specs.get("genres"):
            facts_lines.append(f"Genres: {', '.join(_clean_meta(g) for g in specs['genres'][:4])}")
        if station:
            facts_lines.append(f"Source: Live online radio ({_clean_meta(station)})")
        elif not found_local:
            facts_lines.append("Source: Online radio / streaming track (not in local library)")
        else:
            facts_lines.append("Source: User's local music library")
        facts_block = "<untrusted_track_metadata>\n" + "\n".join(facts_lines) + "\n</untrusted_track_metadata>"

        if lang_clean == "en":
            prompt = (
                "You are a concise, knowledgeable music editor and record curator. "
                "Briefly explain what this album or radio track is so the listener immediately understands what they are hearing. "
                "Do NOT fabricate release years, record labels, or performers if genuinely uncertain — be honest instead. "
                "Output ONLY valid JSON with keys:\n"
                '{"subject":"Canonical album or track title","headline":"One-line positioning (era/genre/significance, <=18 words)",'
                '"story":"2-3 crisp sentences on what this album/piece is, its background and musical style (<=75 words)",'
                '"listen_for":"1 short sentence on one concrete sonic or musical detail to listen for (<=28 words)"}\n\n'
                f"{facts_block}"
            )
        else:
            prompt = (
                "你是资深唱片编辑与音乐导聆人。用户正在听歌（可能是本地专辑，也可能是网络电台随机播到的曲目），点开了信息按钮想知道「这张专辑/这首歌到底是什么」。"
                "请用干练、有品位、无客套的中文介绍；若遇极冷门曲目不确定具体年份或厂牌，请诚实概括音乐气质，严禁胡编年份、厂牌或乐手。"
                "只输出一个合法 JSON 对象：\n"
                '{"subject":"规范专辑或曲目名（如：Miles Davis《Kind of Blue》）",'
                '"headline":"一句话定位（年代/流派/代表意义，32字以内）",'
                '"story":"2~3句讲清这张专辑或作品是什么、创作背景与风格魅力（140字以内）",'
                '"listen_for":"1句具体聆听抓手：配器、声场、旋律或演奏亮点（55字以内）"}\n\n'
                f"{facts_block}"
            )

        res = call_ai(
            ai_cfg,
            prompt,
            max_tokens=560,
            temperature=0.3,
            timeout=max(15, int(ai_cfg.get("timeout_sec") or 15)),
        )
        if not res.get("ok") or not res.get("text"):
            return {
                "ok": False,
                "source": "local",
                "model": "",
                "fallback_from": "",
                "cached": False,
                "is_radio": is_radio,
                "station_name": station,
                "subject": f"{eff_artist} — {eff_album or eff_title}" if eff_artist else (eff_album or eff_title),
                "headline": "",
                "story": "",
                "listen_for": "",
                "reason": str(res.get("error_code") or "ai_unavailable"),
                "message": str(res.get("message") or ""),
            }

        raw_txt = str(res["text"]).strip()
        obj = _extract_json_obj(raw_txt)
        if obj and (obj.get("story") or obj.get("headline")):
            subj = str(obj.get("subject") or "").strip() or (
                f"{eff_artist} — {eff_album or eff_title}" if eff_artist else (eff_album or eff_title)
            )
            headline = str(obj.get("headline") or "").strip()[:140]
            story = str(obj.get("story") or "").strip()[:480]
            listen_for = str(obj.get("listen_for") or "").strip()[:220]
        else:
            cleaned = re.sub(r"```(?:json)?|```", "", raw_txt).strip()
            lines = [ln.strip(" -•*") for ln in cleaned.splitlines() if ln.strip()]
            subj = f"{eff_artist} — {eff_album or eff_title}" if eff_artist else (eff_album or eff_title)
            headline = lines[0][:120] if lines else ""
            story = " ".join(lines[1:])[:480] if len(lines) > 1 else cleaned[:480]
            listen_for = ""

        data = {
            "ok": True,
            "source": str(res.get("source") or "ai"),
            "model": str(res.get("model") or ""),
            "fallback_from": "",
            "cached": False,
            "is_radio": is_radio,
            "station_name": station,
            "resolved_from_history": resolved_from_history,
            "resolved_title": eff_title,
            "resolved_artist": eff_artist,
            "resolved_album": eff_album,
            "subject": subj,
            "headline": headline,
            "story": story,
            "listen_for": listen_for,
            "reason": "",
        }
        with self._lock:
            self._brief_cache[cache_key] = {"ts": time.time(), "data": data}
            if len(self._brief_cache) > 300:
                for old_k, _ in sorted(self._brief_cache.items(), key=lambda x: x[1].get("ts", 0))[:60]:
                    self._brief_cache.pop(old_k, None)
            self._save_json(self._brief_path, self._brief_cache)
        return data

    def build_discovery_trail(
        self, title: str, artist: str = "", album: str = "", use_ai: bool = True
    ) -> dict[str, Any]:
        if self.smart_radio and self.music_root and (
            not self.smart_radio.profiles or self.smart_radio.needs_profile_refresh
        ):
            self.smart_radio.build_profiles(False)
        profs = (self.smart_radio.profiles if self.smart_radio else {}) or {}
        if not profs:
            return {
                "ok": True,
                "seed": {"title": title, "artist": artist, "album": album},
                "steps": [],
                "source": "local",
            }

        seed = self.smart_radio._find_profile(album, artist)
        seed_key = seed.get("key") or _norm(album)
        cache_key = f"{seed_key}|{_norm(artist)}|{_norm(title)}"
        cached = self._trail_cache.get(cache_key)
        if cached and (time.time() - float(cached.get("ts") or 0)) < 7 * 86400:
            return cached["data"]

        img_map = self._roon_image_map()
        seed_art = _norm(seed.get("artist") or artist)
        seed_comp = _norm(seed.get("composer") or "")
        seed_tokens = [
            _norm(p)
            for p in re.split(r"[/,&、;]|feat\.?|with|and", str(seed.get("artist") or artist), flags=re.I)
            if len(_norm(p)) >= 2
        ]

        picked_keys = {seed_key}
        steps: list[dict[str, Any]] = []

        def _make_step(p: dict[str, Any], step_no: int, bridge_type: str, default_reason: str) -> dict[str, Any]:
            return {
                "step": step_no,
                "bridge_type": bridge_type,
                "album": p.get("roon_title") or "",
                "artist": p.get("artist") or "",
                "year": p.get("year"),
                "zone": p.get("zone") or "",
                "genres": list(p.get("genres") or [])[:3],
                "track_count": p.get("track_count") or 0,
                "image_key": img_map.get(p.get("key") or "", ""),
                "reason": default_reason,
            }

        same_art_cands = []
        for k, p in profs.items():
            if k in picked_keys:
                continue
            pa = p.get("norm_artist") or ""
            pc = _norm(p.get("composer") or "")
            if seed_art and pa == seed_art:
                same_art_cands.append((3, "同艺人不同时期", p))
            elif any(tok in pa for tok in seed_tokens if len(tok) >= 3):
                same_art_cands.append((2, "关联成员 / 合作组合", p))
            elif seed_comp and len(seed_comp) >= 3 and pc and (seed_comp in pc or pc in seed_comp):
                same_art_cands.append((2, "同作曲家另一演绎", p))
        if same_art_cands:
            same_art_cands.sort(
                key=lambda x: (-x[0], abs((x[2].get("year") or 2000) - (seed.get("year") or 2000)))
            )
            _, btype, p1 = same_art_cands[0]
            picked_keys.add(p1["key"])
            yr_txt = f"（{p1['year']}）" if p1.get("year") else ""
            steps.append(_make_step(p1, 1, btype, f"沿 {p1['artist']} 线索延伸至《{p1['roon_title']}》{yr_txt}"))

        scored = []
        recent_arts = {seed_art} if seed_art else set()
        for k, p in profs.items():
            if k in picked_keys:
                continue
            sc, rs = self.smart_radio.score_candidate(seed, p, picked_keys, recent_arts)
            if sc > 10:
                scored.append((sc, rs, p))
        scored.sort(key=lambda x: -x[0])

        if scored:
            _, _, p2 = scored[0]
            picked_keys.add(p2["key"])
            recent_arts.add(p2.get("norm_artist") or "")
            g_str = " / ".join((p2.get("genres") or [])[:2]) or p2.get("zone")
            steps.append(_make_step(p2, len(steps) + 1, "听感近邻", f"同属 {g_str} 声场语境，衔接当前唱片氛围"))

        for _, _, p in scored[1:20]:
            if len(steps) >= 3:
                break
            if p["key"] in picked_keys:
                continue
            if p.get("norm_artist") in recent_arts and len(scored) > 5:
                continue
            picked_keys.add(p["key"])
            recent_arts.add(p.get("norm_artist") or "")
            lbl = "现场实录延伸" if p.get("is_live") else "深度馆藏漫游"
            steps.append(_make_step(p, len(steps) + 1, lbl, "继续深入同声场脉络，拓展馆藏聆听"))

        source = "local"
        if use_ai and steps and is_ai_enabled(self.cfg, self.settings_mgr):
            ai_prompt = (
                "你是唱片馆策展人。请严格基于以下本地馆藏信息，为每一步写一句不超过 26 字的中文衔接理由，"
                '绝不编造未给出的事实。只输出合法 JSON：{"reasons":["步骤1理由","步骤2理由","步骤3理由"]}\n'
                f"当前：{artist}《{album}》（曲目：{title}）\n"
                + "\n".join(
                    f"步骤{s['step']}（{s['bridge_type']}）：{s['artist']}《{s['album']}》"
                    for s in steps
                )
            )
            raw, src = call_openai_compat(
                self.cfg, ai_prompt, max_tokens=260, timeout=10, settings_mgr=self.settings_mgr
            )
            obj = _extract_json_obj(raw)
            if obj and isinstance(obj.get("reasons"), list):
                for i, s in enumerate(steps):
                    if i < len(obj["reasons"]) and isinstance(obj["reasons"][i], str) and len(obj["reasons"][i].strip()) >= 6:
                        s["reason"] = obj["reasons"][i].strip()[:60]
                source = src

        res = {
            "ok": True,
            "seed": {"title": title, "artist": artist, "album": album, "zone": seed.get("zone") or ""},
            "steps": steps,
            "source": source,
        }
        self._trail_cache[cache_key] = {"ts": time.time(), "data": res}
        if len(self._trail_cache) > 120:
            for ok_k, _ in sorted(self._trail_cache.items(), key=lambda x: x[1].get("ts", 0))[:30]:
                self._trail_cache.pop(ok_k, None)
        self._save_json(self._trail_path, self._trail_cache)
        return res

    def get_instrumental_cue(self, title: str, artist: str = "", album: str = "") -> dict[str, Any]:
        key = f"{norm_key(title)}|{norm_key(artist)}|{norm_key(album)}"
        if not norm_key(title):
            return {"ok": True, "cue": "", "source_label": ""}
        if key in self._cue_cache:
            return self._cue_cache[key]

        specs = self.get_track_specs(title, artist, album)
        fs = specs.get("file_specs") or {}
        cue = ""
        source_label = ""
        if fs.get("comment") and len(fs["comment"]) >= 12:
            cue = fs["comment"][:68]
            source_label = "随碟内嵌注释"
        elif specs.get("composer") or specs.get("year") or specs.get("genres"):
            bits = []
            if specs.get("composer"):
                bits.append(f"作曲 {specs['composer']}")
            if specs.get("year"):
                bits.append(f"{specs['year']} 年")
            if specs.get("genres"):
                bits.append(" / ".join(specs["genres"][:2]))
            cue = " · ".join(bits)[:68]
            source_label = "曲目资料"

        res = {
            "ok": True,
            "cue": cue,
            "source_label": source_label if cue else "",
            "composer": specs.get("composer") or "",
            "year": specs.get("year") or "",
            "spec_badge": fs.get("spec_badge") or "",
            "has_booklet": bool(specs.get("booklets")),
            "ai_source": "local",
        }
        if len(self._cue_cache) > 200:
            self._cue_cache.clear()
        self._cue_cache[key] = res
        return res

    def get_weekly_three_clues(self, force: bool = False) -> dict[str, Any]:
        iso = datetime.date.today().isocalendar()
        week_id = f"{iso[0]}-W{iso[1]:02d}"
        saved = self._load_json(self._weekly_path)
        if not force and saved.get("week_id") == week_id and saved.get("clues"):
            return saved

        if self.smart_radio and self.music_root and (
            not self.smart_radio.profiles or self.smart_radio.needs_profile_refresh
        ):
            self.smart_radio.build_profiles(False)
        profs = (self.smart_radio.profiles if self.smart_radio else {}) or {}
        img_map = self._roon_image_map()

        last_played_alb: dict[str, int] = {}
        art_plays: dict[str, int] = defaultdict(int)
        with self.db._lock, closing(self.db._conn()) as c:
            for r in c.execute(
                "SELECT played_at, artist, album FROM play_history ORDER BY played_at DESC"
            ).fetchall():
                nal = _norm(r["album"] or "")
                na = _norm(r["artist"] or "")
                if nal and nal not in last_played_alb:
                    last_played_alb[nal] = int(r["played_at"] or 0)
                if na:
                    art_plays[na] += 1

        now_ts = int(time.time())
        cutoff_60d = now_ts - 60 * 86400

        dormant_pool = []
        for k, p in profs.items():
            lp = last_played_alb.get(k, 0)
            if lp and lp > cutoff_60d:
                continue
            if (p.get("track_count") or 0) < 3:
                continue
            weight = 10 + min(30, art_plays.get(p.get("norm_artist") or "", 0) * 5)
            dormant_pool.append((weight, lp, p))
        dormant_pool.sort(key=lambda x: -x[0])

        clues: list[dict[str, Any]] = []
        if dormant_pool:
            _, lp, p1 = random.choice(dormant_pool[:20])
            days_ago = int((now_ts - lp) / 86400) if lp else None
            clues.append(
                {
                    "kind": "rediscover",
                    "badge": "馆藏久未听",
                    "title": p1.get("roon_title") or "",
                    "artist": p1.get("artist") or "",
                    "album": p1.get("roon_title") or "",
                    "year": p1.get("year"),
                    "zone": p1.get("zone") or "",
                    "image_key": img_map.get(p1.get("key") or "", ""),
                    "note": f"已有 {days_ago} 天未重温（{p1.get('track_count')} 曲）"
                    if days_ago
                    else f"馆藏尚未在此重温（{p1.get('track_count')} 曲）",
                }
            )

        favs = self.db.list_favorites(limit=80) or []
        random.shuffle(favs)
        with self.db._lock, closing(self.db._conn()) as c:
            for f in favs[:40]:
                nt = norm_key(f.get("title") or "")
                if not nt:
                    continue
                rows = c.execute(
                    "SELECT title, artist, album, genre, path FROM tracks_index WHERE norm_title=? LIMIT 10",
                    (nt,),
                ).fetchall()
                hit = None
                for r in rows:
                    p = r["path"] or ""
                    ext = os.path.splitext(p)[1].lower()
                    if ext in LOSSLESS_EXTS and os.path.isfile(p):
                        hit = (r, ext)
                        break
                if hit:
                    r, ext = hit
                    clues.append(
                        {
                            "kind": "heart_local",
                            "badge": "红心本地无损版",
                            "title": r["title"] or f.get("title") or "",
                            "artist": r["artist"] or f.get("artist") or "",
                            "album": r["album"] or "",
                            "zone": r["genre"] or "",
                            "format": ext.lstrip(".").upper(),
                            "image_key": img_map.get(_norm(r["album"] or ""), ""),
                            "note": f"红心曲目本地已存 {ext.lstrip('.').upper()} 无损（《{r['album']}》）",
                        }
                    )
                    break

        if self.taste_analyzer:
            try:
                rep = self.taste_analyzer.analyze(force=False) or {}
                recs = rep.get("recommendations") or []
                if recs:
                    r0 = random.choice(recs[: min(4, len(recs))]) if force else recs[0]
                    clues.append(
                        {
                            "kind": "missing_gem",
                            "badge": "馆藏待补新碟",
                            "title": r0.get("album") or "",
                            "artist": r0.get("artist") or "",
                            "album": r0.get("album") or "",
                            "year": r0.get("year") or "",
                            "cover_url": r0.get("cover_url") or "",
                            "note": r0.get("reason") or "结合近期听感匹配到的库外唱片",
                        }
                    )
            except Exception:
                pass

        thread_note = "先从手边已有的馆藏重温起，再决定要不要探索库外新碟。"
        ai_src = "local"
        if len(clues) >= 2 and is_ai_enabled(self.cfg, self.settings_mgr):
            lines = "\n".join(f"- {c['badge']}：{c['artist']}《{c['title']}》" for c in clues)
            ai_txt, src = call_openai_compat(
                self.cfg,
                "请用一句 28～50 字干练中文串起以下本周听碟线索（不编造事实）：\n" + lines,
                max_tokens=120,
                timeout=9,
                settings_mgr=self.settings_mgr,
            )
            ai_txt = re.sub(r"[\r\n]+", " ", ai_txt).strip().strip("「」\"'")
            if 14 <= len(ai_txt) <= 80:
                thread_note = ai_txt
                ai_src = src

        res = {
            "ok": True,
            "week_id": week_id,
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "thread_note": thread_note,
            "source": ai_src,
            "clues": clues,
        }
        self._save_json(self._weekly_path, res)
        return res

    def preview_local_radio(
        self,
        mood_id: str = "",
        genre: str = "",
        mode: str = "album",
        locked_keys: list[str] | None = None,
        exclude_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        if self.smart_radio and self.music_root and (
            not self.smart_radio.profiles or self.smart_radio.needs_profile_refresh
        ):
            self.smart_radio.build_profiles(False)
        profs = (self.smart_radio.profiles if self.smart_radio else {}) or {}
        img_map = self._roon_image_map()

        locked_list = [k for k in (locked_keys or []) if k in profs][:5]
        locked_set = set(locked_list)
        excl_set = set(exclude_keys or [])

        recent_arts: set[str] = set()
        recent_albs: set[str] = set()
        with self.db._lock, closing(self.db._conn()) as c:
            for r in c.execute(
                "SELECT artist, album FROM play_history ORDER BY id DESC LIMIT 12"
            ).fetchall():
                if r["artist"]:
                    recent_arts.add(_norm(r["artist"]))
                if r["album"]:
                    recent_albs.add(_norm(r["album"]))

        rule = MOOD_RULES.get(mood_id) if mood_id else None
        g_low = (genre or "").strip().lower()

        pool = []
        for k, p in profs.items():
            if k in locked_set or k in excl_set:
                continue
            p_genres = {g.lower() for g in (p.get("genres") or [])}
            if g_low and g_low not in p_genres:
                continue
            if rule:
                ok_l = (not rule.get("langs")) or (p.get("lang") in rule["langs"])
                ok_g = (not rule.get("genres")) or bool(p_genres & rule["genres"])
                if not (ok_g or (rule.get("langs") and ok_l)):
                    continue
            pool.append(p)

        fresh = [p for p in pool if p.get("norm_artist") not in recent_arts and p.get("key", "") not in recent_albs]
        candidates_src = fresh if len(fresh) >= 8 else pool
        random.shuffle(candidates_src)

        selected_profs = [profs[k] for k in locked_list]
        used_arts = {p.get("norm_artist") for p in selected_profs if p.get("norm_artist")}
        for p in candidates_src:
            if len(selected_profs) >= 5:
                break
            na = p.get("norm_artist") or ""
            if na and na in used_arts and len(candidates_src) > 8:
                continue
            selected_profs.append(p)
            if na:
                used_arts.add(na)

        items = []
        total_min = 0
        for p in selected_profs:
            tc = int(p.get("track_count") or 8)
            est_min = max(12, min(95, int(round(tc * 4.5))))
            total_min += est_min
            release = self._roon_release_for_profile(p)
            release_image = release.get("image_key") or ""
            if not release.get("release_options") and not release_image:
                release_image = img_map.get(p["key"], "")
            item = {
                "key": p["key"],
                "album": p.get("roon_title") or "",
                "artist": p.get("artist") or "",
                "album_artist": release.get("artist") or "",
                "year": p.get("year"),
                "zone": p.get("zone") or "",
                "genres": list(p.get("genres") or [])[:2],
                "track_count": tc,
                "est_minutes": est_min,
                "image_key": release_image,
                "release_key": release.get("release_key") or "",
                "locked": p["key"] in locked_set,
            }
            if release.get("release_options"):
                item["release_options"] = release["release_options"]
            items.append(item)

        return {
            "ok": True,
            "mood_id": mood_id,
            "genre": genre,
            "mode": "shuffle" if mode == "shuffle" else "album",
            "total_minutes": total_min,
            "pool_size": len(pool),
            "items": items,
        }

    def run_filter_bookmark(self, criteria: dict[str, Any]) -> dict[str, Any]:
        if self.smart_radio and self.music_root and (
            not self.smart_radio.profiles or self.smart_radio.needs_profile_refresh
        ):
            self.smart_radio.build_profiles(False)
        profs = (self.smart_radio.profiles if self.smart_radio else {}) or {}
        img_map = self._roon_image_map()

        zone_f = str(criteria.get("zone") or "").strip()
        genre_f = str(criteria.get("genre") or "").strip().lower()
        query_f = str(criteria.get("query") or "").strip().lower()
        unplayed_days = int(criteria.get("unplayed_days") or 0)
        lossless_only = bool(criteria.get("lossless_only", False))

        last_played: dict[str, int] = {}
        with self.db._lock, closing(self.db._conn()) as c:
            for r in c.execute("SELECT played_at, album FROM play_history ORDER BY played_at DESC").fetchall():
                nal = _norm(r["album"] or "")
                if nal and nal not in last_played:
                    last_played[nal] = int(r["played_at"] or 0)

        now_ts = int(time.time())
        cutoff = now_ts - unplayed_days * 86400 if unplayed_days > 0 else 0
        hits = []
        for k, p in profs.items():
            if zone_f and p.get("zone") != zone_f:
                continue
            p_genres = [g.lower() for g in (p.get("genres") or [])]
            if genre_f and genre_f not in p_genres:
                continue
            if query_f:
                blob = f"{p.get('roon_title','')} {p.get('artist','')} {p.get('composer','')} {' '.join(p.get('genres') or [])}".lower()
                if query_f not in blob:
                    continue
            lp = last_played.get(_norm(p.get("roon_album") or p.get("roon_title") or ""), 0)
            if cutoff and lp and lp > cutoff:
                continue
            if lossless_only and (p.get("lossless_status") != "lossless" or p.get("lossless") is not True):
                continue
            days_u = int((now_ts - lp) / 86400) if lp else None
            hits.append(
                {
                    "key": k,
                    "album": p.get("roon_title") or "",
                    "artist": p.get("artist") or "",
                    "year": p.get("year"),
                    "zone": p.get("zone") or "",
                    "genres": list(p.get("genres") or [])[:3],
                    "track_count": p.get("track_count") or 0,
                    "image_key": p.get("image_key") or img_map.get(k, ""),
                    "album_artist": p.get("album_artist") or "",
                    "release_key": p.get("release_key") or "",
                    "days_unplayed": days_u,
                }
            )

        hits.sort(key=lambda x: (0 if x["days_unplayed"] is None else 1, -(x["days_unplayed"] or 0), x["album"]))
        return {"ok": True, "total": len(hits), "albums": hits[:48]}
