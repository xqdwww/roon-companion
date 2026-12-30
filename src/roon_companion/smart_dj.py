"""Build and revalidate programmes against the current Roon library."""

import json
import re
from collections import defaultdict
from contextlib import closing
from itertools import zip_longest

from .ai_client import AI_PROVIDER_PRESETS, call_ai
from .classical_search import _meets_qualifiers
from .daily_album import GENRE_ZH
from .library import Library, credit_matches, item_id, key
from .lyrics_db import norm_key, strip_track_prefix
from .smart_radio import usable_radio_title

GENRES = {name.casefold(): (tag,) for tag, label in GENRE_ZH.items() for name in (tag, label)}
for tag, labels in {
    "Cantopop": "粤语 粤语歌 港乐 港曲 广东歌 广东话",
    "Mandopop": "国语 国语歌 华语 华语歌 普通话",
    "Instrumental": "纯音乐 器乐",
    "Classical": "古典乐 古典音乐 古典音乐厅",
    "Jazz": "爵士乐",
    "Hip-Hop": "说唱 饶舌",
    "Electronic": "电音 电子乐",
    "Vocal": "人声",
    "Soundtrack": "原声 电影原声 影视原声 配乐 ost",
    "Rock": "摇滚乐",
    "Folk": "民歌",
    "Blues": "蓝调",
    "Metal": "重金属",
    "Pop": "流行歌",
    "Video Game Music": "游戏音乐 游戏配乐",
}.items():
    for alias in labels.split():
        GENRES[alias] = (tag,)
for label in ("日语", "日语歌", "日文歌", "日系"):
    GENRES[label] = ("J-Pop", "J-Rock")


def local_request(query):
    count = re.search(r"(\d{1,3})\s*首", query)
    minutes = re.search(r"(\d{1,3})\s*(?:分钟|min\b)", query)
    text = re.sub(
        r"^(?:请|帮我|给我|我想听|想听|播放|来点|来一[些点组]|放点|听|play\s+)+",
        "",
        query,
        flags=re.I,
    )
    text = re.sub(r"\d+\s*(?:首|分钟|min\b)|歌单|歌曲$", "", text).strip().casefold()
    scene = r"安静|阅读|专注|助眠|舒缓|看书|睡前|轻柔|雨夜|治愈|放松|平静|\b(?:focus|calm|sleep|relaxing)\b"
    quiet = re.search(scene, text)
    text = re.sub(scene + r"|适合|深夜|微醺|通勤", "", text).strip()
    genres = ()
    for suffix in sorted(GENRES, key=len, reverse=True):
        if text.endswith(suffix):
            genres = GENRES[suffix]
            text = text[: -len(suffix)].rstrip(" 的")
            break
    if quiet and not genres:
        genres = ("Instrumental", "New Age", "Chamber music", "Ambient")
    subject = re.sub(r"(?:的歌|的音乐|的作品|时的音乐|音乐)$", "", text).strip(" 的")
    return (
        subject,
        genres,
        int(count[1]) if count else None,
        int(minutes[1]) * 60 if minutes else None,
    )


def result(kind, items=(), title="", message=""):
    return dict(ok=True, kind=kind, items=list(items), title=title, message=message)


def work_key(title):
    # Preserve movement numbers and catalogue identifiers when grouping editions.
    return key(
        re.sub(
            r"[\[(（](?:live|remaster(?:ed)?|acoustic|studio|现场|伴奏)\b.*?[）\])]",
            "",
            strip_track_prefix(title),
            flags=re.I,
        )
    )


