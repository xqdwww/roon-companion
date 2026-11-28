# Roon Companion

A self-hosted, local-first web remote for a Roon Core. This clean-room candidate starts with a small, reviewable scope: multi-zone now-playing, transport controls, an owner-configured volume cap, a far-field vinyl display, and an optional catalogue-backed Classical & Jazz hall. It has no CDN or frontend build step and uses ES2018 JavaScript for older Safari.

This is an independent community project, not affiliated with Roon Labs. It is a draft for local review and has not been published.

## Setup

Python 3.11 or newer is required. Install with `python -m pip install -e .`, then copy `config.example.json` to an untracked `config.json`. Set `roon_host` to the hostname of your Roon Core. The Core extension must be enabled from Roon's extension settings when first connected. Run `roon-companion`; the default address is `http://127.0.0.1:8899`.

Without `roon_host`, the UI opens and reports that the Core is not configured. The app does not scan media or contact a service at import time. The Roon authorization token is saved in the configured state directory after pairing and is excluded from Git.

## Configuration

Environment variables override JSON:

| JSON key | Environment variable | Purpose |
| --- | --- | --- |
| `bind`, `port` | `ROON_BIND`, `ROON_PORT` | Web listener, loopback by default |
| `roon_host`, `roon_port` | `ROON_HOST`, `ROON_CORE_PORT` | Roon Core connection |
| `state_dir` | `ROON_STATE_DIR` | Private token and future app state |
| `music_root` | `ROON_MUSIC_ROOT` | Reserved for future local library features; no scan in v0.1 |
| `default_zone` | `ROON_DEFAULT_ZONE` | Reserved display preference |
| `max_volume` | `ROON_MAX_VOLUME` | Highest volume accepted from this web app, in percent |
| `hall_enabled` | `CONCERT_HALL_ENABLED` | Mount the hall at `/hall-app/` |
| `hall_catalogue` | `CONCERT_CATALOGUE` | Local JSON hall catalogue |
| `access_token` | `ROON_ACCESS_TOKEN` | Required for non-loopback binding |

For LAN access, set a long random `ROON_ACCESS_TOKEN`, use a trusted TLS reverse proxy, and enter the token in the web UI. The web UI keeps it in browser session storage. All `/api/*` endpoints require it when configured. The volume cap only limits commands sent through this app; it cannot constrain the official Roon app or other controllers.

## Concert hall

Set `hall_enabled` and `hall_catalogue` to mount the optional hall. When disabled, its router is not imported or registered. The catalogue is a user-owned JSON file kept outside Git:

```json
{"albums":[{"id":"synthetic-roon-item-key","title":"Example Symphony","artist":"Example Ensemble","genre":"Classical","year":2020,"tracks":[{"title":"First movement","duration_seconds":240}]}]}
```

`id` must be a playable Roon browse item key for playback. The hall only plays IDs present in the configured catalogue and never reads arbitrary media paths. A synthetic sample can be used to inspect layout, but its ID will not play in a real Roon library. No AI guide, automatic NAS catalogue generation, or commercial media is included in this first candidate.

## Release gate

Run `python tools/privacy_scan.py`, `ruff check .`, `python -m compileall -q src tests tools`, `node --check` for both JavaScript files, and `python -m pytest -q`. CI repeats these on Python 3.11 through 3.13. The privacy tool scans the current candidate and every reachable Git blob; it prints finding categories without printing a matched secret.

The candidate intentionally excludes all private Roon databases and tokens, listening history, covers, booklets, music, desktop automation, and third-party client DRM workflows. See [provenance](docs/provenance.md), [security](SECURITY.md), and the [code of conduct](CODE_OF_CONDUCT.md).

The related [music-library-organizer](https://github.com/xqdwww/music-library-organizer) project handles reviewable local music-file organization. This repository does not copy its GPL source; future shared track-comparison logic needs a separately reviewed license and data contract.
