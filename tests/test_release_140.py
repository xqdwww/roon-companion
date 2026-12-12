"""Synthetic recordings and transport events for the 1.4 release."""

import json
import sqlite3
import wave
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import ID3, TALB, TCOM, TIT2, TPE1, USLT
from mutagen.wave import WAVE

from roon_companion.app import create_app
from roon_companion.bridge import CompanionRoonApi, CompanionRoonSocket, RoonBridge
from roon_companion.classical_guides import ClassicalGuideStore
from roon_companion.companion_features import CompanionFeaturesEngine, _composer_from_tags
from roon_companion.config import Config, load_config
from roon_companion.lyric_editing import LyricEditor
from roon_companion.lyrics_db import (
    CompanionDB,
    _index_album_differs,
    _index_title_differs,
    _title_qualifiers,
    extract_lyrics_from_file,
    norm_key,
)
from roon_companion.radio_playlists import LIVE_PAT, NativeRadioManager
from roon_companion.smart_radio import classify_radio_tracks, usable_radio_title

LIVE = "Signal (紅館現場錄音版 / Live)"
OTHER = "Signal (Acoustic)"
ARTIST = "Test Quartet"
ALBUM = "Collected Sessions"


def index(db, path, title, album=ALBUM, artist=ARTIST, zone="Library"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    with closing(db._conn()) as c, c:
        c.execute("""INSERT INTO tracks_index(path,title,artist,album,norm_title,norm_artist,norm_album,genre)
                     VALUES (?,?,?,?,?,?,?,?)""",
                  (str(path), title, artist, album, *map(norm_key, (title, artist, album)), zone))


def tag(path, title, seconds):
    audio = ID3()
    for kind, text in [(TIT2, title), (TPE1, ARTIST), (TALB, ALBUM)]:
        audio.add(kind(encoding=3, text=text))
    audio.add(USLT(encoding=3, lang="eng", text=f"[00:{seconds:02}.00]Opening\n[00:18.00]Ending"))
    audio.save(path)


@pytest.fixture
def compilation(tmp_path):
    root = tmp_path / "music"
    db = CompanionDB(str(tmp_path / "index.sqlite"), str(root))
    db.settings_getter = lambda: {"online": {"lyrics_fallback": "off"}}
    db.lyric_editor = LyricEditor(db, tmp_path, lambda: {})
    for name, title, seconds in [("first", OTHER, 2), ("second", LIVE, 9)]:
        path = root / f"{name}.mp3"
        index(db, path, title)
        tag(path, title, seconds)
    return db, root / "first.mp3", root / "second.mp3"


@pytest.mark.parametrize("specific", ["Live at Riverside", "現場", "演唱會", "Concert", "Unplugged"])
@pytest.mark.parametrize("separator", ["/", "|", "·"])
def test_live_is_redundant_only_with_specific_performance(specific, separator):
    title = f"Signal（{specific} {separator} LIVE）【2019年】[Remastered 2022]"
    assert _title_qualifiers(title) == _title_qualifiers(f"Signal [{specific}]")
    assert not _index_title_differs(title, f"Signal ({specific})")
    assert not _index_title_differs(f"Signal ({specific})", title)


@pytest.mark.parametrize("left,right,different", [
    (LIVE, "Signal (红馆现场录音版)", False), ("Ｓｏｎｇ（ＡＣＯＵＳＴＩＣ）", "Song [Acoustic]", False),
    ("Signal (Acoustic) [Live]", OTHER, True), (OTHER, "Signal [Acoustic / Live]", True),
    ("Signal (Live)", "Signal (Studio)", True), ("Signal [Version A]", "Signal [Version B]", True),
    ("Signal [Live]", "Signal (Live at the Pier)", True), ("Signal [Remix]", "Signal", True),
    ("007", LIVE, False), ("Signal [2005]", "Signal [2012 Remaster]", False),
])
def test_title_evidence(left, right, different):
    assert _index_title_differs(left, right) is different


@pytest.mark.parametrize("album,normalized,expected", [
    ("", "", False), ("", "another", True), ("單曲", "", False), ("Single", "", False),
    ("Collected", "", False), ("Collected Sessions [2022]", "", False), ("New Record", "", True),
])
def test_album_evidence(album, normalized, expected):
    assert _index_album_differs(album, normalized, ALBUM) is expected


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("misindexed", [False, True])
def test_cached_path_and_timing_belong_to_exact_recording(compilation, legacy, misindexed):
    db, other, live = compilation
    track = ("Signal [红馆现场录音版]", ARTIST, ALBUM)
    cache_key = db._lyrics_cache_key(*track)
    with closing(db._conn()) as c, c:
        if misindexed:
            c.execute("UPDATE tracks_index SET title=CASE WHEN path=? THEN ? ELSE 'Signal' END", (str(other), LIVE))
        c.execute("INSERT INTO track_lyrics_cache VALUES (?, 1, ?, ?, ?, ?, 1)", (
            "|".join(map(norm_key, track)) if legacy else cache_key, other.name,
            json.dumps([{"t": 2, "text": "Opening"}]), str(other), other.stat().st_mtime,
        ))
    missing = live.with_name("missing.mp3")
    index(db, missing, LIVE)
    missing.unlink()
    original = other.read_bytes()
    result = db.find_lyrics(*track)
    assert result["synced"] and result["lines"][0]["t"] == 9
    with closing(db._conn()) as c:
        assert c.execute("SELECT file_path FROM track_lyrics_cache WHERE cache_key=?", (cache_key,)).fetchone()[0] == str(live)
    assert db.lyric_editor._audio_path(track) == live
    edited = db.lyric_editor.timing(track, 0, result["original_hash"], 100)
    assert edited["storage_target"] == "file"
    assert "[00:09.10]" in extract_lyrics_from_file(live)
    assert other.read_bytes() == original
    assert db.find_lyrics(OTHER, ARTIST, ALBUM)["lines"][0]["t"] == 2
    assert db.lyric_editor.restore(track, 1)["lines"] == result["lines"]


def test_unqualified_index_uses_embedded_titles_and_refuses_true_duplicates(compilation):
    db, other, live = compilation
    with closing(db._conn()) as c, c:
        c.execute("UPDATE tracks_index SET title='Signal'")
    track = LIVE, ARTIST, ALBUM
    assert db.lyric_editor._audio_path(track) == live
    assert db.find_lyrics(*track)["lines"][0]["t"] == 9
    tag(other, LIVE, 5)
    assert db.lyric_editor._audio_path(track) is None


def test_missing_exact_take_never_inherits_compilation_timestamps(compilation):
    db, other, live = compilation
    live.unlink()
    assert db.lyric_editor._audio_path((LIVE, ARTIST, ALBUM)) is None
    for artist in (ARTIST, ""):
        result = db.find_lyrics(LIVE, artist, ALBUM)
        assert not result["synced"] and all(line["t"] is None for line in result["lines"])
    tag(other, "Signal", 1)
    result = db.find_lyrics(LIVE, ARTIST, ALBUM)
    assert result["lines"] and result["lines"][0]["t"] is None


@pytest.mark.parametrize("provider", ["lrclib_only", "netease_only"])
@pytest.mark.parametrize("candidate,synced", [(OTHER, None), ("Signal", False), (LIVE, True),
                                               ("Signal [红馆现场录音版]", True)])
def test_online_versions_and_untimed_fallback(tmp_path, monkeypatch, provider, candidate, synced):
    db = CompanionDB(str(tmp_path / "db.sqlite"))
    db.settings_getter = lambda: {"online": {"lyrics_fallback": provider}}
    raw = "[00:03.00]Opening\n[00:12.00]Ending"

    def response(url, **kwargs):
        if "lrclib" in url:
            payload = [{"trackName": candidate, "artistName": ARTIST, "albumName": ALBUM, "syncedLyrics": raw}]
        elif "search" in url:
            payload = {"result": {"songs": [{"id": 1, "name": candidate, "album": {"name": ALBUM},
                                              "artists": [{"name": ARTIST}]}]}}
        else:
            payload = {"lrc": {"lyric": raw}}
        return SimpleNamespace(json=lambda: payload, raise_for_status=lambda: None)

    monkeypatch.setattr("roon_companion.lyrics_db.requests.get", response)
    result = db.find_lyrics(LIVE, ARTIST, ALBUM)
    if synced is None:
        assert result["lines"] == []
    else:
        assert result["synced"] is synced and result["lines"]
        assert all((line["t"] is not None) is synced for line in result["lines"])
    if provider == "lrclib_only":
        editor = LyricEditor(db, tmp_path, lambda: {})
        candidates = editor.search((LIVE, ARTIST, ALBUM), "Signal", ARTIST, 0)["candidates"]
        assert [row["synced"] for row in candidates] == ([] if synced is None else [synced])


@pytest.mark.parametrize("empty_mount_point", [False, True])
def test_unmounted_root_is_reported_before_track_or_service_errors(tmp_path, monkeypatch, empty_mount_point):
    config = Config(music_root=tmp_path / "offline", state_dir=tmp_path / "state", music_zones=("Records",))
    if empty_mount_point:
        config.music_root.mkdir()
    client = TestClient(create_app(config), base_url="http://localhost")
    monkeypatch.setattr("roon_companion.lyric_editing.requests.get", Mock(side_effect=AssertionError))
    track = {"title": LIVE, "artist": ARTIST, "album": ALBUM}
    for response in [
        client.get("/api/lyrics/candidates", params=track),
        client.post("/api/lyrics/timing", json={**track, "offset_ms": 100, "selection_revision": 0}),
    ]:
        assert response.status_code == 503 and response.json()["error"] == "library_offline"
        assert "configured music library" in response.json()["detail"]
        assert str(tmp_path) not in response.text
    assert config.music_root.exists() is empty_mount_point
    assert not (config.music_root / "Records").exists()


def test_specs_api_resolves_version_disc_and_abstains_on_ties(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path / "state", music_root=tmp_path / "music")
    bridge = RoonBridge(config)
    client = TestClient(create_app(config, bridge), base_url="http://localhost")
    monkeypatch.setattr(CompanionFeaturesEngine, "_probe_track_file",
                        lambda self, path: {"composer": "Composer", "format": path.split("/")[-1]})
    for number, title in enumerate((OTHER, "Signal", LIVE, "Signal"), 1):
        index(bridge.db, config.music_root / f"CD {number:03d}" / f"{number}.flac", title)

    def specs(title, album=ALBUM):
        return client.get("/api/track/specs", params={"title": title, "artist": ARTIST, "album": album}).json()

    assert specs("Signal!")["found_local"] is False
    assert specs("Signal (Studio)")["found_local"] is False
    assert specs("Signal", ALBUM + " [Disc 004]")["file_specs"]["format"] == "4.flac"
    assert specs("Signal [红馆现场录音版]")["file_specs"]["format"] == "3.flac"
    assert specs(OTHER)["composer"] == "Composer"


def test_composer_tags_preserve_names_and_remove_repeats(tmp_path):
    for key in ("composer", "©wrt", "WM/Composer"):
        assert _composer_from_tags({key: [" A ", "B; A", "C/D", "E / F", "Last, First"]}) == "A, B, C/D, E, F, Last, First"
    path = tmp_path / "demo.mp3"
    tags = ID3()
    tags.add(TCOM(encoding=1, text=["A", "B", "A"]))
    tags.save(path, v2_version=3)
    assert _composer_from_tags(ID3(path)) == "A, B"


def test_guide_cards_use_same_work_and_movement_without_reissues(tmp_path):
    path = tmp_path / "guides.sqlite"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("CREATE TABLE tracks(id,base,details); CREATE TABLE aliases(key,id);")
        for key, work, movement, code in [
            ("a", "suite", "I. Opening", "same"), ("b", "suite", "I. Opening", "same"),
            ("c", "suite", "II. Closing", "other"), ("d", "quartet", "I. Opening", "other"),
            ("e", "suite", "I. Opening", "different"),
        ]:
            base = {"work": {"id": work, "title": "Suite"}, "track": {"movement": movement},
                    "sections": [{"kind": "listening", "items": [{"text": "1998"}, {"text": "Follow the opening duet."}]}]}
            details = {"performer": f"Ensemble {key}", "year": 1998, "isrc": code, "duration_sec": 121}
            conn.execute("INSERT INTO tracks VALUES(?,?,?)", (key, json.dumps(base), json.dumps(details)))
        conn.execute("INSERT INTO aliases VALUES('nas-5', 'e')")
    before = path.read_bytes()
    result = ClassicalGuideStore(path).load_active_guide_payload("a")
    assert result["sections"][0]["items"] == [{"text": "Follow the opening duet."}]
    assert result["sections"][1]["items"] == [
        {"track_id": "e", "label": "Ensemble e · 1998", "summary": "I. Opening · 2:01", "collection": "Playable"}
    ]
    assert before == path.read_bytes()


def queue_item(number, title):
    return {"queue_item_id": number, "length": 180, "three_line": {
        "line1": title, "line2": ARTIST, "line3": ALBUM,
    }}


def test_resume_and_previous_never_randomize_an_existing_playlist(tmp_path):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    items = [queue_item(i, f"Track {i}") for i in range(14)]
    zone = {"state": "playing", "now_playing": items[0], "settings": {"shuffle": True}}
    bridge.api = SimpleNamespace(zones={"room": zone}, playback_control=Mock(return_value=True), shuffle=Mock())
    bridge.radio_mgr = SimpleNamespace(playlist_signatures={"x": {
        "id": "x", "first_track": "track0", "first_album": "collectedsessions",
        "head_albums": ["collectedsessions"] * 5,
    }})
    bridge._on_queue_update("room", items)
    assert bridge.control("room", "pause")
    zone["state"] = "paused"
    bridge._on_roon_state("zones_changed", ["room"])
    assert bridge.control("room", "playpause")
    zone["state"] = "playing"
    bridge._on_roon_state("zones_changed", ["room"])
    assert bridge.control("room", "previous")
    bridge._on_queue_update("room", {"items": items})
    assert bridge.api.playback_control.call_args_list == [call("room", action) for action in ("pause", "playpause", "previous")]
    bridge.api.shuffle.assert_not_called()


def test_queue_generation_survives_removal_reappearance_and_window_shift(tmp_path):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    api = CompanionRoonApi.__new__(CompanionRoonApi)
    api._zones, api._outputs, api._state_callbacks = {"room": {"state": "paused"}}, {}, []
    callbacks = []
    api.register_queue_callback = lambda handler, zone: callbacks.append(handler)
    bridge.api = api
    api.register_state_callback(bridge._on_roon_state)
    bridge._subscribe_queues()
    callbacks[0]({"items": [queue_item(i, str(i)) for i in range(170)]})
    callbacks[0]({"changes": [{"operation": "remove", "index": 0, "count": 169},
                              {"operation": "insert", "index": 1, "items": [queue_item(170, "Final")]}]})
    assert [row["queue_item_id"] for row in bridge.queues["room"]] == [169, 170]
    api._on_state_change({"zones_removed": ["room"]})
    assert not bridge.queues
    api._on_state_change({"zones_added": [{"zone_id": "room", "state": "paused"}]})
    callbacks[0]({"items": [queue_item(100, "Stale")]})
    assert not bridge.queues
    callbacks[1]([queue_item(200, "New")])
    assert bridge.queues["room"][0]["title"] == "New"


@pytest.mark.parametrize("case,expected", [("id", True), ("consumed", True), ("duplicate", False),
                                           ("conflicting_id", False), ("failed", False)])
def test_last_queue_row_needs_transport_evidence(tmp_path, monkeypatch, case, expected):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    monkeypatch.setattr("roon_companion.bridge.time.sleep", lambda _: None)
    last = queue_item(9, "Finale")
    before = [queue_item(7, "First"), queue_item(8, "Finale" if case == "duplicate" else "Middle"), last]
    zone = {"state": "playing", "now_playing": before[0]}
    current = last.copy()
    if case in {"duplicate", "consumed"}:
        current.pop("queue_item_id")
    if case == "conflicting_id":
        current["queue_item_id"] = 7

    def send(command, payload):
        assert command.endswith("/play_from_here")
        assert payload == {"zone_or_output_id": "room", "queue_item_id": 9}
        bridge.queues["room"] = []
        return "MOO/1 COMPLETE Failed" if case == "failed" else "MOO/1 COMPLETE Success"

    bridge.api = SimpleNamespace(zones={"room": zone}, _request=send,
                                 _get_zones=lambda: {"room": dict(zone, now_playing=current)})
    bridge._on_queue_update("room", before)
    assert bridge.play_queue_item("room", 9) is expected
    assert not bridge.play_queue_item("room", 9)


def test_lights_out_is_one_configured_queue_across_all_entries(tmp_path):
    root = tmp_path / "music"
    path = tmp_path / "evening.m3u8"
    config_file = tmp_path / "settings.json"
    config_file.write_text(json.dumps({"lights_out_playlist": str(path), "state_dir": str(tmp_path),
                                       "music_root": str(root), "music_zones": ["Records", "Jazz"]}))
    config = load_config(config_file)
    bridge = RoonBridge(config)
    bridge.api = SimpleNamespace(zones={"room": {"state": "paused"}})
    bridge.play_track_in_album = Mock(return_value=(True, "OK"))
    client = TestClient(create_app(config, bridge), base_url="http://localhost")
    files = ["Jazz/open.mp3", "Records/close.mp3", "Jazz/garbled.mp3"]
    for item, title in zip(files, ["Opening", "Finale", "Track 09"]):
        index(bridge.db, root / item, title, album=title + " Suite", zone=item.split("/")[0])
    outside = tmp_path / "outside.mp3"
    index(bridge.db, outside, "Private")
    (root / "Jazz/alias.mp3").symlink_to(outside)
    path.write_text("\n".join(["#EXTM3U", *files, "../outside.mp3", str(outside), "Jazz/alias.mp3"]))
    api = "/api/native_radio/lights_out"
    status = client.get("/api/native_radio/status").json()["stations"]
    card, = [station for station in status if station["id"] == "lights_out"]
    listing = client.get(api + "/tracks").json()
    assert str(root) not in json.dumps(listing)
    assert card["track_count"] == listing["track_count"] == 2
    assert [track["title"] for track in listing["tracks"]] == ["Opening", "Finale"]
    assert NativeRadioManager(bridge.db, bridge).pick_stream_tracks("lights_out") == [str(root / f) for f in files[:2]]
    for url, body in [(api + "/play", {}), ("/api/playlists/play", {"title": card["name"]}),
                      ("/api/playlists/play", {"station_id": "lights_out", "title": "Wrong"}),
                      ("/api/quick/lights_out", {})]:
        bridge.play_track_in_album.reset_mock()
        result = client.post(url, json={"zone_id": "room", **body}).json()
        assert result["ok"] and result["queued_count"] == 2
        assert [c.args for c in bridge.play_track_in_album.call_args_list] == [
            ("room", "Opening Suite", "Opening", "Play Now"), ("room", "Finale Suite", "Finale", "Queue"),
        ]
    bridge.play_track_in_album.side_effect = [(True, "OK"), (False, "Missing")]
    result = client.post(api + "/play", json={"zone_id": "room"}).json()
    assert not result["ok"] and result["queued_count"] == 1


def test_explicit_station_resolves_exact_playlist_and_does_not_guess(tmp_path):
    config = Config(state_dir=tmp_path)
    bridge = RoonBridge(config)
    bridge.api = SimpleNamespace(zones={"room": {}}, browse_browse=Mock(return_value=True))
    bridge._load_all_browse = Mock(return_value=[{"title": "Night Shift", "item_key": "wrong"}])
    assert not bridge.play_playlist("room", "Night")[0]
    assert bridge.api.browse_browse.call_count == 1
    bridge.play_playlist = Mock(return_value=(True, "OK"))
    client = TestClient(create_app(config, bridge), base_url="http://localhost")
    stations = client.get("/api/native_radio/status").json()["stations"]
    chosen = next(row for row in stations if row["id"] == "jazz")
    result = client.post("/api/playlists/play", json={"station_id": "jazz", "title": "Other", "zone_id": "room"})
    assert result.json()["ok"]
    bridge.play_playlist.assert_called_once_with("room", chosen["name"], "Shuffle")
    assert client.post("/api/playlists/play", json={"station_id": "unknown"}).status_code == 422


def test_auto_radio_cannot_append_after_new_selection(tmp_path):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    bridge.api = SimpleNamespace(zones={"room": {}})
    bridge.play_album_by_title = Mock(return_value=(True, "OK"))
    bridge.albums_cache = [{"title": "Unrelated"}]

    def select(*args, **kwargs):
        bridge._queue_generation["room"] = 2
        return {"title": "Old suggestion"}, None

    bridge.smart_radio = SimpleNamespace(recommend_next=select)
    bridge._native_auto_continue("room", "Source", ARTIST, 1)
    bridge.play_album_by_title.assert_not_called()


def test_radio_reclassifies_stale_evidence_without_unfiltered_fallback(tmp_path):
    assert all(usable_radio_title(title) for title in ("Étude", "Déjà vu", "星·河", "404"))
    assert not any(usable_radio_title(title) for title in ("Track 02", "B - Track 07", "Ä¾Å¼", "�"))
    assert LIVE_PAT.search("春日Live!") and not LIVE_PAT.search("Studio Tour Deluxe")
    scores = {
        "one": {"artist": "Group", "album": "夜の空", "title": "Sky", "lang": "zh", "genres": ["J-Pop"]},
        "two": {"artist": "Group", "title": "Opening", "lang": "en"},
        "three": {"artist": "Pianist", "title": "Waves", "genres": ["Instrumental", "Electronic"], "is_groove": True},
    }
    classify_radio_tracks(scores, {})
    assert scores["one"]["lang"] == scores["two"]["lang"] == "ja"
    assert scores["three"]["is_non_vocal"] and not scores["three"]["is_groove"]
    root = tmp_path / "library"
    db = CompanionDB(str(tmp_path / "music.sqlite"), str(root), ["Library"])
    index(db, root / "Library/Album/demo.mp3", "Ordinary")
    manager = NativeRadioManager(db, None)
    manager.sync_roon_genres = Mock()
    generated = manager.generate_all_playlists()
    assert generated["ok"]
    for station in ("hits", "live", "chinese", "japan", "western", "groove", "deep_cuts"):
        assert not manager.pick_stream_tracks(station)

def test_album_editions_do_not_share_timing_or_edit_targets(compilation):
    db, other, live = compilation
    for path, version, time in [(other, "A", 1), (live, "B", 8)]:
        album = ALBUM + f" [Version {version}]"
        tag(path, LIVE, time)
        tags = ID3(path)
        tags.add(TALB(encoding=3, text=album))
        tags.save(path)
        with closing(db._conn()) as c, c:
            c.execute("UPDATE tracks_index SET title=?,album=? WHERE path=?", (LIVE, album, str(path)))
    for path, version, time in [(other, "A", 1), (live, "B", 8)]:
        track = LIVE, ARTIST, ALBUM + f" [Version {version}]"
        assert db.lyric_editor._audio_path(track) == path
        assert db.find_lyrics(*track)["lines"][0]["t"] == time
    assert not db.find_lyrics(LIVE, ARTIST, ALBUM)["synced"]


def test_online_cache_is_version_specific_and_yields_to_new_local_files(tmp_path, monkeypatch):
    db = CompanionDB(str(tmp_path / "lyrics.sqlite"))
    track = LIVE, ARTIST, ALBUM
    online = {"synced": True, "source": "LRCLIB", "lines": [{"t": 1, "text": "Online"}]}
    fetch = Mock(side_effect=[online, None])
    monkeypatch.setattr(db, "_fetch_online_lyrics_fallback", fetch)
    assert db.find_lyrics(*track) == db.find_lyrics(*track) == online
    fetch.assert_called_once()
    assert not db.find_lyrics(OTHER, ARTIST, ALBUM)["lines"]
    path = tmp_path / "exact.mp3"
    index(db, path, LIVE)
    tag(path, LIVE, 4)
    assert db.find_lyrics(*track)["lines"][0]["t"] == 4
    assert fetch.call_count == 2

def test_radio_uses_current_library_metadata_without_external_scores(tmp_path):
    root = tmp_path / "music"
    db = CompanionDB(str(tmp_path / "index.sqlite"), str(root), ["Library"])
    manager = NativeRadioManager(db, None)
    profiles = {}
    expected = {}
    for station, title, genre in [
        ("japan", "夜の空", "J-Pop"), ("chinese", "星河", "Mandopop"), ("groove", "Wings", "Funk"),
        ("western", "Folk Song", "Folk"), ("live", "Encore [Live]", "Instrumental"),
    ]:
        path = root / "Library" / station / "piece.flac"
        index(db, path, title, artist=station, album=station)
        profiles[str(path.parent)] = {"dir": str(path.parent), "genres": [genre]}
        expected[station] = [str(path)]
    manager._load_profiles_by_dir = Mock(return_value=profiles)
    assert manager.generate_all_playlists()["ok"]
    for station, paths in expected.items():
        assert manager.pick_stream_tracks(station) == paths
    assert not manager.pick_stream_tracks("unknown")


def test_track_specs_reads_real_composer_for_selected_album_edition(tmp_path):
    cfg = Config(state_dir=tmp_path / "state", music_root=tmp_path / "music")
    bridge = RoonBridge(cfg)
    client = TestClient(create_app(cfg, bridge), base_url="http://localhost")
    for edition in ["A", "B"]:
        path = cfg.music_root / f"{edition}.wav"
        index(bridge.db, path, LIVE, album=f"{ALBUM} [Version {edition}]")
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 800, "NONE", ""))
            audio.writeframes(bytes(1600))
        audio = WAVE(path)
        audio.add_tags()
        audio.tags.add(TCOM(encoding=3, text=[f"Writer {edition}"]))
        audio.save()
    params = {"title": LIVE, "artist": ARTIST, "album": f"{ALBUM} (Version B)"}
    result = client.get("/api/track/specs", params=params).json()
    assert result["composer"] == result["file_specs"]["composer"] == "Writer B"
    assert result["file_specs"]["sample_rate"] == 8000
    params["album"] = f"{ALBUM} (Version C)"
    assert not client.get("/api/track/specs", params=params).json()["found_local"]

