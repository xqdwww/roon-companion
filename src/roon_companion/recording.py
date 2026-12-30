"""Shared recording title matching and duration lookup."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict

from .lyrics_db import T2S, norm_key

_TRACK_LABEL = re.compile(r"^\s*(?:(?P<side>[A-Z])(?P<side_no>\d+)[.)-]?\s+|"
                          r"(?:(?P<disc>\d+)-(?P<disc_no>\d+)\.?\s+)|"
                          r"(?P<no>\d+)[.)]\s*)", re.I)


def _track_label(title):
    title = title or ""
    prefix = _TRACK_LABEL.match(title)
    if not prefix:
        return "", "", False, title.strip()
    number = prefix["side_no"] or prefix["disc_no"] or prefix["no"]
    return str(int(number)), str(int(prefix["disc"])) if prefix["disc"] else "", bool(prefix["side"]), title[prefix.end():].strip()


def _recording_title_key(value):
    normalized = unicodedata.normalize("NFKD", value.casefold()).translate(T2S)
    return "".join(char for char in normalized if char.isalnum())


def match_display_track(title, tracks):
    number, disc, side, name = _track_label(title)
    truncated = name.endswith(("...", "…"))
    needle = _recording_title_key(name.rstrip(".…").strip())
    if not needle:
        return None
    choices = []
    for row in tracks:
        native = row.get("play_track") or row.get("title") or ""
        track_no, track_disc, _, track_name = _track_label(native)
        name_key = _recording_title_key(track_name)
        if name_key == needle or (truncated and name_key.startswith(needle)):
            choices.append((track_no, track_disc, row))
    if number:
        numbered = [choice for choice in choices if choice[0] == number and (not disc or (choice[1] or "1") == disc)]
        choices = numbered or [choice for choice in choices if not choice[0] or (side and len(choices) == 1)]
    return choices[0][2] if len(choices) == 1 else None


def fill_track_durations(conn, tracks):
    """Fill durations from the indexed source file or a unique matching recording."""
    pending = [track for track in tracks if not (track.get("duration_sec") or track.get("dur_sec"))]
    candidates = defaultdict(list)
    source_paths = {track.get("_path") or track.get("path") for track in pending} - {None, ""}
    albums = {norm_key(track.get("album") or "") for track in pending} - {""}
    by_path = {}
    if source_paths:
        params = tuple(source_paths)
        markers = ",".join("?" for _ in params)
        by_path = dict(conn.execute(
            f"SELECT path, duration_sec FROM tracks_index WHERE path IN ({markers}) AND duration_sec > 0",
            params,
        ))
    if albums:
        params = tuple(albums)
        markers = ",".join("?" for _ in params)
        for title, album, artist, duration in conn.execute(
            f"""SELECT title, norm_album, artist, duration_sec FROM tracks_index
                WHERE norm_album IN ({markers}) AND duration_sec > 0""", params
        ):
            candidates[(album, _recording_title_key(_track_label(title)[3]))].append((norm_key(artist or ""), duration))
    for track in pending:
        duration = by_path.get(track.get("_path") or track.get("path"))
        if not duration:
            title = _recording_title_key(_track_label(track.get("play_track") or track.get("title"))[3])
            matching = candidates[norm_key(track.get("album") or ""), title]
            names = {norm_key(track.get(field) or "") for field in ("artist", "album_artist")} - {""}
            credited = [seconds for artist, seconds in matching if artist in names]
            durations = set(credited or (seconds for _, seconds in matching))
            if len(durations) == 1:
                duration = durations.pop()
        if duration:
            track["duration_sec"] = duration
    for track in tracks:
        track["dur_sec"] = track["duration_sec"] = int(track.get("duration_sec") or track.get("dur_sec") or 0)


def nfc(s: str | None) -> str:
    return unicodedata.normalize("NFC", s or "")


def _release_identity(item: dict) -> dict:
    metadata = item.get("metadata")
    sources = (item, metadata) if isinstance(metadata, dict) else (item,)

    def field(*names):
        for source in sources:
            for name in names:
                value = source.get(name)
                if isinstance(value, str) and value.strip():
                    return nfc(value).strip()
                if type(value) in (int, float):
                    return value
        return ""

    return {
        "title": field("title"),
        "subtitle": field("subtitle", "artist"),
        "image_key": field("image_key"),
        "year": field("year", "release_year", "album_year"),
        "edition": field("edition", "version", "release_version", "media_version"),
    }


def _release_key(identity: dict) -> str:
    # Browse item keys are session-local. Only the metadata shown by the picker is stable.
    fields = {name: str(value).casefold() for name, value in identity.items()}
    fields["image_key"] = identity["image_key"]  # Roon artwork identifiers are opaque.
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "rk_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _track_variant(item: dict) -> str:
    identity = [nfc(item.get(field)).strip() for field in ("title", "subtitle", "image_key")]
    return "tv_" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def _cached_release_row(item: dict) -> dict:
    """Keep the stable release identity needed by offline callers.

    Roon browse ``item_key`` values are session-local, so callers must carry
    the visible metadata instead.  The derived key intentionally excludes the
    session item key and can therefore be sent back through a fresh browse.
    """
    identity = _release_identity(item)
    row = {
        "title": identity["title"],
        "subtitle": identity["subtitle"],
        "image_key": identity["image_key"],
        "year": identity["year"] or None,
        "edition": identity["edition"] or "",
    }
    if row["title"]:
        row["release_key"] = _release_key(identity)
    return row


def track_rows(items):
    return [row for row in items if row.get("title") and row["title"] != "Play Album"
            and row.get("hint") != "action"]


def release_signature(tracks):
    labels = [nfc(track["title"]) for track in tracks]
    return "tracks_" + hashlib.sha256(json.dumps(labels, ensure_ascii=False).encode()).hexdigest()
