"""Unified multi-platform online music catalog & deep-link adapter.

Supports:
  - apple_music: Free public iTunes Search API (storefront region aware) + music.apple.com / music://
  - netease:     NetEase cloudsearch/pc (with album covers) + fallback /api/search/get + optional custom API +
                 fixed no-trailing-slash orpheus://song/{id} & orpheus://album/{id} (macOS 3.0 compatible)
  - deezer:      Free public Deezer Search API + deezer.com / deezer://
  - spotify:     Official OAuth2 Client Credentials when client_id + client_secret configured;
                 otherwise public metadata preview + direct open.spotify.com / spotify: search links
  - tidal:       Official OAuth2 Client Credentials when configured; otherwise preview + listen.tidal.com / tidal://
  - qobuz:       Public metadata preview + direct play.qobuz.com search links
  - qq_music:    Optional custom JSON search API; otherwise public metadata preview + direct y.qq.com links
  - custom:      User-defined search URL template ({query}/{artist}/{album}/{title}) + optional JSON catalog endpoint
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from typing import Any

import requests

try:
    from .settings_manager import SettingsValidationError, validate_external_url
except ImportError:
    from settings_manager import SettingsValidationError, validate_external_url

_NE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://music.163.com/",
}

MUSIC_PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "apple_music",
        "label": "Apple Music",
        "short_label": "Apple Music",
        "capability": "native_search",
        "needs_country": True,
        "supports_api_base": False,
        "supports_oauth": False,
        "supports_template": False,
        "hint": "免配置原生站内搜单曲与专辑，支持区服切换（US / CN / JP 等）与网页/App 跳转。",
    },
    {
        "id": "netease",
        "label": "网易云音乐",
        "short_label": "网易云",
        "capability": "native_search",
        "needs_country": False,
        "supports_api_base": True,
        "supports_oauth": False,
        "supports_template": False,
        "hint": "原生搜单曲/专辑并带封面，支持网页直达与网易云 App 跳转；海外网络可填自建 API 地址。",
    },
    {
        "id": "deezer",
        "label": "Deezer",
        "short_label": "Deezer",
        "capability": "native_search",
        "needs_country": False,
        "supports_api_base": False,
        "supports_oauth": False,
        "supports_template": False,
        "hint": "免配置全球公开目录直搜，欧美与爵士曲库元数据齐全。",
    },
    {
        "id": "spotify",
        "label": "Spotify",
        "short_label": "Spotify",
        "capability": "oauth_or_deeplink",
        "needs_country": True,
        "supports_api_base": False,
        "supports_oauth": True,
        "supports_template": False,
        "hint": "选填官方 Client ID / Secret 可启用站内直搜；不填也可展示曲目并一键直达 Spotify。",
    },
    {
        "id": "tidal",
        "label": "Tidal",
        "short_label": "Tidal",
        "capability": "oauth_or_deeplink",
        "needs_country": True,
        "supports_api_base": False,
        "supports_oauth": True,
        "supports_template": False,
        "hint": "支持无损流媒体直达检索；选填 Tidal Developer 凭据可解锁原生搜索。",
    },
    {
        "id": "qobuz",
        "label": "Qobuz",
        "short_label": "Qobuz",
        "capability": "metadata_plus_deeplink",
        "needs_country": True,
        "supports_api_base": False,
        "supports_oauth": False,
        "supports_template": False,
        "hint": "展示标准单曲/专辑候选并精准跳转至 Qobuz 网页检索对应唱片。",
    },
    {
        "id": "qq_music",
        "label": "QQ 音乐",
        "short_label": "QQ 音乐",
        "capability": "metadata_plus_deeplink",
        "needs_country": False,
        "supports_api_base": True,
        "supports_oauth": False,
        "supports_template": False,
        "hint": "展示匹配曲目并精准跳转至 QQ 音乐网页搜索；可选填自建兼容搜索接口。",
    },
    {
        "id": "custom",
        "label": "自定义网络曲库",
        "short_label": "自定义曲库",
        "capability": "custom",
        "needs_country": False,
        "supports_api_base": True,
        "supports_oauth": False,
        "supports_template": True,
        "hint": "支持自定义搜索链接模板（如 https://bandcamp.com/search?q={query}）与可选 JSON 搜索接口。",
    },
]

_PRESET_MAP = {p["id"]: p for p in MUSIC_PROVIDER_PRESETS}
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_TOKEN_LOCK = threading.Lock()


def list_music_presets() -> list[dict[str, Any]]:
    return [dict(p) for p in MUSIC_PROVIDER_PRESETS]


def get_music_provider_meta(provider_id: str) -> dict[str, Any]:
    pid = (provider_id or "apple_music").strip().lower()
    return dict(_PRESET_MAP.get(pid, _PRESET_MAP["apple_music"]))


def _https_pic(url: str, size_param: str = "") -> str:
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith("http://"):
        u = "https://" + u[7:]
    if size_param and "?" not in u:
        u = f"{u}?{size_param}"
    return u


def _to_apple_app_url(web_url: str) -> str:
    if web_url.startswith("https://"):
        return "music://" + web_url[8:]
    if web_url.startswith("http://"):
        return "music://" + web_url[7:]
    return web_url


def build_netease_desktop_orpheus_url(kind: str, item_id: str | int, cmd: str = "download") -> str:
    """Build NetEase Music Desktop 3.x (macOS/Windows CEF) Base64 JSON orpheus:// deep link.

    Desktop 3.x strips `orpheus://`, Base64-decodes the payload to UTF-8 JSON, and dispatches
    `onWebMessage` by `cmd` (`download` opens the album page + queues full-album download;
    `play` starts playback). Plain `orpheus://album/<id>` fails JSON.parse on Desktop 3.x.
    """
    iid = str(item_id or "").strip()
    if not iid:
        return ""
    k = "album" if kind == "album" else "song"
    c = "play" if cmd == "play" else "download"
    payload = json.dumps({"type": k, "id": iid, "cmd": c}, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(payload).decode("ascii")
    return f"orpheus://{b64}"


def build_search_links(
    provider_id: str,
    query: str,
    *,
    country: str = "US",
    search_url_template: str = "",
) -> tuple[str, str]:
    """Return (web_url, app_url) for a search query on the given platform."""
    q = (query or "").strip()
    enc = urllib.parse.quote(q)
    cc = (country or "US").strip().lower()
    pid = (provider_id or "apple_music").strip().lower()

    if pid == "netease":
        return (
            f"https://music.163.com/#/search/m/?s={enc}&type=1",
            f"orpheus://search/{enc}" if q else "orpheus://",
        )
    if pid == "deezer":
        return (f"https://www.deezer.com/search/{enc}", f"deezer://www.deezer.com/search/{enc}")
    if pid == "spotify":
        return (f"https://open.spotify.com/search/{enc}", f"spotify:search:{enc}")
    if pid == "tidal":
        return (f"https://listen.tidal.com/search?q={enc}", f"tidal://search?q={enc}")
    if pid == "qobuz":
        return (f"https://play.qobuz.com/search?q={enc}", f"https://play.qobuz.com/search?q={enc}")
    if pid == "qq_music":
        return (f"https://y.qq.com/n/ryqq/search?w={enc}&t=song", f"https://y.qq.com/n/ryqq/search?w={enc}&t=song")
    if pid == "custom":
        tpl = (search_url_template or "").strip()
        if tpl:
            try:
                validate_external_url(tpl, allow_private=True, allow_template_tokens=True)
                u = (
                    tpl.replace("{query}", enc)
                    .replace("{title}", enc)
                    .replace("{artist}", enc)
                    .replace("{album}", enc)
                )
                return (u, u)
            except SettingsValidationError:
                pass
        return (f"https://music.apple.com/{cc}/search?term={enc}", _to_apple_app_url(f"https://music.apple.com/{cc}/search?term={enc}"))
    web = f"https://music.apple.com/{cc}/search?term={enc}"
    return (web, _to_apple_app_url(web))


def _search_itunes(q: str, limit: int, country: str) -> tuple[list[dict], list[dict]]:
    songs: list[dict] = []
    albums: list[dict] = []
    cc = (country or "US").strip().upper()
    web_search, _ = build_search_links("apple_music", q, country=cc)
    try:
        rs = requests.get(
            "https://itunes.apple.com/search",
            params={"term": q, "media": "music", "entity": "song", "limit": limit, "country": cc},
            timeout=6,
        )
        if rs.ok:
            for item in (rs.json() or {}).get("results") or []:
                w_song = item.get("trackViewUrl") or web_search
                w_alb = item.get("collectionViewUrl") or web_search
                songs.append(
                    {
                        "id": str(item.get("trackId") or ""),
                        "title": item.get("trackName") or "",
                        "artist": item.get("artistName") or "",
                        "album": item.get("collectionName") or "",
                        "album_id": str(item.get("collectionId") or ""),
                        "duration_sec": int((item.get("trackTimeMillis") or 0) / 1000),
                        "cover_url": _https_pic(item.get("artworkUrl100") or ""),
                        "web_url": w_song,
                        "album_web_url": w_alb,
                        "app_url": _to_apple_app_url(w_song),
                        "album_app_url": _to_apple_app_url(w_alb),
                    }
                )
    except Exception:
        pass
    try:
        ra = requests.get(
            "https://itunes.apple.com/search",
            params={"term": q, "media": "music", "entity": "album", "limit": min(8, limit), "country": cc},
            timeout=6,
        )
        if ra.ok:
            for item in (ra.json() or {}).get("results") or []:
                w_alb = item.get("collectionViewUrl") or web_search
                albums.append(
                    {
                        "id": str(item.get("collectionId") or ""),
                        "album": item.get("collectionName") or "",
                        "artist": item.get("artistName") or "",
                        "year": str(item.get("releaseDate") or "")[:4],
                        "size": int(item.get("trackCount") or 0),
                        "cover_url": _https_pic(item.get("artworkUrl100") or ""),
                        "web_url": w_alb,
                        "app_url": _to_apple_app_url(w_alb),
                    }
                )
    except Exception:
        pass
    return songs, albums


def _search_deezer(q: str, limit: int) -> tuple[list[dict], list[dict]]:
    songs: list[dict] = []
    albums: list[dict] = []
    try:
        rs = requests.get("https://api.deezer.com/search/track", params={"q": q, "limit": limit}, timeout=6)
        if rs.ok:
            for item in (rs.json() or {}).get("data") or []:
                sid = str(item.get("id") or "")
                alb = item.get("album") or {}
                aid = str(alb.get("id") or "")
                art = (item.get("artist") or {}).get("name") or ""
                w_song = item.get("link") or (f"https://www.deezer.com/track/{sid}" if sid else "")
                w_alb = f"https://www.deezer.com/album/{aid}" if aid else w_song
                songs.append(
                    {
                        "id": sid,
                        "title": item.get("title") or "",
                        "artist": art,
                        "album": alb.get("title") or "",
                        "album_id": aid,
                        "duration_sec": int(item.get("duration") or 0),
                        "cover_url": _https_pic(alb.get("cover_medium") or alb.get("cover") or ""),
                        "web_url": w_song,
                        "album_web_url": w_alb,
                        "app_url": f"deezer://www.deezer.com/track/{sid}" if sid else w_song,
                        "album_app_url": f"deezer://www.deezer.com/album/{aid}" if aid else w_alb,
                    }
                )
    except Exception:
        pass
    try:
        ra = requests.get("https://api.deezer.com/search/album", params={"q": q, "limit": min(8, limit)}, timeout=6)
        if ra.ok:
            for item in (ra.json() or {}).get("data") or []:
                aid = str(item.get("id") or "")
                w_alb = item.get("link") or (f"https://www.deezer.com/album/{aid}" if aid else "")
                albums.append(
                    {
                        "id": aid,
                        "album": item.get("title") or "",
                        "artist": (item.get("artist") or {}).get("name") or "",
                        "year": "",
                        "size": int(item.get("nb_tracks") or 0),
                        "cover_url": _https_pic(item.get("cover_medium") or item.get("cover") or ""),
                        "web_url": w_alb,
                        "app_url": f"deezer://www.deezer.com/album/{aid}" if aid else w_alb,
                    }
                )
    except Exception:
        pass
    return songs, albums


def _search_netease(q: str, limit: int, api_base_url: str = "") -> tuple[list[dict], list[dict]]:
    songs: list[dict] = []
    albums: list[dict] = []
    base = (api_base_url or "").strip().rstrip("/")
    if base:
        base = validate_external_url(base, allow_private=True, field_name="网易云 API 地址").rstrip("/")

    # Songs: prefer cloudsearch/pc (returns full album artwork picUrl!), fallback to /api/search/get
    raw_songs: list[dict] = []
    try:
        if base:
            rs = requests.get(
                f"{base}/cloudsearch",
                params={"keywords": q, "type": 1, "limit": limit},
                timeout=6,
                allow_redirects=False,
            )
            if rs.ok:
                raw_songs = ((rs.json() or {}).get("result") or {}).get("songs") or []
        else:
            rs = requests.post(
                "https://music.163.com/api/cloudsearch/pc",
                data={"s": q, "type": 1, "limit": limit},
                headers=_NE_HEADERS,
                timeout=6,
            )
            if rs.ok:
                raw_songs = ((rs.json() or {}).get("result") or {}).get("songs") or []
    except Exception:
        raw_songs = []

    if not raw_songs and not base:
        try:
            rs = requests.get(
                "https://music.163.com/api/search/get",
                params={"s": q, "type": 1, "limit": limit},
                headers=_NE_HEADERS,
                timeout=6,
            )
            if rs.ok:
                raw_songs = ((rs.json() or {}).get("result") or {}).get("songs") or []
        except Exception:
            pass

    for sg in raw_songs[:limit]:
        sid = sg.get("id")
        if not sid:
            continue
        ars_raw = sg.get("ar") or sg.get("artists") or []
        ars = [a.get("name", "") for a in ars_raw if isinstance(a, dict) and a.get("name")]
        alb = sg.get("al") or sg.get("album") or {}
        aid = alb.get("id")
        dur_ms = int(sg.get("dt") or sg.get("duration") or 0)
        pic = _https_pic(alb.get("picUrl") or alb.get("blurPicUrl") or "", "param=160y160")
        w_song = f"https://music.163.com/#/song?id={sid}"
        w_alb = f"https://music.163.com/#/album?id={aid}" if aid else w_song
        # Mobile iOS/Android uses orpheus://song/<id>; Desktop 3.x (macOS/Win) requires Base64 JSON orpheus://<b64>
        app_song = f"orpheus://song/{sid}"
        app_alb = f"orpheus://album/{aid}" if aid else app_song
        desk_song = build_netease_desktop_orpheus_url("song", sid, "download")
        desk_alb = build_netease_desktop_orpheus_url("album", aid, "download") if aid else desk_song
        songs.append(
            {
                "id": str(sid),
                "title": sg.get("name") or "",
                "artist": " / ".join(ars),
                "album": alb.get("name") or "",
                "album_id": str(aid) if aid else "",
                "duration_sec": int(round(dur_ms / 1000.0)) if dur_ms else 0,
                "cover_url": pic,
                "web_url": w_song,
                "album_web_url": w_alb,
                "app_url": app_song,
                "album_app_url": app_alb,
                "desktop_app_url": desk_song,
                "album_desktop_app_url": desk_alb,
                "orpheus_url": desk_song,
                "orpheus_album_url": desk_alb if aid else "",
            }
        )

    # Albums
    raw_albums: list[dict] = []
    try:
        if base:
            ra = requests.get(
                f"{base}/cloudsearch",
                params={"keywords": q, "type": 10, "limit": min(8, limit)},
                timeout=6,
                allow_redirects=False,
            )
        else:
            ra = requests.get(
                "https://music.163.com/api/search/get",
                params={"s": q, "type": 10, "limit": min(8, limit)},
                headers=_NE_HEADERS,
                timeout=6,
            )
        if ra.ok:
            raw_albums = ((ra.json() or {}).get("result") or {}).get("albums") or []
    except Exception:
        pass

    for al in raw_albums[: min(8, limit)]:
        aid = al.get("id")
        if not aid:
            continue
        art_name = ((al.get("artist") or {}).get("name") or "").strip()
        pic = _https_pic(al.get("picUrl") or al.get("blurPicUrl") or "", "param=160y160")
        pt = al.get("publishTime")
        yr = str(time.gmtime(int(pt) / 1000).tm_year) if pt else ""
        w_alb = f"https://music.163.com/#/album?id={aid}"
        app_alb = f"orpheus://album/{aid}"
        desk_alb = build_netease_desktop_orpheus_url("album", aid, "download")
        albums.append(
            {
                "id": str(aid),
                "album": al.get("name") or "",
                "artist": art_name,
                "year": yr,
                "size": int(al.get("size") or 0),
                "cover_url": pic,
                "web_url": w_alb,
                "app_url": app_alb,
                "desktop_app_url": desk_alb,
                "orpheus_url": desk_alb,
            }
        )
    return songs, albums


def _get_spotify_token(client_id: str, client_secret: str) -> str:
    cache_key = f"spotify:{client_id}"
    with _TOKEN_LOCK:
        tok, exp = _TOKEN_CACHE.get(cache_key, ("", 0.0))
        if tok and time.monotonic() < exp:
            return tok
    b64 = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    resp = requests.post(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": f"Basic {b64}"},
        data={"grant_type": "client_credentials"},
        timeout=6,
        allow_redirects=False,
    )
    if resp.status_code != 200:
        return ""
    data = resp.json() or {}
    tok = str(data.get("access_token") or "")
    ttl = max(60, int(data.get("expires_in") or 3600) - 60)
    if tok:
        with _TOKEN_LOCK:
            _TOKEN_CACHE[cache_key] = (tok, time.monotonic() + ttl)
    return tok


def _search_spotify_native(q: str, limit: int, country: str, client_id: str, client_secret: str) -> tuple[list[dict], list[dict]]:
    tok = _get_spotify_token(client_id, client_secret)
    if not tok:
        return [], []
    resp = requests.get(
        "https://api.spotify.com/v1/search",
        headers={"Authorization": f"Bearer {tok}"},
        params={"q": q, "type": "track,album", "limit": min(10, limit), "market": (country or "US").upper()},
        timeout=6,
        allow_redirects=False,
    )
    if resp.status_code != 200:
        return [], []
    data = resp.json() or {}
    songs: list[dict] = []
    albums: list[dict] = []
    for item in ((data.get("tracks") or {}).get("items") or [])[:limit]:
        sid = str(item.get("id") or "")
        alb = item.get("album") or {}
        aid = str(alb.get("id") or "")
        imgs = alb.get("images") or []
        cov = imgs[-1].get("url", "") if imgs else ""
        ars = [a.get("name", "") for a in (item.get("artists") or []) if a.get("name")]
        w_song = (item.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/track/{sid}"
        w_alb = (alb.get("external_urls") or {}).get("spotify") or (f"https://open.spotify.com/album/{aid}" if aid else w_song)
        songs.append(
            {
                "id": sid,
                "title": item.get("name") or "",
                "artist": " / ".join(ars),
                "album": alb.get("name") or "",
                "album_id": aid,
                "duration_sec": int((item.get("duration_ms") or 0) / 1000),
                "cover_url": _https_pic(cov),
                "web_url": w_song,
                "album_web_url": w_alb,
                "app_url": f"spotify:track:{sid}" if sid else w_song,
                "album_app_url": f"spotify:album:{aid}" if aid else w_alb,
            }
        )
    for item in ((data.get("albums") or {}).get("items") or [])[: min(8, limit)]:
        aid = str(item.get("id") or "")
        imgs = item.get("images") or []
        cov = imgs[-1].get("url", "") if imgs else ""
        ars = [a.get("name", "") for a in (item.get("artists") or []) if a.get("name")]
        w_alb = (item.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/album/{aid}"
        albums.append(
            {
                "id": aid,
                "album": item.get("name") or "",
                "artist": " / ".join(ars),
                "year": str(item.get("release_date") or "")[:4],
                "size": int(item.get("total_tracks") or 0),
                "cover_url": _https_pic(cov),
                "web_url": w_alb,
                "app_url": f"spotify:album:{aid}" if aid else w_alb,
            }
        )
    return songs, albums


def _search_custom_json(q: str, limit: int, api_base_url: str, api_key: str = "") -> tuple[list[dict], list[dict]]:
    base = validate_external_url(api_base_url, allow_private=True, field_name="自定义曲库 API").rstrip("/")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    resp = requests.get(
        base,
        params={"q": q, "limit": limit},
        headers=headers,
        timeout=6,
        allow_redirects=False,
    )
    if resp.status_code != 200:
        return [], []
    data = resp.json() or {}
    songs = [s for s in (data.get("songs") or []) if isinstance(s, dict)][:limit]
    albums = [a for a in (data.get("albums") or []) if isinstance(a, dict)][:limit]
    return songs, albums


def _rewrite_links_for_provider(
    songs: list[dict],
    albums: list[dict],
    provider_id: str,
    *,
    country: str = "US",
    search_url_template: str = "",
) -> tuple[list[dict], list[dict]]:
    """Retarget metadata preview items so every click lands on the user's chosen music platform."""
    out_s = []
    for s in songs:
        q_song = f"{s.get('artist', '')} {s.get('title', '')}".strip()
        q_alb = f"{s.get('artist', '')} {s.get('album') or s.get('title', '')}".strip()
        ws, aps = build_search_links(provider_id, q_song, country=country, search_url_template=search_url_template)
        wa, apa = build_search_links(provider_id, q_alb, country=country, search_url_template=search_url_template)
        ns = dict(s)
        ns["web_url"] = ws
        ns["album_web_url"] = wa
        ns["app_url"] = aps
        ns["album_app_url"] = apa
        out_s.append(ns)

    out_a = []
    for a in albums:
        q_alb = f"{a.get('artist', '')} {a.get('album', '')}".strip()
        wa, apa = build_search_links(provider_id, q_alb, country=country, search_url_template=search_url_template)
        na = dict(a)
        na["web_url"] = wa
        na["app_url"] = apa
        out_a.append(na)
    return out_s, out_a