def test_queue_subscription_captures_an_immediate_core_snapshot(tmp_path):
    socket = CompanionRoonSocket("ws://invalid.test/api")
    socket.connected = True
    bridge = RoonBridge(Config(state_dir=tmp_path))
    api = CompanionRoonApi.__new__(CompanionRoonApi)
    api._zones, api._outputs, api._roonsocket = {"room": {"state": "paused"}}, {}, socket
    bridge.api = api

    def immediate(data, opcode):
        header, body = data.decode().split("\n\n")
        request = header.splitlines()[1]
        if "/subscribe_queue" in header:
            assert json.loads(body)["zone_or_output_id"] == "room"
            snapshot = json.dumps({"items": [queue_item(41, "Opening")]})
            socket.on_message(f"MOO/1 CONTINUE Subscribed\n{request}\nContent-Type: application/json\n\n{snapshot}")

    with patch.object(socket._socket, "send", immediate):
        bridge._subscribe_queues()
        assert bridge.queues["room"][0]["queue_item_id"] == 41
        api._zones.clear()
        bridge._subscribe_queues()
        assert not socket._subscriptions and not bridge.queues


@pytest.mark.parametrize("change", [
    {"operation": "insert", "index": -1, "items": []}, {"operation": "remove", "index": 1, "count": 2},
    {"operation": "insert", "index": 0, "items": [None]}, {"operation": "unknown", "index": 0},
])
def test_bad_queue_delta_invalidates_old_targets_until_resubscription(tmp_path, change):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    subscriptions = []
    bridge.api = SimpleNamespace(zones={"room": {}}, register_queue_callback=lambda fn, _: subscriptions.append(fn))
    bridge._subscribe_queues()
    subscriptions[0]([queue_item(2, "Old")])
    subscriptions[0]({"changes": [change]})
    assert not bridge.queues and not bridge.play_queue_item("room", 2)
    bridge._on_roon_state("zones_changed", ["room"])
    subscriptions[1]([queue_item(5, "New")])
    subscriptions[0]([queue_item(2, "Stale")])
    assert bridge.queues["room"][0]["queue_item_id"] == 5
