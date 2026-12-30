"""Exact release and recording identities shared by Listen Later and Smart DJ."""

import re
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .lyrics_db import norm_key, strip_track_prefix
from .recording import (
    _cached_release_row,
    _recording_title_key,
    _track_variant,
    nfc,
    release_signature,
    track_rows,
)


def key(label):
    return _recording_title_key(str(label or ""))


def credit_matches(credit, artist):
    if not artist:
        return True
    return key(artist) in {
        key(credit),
        *(
            key(part)
            for part in re.split(
                r"[,，、;；]|\s+(?:&|feat\.?|ft\.?|with)\s+", credit or "", flags=re.I
            )
        ),
    }


def read_albums(api, current):
    """Use an independent Browse cursor. Never publish an incomplete index."""
    session = dict(hierarchy="albums", multi_session_key=uuid4().hex)

    def browse(**action):
        if not current():
            raise InterruptedError
        return api.browse_browse({**session, **action})["list"]

    def page(**action):
        total = browse(**action)["count"]
        rows = []
        while len(rows) < total:
            if not current():
                raise InterruptedError
            batch = api.browse_load(
                dict(session, offset=len(rows), count=min(100, total - len(rows)))
            )
            if batch["list"]["count"] != total or not batch["items"]:
                raise ValueError("Library changed during indexing")
            rows.extend(batch["items"])
        if len(rows) != total:
            raise ValueError("Unexpected Browse page")
        return rows

    for album in page(pop_all=True):
        yield album, track_rows(page(item_key=album["item_key"]))
        if browse(pop_levels=1)["level"] != 0:
            raise ValueError("Unexpected Browse level")


def releases(albums):
    rows = [
        dict(a)
        if a.get("release_key")
        and set(a) <= {"title", "subtitle", "image_key", "release_key", "year", "edition"}
        and "subtitle" in a
        and "image_key" in a
        else _cached_release_row(a)
        for a in albums
    ]
    counts = Counter(row.get("release_key") for row in rows)
    for row, album in zip(rows, albums):
        if counts[row.get("release_key")] > 1:
            row["release_key"] = ""
        elif album.get("release_key"):
            row["release_key"] = album["release_key"]
    return rows


def identity(row):
    return (
        key(row["title"]),
        key(row["subtitle"]),
        row["image_key"],
        row.get("year"),
        row.get("edition"),
    )


def item_id(*fields):
    return sha256("\0".join(fields).encode()).hexdigest()[:32]


class RecordingIndex:
    def __init__(self, entries):
        entries = list(entries)
        self.albums = releases([album for album, _ in entries])
        self.by_title = defaultdict(list)
        self.by_release = defaultdict(list)
        self.by_id = {}
        self.versions = defaultdict(list)
        for row, (_, tracks) in zip(self.albums, entries):
            self.versions[identity(row)].append(row)
            if tracks and not row["release_key"]:
                row["release_key"] = release_signature(tracks)
                row["track_count"] = len(tracks)
                row["first_track"] = tracks[0]["title"]
        for versions in self.versions.values():
            counts = Counter(v["release_key"] for v in versions)
            for row in versions:
                if counts[row["release_key"]] > 1:
                    row["release_key"] = ""
        for album, (_, tracks) in zip(self.albums, entries):
            variants = Counter(map(_track_variant, tracks))
            for track in tracks:
                variant = _track_variant(track)
                label = nfc(track["title"])
                credit = nfc(track.get("subtitle")) or album["subtitle"]
                row = dict(
                    album,
                    type="track",
                    album=album["title"],
                    album_artist=album["subtitle"],
                    title=strip_track_prefix(label),
                    play_track=label,
                    artist=credit,
                    track_variant=variant,
                    track_image=track.get("image_key") or "",
                    duration_sec=track.get("length")
                    or track.get("duration_sec")
                    or track.get("duration")
                    or 0,
                    id=item_id(
                        album["title"],
                        album["subtitle"],
                        album["image_key"],
                        album["release_key"],
                        variant,
                    ),
                )
                if not album["release_key"] or variants[variant] > 1:
                    row["unavailable"] = True
                else:
                    self.by_id[row["id"]] = row
                    self.by_release[row["release_key"]].append(row)
                self.by_title[key(row["title"])].append(row)

    def exact(self, title):
        return self.by_title.get(key(strip_track_prefix(title)), ())

    def transport(self, album, title, artist, image):
        hits = [
            r
            for r in self.exact(title)
            if key(r["album"]) == key(album)
            and credit_matches(r["artist"], artist)
            and (not image or image in (r["image_key"], r["track_image"]))
        ]
        if len(hits) == 1 and not hits[0].get("unavailable"):
            return hits[0]


