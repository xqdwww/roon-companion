"""A small, optional concert-hall router for the local companion app.

The module deliberately owns only a read-only synthetic catalogue view and a
single playback callback.  It does not discover files, call a remote service,
or interpret any external media metadata.
"""

from __future__ import annotations

import html
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import APIRouter
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StrictStr

_ALLOWED_GENRES = frozenset({"Classical", "Jazz"})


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
            tracks.append(
                _Track(title=track_title, duration_seconds=duration_seconds)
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


def _render_index() -> str:
    """Build the static page; catalogue values arrive through JSON instead."""

    page_title = html.escape("古典与爵士音乐厅")
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{page_title}</title>
    <style>
      :root {{ color-scheme: dark; font-family: -apple-system, BlinkMacSystemFont,
        "Segoe UI", sans-serif; background: #0c1013; color: #f4f3ed; }}
      * {{ box-sizing: border-box; }}
      body {{ margin: 0 auto; max-width: 58rem; padding: 1.5rem 1.25rem 4rem;
        background: radial-gradient(circle at 80% 0%, #26383a, #0c1013 55%);
        min-height: 100vh; }}
      header {{ align-items: center; display: flex; gap: 1rem; flex-wrap: wrap;
        justify-content: space-between; margin-bottom: 2rem; }}
      h1 {{ font-size: clamp(2rem, 5vw, 3.2rem); margin: 0; }}
      a {{ color: #dcb66c; text-decoration: none; }}
      label {{ display: inline-flex; gap: .5rem; align-items: center;
        color: #a2b0b0; }}
      input, button {{ font: inherit; padding: .6rem .8rem; border-radius: .7rem;
        border: 1px solid #364447; background: #273438; color: #f4f3ed; }}
      input {{ max-width: 11rem; }}
      button {{ cursor: pointer; }}
      button:hover {{ border-color: #dcb66c; }}
      ul {{ list-style: none; padding: 0; }}
      li.album {{ border: 1px solid #2d393c; background: #172025;
        border-radius: 1.2rem; margin: 1rem 0; padding: 1.3rem; }}
      .album-heading {{ align-items: baseline; display: flex; gap: .5rem;
        flex-wrap: wrap; }}
      .album-heading h2 {{ margin: 0; }}
      li.album ul {{ margin: 1rem 0; color: #a2b0b0; }}
      li.album li {{ padding: .15rem 0; }}
      .muted {{ color: #a2b0b0; }}
      #status {{ min-height: 1.4em; }}
    </style>
  </head>
  <body>
    <header>
      <div><a href="/">← 返回主控</a><h1>{page_title}</h1></div>
      <label>音区 ID <input id="zone-id" name="zone" autocomplete="off"
        value=""></label>
    </header>
    <p id="status" class="muted" role="status" aria-live="polite">正在读取馆藏…</p>
    <ul id="albums" aria-label="馆藏专辑"></ul>
    <script>
      (function () {{
        "use strict";
        var list = document.querySelector("#albums");
        var status = document.querySelector("#status");
        var zoneInput = document.querySelector("#zone-id");
        var savedZone = sessionStorage.getItem("roonCompanionZone");

        if (savedZone) {{
          zoneInput.value = savedZone;
        }}

        function authenticatedHeaders(headers) {{
          var token = sessionStorage.getItem("roonCompanionToken");
          if (token) {{
            headers.Authorization = "Bearer " + token;
          }}
          return headers;
        }}

        function clearList() {{
          while (list.firstChild) {{
            list.removeChild(list.firstChild);
          }}
        }}

        function requestPlayback(albumId, button) {{
          var zoneId = zoneInput.value.trim();
          if (!zoneId) {{
            status.textContent = "请先填写音区 ID。";
            zoneInput.focus();
            return;
          }}

          button.disabled = true;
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
              button.disabled = false;
            }});
        }}

        function renderAlbums(albums) {{
          clearList();
          if (!Array.isArray(albums) || albums.length === 0) {{
            status.textContent = "当前没有可展示的专辑。";
            return;
          }}

          albums.forEach(function (album) {{
            var item = document.createElement("li");
            item.className = "album";
            var heading = document.createElement("div");
            heading.className = "album-heading";
            var title = document.createElement("h2");
            title.textContent = album.title;
            var artist = document.createElement("span");
            artist.className = "muted";
            artist.textContent = album.artist + " · " + album.genre + " · "
              + album.year;
            heading.appendChild(title);
            heading.appendChild(artist);
            item.appendChild(heading);

            var tracks = document.createElement("ul");
            album.tracks.forEach(function (track) {{
              var trackItem = document.createElement("li");
              trackItem.textContent = track.title + " ("
                + track.duration_seconds + "s)";
              tracks.appendChild(trackItem);
            }});
            item.appendChild(tracks);

            var button = document.createElement("button");
            button.type = "button";
            button.textContent = "播放整张专辑";
            button.addEventListener("click", function () {{
              requestPlayback(album.id, button);
            }});
            item.appendChild(button);
            list.appendChild(item);
          }});
          status.textContent = "馆藏 " + albums.length + " 张专辑";
        }}

        fetch("./api/catalogue", {{
          headers: authenticatedHeaders({{ "Accept": "application/json" }})
        }})
          .then(function (response) {{
            if (!response.ok) {{
              throw new Error("catalogue failed");
            }}
            return response.json();
          }})
          .then(function (payload) {{ renderAlbums(payload.albums); }})
          .catch(function () {{
            clearList();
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
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Unknown album")
        return {"ok": bool(play_album(request.album_id, request.zone_id))}

    return router
