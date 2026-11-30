# Source Provenance & Licensing

## License Alignment (`GPL-2.0-or-later`)

Starting with `0.2.0`, this repository is licensed under the **GNU General Public License v2.0 or later** (`GPL-2.0-or-later`). This aligns directly with the `mutagen` audio-tagging library (GPL-2.0-or-later) and the sibling [`music-library-organizer`](https://github.com/xqdwww/music-library-organizer) project.

## Provenance

- `0.1.0` established the clean configuration boundary, loopback/LAN access guard, owner-only (`0600`) token storage, fail-closed Concert Hall router, privacy scanner, and CI harness.
- `0.2.0` integrates the full offline Roon Companion backend engines and ES2018 web UI authored by the project maintainer, with all host-specific paths, private LAN addresses, private desktop integrations, runtime databases, artwork binaries, and personal library records removed.
- Release screenshots depict fictional artists, songs and rooms, with original demonstration artwork and lyrics.
- The Roon adapter interacts with Roon Core solely through the public `roonapi` Python package.
- Optional AI helpers use standard OpenAI-compatible HTTP chat endpoints configured explicitly by the user (`AI_BASE_URL` / `AI_API_KEY`) and fall back automatically to deterministic local rules when unconfigured or offline.
- Every commit and working tree is verified by `tools/privacy_scan.py` prior to release.