def search_music_catalog(
    music_cfg: dict[str, Any] | None,
    query: str,
    *,
    limit: int = 8,
    provider_override: str = "",
) -> dict[str, Any]:
    """Search songs & albums using the active (or overridden) online music library provider."""
    cfg = dict(music_cfg or {})
    pid = (provider_override or cfg.get("provider") or "apple_music").strip().lower()
    if pid not in _PRESET_MAP:
        pid = "apple_music"
    meta = _PRESET_MAP[pid]
    country = (cfg.get("country") or "US").strip().upper()
    open_mode = (cfg.get("open_mode") or "web").strip().lower()
    api_base = str(cfg.get("api_base_url") or "").strip() if not provider_override or provider_override == cfg.get("provider") else ""
    tpl = str(cfg.get("search_url_template") or "").strip() if not provider_override or provider_override == cfg.get("provider") else ""
    client_id = str(cfg.get("client_id") or "").strip() if not provider_override or provider_override == cfg.get("provider") else ""
    client_secret = str(cfg.get("client_secret") or "").strip() if not provider_override or provider_override == cfg.get("provider") else ""
    api_key = str(cfg.get("api_key") or "").strip() if not provider_override or provider_override == cfg.get("provider") else ""

    q = (query or "").strip()
    lim = max(1, min(15, int(limit or 8)))
    search_web, search_app = build_search_links(pid, q, country=country, search_url_template=tpl)

    if not q:
        return {
            "ok": False,
            "query": "",
            "provider": pid,
            "provider_label": meta["label"],
            "open_mode": open_mode,
            "capability": meta["capability"],
            "fallback_used": False,
            "fallback_note": "",
            "songs": [],
            "albums": [],
            "search_web_url": search_web,
            "search_app_url": search_app,
            "error": "请输入搜索关键词",
        }

    songs: list[dict] = []
    albums: list[dict] = []
    capability = "native_search"
    fallback_used = False
    fallback_note = ""

    if pid == "apple_music":
        songs, albums = _search_itunes(q, lim, country)
        if not songs and not albums:
            songs, albums = _search_deezer(q, lim)
            if songs or albums:
                songs, albums = _rewrite_links_for_provider(songs, albums, pid, country=country)
                capability = "metadata_plus_deeplink"
                fallback_used = True
                fallback_note = "Apple Music 公开搜索暂时超时，已展示匹配候选并导向 Apple Music 检索"
    elif pid == "netease":
        songs, albums = _search_netease(q, lim, api_base_url=api_base)
        if not songs and not albums:
            songs, albums = _search_itunes(q, lim, "CN")
            if songs or albums:
                songs, albums = _rewrite_links_for_provider(songs, albums, pid, country="CN")
                capability = "metadata_plus_deeplink"
                fallback_used = True
                fallback_note = "网易云公开接口暂时限流，已借用公开目录展示候选并直达网易云检索"
    elif pid == "deezer":
        songs, albums = _search_deezer(q, lim)
        if not songs and not albums:
            songs, albums = _search_itunes(q, lim, country)
            if songs or albums:
                songs, albums = _rewrite_links_for_provider(songs, albums, pid, country=country)
                capability = "metadata_plus_deeplink"
                fallback_used = True
                fallback_note = "Deezer 接口暂时超时，已展示匹配候选并导向 Deezer 检索"
    elif pid == "spotify":
        if client_id and client_secret:
            try:
                songs, albums = _search_spotify_native(q, lim, country, client_id, client_secret)
            except Exception:
                songs, albums = [], []
        if not songs and not albums:
            songs, albums = _search_itunes(q, lim, country)
            if not songs and not albums:
                songs, albums = _search_deezer(q, lim)
            songs, albums = _rewrite_links_for_provider(songs, albums, pid, country=country)
            capability = "metadata_plus_deeplink"
            fallback_used = True
            fallback_note = (
                "未配置 Spotify Client ID/Secret，已展示标准曲目并一键直达 Spotify"
                if not (client_id and client_secret)
                else "Spotify 凭据校验未通过，已自动回退精准直达链接"
            )
    elif pid in {"tidal", "qobuz", "qq_music"}:
        if pid == "qq_music" and api_base:
            try:
                songs, albums = _search_custom_json(q, lim, api_base, api_key=api_key)
            except Exception:
                songs, albums = [], []
        if not songs and not albums:
            ref_cc = "CN" if pid == "qq_music" else country
            songs, albums = _search_itunes(q, lim, ref_cc)
            if not songs and not albums:
                songs, albums = _search_deezer(q, lim)
            songs, albums = _rewrite_links_for_provider(songs, albums, pid, country=ref_cc)
            capability = "metadata_plus_deeplink"
            fallback_used = True
            fallback_note = f"已展示匹配曲目与专辑，点击即可直达 {meta['label']} 对应检索页"
    elif pid == "custom":
        if api_base:
            try:
                songs, albums = _search_custom_json(q, lim, api_base, api_key=api_key)
            except Exception:
                songs, albums = [], []
        if not songs and not albums:
            songs, albums = _search_itunes(q, lim, country)
            songs, albums = _rewrite_links_for_provider(
                songs, albums, pid, country=country, search_url_template=tpl
            )
            capability = "metadata_plus_deeplink" if (songs or albums) else "deeplink_only"
            fallback_used = True
            fallback_note = "已展示匹配候选，点击按自定义模板跳转"

    return {
        "ok": True,
        "query": q,
        "provider": pid,
        "provider_label": meta["label"],
        "open_mode": open_mode,
        "capability": capability,
        "fallback_used": fallback_used,
        "fallback_note": fallback_note,
        "songs": songs,
        "albums": albums,
        "search_web_url": search_web,
        "search_app_url": search_app,
    }


def test_music_catalog(music_cfg: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    res = search_music_catalog(music_cfg, "Miles Davis Kind of Blue", limit=3)
    ms = int((time.monotonic() - t0) * 1000)
    sc = len(res.get("songs") or [])
    ac = len(res.get("albums") or [])
    ok = bool(res.get("ok")) and (sc > 0 or ac > 0 or res.get("capability") == "deeplink_only")
    note = res.get("fallback_note") or (
        f"检索正常：命中 {sc} 首单曲 / {ac} 张专辑（{ms} ms）"
        if ok
        else "未命中测试曲目，请检查网络或自定义接口地址"
    )
    return {
        "ok": ok,
        "provider": res.get("provider", ""),
        "provider_label": res.get("provider_label", ""),
        "capability": res.get("capability", ""),
        "songs_count": sc,
        "albums_count": ac,
        "latency_ms": ms,
        "search_web_url": res.get("search_web_url", ""),
        "message": note,
    }
