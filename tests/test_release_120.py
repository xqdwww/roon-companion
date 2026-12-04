from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.bridge import CompanionRoonSocket, RoonBridge
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.favorites import RADIO_FILENAME, export_filename
from roon_companion.lyrics_db import CompanionDB, norm_key
from roon_companion.radio_playlists import NATIVE_STATIONS, NativeRadioManager, publish_playlist


def seed_track(db, path, title, artist, album, zone):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    with closing(db._conn()) as con, con:
        con.execute(
            "INSERT INTO tracks_index(path,title,artist,album,norm_title,norm_artist,norm_album,genre) VALUES(?,?,?,?,?,?,?,?)",
            (str(path), title, artist, album, norm_key(title), norm_key(artist), norm_key(album), zone),
        )


def local_app(tmp_path, zones, monkeypatch):
    root = tmp_path / "library"
    state = tmp_path / "state"
    state.mkdir()
    root.mkdir()
    for zone in zones:
        (root / zone).mkdir(exist_ok=True)
    config = Config(music_root=root, music_zones=tuple(zones), state_dir=state)
    db = CompanionDB(str(state / "companion.db"), str(root), zones)
    bridge = RoonBridge(config)
    bridge.connected = True
    bridge.api = SimpleNamespace(zones={"room": {"state": "paused", "display_name": "Listening Room", "outputs": []}})
    bridge.start_scheduler = Mock()
    bridge.close = Mock()
    bridge.refresh_library_cache = Mock()
    bridge.get_playlists = Mock(return_value=[])
    bridge.get_tag_items = Mock(return_value=[])
    monkeypatch.setattr(CompanionDB, "rebuild_index_background", lambda *_, **__: None)
    return config, db, bridge, TestClient(create_app(config, bridge), base_url="http://localhost")


def playlist_tracks(path):
    marker, *tracks = path.read_text(encoding="utf-8").splitlines()
    assert marker == "#EXTM3U"
    for track in tracks:
        relative = Path(track)
        assert not relative.is_absolute() and ".." not in relative.parts
        assert (path.parent / relative).resolve().is_relative_to(path.parent.resolve())
        assert (path.parent / relative).is_file()
    assert len(tracks) == len(set(tracks))
    return set(tracks)


def test_favorites_import_export_removal_and_read_failure(tmp_path, monkeypatch):
    zones = ["Records", "Scores"]
    config, db, bridge, client = local_app(tmp_path, zones, monkeypatch)
    seed_track(db, config.music_root / "Records/Artist/Album/Song One.flac", "Song One", "Artist", "Album", "Records")
    seed_track(db, config.music_root / "Scores/Composer/Score/Theme.flac", "Theme", "Composer", "Score", "Scores")
    local = {"title": "Local Heart", "artist": "Artist", "album": "Album"}
    seed_track(db, config.music_root / "Records/Artist/Album/Local Heart.flac", *local.values(), "Records")
    assert db.toggle_favorite("Song One", "Artist", "Live Version")

    sources = {
        "Favorites": [{"title": "1. Song One", "artist": "Artist", "image_key": "art"}],
        "最爱": [{"title": "Theme", "artist": "Composer"}],
    }
    bridge.get_playlists.return_value = [{"title": title} for title in sources]
    monkeypatch.setattr(bridge, "get_playlist_tracks", lambda title, limit: sources[title])
    records = config.music_root / zones[0] / export_filename(zones[0], len(zones))
    scores = config.music_root / zones[1] / export_filename(zones[1], len(zones))
    with client:
        result = client.post("/api/favorites/sync").json()
        # Release-specific hearts do not grant Roon permission to delete or broaden that favorite.
        assert result["ok"] and result["added"] == 1 and result["roon_tracks"] == 2
        assert playlist_tracks(scores) == {"Composer/Score/Theme.flac"}
        assert client.post("/api/favorite/toggle", json=local).json()["favorited"]
        assert "Artist/Album/Local Heart.flac" in playlist_tracks(records)
        snapshot = db.get_setting("roon_fav_playlist_snapshot")
        scores_before = scores.read_bytes()
        sources["Favorites"] = []
        sources["最爱"] = None
        denied = client.post("/api/favorites/sync").json()
        assert denied["ok"] is False and denied["removed"] == denied["added"] == 0
        assert db.get_setting("roon_fav_playlist_snapshot") == snapshot and scores.read_bytes() == scores_before

        sources["最爱"] = []
        cleared = client.post("/api/favorites/layered/sync").json()
        assert cleared["ok"] and cleared["removed"] == 1 and playlist_tracks(scores) == set()
        assert db.is_favorite("Song One", "Artist", "Live Version")
        assert db.is_favorite(**local)
        assert not db.is_favorite("Theme", "Composer", "Score")
        assert bridge.get_tag_items.call_count >= 2


