"""Roon Favorites sources and local files eligible for M3U8 export."""

from contextlib import closing
from pathlib import Path

from .lyrics_db import AUDIO_EXTS, norm_key, strip_track_prefix

ROON_FAVORITES = ("最爱", "Favorites")
EXPORT_FILENAME = "00 ❤️ Companion Favorites.m3u8"
RADIO_FILENAME = "00 ❤️ 红心电台 · 我的收藏.m3u8"
LOSSLESS = {".flac", ".dsf", ".wav", ".aiff", ".alac"}


def library_partitions(music_root: str, zones: list[str]) -> dict[str, Path]:
    if not music_root or not Path(music_root).is_dir():
        return {}
    root = Path(music_root).resolve()
    partitions = {}
    for zone in zones or ["."]:
        directory = root / zone
        if directory.is_relative_to(root) and directory.resolve() == directory and directory.is_dir():
            partitions[zone] = directory
    return partitions


def relative_track(path: Path, root: Path) -> str | None:
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
    except (OSError, RuntimeError):
        return None
    relative = resolved.relative_to(root).as_posix()
    if relative.startswith("#") or any(c in relative for c in ("\r", "\n", "\\")):
        return None
    return relative


def export_filename(zone: str, partition_count: int) -> str:
    if partition_count <= 1:
        return EXPORT_FILENAME
    return f"{Path(EXPORT_FILENAME).stem} ({zone.replace('/', ' · ')}).m3u8"


def favorite_paths(db, partitions: dict[str, Path]) -> dict[str, list[Path]]:
    """Resolve each heart to its best indexed recording under the configured roots."""
    paths: dict[str, list[Path]] = {zone: [] for zone in partitions}
    if not partitions:
        return paths
    seen: set[Path] = set()
    roots = sorted(partitions.items(), key=lambda entry: -len(entry[1].parts))
    favorites = db.list_favorites(limit=None)
    with closing(db._conn()) as con:
        for favorite in favorites:
            title = norm_key(strip_track_prefix(favorite["title"]))
            artist = norm_key(favorite["artist"])
            album = norm_key(favorite["album"])
            if not title:
                continue
            rows = con.execute(
                "SELECT path, artist, album FROM tracks_index WHERE norm_title = ? ORDER BY path", (title,)
            ).fetchall()
            matches = []
            for row in rows:
                if not row["path"]:
                    continue
                path = Path(row["path"])
                if path.suffix.lower() not in AUDIO_EXTS | LOSSLESS:
                    continue
                row_artist, row_album = norm_key(row["artist"]), norm_key(row["album"])
                artist_match = bool(artist and row_artist and (artist in row_artist or row_artist in artist))
                album_match = bool(album and row_album == album)
                if artist and not (artist_match or album_match or (not row_artist and len(rows) == 1)):
                    continue
                for zone, root in roots:
                    relative = relative_track(path, root)
                    if relative is not None:
                        score = (album_match, row_artist == artist, artist_match, path.suffix.lower() in LOSSLESS)
                        matches.append((score, zone, root / relative))
                        break
            if matches:
                _, zone, path = max(matches, key=lambda match: match[0])
                if path not in seen:
                    seen.add(path)
                    paths[zone].append(path)
    return paths


def read_roon_favorites(player) -> tuple[list[str], dict[str, dict]] | None:
    if not getattr(player, "connected", False) or not hasattr(player, "get_playlist_tracks"):
        return None
    playlists = player.get_playlists()
    if playlists is None:
        return None
    names = {name.casefold() for name in ROON_FAVORITES}
    matched = [p["title"] for p in playlists if p["title"].strip().casefold() in names]
    sources = [(player.get_playlist_tracks, name) for name in matched]
    if hasattr(player, "get_tag_items"):
        sources.extend((player.get_tag_items, name) for name in ROON_FAVORITES)

    current: dict[str, dict] = {}
    for read, name in sources:
        items = read(name, limit=None)
        if items is None:
            return None
        for item in items:
            title = strip_track_prefix(item.get("title") or "")
            artist = (item.get("artist") or "").strip()
            if norm_key(title):
                key = f"{norm_key(title)}|{norm_key(artist)}"
                current.setdefault(key, {
                    "title": title, "artist": artist,
                    "album": (item.get("album") or "").strip(), "image_key": item.get("image_key") or "",
                })
    return matched, current
