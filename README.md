# Roon Companion · 离线全能伴侣

A self-hosted, offline-first web remote, synced lyrics & OLED vinyl display, smart radio engine, and optional Classical & Jazz Concert Hall for your **Roon Core** — built with **zero frontend build step** and **strict ES2018 JavaScript** so even legacy iPads (iPad Mini 2 / iOS 12.5.8 Safari) work smoothly.

一款面向 **Roon Core** 的离线优先局域网全能伴侣：集多区播控、实时双语滚动歌词、OLED 黑胶远距副屏、智能整专电台、每日一碟导赏、中英双语古典检索引擎与可选内嵌古典/爵士音乐厅于一体。**零前端构建依赖，严格 ES2018 语法兼容**，连 iOS 12.5.8 的老旧 iPad Mini 2 也能原生流畅运行。

> Independent community project licensed under **GPL-2.0-or-later**; not affiliated with Roon Labs.  
> Related library curation project: [xqdwww/music-library-organizer](https://github.com/xqdwww/music-library-organizer).

---

## Highlights · 核心特性

- **Multi-Zone Web Remote (`/`)**: Responsive desktop/iPad split-pane & mobile UI with Warm Paper Light and Deep Slate Dark themes, real-time WebSocket + polling sync, queue control, per-output max volume guard, sleep timer fade-out, music alarm clock, and one-URL iOS Shortcuts / Siri endpoints (`/api/quick/*`).
- **Synced Bilingual Lyrics & OLED Vinyl Display (`/display`)**: Embedded FLAC/MP4/MP3/DSF lyrics + `.lrc` parser (with bilingual lines, `[offset:]`, and corrupt-payload filtering) + public LRCLIB fallback. Dedicated `/display` page with spinning vinyl & animated tonearm, far-field font presets, burn-in pixel shift, night dimmer, instrumental listening cues, and standby clock + Daily Album frame.
- **Bilingual Classical & Omni-Search**: Unified search across Artists, Composers, Albums, and Tracks with Chinese/English classical shorthand expansion (e.g., `贝多芬第九`, `自新大陆`, `莫扎特20`, `肖邦夜曲`), 41-genre explorer, Recently Added wall, and reusable local filter bookmarks.
- **Smart Album Radio & 11 Local Stations**: 6-dimension offline album affinity continuation (`smart_radio.py`), 11 curated `.m3u8` local radio playlists (`radio_playlists.py`) with anti-repeat rotation, pre-listen 5-album preview with lock-to-reroll, plus 10 curated online Hi-Fi radio streams (Radio Paradise FLAC, Naim, FIP, Cinemix, SomaFM, KEXP).
- **Daily Album Editorial & Taste Insights**: Daily magazine-grade album pick (`daily_album.py`) with local audio forensics (bit depth, sample rate, duration, credits) + listening momentum analysis (`taste_analyzer.py`), Weekly 3 Clues, local PDF/image booklet viewer (realpath-jailed), and 3-step library discovery trail (`companion_features.py`).
- **Unified Settings Center & Multi-Provider Interfaces (`⚙ 设置`)**: Web-configurable 4-tab Settings Center (`AI 接口`, `网络曲库`, `播放与外观`, `系统状态`) backed by owner-only (`0600`) `runtime_settings.json` with instant hot reload, one-click connectivity tests, secret masking, SSRF URL guards, and host-change anti-exfiltration protection. Supports OpenAI, Anthropic Claude, Google Gemini, DeepSeek, OpenRouter, Ollama, and custom OpenAI-compatible gateways, plus 8 online music library adapters (Apple Music, NetEase Cloud Music with Desktop 3.x Base64 `orpheus://` & iOS deep links, Deezer, Spotify, Tidal, Qobuz, QQ Music, Custom URL template).
- **Optional Concert Hall (`/hall-app/`)**: Disabled by default (`CONCERT_HALL_ENABLED=false`). When enabled with a local `catalogue.json` (generated via `roon-companion scan-hall`), mounts a zero-`innerHTML` Classical & Jazz hall supporting standalone and embedded `?embed=1` views, side-by-side version compare cards, and dual timed whole-work plans with single-unit swap — powered by the unified AI provider with instant local rule fallback.
- **Read-Only Roon Artwork Audit & Curation Skill**: Includes [`tools/roon_image_audit.py`](tools/roon_image_audit.py) for auditing missing Artist/Composer/Album portraits directly via the Roon Extension API, and [`skills/roon-music-library/SKILL.md`](skills/roon-music-library/SKILL.md) documenting the 8-step reversible Roon library workflow.

---

## Quick Start · 快速开始

Requires **Python 3.11+**.

```bash
python -m pip install -e .
cp config.example.json config.json
```

Edit `config.json` (excluded from Git):

```json
{
  "bind": "127.0.0.1",
  "port": 8899,
  "roon_host": "roon-core.local",
  "roon_port": 9100,
  "music_root": "/path/to/your/music",
  "max_volume": 80
}
```

Start the server:

```bash
roon-companion
```

1. Open `http://127.0.0.1:8899` (main console) or `http://127.0.0.1:8899/display` (OLED vinyl display).
2. On first connection, authorize **Roon Companion** inside Roon under `Settings -> Extensions -> Enable`.
3. Your pairing token is written atomically with `0600` owner-only permissions inside `state_dir`.

> Without `roon_host` set, the UI still launches cleanly so you can inspect the interface; no network discovery or library scan runs at module import time. Set `"roon_host": "auto"` to enable LAN UDP discovery for your Roon Core.

---

## Configuration · 配置项

Environment variables override values in `config.json` (pointed to by `ROON_CONFIG`, default `./config.json`):

| JSON key | Environment variable | Default | Purpose |
| --- | --- | --- | --- |
| `bind`, `port` | `ROON_BIND`, `ROON_PORT` | `127.0.0.1`, `8899` | Web server listen host & port |
| `roon_host`, `roon_port` | `ROON_HOST`, `ROON_CORE_PORT` | `""`, `9100` | Roon Core hostname/IP (`"auto"` for UDP discovery) |
| `state_dir` | `ROON_STATE_DIR` | `~/.local/state/roon-companion` | Private SQLite DB, pairing token (`0600`), caches |
| `music_root` | `ROON_MUSIC_ROOT` | `null` | Optional local music library root for embedded lyrics, specs, booklets, and local `.m3u8` radio |
| `music_zones` | `ROON_MUSIC_ZONES` | auto-detected | Optional comma-separated/list partition subfolders inside `music_root` |
| `default_zone` | `ROON_DEFAULT_ZONE` | `""` | Preferred Roon zone display name or ID |
| `max_volume` | `ROON_MAX_VOLUME` | `80` | Global volume ceiling (%) enforced by Companion |
| `access_token` | `ROON_ACCESS_TOKEN` | `""` | Bearer token (>=24 chars) required when binding non-loopback |
| `allow_lan_no_auth` | `ROON_ALLOW_LAN_NO_AUTH` | `false` | Explicitly allow unauthenticated LAN binding (home network only) |
| `settings_readonly` | `ROON_SETTINGS_READONLY` | `false` | Lock all server-side Web UI settings changes to read-only |
| `allow_lan_settings_write` | `ROON_ALLOW_LAN_SETTINGS_WRITE` | `false` | Explicitly allow editing AI / sensitive music endpoints under unauthenticated LAN mode |
| `hall_enabled` | `CONCERT_HALL_ENABLED` | `false` | Mount optional Concert Hall at `/hall-app/` |
| `hall_catalogue` | `CONCERT_CATALOGUE` | `null` | Path to user-owned Concert Hall `catalogue.json` |
| `ai_provider`, `ai_base_url`, `ai_api_key`, `ai_model` | `AI_PROVIDER`, `AI_BASE_URL`, `AI_API_KEY`, `AI_MODEL` | `none`, `""`, `""`, `gpt-4o-mini` | Optional AI provider preset (`openai`/`anthropic`/`gemini`/`deepseek`/`openrouter`/`ollama`/`openai_compat`), endpoint, key & model (offline rule fallback when unset) |
| `music_provider`, `music_country`, `music_open_mode` | `ROON_MUSIC_PROVIDER`, `ROON_MUSIC_COUNTRY`, `ROON_MUSIC_OPEN_MODE` | `apple_music`, `US`, `web` | Default online catalog adapter (`apple_music`/`netease`/`deezer`/`spotify`/`tidal`/`qobuz`/`qq_music`/`custom`), storefront country, and open mode (`web`/`app_uri`) |
| `live_radio_config` | `ROON_LIVE_RADIO_CONFIG` | bundled list | Optional custom JSON list of online radio stations |

### LAN Security · 局域网安全

- Binding to `127.0.0.1` rejects untrusted `Host` headers (`403`).
- Binding to `0.0.0.0` (or a LAN IP) **fails closed** unless you set a random `ROON_ACCESS_TOKEN` (>= 24 characters) or explicitly opt into `ROON_ALLOW_LAN_NO_AUTH=true` on a trusted private home LAN.
- When `ROON_ACCESS_TOKEN` is active, all `/api/*`, `/hall-app/api/*`, and `/ws` routes require the token; the web UI prompts once and stores it only in browser `sessionStorage`.
- Under unauthenticated LAN mode (`ROON_ALLOW_LAN_NO_AUTH=true` without `ROON_ACCESS_TOKEN`), editing AI endpoints or sensitive music credentials via Web UI is locked (`403`) unless you explicitly opt into `ROON_ALLOW_LAN_SETTINGS_WRITE=true`. Environment-pinned settings are always read-only in the Web UI.

---

## Optional Concert Hall · 可选古典与爵士音乐厅

Generate a validated `catalogue.json` from any local Classical or Jazz folder (keep it outside Git):

```bash
roon-companion scan-hall /path/to/Classical --output ~/.local/state/roon-companion/hall_catalogue.json
```

Enable it in `config.json` or via environment variables:

```bash
CONCERT_HALL_ENABLED=true \
CONCERT_CATALOGUE=~/.local/state/roon-companion/hall_catalogue.json \
roon-companion
```

- Access standalone at `/hall-app/` or directly from Tab 4 (`音乐厅`) inside the main Companion console.
- Malformed or symlinked catalogue files fail closed (`{"albums": []}`). All rendered strings use `textContent` (zero `innerHTML`).

---

## Read-Only Artwork Audit Tool · Roon 头像与封面审计

Inspect which Artists, Composers, and Albums currently lack artwork inside your live Roon database:

```bash
python tools/roon_image_audit.py --output roon_live_audit.json
```

---

## Architecture · 架构概览

```text
src/roon_companion/
├── app.py                  # FastAPI routes, WebSocket push, settings API, access guard, artwork proxy
├── ai_client.py            # Unified AI client (OpenAI-compat, Anthropic, Gemini) + circuit breaker
├── music_catalog.py        # 8-platform online music catalog & deep-link adapter (incl. NetEase 3.x)
├── settings_manager.py     # Thread-safe 0600 runtime settings store, secret masking, SSRF/host guards
├── bridge.py               # Thread-safe Roon API bridge, 0600 token storage, sleep/alarm scheduler
├── config.py               # Explicit JSON + ENV configuration & validation
├── hall.py                 # Optional Concert Hall router, AI compare/dual-plan, scan-hall CLI
├── lyrics_db.py            # SQLite index, embedded/LRC/LRCLIB lyrics, favorites, alarms, history
├── classical_search.py     # Bilingual Chinese/English classical work & composer search index
├── smart_radio.py          # 6-dimension offline album affinity engine
├── radio_playlists.py      # 11 tailored native Roon .m3u8 radio playlist generator
├── daily_album.py          # Daily editorial album pick & audio forensics
├── taste_analyzer.py       # Listening trend analyzer & out-of-library discovery
├── companion_features.py   # Specs, realpath-jailed booklets, 3-step trail, cues, weekly clues
└── static/
    ├── index.html          # Main ES2018 console (Light/Dark, desktop/iPad/mobile)
    ├── display.html        # OLED vinyl + far-field lyrics display
    └── live_radio_stations.json
```

---

## Development & Release Gate · 测试与发布门禁

```bash
python -m pip install -e '.[dev]'
python tools/privacy_scan.py
ruff check .
python -m compileall -q src tests tools
python -m pytest -q
```

`tools/privacy_scan.py` scans both the working tree and **every reachable Git blob and commit message**, failing closed on personal paths, private IP literals, credentials, binary media, or runtime state directories.

See [docs/provenance.md](docs/provenance.md), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), [SECURITY.md](SECURITY.md), and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
