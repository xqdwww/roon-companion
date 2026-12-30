<div align="center">

# Roon Companion

**Choose a room and an album from your phone. Follow the record and its synced lyrics on a second screen.**

[![CI](https://github.com/xqdwww/roon-companion/actions/workflows/ci.yml/badge.svg)](https://github.com/xqdwww/roon-companion/actions/workflows/ci.yml)
[![License: GPL-2.0-or-later](https://img.shields.io/badge/License-GPL--2.0--or--later-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](pyproject.toml)
[![Legacy iPad target](https://img.shields.io/badge/Frontend-ES2018%20%2F%20iOS%2012.5%2B-c69c3a.svg)](#highlights)

**English** · [简体中文](README.zh-CN.md)

</div>

---

Roon Companion runs on your computer and connects to your Roon Server. Use the ↑↓ button to choose a room, then search your library. When an album has several editions, choose one to see its tracks, total duration and favorites. Playback and local library browsing work offline.

| Main Web Remote (`/`) · Deep Slate Dark | OLED Vinyl Second Screen (`/display`) |
| :---: | :---: |
| ![Main Web Remote with synced bilingual lyrics](docs/screenshots/remote-play-dark.png) | ![OLED Vinyl Second Screen with animated tonearm and far-field lyrics](docs/screenshots/display-vinyl.png) |

<details>
<summary>Preview Warm Paper Light mode & built-in Settings Center (<code>⚙ Settings</code>)</summary>
<br>
<p align="center">
  <img src="docs/screenshots/settings-light.png" alt="Warm Paper Light theme and unified Settings Center modal" width="84%">
</p>
</details>

Screenshots use a fictional library, original artwork and lyrics, and sample rooms.

[Releases](https://github.com/xqdwww/roon-companion/releases) · [1.5.0 changelog](CHANGELOG.md#150--2026-12-30)

---

## Quick Start · 3 Steps

Requires **Python 3.11+**.

```bash
git clone https://github.com/xqdwww/roon-companion.git
cd roon-companion
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
cp config.example.json config.json
```

1. **Point to your Roon Core** in `config.json` (git-ignored):

   ```json
   {
     "bind": "127.0.0.1",
     "port": 8899,
     "roon_host": "auto",
     "roon_port": 9100,
     "music_root": "/path/to/your/music",
     "max_volume": 80
   }
   ```

   *(Leave `music_root` as `null` if you only want remote control + OLED display; set `roon_host` to your Core hostname/IP or `"auto"` for LAN UDP discovery.)*

2. **Start the server and authorize in Roon**:

   ```bash
   roon-companion
   ```

   Open Roon → **Settings → Extensions → Enable** next to **Roon Companion**. Your pairing token is saved atomically with `0600` owner-only permissions inside `state_dir`.

3. **Open in any browser**:
   - Main console: `http://127.0.0.1:8899`
   - OLED vinyl second screen: `http://127.0.0.1:8899/display`

> Want to preview the UI before pairing? Run `roon-companion` with `roon_host` left empty — the interface starts cleanly without scanning or probing your network.

---

## What Works Locally vs. What Is Optional

| Tier | What You Need | Features Unlocked |
| --- | --- | --- |
| **1. Core Remote** *(default)* | Roon Core only | Multi-zone playback, Live Radio, queue control, global and per-output volume ceilings, safe room selection, sleep timer fade-out, music alarms, OLED vinyl display, Warm Paper Light / Deep Slate Dark themes, iOS Shortcuts endpoints (`/api/quick/*`) |
| **2. Local Library** *(optional)* | Set `music_root` | Embedded lyrics and timing/correction tools (FLAC/MP4/MP3/DSF), Hi-Fi recording specs & PDF booklet viewer, 6-dimension offline smart album radio, 12 curated local `.m3u8` stations, bilingual Chinese/English classical search, Daily Album audio forensics, optional Concert Hall (`/hall-app/`) |
| **3. Online & AI Add-Ons** *(optional, in `⚙ Settings`)* | Toggle / configure in Web UI | Unified AI interface (OpenAI, Anthropic Claude, Google Gemini, DeepSeek, OpenRouter, Ollama, OpenAI-compatible gateways), 8 online music catalog adapters (Apple Music, NetEase Cloud Music, Deezer, Spotify, Tidal, Qobuz, QQ Music, Custom), LRCLIB/NetEase lyrics fallback, live bilingual AI translation |

---

## Highlights

- **Listen Later** — Tap the bookmark on Play to add or remove an item, with Undo. Tap the count or open Mine → Favorites & Lists. Choose an edition before playing ambiguous matches. After connection or a library refresh, track matching waits for the background Roon recording index.
- **Play Next** — Tap ↳ in the queue or select up to 20 tracks. Copies play in tap order and the original entries remain in place. Switching rooms clears the selection.
- **Smart DJ** — Preview artists, tracks, classical works and mixes from your library. Genre filtering uses local tags. An enabled OpenAI-compatible provider receives your request and candidate track metadata for ordering. Local rules work offline. Only **Save playlist** stores a playlist in Companion.
- **Single artwork** — Set `music_root` and index your files to see embedded artwork for individual tracks in Singles folders. If a recording cannot be identified uniquely, the remote and display use Roon artwork.
- **Zero-Build Frontend** uses pure HTML/CSS and strict ES2018 JavaScript with monochrome SVG icons in both themes. WebSocket and HTTP polling share an ordered playback state. The compatibility target is **iOS 12.5.8 Safari on iPad mini 2**. Play, Display and Concert Hall share touch volume controls.
- **Synced Bilingual Lyrics & OLED Vinyl Display (`/display`)**: Parses embedded tags and `.lrc` files (including dual-language lines, `[offset:]`, and corrupt-payload filtering) with optional public fallback. Find and preview lyrics, adjust timing, or restore your previous lyrics from the remote. Lyrics and audio specs follow the selected recording. Track info shows the composer when available. If the library is offline, reconnect and retry the edit. No write is queued. Optional AI translation refreshes both screens automatically. The display features a spinning vinyl record, animated tonearm, far-field font presets, pixel-shift burn-in protection, night dimmer, instrumental listening cues, and standby clock + Daily Album frame.
- **Unified Settings Center (`⚙ Settings`)**: 4-tab runtime configuration (**AI Interface**, **Online Music Library**, **Playback & Appearance**, **System Status**) saved atomically at `0600` in `state_dir/runtime_settings.json` with hot reload, one-click connectivity probes, secret masking, SSRF URL guards, and host-change anti-exfiltration protection.
- **Bilingual Classical & Omni-Search**: Unified search across Artists, Composers, Albums, and Tracks with Chinese/English classical shorthand expansion (e.g., `Beethoven 9`, `贝多芬第九`, `自新大陆`, `Chopin Nocturnes`), 41-genre explorer, Recently Added wall, and reusable filter bookmarks. Search includes recording lengths and recognizes act numbers such as Act III and 第三幕.
- **Favorites sync and radio** — Companion reads the Roon `最爱` and `Favorites` playlists and tags. It exports Companion hearts as M3U8 playlists for Roon to scan. Set `music_root` and, when needed, `music_zones` to match watched storage directories. Favorites Radio rotates up to 60 tracks from a single configured partition per round. Use **Sync favorites** in Mine to import again and export now.
- **Smart Album Radio & 12 Local Stations**: 6-dimension offline album affinity continuation (`smart_radio.py`), 12 curated `.m3u8` local playlists (`radio_playlists.py`) with anti-repeat rotation and recoverable updates. Preview up to five releases, then play now, queue, or add next. Lossless bookmarks require every indexed track to be lossless.
- **Live Radio** — Open **Radio → Live Radio** to play stations saved in Roon’s **My Live Radio**. Saved stations appear first. [Import the 11 public Hi-Fi presets](#live-radio-imports) individually or in a batch.
- **Lights Out** — Point `lights_out_playlist` at your own UTF-8 M3U8 file to add a station. Use one path per line relative to `music_root`, across any configured partitions. The station list and playback queue use the same available indexed tracks in file order.
- **Daily Album Editorial & Listening Insights**: Daily album spotlight (`daily_album.py`) with local bit-depth / sample-rate / credit forensics, listening trend analysis (`taste_analyzer.py`), Weekly 3 Clues, local PDF/image booklet viewer (realpath-jailed), and 3-step library discovery trail (`companion_features.py`).
- **Optional Classical & Jazz Concert Hall (`/hall-app/`)**: Disabled by default (`CONCERT_HALL_ENABLED=false`). Generate a local `catalogue.json` via `roon-companion scan-hall` to unlock standalone or embedded (`?embed=1`) browsing, side-by-side version comparisons, and dual timed whole-work listening plans with single-unit swap. Availability is cached, hidden views pause polling, and a local guide is available when AI is offline.
- **Room Safety & Saved Listening** — The global and per-output ceilings apply to live changes and sleep recovery. Save a playback position and see your Companion hearts, Concert Hall plans, and Roon playlists in Mine.
- **Read-Only Roon Artwork Audit & Library Workflow**: Includes [`tools/roon_image_audit.py`](tools/roon_image_audit.py) to audit missing Artist/Composer/Album artwork via the Roon Extension API, plus [`skills/roon-music-library/SKILL.md`](skills/roon-music-library/SKILL.md).

## Live Radio imports

Roon’s official Extension API can’t add stations directly. You can add any of the 11 public Hi-Fi stations by hand or let the macOS tool operate Roon Desktop for you.

**Quick add on any OS.** In **Radio → Live Radio**, tap a card marked **Add in Roon** to copy its stream URL. Paste it into **My Live Radio → + Add station** in Roon, save it, then tap **Refresh** in Companion.

**Batch import on macOS.** Start Companion and open **My Live Radio** in Roon Desktop. Scroll to the top and keep the window in place. Allow your terminal under **System Settings → Privacy & Security → Accessibility**. Run these commands from the repository root.

1. Run `python tools/roon_radio_manager.py --record` once. Follow the prompts and tap **Control** over each of the five targets, then calibrate the image picker. Open `~/.local/state/roon-companion/live_radio/stage/` in the picker. When calibration finishes, cancel the test dialogs and return to the station list.
2. Run `python tools/roon_radio_manager.py --add-all`. The tool skips stations already saved under their name or display title and attaches a generated 800×800 JPEG to each new station. Move the pointer to the top-left corner to stop. When done, tap **Refresh** in Companion.

Use `--record-cover` to recalibrate only the image picker. To omit covers, add `--no-cover` to both commands. If the picker hides the staging folder, use the same visible `--state-dir` for both commands.

**Preview on Linux, Windows or macOS.** Use `--api` for a different Companion base URL and set `ROON_COMPANION_TOKEN` if authentication is required.

```bash
python tools/roon_radio_manager.py --list        # Check which stations are saved
python tools/roon_radio_manager.py --gen-covers  # Write JPEGs to the covers/ folder in the state directory
```

---

## Configuration

Environment variables override values in `config.json` (selected via `ROON_CONFIG`, default `./config.json`) and are locked read-only in the Web UI:

| JSON key | Environment variable | Default | Purpose |
| --- | --- | --- | --- |
| `bind`, `port` | `ROON_BIND`, `ROON_PORT` | `127.0.0.1`, `8899` | Web server listen host & port |
| `roon_host`, `roon_port` | `ROON_HOST`, `ROON_CORE_PORT` | `""`, `9100` | Roon Core hostname/IP (`"auto"` for UDP discovery) |
| `state_dir` | `ROON_STATE_DIR` | `~/.local/state/roon-companion` | Private SQLite DB, pairing token (`0600`), `runtime_settings.json` (`0600`), caches |
| `music_root` | `ROON_MUSIC_ROOT` | `null` | Optional local music library root for embedded lyrics, specs, booklets, and `.m3u8` radio |
| `music_zones` | `ROON_MUSIC_ZONES` | auto-detected | Optional comma-separated/list partition folders inside `music_root` |
| `default_zone` | `ROON_DEFAULT_ZONE` | `""` | Preferred Roon zone display name or ID |
| `max_volume` | `ROON_MAX_VOLUME` | `80` | Hard global volume ceiling (%) enforced by Companion |
| `access_token` | `ROON_ACCESS_TOKEN` | `""` | Bearer token (`>= 24` chars) required when binding non-loopback |
| `allow_lan_no_auth` | `ROON_ALLOW_LAN_NO_AUTH` | `false` | Explicitly allow unauthenticated LAN binding (trusted home network only) |
| `settings_readonly` | `ROON_SETTINGS_READONLY` | `false` | Lock all server-side Web UI settings changes to read-only |
| `allow_lan_settings_write` | `ROON_ALLOW_LAN_SETTINGS_WRITE` | `false` | Explicitly allow editing AI / sensitive catalog endpoints under unauthenticated LAN mode |
| `hall_enabled`, `hall_catalogue` | `CONCERT_HALL_ENABLED`, `CONCERT_CATALOGUE` | `false`, `null` | Mount optional Concert Hall at `/hall-app/` with your local `catalogue.json` |
| `classical_guides_store` | `CLASSICAL_GUIDES_STORE` | `null` | Path to a user-supplied SQLite listening-guide store |
| `ai_provider`, `ai_base_url`, `ai_api_key`, `ai_model` | `AI_PROVIDER`, `AI_BASE_URL`, `AI_API_KEY`, `AI_MODEL` | `none`, `""`, `""`, `gpt-4o-mini` | Optional AI preset (`openai`/`anthropic`/`gemini`/`deepseek`/`openrouter`/`ollama`/`openai_compat`), endpoint, key & model |
| `music_provider`, `music_country`, `music_open_mode` | `ROON_MUSIC_PROVIDER`, `ROON_MUSIC_COUNTRY`, `ROON_MUSIC_OPEN_MODE` | `apple_music`, `US`, `web` | Default online catalog adapter (`apple_music`/`netease`/`deezer`/`spotify`/`tidal`/`qobuz`/`qq_music`/`custom`), storefront country, and open mode (`web`/`app_uri`) |
| `live_radio_config` | `ROON_LIVE_RADIO_CONFIG` | bundled list | Optional JSON file replacing the bundled Live Radio presets |
| `lights_out_playlist` | `ROON_LIGHTS_OUT_PLAYLIST` | `null` | Optional path to a Lights Out M3U8 playlist |

### LAN Security

- Binding to `127.0.0.1` rejects untrusted `Host` headers (`403`).
- Binding to `0.0.0.0` (or a LAN IP) **fails closed** unless you configure `ROON_ACCESS_TOKEN` (`>= 24` chars) or explicitly opt into `ROON_ALLOW_LAN_NO_AUTH=true` on a trusted private home network.
- When `ROON_ACCESS_TOKEN` is active, all `/api/*`, `/hall-app/api/*`, and `/ws` routes require the token. The remote uses the tab’s `sessionStorage` or keeps the token in page memory if storage is blocked.
- Under unauthenticated LAN mode (`ROON_ALLOW_LAN_NO_AUTH=true` without `ROON_ACCESS_TOKEN`), editing AI endpoints or sensitive music credentials via Web UI is locked (`403`) unless you explicitly enable `ROON_ALLOW_LAN_SETTINGS_WRITE=true`.

---

## Optional Classical Listening Guides

Set `CLASSICAL_GUIDES_STORE` or `classical_guides_store` to the path of your own SQLite guide store. With an indexed `music_root`, matched recordings show guides in Play and the album sheet, and instrumental cues appear on the tablet display. The same guides appear in Concert Hall when enabled. Comparison cards can also show other performances of the same work and movement in the store, with performer, year and duration when available. Comparison playback requires an identifiable local track and a unique matching release in Roon.

Companion opens the store read-only and ships without guide content. The store uses `tracks(id, album_id, disc, track, details, base)` and `aliases(key, id)`, with optional `comparisons(id, payload)`, `file_manifest(relative_path, track_id)`, and `track_keys(id, nas_id, release_track_id, path, local_relative_path)`. Store guide text in `base` as a JSON object with `track`, `work`, and `sections`; put recording duration in the `details` JSON object and comparison entries in the `payload` JSON array. Use `path:` aliases or manifest paths relative to `music_root` for portable matching, preserving filename case in the manifest. The feature stays inactive when the path is unset or the file is missing.

## Optional Concert Hall & Artwork Audit

Generate a validated `catalogue.json` from any local Classical or Jazz folder (keep it outside Git):

```bash
roon-companion scan-hall /path/to/Classical --output ~/.local/state/roon-companion/hall_catalogue.json
CONCERT_HALL_ENABLED=true CONCERT_CATALOGUE=~/.local/state/roon-companion/hall_catalogue.json roon-companion
```

Choose a Roon room or local playback, then start an album or select a track. For browser playback, set `music_root` to the directory you scanned and use a format your browser can play. Rerun `scan-hall` if an older catalogue has no relative paths. When authentication is enabled, audio URLs contain the access token. Keep them private.

Audit missing Artist, Composer, and Album artwork inside your live Roon database (read-only):

```bash
python tools/roon_image_audit.py --output roon_live_audit.json
```

---

## Architecture

```text
src/roon_companion/
├── app.py                  # FastAPI routes, WebSocket push, settings API, access guard, artwork proxy
├── ai_client.py            # Unified AI client (OpenAI-compat, Anthropic, Gemini) + circuit breaker
├── music_catalog.py        # 8-platform online music catalog & deep-link adapter
├── settings_manager.py     # Thread-safe 0600 runtime settings store, secret masking, SSRF/host guards
├── library.py              # Roon recording index and Listen Later matching
├── smart_dj.py             # Local programmes, candidate ranking and explicit saves
├── track_art.py            # Embedded artwork for singles
├── bridge.py               # Thread-safe Roon API bridge, 0600 token storage, sleep/alarm scheduler
├── config.py               # Explicit JSON + ENV configuration & validation
├── hall.py                 # Optional Concert Hall router, compare/dual-plan, scan-hall CLI
├── lyric_editing.py        # Lyric candidates, timing, correction, restore, and translation
├── file_transactions.py   # Atomic library edits with backup journals and SMB lock fallback
├── recording.py           # Track title matching and duration lookup
├── lyrics_db.py            # SQLite index, embedded/LRC/LRCLIB lyrics, favorites, alarms, history
├── classical_search.py     # Bilingual Chinese/English classical work & composer search index
├── smart_radio.py          # 6-dimension offline album affinity engine
├── radio_playlists.py      # 12 native Roon .m3u8 radio playlist generator
├── daily_album.py          # Daily editorial album pick & audio forensics
├── taste_analyzer.py       # Listening trend analyzer & out-of-library discovery
├── companion_features.py   # Specs, realpath-jailed booklets, 3-step trail, cues, weekly clues
└── static/
    ├── index.html          # Main ES2018 console (Light/Dark, desktop/iPad/mobile)
    ├── display.html        # OLED vinyl + far-field lyrics display
    ├── playback-state.js    # Playback state, progress and Concert Hall queue
    ├── volume-controls.js   # Shared touch slider and volume requests
    ├── active-guide.js      # Listening guides and comparison cards
    ├── assets.js            # Authenticated media URLs and queue rendering helpers
    ├── lyric-timing.js      # Shared synchronized lyric line selection
    └── live_radio_stations.json
```

---

## Development & Release Gate

```bash
python -m pip install -e '.[dev]'
python tools/privacy_scan.py
ruff check .
python -m compileall -q src tests tools
node --test tests/*.test.cjs
python tools/check_browser.py
python -m pytest -q
```

`tools/privacy_scan.py` scans both the working tree and **every reachable Git blob and commit message**, failing closed on personal paths, private IP literals, credentials, audio/database artifacts, or runtime state directories (allowing only audited synthetic PNGs under `docs/screenshots/`).

---

> Independent community project licensed under **GPL-2.0-or-later**; not affiliated with Roon Labs.  
> Related library curation toolkit: [xqdwww/music-library-organizer](https://github.com/xqdwww/music-library-organizer) · See [docs/provenance.md](docs/provenance.md), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), [SECURITY.md](SECURITY.md), and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
