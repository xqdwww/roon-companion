---
name: roon-music-library
description: >-
  End-to-end curation workflow for offline Roon music libraries: reversible metadata
  standardization, 41-genre canonicalization, rogue-tag purging, cover art & offline
  lyrics embedding, and artist/composer portrait verification.
---

# Roon Offline Music Library — Curation & Import Workflow

A vendor-neutral, agent-ready workflow for maintaining an offline Roon library stored
under a user-configured `<music_root>` (for example partitioned into `Library`,
`Classical`, `Jazz`, and `Soundtrack`).

## Core Guardrails

1. **100% Reversible**: Every tag edit or file move should be logged to a rollback journal
   under `<music_root>/_rollback_backup/ops_journal.jsonl`. Move retired copies to an
   archive directory instead of deleting them permanently.
2. **Protected Directories**: Never modify Roon backup folders (`RoonBackups`) or
   unverified review folders.
3. **Unicode & Network-Share Safety**: Normalize filenames and tags to Unicode NFC before
   matching across macOS/Linux/SMB shares. Parallelize read-only scans, but never run two
   concurrent writers against the same audio files.
4. **Visual Portrait Audit**: Never upload unverified artist or composer portraits into
   Roon; always generate a contact sheet and inspect every tile visually first.

---

## 8-Step New Album Import Pipeline

### 1. Quality Gate & Placement
- Prefer lossless formats (`FLAC`, `ALAC`, `DSF`, `WAV`). Flag low-bitrate lossy files
  (`<=160 kbps`), redundant compilations, or sampler discs for human confirmation before
  importing.
- When importing a lossless upgrade of an existing lossy album, archive the superseded
  low-bitrate copy rather than keeping duplicates.
- Place albums in clean partition roots:
  - `<music_root>/Library/<Canonical Artist>/<Album> [YYYY]/`
  - `<music_root>/Classical/<Composer>/<Album> [YYYY]/`
  - `<music_root>/Jazz/<Canonical Artist>/<Album> [YYYY]/`
  - `<music_root>/Soundtrack/<Album> [YYYY]/`

### 2. Folder Hygiene & Booklet Deduplication
- Archive non-audio sidecar clutter (`.log`, `.cue`, `.txt`, `.url`, `.ini`, `.db`) from
  album subfolders, while preserving root-level auto-generated Roon `.m3u8` radio playlists
  and genuine `.pdf` album booklets.
- Deduplicate identical multi-disc booklet scans by content hash and keep a single master
  copy in a parent `Booklet/` folder.

### 3. Core Metadata Standardization
- Unify artist and composer spellings across languages; strip trailing role annotations
  such as `(violin)` or `(piano)` from artist names; split multi-artists consistently.
- Clean rip clutter from `ALBUM` tags (`[FLAC]`, `[Hi-Res]`, `[Disc 2]`, site domains).
- Give multi-disc sets one unified `ALBUM` title with `DISCNUMBER` (`1/N`..`N/N`) and
  optional `DISCSUBTITLE`; set `COMPILATION=1` and `ALBUMARTIST=Various Artists` for
  compilations.
- Record the original first-release year in `DATE`, and ensure Classical tracks carry
  canonical `COMPOSER` tags.

### 4. 41-Genre Canonicalization & Rogue-Tag Purge
- Map tracks strictly into a controlled 41-genre taxonomy (max 3 genres per track; no
  numeric IDs, `Other`, or duplicate localized synonyms):
  `Classical`, `Jazz`, `Soundtrack`, `Pop`, `Rock`, `Folk`, `Blues`, `Soul`, `R&B`,
  `Funk`, `Hip-Hop`, `Electronic`, `Metal`, `Country`, `Reggae`, `World`, `New Age`,
  `Vocal`, `Instrumental`, `Singer/Songwriter`, `Mandopop`, `Cantopop`, `J-Pop`,
  `J-Rock`, `Alternative Rock`, `Indie Rock`, `Classic Rock`, `Hard Rock`, `Blues Rock`,
  `BritPop`, `Progressive Rock`, `Folk Rock`, `Video Game Music`, `Vocal Jazz`,
  `Jazz Fusion`, `Symphony`, `Orchestral`, `Concerto`, `Opera`, `Chamber music`, `Choral`.
- **ID3v2.3 Rule**: On MP3/DSF ID3v2.3 files, serialize multiple genres as a single `"; "`
  separated string (for example `J-Pop; J-Rock`) because Roon does not split `/` in
  ID3v2.3 frames. Always preserve `Singer/Songwriter`.
- **Rogue-Tag Purge** (prevents stray tags from flooding Roon's Genres screen):
  - Delete across all formats: `style`, `TXXX:style`, `sub-genre`, `ab:genre`, `ab:mood`,
    `grouping`, `contentgroup`, `TIT1`, `©grp`.
  - Delete on **non-Classical** tracks: `WORK`, `PART`, `MVNM`, `©wrk`, `©mvn`, `TIT3`.
    Preserve `WORK`/`PART`/`©wrk`/`©mvn` on Classical tracks for multi-movement grouping.

### 5. Cover Art
- Ensure every album folder has a clean RGB JPEG `cover.jpg` (`>=800x800`) and embedded
  track artwork where appropriate.

### 6. Offline Embedded Lyrics
- Convert external `.lrc` sidecars to UTF-8, strip metadata headers, embed into audio tags
  (`LYRICS` / `©lyr` / `USLT`), and archive the sidecar.
- Never fabricate lyrics or write placeholder strings into pure instrumental/classical
  tracks. When fetching lyrics from public sources (such as LRCLIB), require both artist
  matching and track duration within `±8.0s` before embedding.

### 7. Artist & Composer Portraits Audit
- Run `python tools/roon_image_audit.py` against your Roon Core to export the exact list
  of artists, composers, and albums currently missing artwork in Roon.
- Visually review every candidate portrait on a contact sheet before importing into Roon.

### 8. Verification & Roon Rescan
- Spot-check updated files to verify canonical genres, zero rogue frames, valid dates,
  intact covers/lyrics, and journal entries.
- Trigger `POST /api/native_radio/refresh` on Roon Companion so new albums enter the
  "New Arrivals" and genre playlists, then rescan in Roon (`Edit -> Re-scan Album` or
  `Settings -> Storage -> Force rescan`).
- Recommended Roon import settings:
  - `Use genres extracted from file tags = Yes`
  - `Use genres from Roon's metadata database = No`
  - `Lyrics / Synchronized Lyrics = Prefer File`