def test_import_snapshot_keeps_local_unheart_and_uses_exact_legacy_key(tmp_path):
    db = CompanionDB(str(tmp_path / "favorites.sqlite"))
    song = {"title": "One Song", "artist": "An Artist", "album": "Original", "image_key": ""}
    key = "onesong|anartist"
    assert db.reconcile_roon_favorites({key: song}) == (1, 0)
    assert not db.toggle_favorite(**song)
    assert db.reconcile_roon_favorites({key: song}) == (0, 0)
    assert not db.is_favorite("One Song", "An Artist", "Original")
    assert db.reconcile_roon_favorites({key: song}, force=True) == (1, 0)
    with closing(db._conn()) as con, con:
        con.execute(
            "INSERT INTO favorites(fav_key,title,artist,album,image_key,created_at) VALUES(?,?,?,?,?,?)",
            (key + "|live", "One Song", "An Artist", "Live", "", 0),
        )
    assert db.reconcile_roon_favorites({}) == (0, 1)
    assert db.is_favorite("One Song", "An Artist", "Live")
    assert not db.is_favorite("One Song", "An Artist", "Original")


def test_browse_keeps_action_list_tracks_and_propagates_missing_pages(tmp_path):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    bridge.connected = True
    song = {"title": "Play With Fire", "subtitle": "Artist", "hint": "action_list", "image_key": "art"}
    action = {"title": "Play Playlist", "hint": "action_list"}
    root = {
        "playlists": [{"title": "Favorites", "item_key": "fav"}],
        "browse": [{"title": "Library", "item_key": "library"}],
        "library": [{"title": "Tags", "item_key": "tags"}],
        "tags": [{"title": "Favorites", "item_key": "tag"}],
        "tag": [song],
        "fav": [action, song, {"title": "Queue", "hint": "action"}],
    }
    node = ""
    broken_page = False

    def browse(opts):
        nonlocal node
        node = opts.get("item_key", opts["hierarchy"])
        return {"action": "list", "list": {"count": len(root[node])}}

    def load(opts):
        offset = opts["offset"]
        if broken_page and offset and node == "fav":
            return None
        return {"items": root[node][offset:offset + 2], "list": {"count": len(root[node])}}

    bridge.api = SimpleNamespace(browse_browse=browse, browse_load=load)
    assert bridge.get_playlists()[0]["title"] == "Favorites"
    expected = [{"title": "Play With Fire", "artist": "Artist", "album": "", "image_key": "art"}]
    assert bridge.get_playlist_tracks("Favorites") == expected
    assert bridge.get_tag_items("Favorites") == expected
    broken_page = True
    assert bridge.get_playlist_tracks("Favorites") is None
    root["fav"] = []
    assert bridge.get_playlist_tracks("Favorites") == []


def test_favorites_radio_rotates_across_watched_roots_and_plays(tmp_path, monkeypatch):
    config, db, bridge, client = local_app(tmp_path, ["Records", "Scores"], monkeypatch)
    assert (NATIVE_STATIONS[0]["id"], NATIVE_STATIONS[0]["strategy"], NATIVE_STATIONS[0]["target_tracks"]) == (
        "favorites", "favorites", 60,
    )
    for zone in config.music_zones:
        for number in range(60):
            title = f"{zone} Song {number:03d}"
            seed_track(db, config.music_root / zone / "Artist" / "Album" / f"{title}.flac", title, "Artist", "Album", zone)
            assert db.toggle_favorite(title, "Artist", "Album")
    other = tmp_path / "outside.flac"
    other.touch()
    linked = config.music_root / "Records" / "Escaped.flac"
    linked.symlink_to(other)
    with closing(db._conn()) as con, con:
        con.execute("INSERT INTO tracks_index(path, title, norm_title) VALUES(?,?,?)", (str(linked), "Escaped", "escaped"))
    assert db.toggle_favorite("Escaped")

    bridge.get_playlists.return_value = [{"title": "Favorites", "subtitle": "120 tracks"}]
    bridge.get_playlist_tracks = Mock(return_value=[])
    bridge.play_playlist = Mock(return_value=(True, "Playing"))
    bridge.set_shuffle = Mock(return_value=True)
    with client:
        first = client.post("/api/native_radio/refresh").json()
        assert first["ok"] and first["stations"][0]["id"] == "favorites"
        path1 = Path(first["stations"][0]["path"])
        tracks1 = playlist_tracks(path1)
        second = client.post("/api/native_radio/refresh").json()
        assert second["ok"] and second["stations"][0]["fresh_pct"] == 100
        path2 = Path(second["stations"][0]["path"])
        assert path1 != path2 and not path1.exists()
        tracks2 = playlist_tracks(path2)
        assert len(tracks1) == len(tracks2) == 60 and not tracks1 & tracks2
        assert "Escaped.flac" not in tracks1 | tracks2
        assert len(NativeRadioManager(db, bridge).rotation_history["favorites"]) == 120

        station = client.get("/api/native_radio/status").json()["stations"][0]
        assert station["id"] == station["kind"] == "favorites" and station["track_count"] == 60
        assert station["zone"] == path2.parent.name
        bridge.get_playlists.return_value.insert(0, {"title": Path(RADIO_FILENAME).stem, "subtitle": "60 tracks"})
        play = client.post("/api/native_radio/favorites/play", json={"zone_id": "room"}).json()
        assert play["ok"] and play["playlists"] == [path2.stem]
        bridge.play_playlist.assert_called_with("room", path2.stem, action="Play Now")
        bridge.set_shuffle.assert_called_with("room", True)
        assert client.post("/api/playlists/play", json={"station_id": "favorites", "shuffle": False}).json()["ok"]
        bridge.set_shuffle.assert_called_with("room", False)
        bridge.get_playlists.return_value.pop(0)
        assert client.post("/api/playlists/play", json={"title": "红心电台", "action": "Queue"}).json()["ok"]
        bridge.play_playlist.assert_called_with("room", "Favorites", action="Queue")
        assert client.post("/api/native_radio/favorites/play", json={"zone_id": "absent"}).status_code == 409


