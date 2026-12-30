"""Read a unique indexed single's embedded artwork without accepting client paths."""

import io
import os
import stat
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import mutagen
from mutagen.id3 import ID3
from PIL import Image, ImageChops, ImageStat

from .library import key
from .lyrics_db import AUDIO_EXTS, SINGLE_ALBUMS, norm_key, strip_track_prefix


def _picture(stream, suffix, title, artist):
    pictures = None
    if suffix == ".mp3":
        tags = ID3(stream)
    else:
        audio = mutagen.File(stream)
        if audio is None:
            return
        pictures = getattr(audio, "pictures", None)
        tags = audio.tags or {}

    def first(*fields):
        for name in fields:
            value = tags.get(name)
            if value:
                return str(value[0] if isinstance(value, list) else value)
        return ""

    tagged = first("TIT2", "title", "©nam")
    credit = first("TPE1", "artist", "©ART")
    if tagged and key(strip_track_prefix(tagged)) != key(title):
        return
    if credit and artist and key(credit) != key(artist):
        return
    if suffix != ".mp3" and pictures:
        return next((p for p in pictures if p.type == 3), pictures[0]).data
    if tags.get("covr"):
        return bytes(tags["covr"][0])
    if hasattr(tags, "getall"):
        covers = tags.getall("APIC")
        if covers:
            return next((p for p in covers if p.type == 3), covers[0]).data


def _media_file(root, relative):
    # Open each component beneath the directory descriptor, even if a symlink
    # was swapped in after index lookup.
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Untrusted media path")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    return os.fdopen(fd, "rb")


def _comparison_sample(image):
    return image.convert("RGB").resize((24, 24), Image.Resampling.BOX)


@lru_cache(maxsize=24)
def _folder_sample(root, relative, stamp):
    with _media_file(root, relative) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16_000_000:
            return
        with Image.open(stream, formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height <= 25_000_000:
                return _comparison_sample(image)


def _folder_art(root, folder):
    for name in ("cover.jpg", "folder.jpg", "cover.png", "folder.png"):
        relative = folder / name
        try:
            info = (root / relative).lstat()
            if stat.S_ISREG(info.st_mode):
                return _folder_sample(root, relative, (info.st_ino, info.st_mtime_ns, info.st_size))
        except (OSError, ValueError, Image.DecompressionBombError):
            continue


@lru_cache(maxsize=96)
def _thumbnail(root, relative, stamp, size, title, artist, folder_art):
    with _media_file(root, relative) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stamp != (info.st_ino, info.st_mtime_ns, info.st_size):
            return
        data = _picture(stream, relative.suffix.lower(), title, artist)
    if not data or len(data) > 16_000_000:
        return
    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as cover:
        if cover.width * cover.height > 25_000_000:
            return
        if folder_art:
            sample = Image.frombytes("RGB", (24, 24), folder_art)
            difference = ImageChops.difference(_comparison_sample(cover), sample)
            if max(ImageStat.Stat(difference).rms) < 3:
                return
        cover.thumbnail((size, size))
        output = io.BytesIO()
        cover.convert("RGB").save(output, format="JPEG", quality=87)
        return output.getvalue()


@lru_cache(maxsize=16)
def _folder_tracks(folder, stamp):
    rows = defaultdict(list)
    for path in folder.iterdir():
        if path.name.startswith(".") or path.suffix.lower() not in AUDIO_EXTS:
            continue
        name = strip_track_prefix(path.stem)
        singer, sep, label = name.partition(" - ")
        rows[key(label if sep else name)].append((key(singer) if sep else "", path))
    return rows


def _singles_paths(db, root, album, title, artist):
    # Before the first scan, search only the exact singles folders of watched partitions.
    folders = {root / album}
    for zone in db.zones:
        base = root / zone
        folders.add(base if base.name == album else base / album)
    for folder in folders:
        if (
            not folder.is_relative_to(root)
            or ".." in folder.parts
            or folder.resolve() != folder
            or not folder.is_dir()
        ):
            continue
        info = folder.stat()
        rows = _folder_tracks(folder, (info.st_ino, info.st_mtime_ns))
        for singer, path in rows.get(key(title), ()):
            if artist and singer != key(artist):
                continue
            if not path.is_symlink() and path.is_file():
                yield path.relative_to(root)


def track_art(db, album, title, artist, size):
    if not db.music_root or album not in SINGLE_ALBUMS or not title.strip():
        return
    if any(
        "\0" in text or ".." in text.replace("\\", "/").split("/") or text.startswith(("/", "\\"))
        for text in (title, artist)
    ):
        return
    title = strip_track_prefix(title)
    if not key(title) or (artist and not key(artist)):
        return
    with closing(db._conn()) as conn:
        candidates = conn.execute(
            "SELECT path,title,artist,album FROM tracks_index WHERE norm_title=?",
            (norm_key(title),),
        ).fetchall()
    try:
        root = Path(db.music_root).resolve(strict=True)
        paths = set()
        for row in candidates:
            if (
                row["album"] != album
                or key(row["title"]) != key(title)
                or (artist and key(row["artist"]) != key(artist))
            ):
                continue
            path = Path(row["path"] or "")
            if ".." in path.parts or path.suffix.lower() not in AUDIO_EXTS:
                continue
            singer, sep, label = strip_track_prefix(path.stem).partition(" - ")
            if sep and (key(label) != key(title) or (artist and key(singer) != key(artist))):
                continue
            if (
                path.is_relative_to(Path(db.music_root))
                and path.resolve().is_relative_to(root)
                and not path.is_symlink()
                and path.is_file()
            ):
                paths.add(path.relative_to(db.music_root))
        paths.update(_singles_paths(db, root, album, title, artist))
        if len(paths) == 1:
            relative = paths.pop()
            info = (root / relative).stat()
            sample = _folder_art(root, relative.parent)
            return _thumbnail(
                root,
                relative,
                (info.st_ino, info.st_mtime_ns, info.st_size),
                size,
                title,
                artist,
                sample.tobytes() if sample else None,
            )
    except (OSError, RuntimeError, ValueError, mutagen.MutagenError, Image.DecompressionBombError):
        return
