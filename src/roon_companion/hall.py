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
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StrictStr

from .companion_features import call_openai_compat, is_ai_enabled
from .config import Config

_ALLOWED_GENRES = frozenset({"Classical", "Jazz"})
_AUDIO_EXTS = frozenset({".flac", ".m4a", ".mp3", ".dsf", ".wav", ".alac", ".aac", ".aiff", ".ogg"})


@dataclass(frozen=True)
class _Track:
    title: str
    duration_seconds: int

    def as_public_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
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


def _non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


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
            tracks.append(_Track(title=track_title, duration_seconds=duration_seconds))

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
            tracks.append({"title": t_title, "duration_seconds": dur})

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
                f"时长上《{longest['title']}》最完整（{longest['duration_label']}），"
                f"《{shortest['title']}》更紧凑（{shortest['duration_label']}）。"
            )
        parts.append("可先从两版的首轨对比音色、速度与声场重心。")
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


def _render_index() -> str:
    """Build the static ES2018 page; catalogue values arrive through JSON and DOM textContent."""

    page_title = html.escape("古典与爵士音乐厅")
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
        padding: 1.4rem 1.25rem 3.5rem;
        background: var(--bg);
        background-image: var(--bg-grad);
        color: var(--text);
        min-height: 100vh;
      }}
      body.embedded {{
        max-width: 100%;
        padding: 0.9rem 1rem 2rem;
        background-image: none;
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
      #status {{ min-height: 1.3em; margin: 0 0 0.85rem; }}
    </style>
  </head>
  <body>
    <header>
      <div>
        <a class="back-link" href="/">← 返回主控</a>
        <h1>{page_title}</h1>
      </div>
      <label>音区 ID <input id="zone-id" name="zone" autocomplete="off" value=""></label>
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
    <button type="button" id="reset-filter" hidden>清除筛选</button>
    <ul id="albums" aria-label="馆藏专辑"></ul>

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
        var curatePanel = document.querySelector("#curate-panel");
        var curatePlans = document.querySelector("#curate-plans");
        var curateNote = document.querySelector("#curate-note");

        var resetFilter = document.querySelector("#reset-filter");
        var allAlbums = null;
        var activeGenre = "all";
        var selectedCompare = [];
        var lastDualPlans = [];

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
          if (ev && ev.data && ev.data.type === "rc-theme") {{
            applyTheme(ev.data.theme);
          }}
        }});

        var savedZone = sessionStorage.getItem("roonCompanionZone");
        if (savedZone) {{
          zoneInput.value = savedZone;
        }}
        zoneInput.addEventListener("change", function () {{
          sessionStorage.setItem("roonCompanionZone", zoneInput.value.trim());
        }});

        function authenticatedHeaders(headers) {{
          var token = sessionStorage.getItem("roonCompanionToken");
          if (token) {{
            headers.Authorization = "Bearer " + token;
          }}
          return headers;
        }}

        function clearNode(node) {{
          while (node.firstChild) {{
            node.removeChild(node.firstChild);
          }}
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

        function requestPlayback(albumId, button) {{
          var zoneId = zoneInput.value.trim();
          if (!zoneId) {{
            status.textContent = "请先填写音区 ID。";
            zoneInput.focus();
            return;
          }}
          if (button) {{
            button.disabled = true;
          }}
          fetch("./api/play", {{
            method: "POST",
            headers: authenticatedHeaders({{ "Content-Type": "application/json" }}),
            body: JSON.stringify({{ album_id: albumId, zone_id: zoneId }})
          }})
            .then(function (response) {{
              return response.json().then(function (payload) {{
                if (!response.ok || !payload.ok) {{
                  throw new Error("playback failed");
                }}
              }});
            }})
            .then(function () {{
              status.textContent = "已请求播放。";
            }})
            .catch(function () {{
              status.textContent = "播放未启动，请检查音区与 Roon 连接。";
            }})
            .then(function () {{
              if (button) {{
                button.disabled = false;
              }}
            }});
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
            top.appendChild(heading);

            var tracks = document.createElement("ul");
            album.tracks.forEach(function (track) {{
              var trackItem = document.createElement("li");
              trackItem.textContent = track.title + " (" + track.duration_seconds + "s)";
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
) -> APIRouter:
    """Create the optional concert-hall API and native HTML view."""

    albums = _load_catalogue(catalogue_path)
    albums_by_id = {album.album_id: album for album in albums}
    router = APIRouter(prefix="/hall-app")

    @router.get("/", response_class=HTMLResponse)
    def hall_index() -> HTMLResponse:
        return HTMLResponse(_render_index())

    @router.get("/api/catalogue")
    def get_catalogue() -> dict[str, object]:
        return {"albums": [album.as_public_dict() for album in albums]}

    @router.post("/api/play")
    def play(request: _PlayRequest) -> dict[str, bool]:
        if request.album_id not in albums_by_id:
            raise HTTPException(status_code=404, detail="Unknown album")
        return {"ok": bool(play_album(request.album_id, request.zone_id))}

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