class Library:
    def __init__(self, player):
        albums = getattr(player, "albums_cache", None) or []
        self.ready = bool(
            albums
            and getattr(player, "connected", True)
            and getattr(player, "library_ready", True)
            and getattr(player, "_transport_available", lambda: True)()
        )
        self.index = getattr(player, "recordings", None)
        self.albums = defaultdict(list)
        self.native_groups = set()
        if not albums:
            return
        # Reconcile by visible metadata only. Browse ordering changes between sessions.
        grouped = defaultdict(list)
        for album in releases(albums):
            grouped[identity(album)].append(album)
        if self.index:
            catalogue = Counter(sig[:3] for sig, rows in grouped.items() for row in rows)
            native_counts = Counter(
                sig[:3] for sig, rows in self.index.versions.items() for row in rows
            )
            self.native_groups = {
                sig for sig, count in native_counts.items() if catalogue[sig] == count
            }
        for signature, rows in grouped.items():
            native = self.index.versions.get(signature, []) if self.index else []
            if len(rows) > 1 and len(native) == len(rows):
                rows = native
            self.albums[signature[0]].extend(rows)

    def match(self, item):
        song = item.get("kind") == "song"
        release = item.get("release_key") or ""
        if not self.ready or ((song or release.startswith("tracks_")) and self.index is None):
            return dict(matched=False, status="unverified")
        title = item.get("title")
        artist = item.get("artist")
        credit = item.get("album_artist") or ("" if song else artist)
        if (song and not key(artist)) or (not song and not key(credit) and not release):
            return dict(matched=False, status="unverified")
        album = key(item.get("album") or ("" if song else title))
        if song and album == key(title):
            album = ""
        choices = []
        if song:
            for track in self.index.exact(title):
                signature = (key(track["album"]), key(track["album_artist"]), track["image_key"])
                if signature not in self.native_groups or (album and signature[0] != album):
                    continue
                if key(track["artist"]) != key(artist):
                    continue
                if credit and key(credit) != signature[1]:
                    continue
                if item.get("image_key") and item["image_key"] != track["image_key"]:
                    continue
                if release and release != track["release_key"]:
                    continue
                version = dict(
                    title=track["album"],
                    subtitle=track["album_artist"],
                    play_track=track["play_track"],
                    track_artist=track["artist"],
                    track_variant=track["track_variant"],
                )
                for field in (
                    "image_key",
                    "year",
                    "edition",
                    "release_key",
                    "track_count",
                    "first_track",
                ):
                    if field in track:
                        version[field] = track[field]
                if track.get("unavailable"):
                    return dict(matched=False, status="unverified")
                choices.append(version)
        else:
            choices = [
                row
                for row in self.albums.get(album, ())
                if (not credit or key(credit) == key(row["subtitle"]))
                and (not item.get("image_key") or item["image_key"] == row["image_key"])
                and (not release or release == row["release_key"])
            ]
        if not choices:
            return dict(matched=False, status="missing")
        kind = "song" if song else "album"
        if len(choices) != 1 or not choices[0]["release_key"]:
            return dict(
                matched=True, status="ambiguous", ambiguous=True, kind=kind, versions=choices
            )
        return dict(matched=True, status="matched", ambiguous=False, kind=kind, **choices[0])

    def pin(self, data):
        if not self.ready or not data.get("track_title"):
            return
        if data.get("release_key"):
            return
        name = data.get("album") or data.get("title")
        image = data.get("image_key")
        if self.index:
            track = self.index.transport(name, data["track_title"], data.get("artist"), image)
            if track and (
                not data.get("album_artist")
                or key(data["album_artist"]) == key(track["album_artist"])
            ):
                data.update(
                    {field: track[field] for field in ("image_key", "album_artist", "release_key")}
                )
                return
        if data.get("kind") == "song":
            return
        hits = [
            a
            for a in self.albums.get(key(name), [])
            if image
            and a["image_key"] == image
            and (not data.get("album_artist") or key(data["album_artist"]) == key(a["subtitle"]))
        ]
        if len(hits) == 1:
            data.update(album_artist=hits[0]["subtitle"], release_key=hits[0]["release_key"])


def owned(db, library, row):
    """Keep catalogue ownership independent of transport availability and selectors."""
    album = row.get("album") or ""
    artist = row.get("album_artist") or row.get("artist")
    song = row.get("kind") == "song"
    if not key(artist) or (song and not key(row.get("artist"))):
        return False
    if not song and not row.get("size"):
        # Roon-only installations can still verify the title and full artist credit.
        if db.music_root or row.get("album_id"):
            return False
        return any(key(a["subtitle"]) == key(artist) for a in library.albums.get(key(album), ()))
    if not db.music_root:
        return False
    if song and key(album) == key(row["title"]):
        album = ""
    column, value = ("norm_title", row["title"]) if song else ("norm_album", album)
    with closing(db._conn()) as conn:
        candidates = conn.execute(
            f"SELECT title,artist,album,path FROM tracks_index WHERE {column}=?", (norm_key(value),)
        ).fetchall()
    folders = defaultdict(set)
    try:
        root = Path(db.music_root).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    for entry in candidates:
        if key(entry["artist"]) != key(row["artist"] if song else artist):
            continue
        if album and key(entry["album"]) != key(album):
            continue
        try:
            path = Path(entry["path"] or "").resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if not path.is_relative_to(root) or not path.is_file():
            continue
        if song:
            if key(entry["title"]) == key(value):
                return True
        else:
            folders[path.parent].add(path)
    return any(len(paths) == row.get("size") for paths in folders.values())
