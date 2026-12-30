# Changelog

## 1.5.0 · 2026-12-30

- Open Listen Later from Play or Mine. Undo changes, browse locally playable releases and keep unmatched items for later lookup. Preserve existing lists during the database upgrade.
- Insert copies of up to 20 queue items in tap order. Refresh queue subscriptions on reconnect and reject expired selections.
- Show embedded artwork for indexed singles on the remote and display, with the same access controls as album art.
- Preview Smart DJ selections from the Roon recording index and classical search. Use optional OpenAI-compatible ranking or offline rules. Save playlists explicitly.
- Refresh changed lyrics, improve long album titles on tablets, and refine radio, taste, weekly clues and Daily Album recording selection.

## 1.4.1 · 2026-12-13

- Show stations saved in Roon’s My Live Radio first. Play them by their Roon titles, keeping different mixes from the same broadcaster separate.
- Tap a preset marked **Add in Roon** to copy its stream URL. If the browser blocks copying, the URL is available to copy manually. Save the station in Roon, then refresh Live Radio.
- Recognize Chinese and legacy Internet Radio menus and the Chinese **立即播放** action.
- Add Radio Paradise Global Mix, bringing the public Live Radio presets to 11.
- Use `tools/roon_radio_manager.py` to list stations and generate 800×800 JPEG covers on any OS, or batch-import missing stations with covers on macOS.

## 1.4.0 · 2026-12-13

- Match lyrics, timing edits and audio specs to the selected recording on multi-version albums. Show the composer in track info and explain how to reconnect an offline music library.
- Resume without skipping a track. Play the selected queue row through the last item, clear unavailable rooms and keep the chosen release when replaying a track.
- Play Concert Hall recordings in the browser or in Roon. Ignore late playback replies and compare performances of the same movement from your guide store.
- Improve touch volume controls in Play, Display and Concert Hall. Keep iPad guides in place while lyrics load and handle blocked browser storage.
- Refine station filters and start the exact playlist selected. Add an optional Lights Out station that plays your own M3U8 in order.

## 1.3.0 · 2026-12-06

- Add optional classical listening guides from a local SQLite store. Read and compare recordings in Play, the album sheet, and Concert Hall. Use the active room to play a comparison when Roon can confirm the release and track.
- Keep lyric translation, timing, and correction available when switching back from a guide. Show listening cues and larger text on the tablet display.
- Honor catalogue numbers and movement qualifiers in classical search. Preserve Roon track variants in the album sheet and refresh stale lyrics after edits or library indexing.

## 1.2.0 · 2026-12-04

- Import changes from Roon Favorites playlists and tags. Export Companion hearts as recoverable M3U8 files in configured library partitions. A failed Roon read preserves existing hearts, and Roon removals preserve release-specific Companion hearts.
- Put Favorites Radio first among 12 native stations. Rotate up to 60 tracks from one watched partition per round, prioritizing tracks outside the recent rotation, and support shuffle in the selected room.
- Keep progress stable on the remote and display through Roon metadata updates, manual seeks and server restarts. Recover playback in stopped rooms where Roon supports going back to the previous track.
- Show up to 60 recent additions, 48 albums per filter bookmark and 80 albums in omni-search, with 12 albums in the All preview.
- Balance the Mine columns, make display seeking keyboard-accessible and accept direct numeric lyric timing adjustments.
- Use unique temporary files for JSON cache and playlist state updates.

## 1.1.0 · 2026-12-02

### Playback and library

- Apply the global volume ceiling to browser controls, changes from Roon, and sleep-timer recovery. Ask users to reselect a room if their chosen room or output goes offline.
- Keep the remote and vinyl display in sync. Remove the current track from the upcoming queue while preserving intentional repeats.
- Keep track and edition details in listening history and Daily Album. Show recording durations in search and use the same act number for Chinese and English classical queries.
- Count only time spent playing in new listening records. Keep favorites-based ranking separate from actual play counts.
- Open Unicode PDF booklet names correctly.

### Lyrics and saved listening

- Preview lyric candidates, apply corrections, adjust timing, and restore the original. Bilingual translations appear as soon as the configured AI service finishes.
- Save supported audio tag edits and playlist updates atomically, with backups for recovery.
- Save and resume listening positions. View Companion hearts, Concert Hall plans, and Roon playlists together in Mine.
- Preview and validate radio selections before playback. Choose Play Now, Queue, or Add Next. Lossless filters show only releases with confirmed lossless tracks.

### Display and Concert Hall

- Refresh the monochrome icons, search, queue, radio, and album layouts across mobile and tablet sizes.
- Keep the display artwork current as tracks change and reload Daily Album at midnight.
- Cache Concert Hall availability, pause polling when the Hall is hidden, and show a local listening guide when AI is unavailable.

## 1.0.0 · 2026-11-30

First tagged release for the self-hosted Roon web remote.

- Select a playback room from the compact output menu on the remote or tablet display.
- Pick between matching album editions when Roon provides distinct metadata. View track durations, total time and favorites together.
- Album artwork loads in token-protected rooms on both screens. External artwork requests keep their original URLs.
- Opening multiple screens on first use now shares one listening report while it is being prepared.
- Keep the latest search results when earlier network requests finish late. Queue navigation checks the result reported by Roon.
- Preview radio selections with their actual size and receive feedback when a requested recording cannot be identified.
- Install in a Python 3.11+ virtual environment. Run `roon-companion --help` or `--version` before configuring a server.

## 0.2.0 development series

- Switched license to **GPL-2.0-or-later** to align cleanly with `mutagen` and the sibling `music-library-organizer` repository.
- Upgraded `RoonBridge` with live seek interpolation, queue callbacks, Browse API album/track/composer/genre/playlist/live-radio playback, sleep timer fade-out, music alarms, natural-language DJ, and real-time max-volume guard while preserving `0600` owner-only token enforcement.
- Added full offline backend engines: embedded & bilingual LRC/LRCLIB lyrics (`lyrics_db.py`), bilingual classical shorthand search (`classical_search.py`), 6-dimension smart album radio (`smart_radio.py`), 11 tailored `.m3u8` local radio playlists (`radio_playlists.py`), Daily Album editorial pick (`daily_album.py`), listening taste trends (`taste_analyzer.py`), and recording specs / realpath-jailed booklets / 3-step library trail / instrumental cues / weekly 3 clues / pre-listen radio preview (`companion_features.py`).
- Upgraded full ES2018 frontends (`index.html` and `display.html`) with Warm Paper Light & Deep Slate Dark themes, desktop/iPad/mobile layouts, transparent optional Bearer token support, and iOS 12.5.8 Safari compatibility.
- Enhanced optional Concert Hall (`hall.py`) with `?embed=1` iframe theme sync, side-by-side version comparison cards, dual timed whole-work plans with single-unit swap, optional OpenAI-compatible AI (`AI_BASE_URL`), and `roon-companion scan-hall` CLI.
- Added read-only `tools/roon_image_audit.py` CLI and desensitized `skills/roon-music-library/SKILL.md`.

## 0.1.0

- Initial clean-room local web remote, far-field display, explicit configuration, owner-only token storage, optional catalogue-backed concert hall, privacy gate, and CI.