class SmartDJ:
    def __init__(self, db, bridge, radio, ai_settings, classical, expand):
        self.db, self.bridge, self.radio = db, bridge, radio
        self.ai_settings, self.classical, self.expand = ai_settings, classical, expand

    @staticmethod
    def albums(library):
        for versions in library.albums.values():
            for row in versions:
                if row["release_key"]:
                    yield dict(
                        row,
                        id=item_id("album", row["title"], row["subtitle"], row["release_key"]),
                        type="album",
                        album=row["title"],
                        artist=row["subtitle"],
                    )

    def model(self, payload, instruction):
        config = self.ai_settings()
        if not config.get("enabled") or not any(
            p["id"] == config.get("provider") and p["protocol"] == "openai_compat"
            for p in AI_PROVIDER_PRESETS
        ):
            return {}
        try:
            reply = call_ai(
                config,
                json.dumps(payload, ensure_ascii=False),
                system=instruction,
                max_tokens=2048,
                temperature=0.2,
            )
            if reply.get("ok") and reply.get("finish_reason") in ("stop", None, ""):
                value = json.loads(reply["text"])
                if isinstance(value, dict):
                    return value
        except (ValueError, KeyError, TypeError, RuntimeError, OSError, AttributeError):
            pass
        return {}

    def evidence(self):
        tags = defaultdict(set)
        for p in self.radio.profiles.values():
            album = key(p.get("roon_title") or p.get("album"))
            artist = key(p.get("album_artist") or p.get("artist"))
            tags[album, artist].update(key(g) for g in p.get("genres") or [])
        durations = defaultdict(set)
        with closing(self.db._conn()) as conn:
            for row in conn.execute(
                "SELECT album,artist,title,genre,duration_sec FROM tracks_index"
            ):
                album, artist = key(row["album"]), key(row["artist"])
                identity = (album, artist, key(strip_track_prefix(row["title"] or "")))
                if row["duration_sec"]:
                    durations[identity].add(row["duration_sec"])
                for label in (row["genre"] or "").split(";"):
                    for tag in GENRES.get(label.strip().casefold(), ()):
                        tags[identity].add(key(tag))
        return tags, durations

    def classical_items(self, query, library):
        albums = [r for group in library.albums.values() for r in group]
        titles = defaultdict(list)
        for album in albums:
            titles[norm_key(album["title"])].append(album)
        unique = {k: versions[0] for k, versions in titles.items() if len(versions) == 1}
        matches = self.classical.search(
            query,
            albums,
            {r["title"].lower(): r for r in unique.values()},
            unique,
            {},
            db=self.db,
            limit=32,
        )
        intent = matches.get("intent")
        if not intent:
            return []
        found = {}
        # Check the movement itself, even for recordings without a filesystem entry.
        for track in library.index.by_id.values():
            title = track["title"]
            credits = track["artist"] + " " + track["album_artist"]
            if intent.get("qualified") and not _meets_qualifiers(
                intent, title, track["album"], credits
            ):
                continue
            context = track["album"] + " " + credits
            if self.classical._score_blob(title, title.lower(), intent, context, context.lower()):
                found[track["id"]] = track
        for row in matches.get("tracks", ()):
            for t in library.index.exact(row["title"]):
                if (
                    not t.get("unavailable")
                    and key(t["album"]) == key(row["album"])
                    and (
                        not row.get("album_artist")
                        or key(row["album_artist"]) == key(t["album_artist"])
                    )
                    and (not row.get("image_key") or row["image_key"] == t["image_key"])
                    and (not row.get("release_key") or row["release_key"] == t["release_key"])
                ):
                    found[t["id"]] = t
        if not found and not intent.get("movement") and not intent.get("movement_number"):
            # An album-level work hit is only evidence for that album, never for a movement.
            matched_titles = {key(a["title"]) for a in matches.get("albums", ())}
            for album in self.albums(library):
                title, credits = album["title"], album["artist"]
                if key(title) not in matched_titles:
                    continue
                if intent.get("qualified") and not _meets_qualifiers(
                    intent, title, credits=credits
                ):
                    continue
                if self.classical._score_blob(
                    title, title.lower(), intent, credits, credits.lower()
                ):
                    found[album["id"]] = album
        return list(found.values())[:32]

    def resolve(self, raw):
        query = str(raw or "").strip()[:500]
        library = Library(self.bridge)
        if not key(query) or not library.ready:
            return result("empty", message="请输入点歌内容并确认 Roon 曲库已就绪")
        cleaned = re.sub(
            r"^(?:请播放|请放一首|播放|放一首|来一首|play\s+)\s*", "", query, flags=re.I
        )
        named = re.fullmatch(r"(?:想听|听|放)?(.*?)《(.+?)》", cleaned)
        artist, title = (named[1].strip().removesuffix("的"), named[2]) if named else ("", cleaned)
        albums = list(self.albums(library))
        exact = [
            row
            for row in albums
            if key(row["title"]) == key(title) and (not artist or key(artist) == key(row["artist"]))
        ]
        if library.index:
            exact += [
                t
                for t in library.index.exact(title)
                if not t.get("unavailable") and credit_matches(t["artist"], artist)
            ]
        if exact and (named or cleaned.casefold() not in GENRES):
            return result("direct" if len(exact) == 1 else "choices", exact[:32])
        if named or not library.index:
            return result("empty", message="暂时无法在 Roon 中确认这版录音")
        subject, genres, count, seconds = local_request(query)
        classical = (
            self.classical_items(subject or cleaned, library)
            if not genres and not count and not seconds
            else []
        )
        if classical:
            return result("direct" if len(classical) == 1 else "choices", classical)
        required = {key(g) for g in genres}
        terms = {key(subject)} if subject else set()
        if subject:
            terms.update(
                key(s) for s in self.expand(subject) if key(subject) in map(key, self.expand(s))
            )
        tags, durations = self.evidence()
        if required == {key("Classical")}:
            required.update(
                map(key, ("Symphony", "Orchestral", "Concerto", "Opera", "Chamber music", "Choral"))
            )
        if not required and subject and re.search("适合|氛围|心情|时候|场景", query):
            brief = self.model(
                dict(query=query, genres=list(GENRE_ZH)),
                'Map a mood-only request to listed genres. Return JSON {"genres":["Jazz"]}. '
                "If an artist or work is named return an empty list.",
            )
            suggested = brief.get("genres")
            if isinstance(suggested, list):
                required.update(key(g) for g in suggested if isinstance(g, str) and g in GENRE_ZH)
                if required:
                    terms.clear()
        groups = defaultdict(list)
        seen = set()
        for row in library.index.by_id.values():
            album, credit, singer = map(key, (row["album"], row["album_artist"], row["artist"]))
            identity = (album, singer, key(row["title"]))
            evidence = (
                tags.get(identity) or tags.get((album, credit)) or tags.get((album, singer), ())
            )
            if required and required.isdisjoint(evidence):
                continue
            if terms and not any(
                t and (t in singer or t in credit or t in album or t in key(row["title"]))
                for t in terms
            ):
                continue
            lengths = durations.get(identity)
            if not row["duration_sec"] and lengths and len(lengths) == 1:
                row = dict(row, duration_sec=next(iter(lengths)))
            if not usable_radio_title(row["title"]) or 0 < row["duration_sec"] < 45:
                continue
            work = (singer, work_key(row["title"]))
            if work not in seen:
                seen.add(work)
                groups[singer].append(row)
        if not groups:
            if not required and not count:
                choices = [a for a in albums if key(cleaned) in key(a["title"] + " " + a["artist"])]
                if choices:
                    return result("choices", choices[:24])
            return result("empty", message="没有符合条件且能确认版本的录音")
        pool = []
        for batch in zip_longest(*groups.values()):
            pool.extend(t for t in batch if t)
            if len(pool) >= 64:
                break
        pool = pool[:64]
        candidates = [{k: t[k] for k in ("title", "artist", "album", "duration_sec")} for t in pool]
        answer = self.model(
            dict(query=query, candidates=candidates),
            'Select only candidate numbers, starting at 1. Return JSON {"picks":[1],"title":"..."}.',
        )
        picks = answer.get("picks")
        chosen = []
        if isinstance(picks, list):
            chosen = [
                pool[i - 1]
                for i in dict.fromkeys(i for i in picks if type(i) is int and 1 <= i <= len(pool))
            ]
        playlist = []
        elapsed = 0
        selected = {row["id"] for row in chosen}
        for track in chosen + [row for row in pool if row["id"] not in selected]:
            duration = track["duration_sec"]
            if seconds is not None and (not duration or elapsed + duration > seconds):
                continue
            if len(playlist) >= min(count if count is not None else 12, 32):
                break
            playlist.append(track)
            elapsed += duration
        if not playlist:
            return result("empty", message="没有符合时长或首数要求的录音")
        name = answer.get("title") if chosen else None
        return result("mix", playlist, str(name or query)[:80])

    def identified(self, ids):
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 32
            or not all(isinstance(i, str) and len(i) == 32 for i in ids)
        ):
            raise ValueError("曲目标识无效")
        library = Library(self.bridge)
        if not library.ready:
            raise ValueError("曲库未就绪")
        albums = {a["id"]: a for a in self.albums(library)}
        index = library.index.by_id if library.index else {}
        items = [albums.get(i) or index.get(i) for i in ids]
        if not all(items):
            raise ValueError("录音已变化，请重新点歌")
        return items

    def play(self, zone, ids):
        items = self.identified(ids)
        if len(items) == 1:
            row = items[0]
            selectors = dict(image_key=row["image_key"], release_key=row["release_key"])
            if row["type"] == "album":
                ok, msg = self.bridge.play_album_by_title(
                    zone, row["album"], artist=row["artist"], **selectors
                )
            else:
                ok, msg = self.bridge.play_track_in_album(
                    zone,
                    row["album"],
                    row["play_track"],
                    artist=row["album_artist"],
                    track_variant=row["track_variant"],
                    **selectors,
                )
            return dict(ok=ok, message=str(msg))
        if any(t["type"] != "track" for t in items):
            raise ValueError("请选择一张专辑或一组录音")
        return self.bridge.play_sequence(zone, items, selected_versions=True)

    def save(self, title, ids):
        items = self.identified(ids)
        if any(t["type"] != "track" for t in items):
            raise ValueError("只能保存曲目")
        title = str(title or "我的歌单").strip()[:80]
        ident = item_id(title, *ids)
        with self.db._lock, closing(self.db._conn()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dj_lists(id TEXT PRIMARY KEY,title TEXT,items TEXT)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO dj_lists VALUES(?,?,?)",
                (ident, title, json.dumps(items, ensure_ascii=False)),
            )
        return dict(ok=True, id=ident, message="歌单已保存")

    def saved(self):
        with closing(self.db._conn()) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dj_lists'"
            ).fetchone():
                return []
            return [
                dict(id=i, title=t, items=json.loads(rows))
                for i, t, rows in conn.execute(
                    "SELECT id,title,items FROM dj_lists ORDER BY rowid DESC"
                )
            ]