def test_favorites_radio_two_full_rounds_in_one_root_survive_restart(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    db = CompanionDB(str(tmp_path / "app.sqlite"), str(root), ["."])
    bridge = RoonBridge(Config(state_dir=tmp_path))
    for i in range(123):
        title = f"Track {i:03d}"
        seed_track(db, root / "Artist" / "Record" / f"{title}.flac", title, "Artist", "Record", ".")
        db.toggle_favorite(title, "Artist", "Record")
    path = root / RADIO_FILENAME
    first = NativeRadioManager(db, bridge)
    assert first.generate_all_playlists()["ok"]
    round_one = playlist_tracks(path)
    second = NativeRadioManager(db, bridge)
    assert second.generate_all_playlists()["ok"]
    round_two = playlist_tracks(path)
    assert len(round_one) == len(round_two) == 60 and not round_one & round_two
    assert len(second.pick_stream_tracks("favorites")) == 60


def test_seek_position_ignores_settings_updates_and_resumes_from_frozen_anchor(tmp_path, monkeypatch):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    bridge.connected = True
    zone = {
        "display_name": "Room", "state": "playing", "seek_position": 40,
        "now_playing": {"length": 180, "seek_position": 0, "three_line": {"line1": "Song", "line3": "Album"}},
    }
    bridge.api = SimpleNamespace(zones={"room": zone}, seek=Mock(return_value=True))
    clock = SimpleNamespace(tick=0)
    monkeypatch.setattr("roon_companion.bridge.time.monotonic", lambda: clock.tick)
    monkeypatch.setattr(bridge, "_check_playback_hooks", Mock())

    def position():
        return bridge.state()["zones"][0]["now_playing"]["seek_position"]

    bridge._on_roon_state("zones_seek_changed", ["room"])
    clock.tick = 11
    bridge._on_roon_state("zones_changed", ["room"])
    assert position() == 51
    zone["state"] = "paused"
    bridge._on_roon_state("zones_changed", ["room"])
    clock.tick = 30
    assert position() == 51
    zone["state"] = "playing"
    bridge._on_roon_state("zones_changed", ["room"])
    clock.tick = 33
    assert position() == 54

    assert bridge.seek("room", 72) and position() == 72
    bridge.api.seek.return_value = False
    assert not bridge.seek("room", 15) and position() == 72
    assert bridge.state()["server_boot_id"] != RoonBridge(bridge.config).state()["server_boot_id"]


def test_seek_request_updates_state_before_response_and_offloads_transport(tmp_path, monkeypatch):
    _, _, bridge, client = local_app(tmp_path, ["."], monkeypatch)
    zone = bridge.api.zones["room"]
    zone.update(now_playing={"length": 180, "three_line": {"line1": "Song"}})
    entered = threading.Event()
    release = threading.Event()

    def seek(*args, **kwargs):
        entered.set()
        return release.wait(timeout=3)

    bridge.api.seek = seek
    with client, client.websocket_connect("/ws") as ws, ThreadPoolExecutor() as executor:
        before = ws.receive_json()["data"]
        request = executor.submit(client.post, "/api/seek", json={"zone_id": "room", "seconds": 76})
        assert entered.wait(2)
        assert client.get("/api/state").json()["zones"][0]["seek_position"] == 0
        release.set()
        assert request.result(timeout=3).json()["ok"]
        after = ws.receive_json()["data"]
        assert after["server_boot_id"] == before["server_boot_id"]
        assert after["state_seq"] > before["state_seq"] and after["zones"][0]["seek_position"] == 76


def test_replace_json_uses_unique_temps(tmp_path):
    path = tmp_path / "features.json"
    payloads = [{"index": n, "data": "example" * 800} for n in range(16)]
    start = threading.Barrier(len(payloads))

    def write(data):
        start.wait(timeout=3)
        CompanionFeaturesEngine._save_json(path, data)

    with ThreadPoolExecutor(max_workers=len(payloads)) as executor:
        list(executor.map(write, payloads))
    assert json.loads(path.read_text()) in payloads
    assert list(tmp_path.iterdir()) == [path]


def test_radio_playlist_failure_keeps_rotation_history(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    db = CompanionDB(str(tmp_path / "app.sqlite"), str(root), ["."])
    seed_track(db, root / "Track.flac", "Track", "", "", ".")
    assert db.toggle_favorite("Track")
    manager = NativeRadioManager(db, RoonBridge(Config(state_dir=tmp_path)))
    original = publish_playlist

    def blocked(*args):
        if args[2].name == RADIO_FILENAME:
            raise OSError("Could not write playlist")
        return original(*args)

    monkeypatch.setattr("roon_companion.radio_playlists.publish_playlist", blocked)
    assert manager.generate_all_playlists()["ok"] is False
    assert "favorites" not in manager.rotation_history and not (root / RADIO_FILENAME).exists()


def test_stopped_room_recovers_and_socket_logs_disconnect_once(tmp_path, monkeypatch, caplog):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    zone = {"state": "stopped", "is_play_allowed": False, "is_previous_allowed": True}
    bridge.api = SimpleNamespace(zones={"room": zone}, playback_control=Mock(return_value=True))
    monkeypatch.setattr("roon_companion.bridge.time.sleep", lambda _: None)
    assert bridge.control("room", "playpause")
    assert [call.args for call in bridge.api.playback_control.call_args_list] == [("room", "previous"), ("room", "play")]
    socket = CompanionRoonSocket("ws://invalid.test/api")
    monkeypatch.setattr(socket._socket, "run_forever", Mock(return_value=False))
    socket.run()
    assert socket.failed_state
    assert sum("Roon connection closed unexpectedly" in record.message for record in caplog.records) == 1


def test_search_endpoints_return_full_expanded_album_limits(tmp_path):
    config = Config(state_dir=tmp_path)
    bridge = RoonBridge(config)
    bridge.start_scheduler = Mock()
    bridge.albums_cache = [{"title": f"Session {i:02d}", "subtitle": "Fixture Artist"} for i in range(85)]
    profiles = {
        row["title"]: {
            "schema_version": 2, "dir": str(tmp_path / row["title"]),
            "first_seen": 1_700_000_000 + i, "roon_album": row["title"], "roon_title": row["title"],
            "artist": row["subtitle"], "image_key": "", "lossless_status": "lossless", "genres": ["Jazz"],
        }
        for i, row in enumerate(bridge.albums_cache)
    }
    (tmp_path / "album_profiles.json").write_text(json.dumps(profiles), encoding="utf-8")
    with TestClient(create_app(config, bridge), base_url="http://localhost") as client:
        recent = client.get("/api/library/recent_albums").json()["albums"]
        loaded = client.get("/api/library/recent_albums?limit=60").json()["albums"]
        assert len(recent) == 30 and len(loaded) == 60
        assert loaded[:30] == recent and loaded[0]["title"] == "Session 84"
        assert len(client.get("/api/library/omni_search?q=Session").json()["albums"]) == 80
        hits = client.post("/api/filter_bookmarks/run", json={"criteria": {"genre": "Jazz"}}).json()
        assert hits["total"] == 85 and len(hits["albums"]) == 48


def test_late_seek_ack_does_not_overwrite_latest_request(tmp_path):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    first_entered = threading.Event()
    release_first = threading.Event()

    def seek(_zone, seconds, **_kwargs):
        if seconds == 30:
            first_entered.set()
            return release_first.wait(timeout=3)
        return True

    zone = {"state": "paused", "now_playing": {"length": 180, "three_line": {"line1": "Track"}}}
    bridge.api = SimpleNamespace(zones={"room": zone}, seek=seek)
    with ThreadPoolExecutor() as executor:
        first = executor.submit(bridge.seek, "room", 30)
        assert first_entered.wait(timeout=2)
        assert bridge.seek("room", 80)
        release_first.set()
        assert first.result(timeout=2)
    assert bridge.state()["zones"][0]["seek_position"] == 80
