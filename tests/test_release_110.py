from __future__ import annotations

import errno
import json
import secrets
import stat
import time
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import ID3, TIT2, USLT

from roon_companion import file_transactions
from roon_companion.app import create_app
from roon_companion.bridge import CompanionRoonSocket, RoonBridge
from roon_companion.classical_search import _movement_score, parse_classical_query
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.lyrics_db import CompanionDB, extract_lyrics_from_file, norm_key
from roon_companion.recording import match_display_track
from roon_companion.smart_radio import SmartRadioEngine


def indexed_track(db, file, title="Example Song", artist="Example Artist", album="Example Album", seconds=180):
    values = (title, artist, album)
    with db._lock, db._conn() as conn:
        conn.execute(
            """INSERT INTO tracks_index
               (path,title,artist,album,norm_title,norm_artist,norm_album,duration_sec,genre)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (str(file), *values, *map(norm_key, values), seconds, "Classical"),
        )


def fake_player(config):
    bridge = RoonBridge(config)
    requests = []
    speakers = {}
    for tag, state in (("a", "playing"), ("b", "paused")):
        speaker = {
            "output_id": "out-" + tag, "display_name": "Output " + tag,
            "volume": {"type": "number", "value": 50, "min": 0, "max": 100, "step": 1},
        }
        speakers[tag] = {"display_name": "Room " + tag, "state": state, "outputs": [speaker]}
    bridge.api = SimpleNamespace(
        zones=speakers,
        outputs={"out-" + tag: zone["outputs"][0] for tag, zone in speakers.items()},
        change_volume_raw=lambda output, value, **_: requests.append((output, value)) or True,
        playback_control=lambda zone, action: requests.append((zone, action)) or True,
        stop=lambda: None,
    )
    bridge.start_scheduler = lambda: None
    return bridge, requests


def test_transport_caps_volume_and_never_redirects_dead_rooms(tmp_path):
    config = Config(state_dir=tmp_path, default_zone="Room b")
    bridge, calls = fake_player(config)
    with TestClient(create_app(config, bridge), base_url="http://localhost") as client:
        assert client.patch("/api/settings", json={"playback": {"max_volume": 30}}).status_code == 200
        for path, payload in (
            ("/api/control", {"action": "play", "zone_id": "missing"}),
            ("/api/volume", {"output_id": "missing", "value": 45}),
            ("/api/mute", {"output_id": "missing"}),
            ("/api/transfer", {"from_zone": "a", "to_zone": "missing"}),
        ):
            response = client.post(path, json=payload)
            assert response.status_code == 409
            assert response.json()["detail"] == "zone_unavailable"
        assert client.post("/api/quick/vol/up?zone=missing").status_code == 409
        assert not calls
        assert client.post("/api/control", json={"action": "play"}).json()["ok"]
        assert calls[-1] == ("b", "play")
        assert client.post("/api/volume", json={"value": 42, "output_id": "out-a"}).json()["volume"] == 30
        assert client.post("/api/volume", json={
            "value": 8, "output_id": "out-a", "method": "relative",
        }).json()["volume"] == 30
        assert client.get("/api/state").json()["zones"][0]["outputs"][0]["max_guard"] == 30
        with client.websocket_connect("/ws") as ws:
            snapshot = ws.receive_json()["data"]
            first_poll = client.get("/api/state").json()["state_seq"]
            second_poll = client.get("/api/state").json()["state_seq"]
            bridge._emit_state()
            broadcast = ws.receive_json()["data"]["state_seq"]
            assert snapshot["state_seq"] < first_poll < second_poll < broadcast


def test_global_volume_cap_applies_on_native_callback_and_sleep_restore(tmp_path, monkeypatch):
    bridge, calls = fake_player(Config(state_dir=tmp_path))
    bridge.connected = True
    bridge.api.outputs["out-a"]["volume"]["value"] = 70
    bridge.api.outputs["out-b"]["volume"]["value"] = 10
    corrected = Event()

    def change_volume(output_id, value, **kwargs):
        calls.append((output_id, value))
        bridge.api.outputs[output_id]["volume"]["value"] = value
        corrected.set()
        return True

    bridge.api.change_volume_raw = change_volume
    with TestClient(create_app(bridge.config, bridge), base_url="http://localhost") as client:
        assert client.patch("/api/settings", json={"playback": {"max_volume": 30}}).status_code == 200
        bridge._on_roon_state("zones_seek_changed", ["a"])
        assert corrected.wait(3)
        assert calls == [("out-a", 30)]

        bridge.api.outputs["out-a"]["volume"]["value"] = 8
        assert bridge.set_sleep_timer("a", "countdown", 1)
        bridge.sleep_timers["a"].update(end_ts=0, orig_vol=70, orig_output_id="out-a")
        monkeypatch.setattr(bridge._stop_ev, "wait", lambda _: bridge._stop_ev.set())
        with monkeypatch.context() as patch:
            patch.setattr("roon_companion.bridge.time.sleep", lambda _: None)
            bridge._scheduler_loop()
        assert calls[-2:] == [("a", "pause"), ("out-a", 30)]
        assert "a" not in bridge.sleep_timers


def test_play_time_excludes_pause_and_keeps_release(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path)
    bridge, _ = fake_player(config)
    db = bridge.db = CompanionDB(str(tmp_path / "history.sqlite"))
    clock = iter([0, 1, 61, 97, 102])
    real_monotonic = time.monotonic
    monkeypatch.setattr("roon_companion.bridge.time.monotonic", lambda: next(clock))
    zone = bridge.api.zones["a"]
    native = {"length": 120, "image_key": "cover-example"}
    bridge.albums_cache = [{"title":"Album", "subtitle":"Album Artist", "image_key":"cover-example"}]
    recording = ("Track", "Track Artist", "Album", "cover-example")
    bridge._track_play_time("a", zone, recording, native)
    zone["state"] = "paused"
    bridge._track_play_time("a", zone, recording, native)
    zone["state"] = "playing"
    bridge._track_play_time("a", zone, recording, native)
    assert not db.get_stats()["recent"]
    bridge._track_play_time("a", zone, recording, native)
    zone["state"] = "paused"
    bridge._track_play_time("a", zone, recording, native)
    monkeypatch.setattr("roon_companion.bridge.time.monotonic", real_monotonic)
    row = db.get_stats()["recent"][0]
    assert row["listened_sec"] == 42
    assert row["duration"] == 120
    assert row["album_artist"] == "Album Artist" and row["release_key"] and row["play_track"] == "Track"


def test_websocket_disconnect_ignores_empty_and_socket_frames(monkeypatch):
    received = []
    monkeypatch.setattr(
        "roon_companion.bridge.RoonApiWebSocket.on_message",
        lambda self, socket, frame: received.append(frame),
    )
    adapter = object.__new__(CompanionRoonSocket)
    adapter.on_message(object(), None)
    adapter.on_message(object(), b"")
    adapter.on_message(object(), "session-frame")
    assert received == [b"session-frame"]


@pytest.mark.parametrize("unsupported", [errno.EISDIR, errno.ENOTSUP])
def test_playlist_durability_smb_fallback_and_jail(tmp_path, monkeypatch, unsupported):
    root = tmp_path / "library"
    root.mkdir()
    music_file = root / "list.m3u8"
    music_file.write_bytes(b"old")
    local_temp = tmp_path / "local"
    local_temp.mkdir()
    actual_flock = file_transactions.fcntl.flock
    failed = []

    def flock(fd, mode):
        if stat.S_ISDIR(file_transactions.os.fstat(fd).st_mode):
            failed.append(mode)
            raise OSError(unsupported, "SMB")
        return actual_flock(fd, mode)

    monkeypatch.setattr(file_transactions.tempfile, "gettempdir", lambda: str(local_temp))
    monkeypatch.setattr(file_transactions.fcntl, "flock", flock)
    operation = file_transactions.edit_library_file(
        root, tmp_path, music_file, lambda f: (f.truncate(0), f.write(b"new")),
    )
    assert music_file.read_bytes() == b"new" and failed
    assert len(list(local_temp.glob("*/*.lock"))) == 1
    assert (tmp_path / "file_transactions" / operation / "original").read_bytes() == b"old"
    file_transactions.restore_library_file(root, tmp_path, music_file, operation)
    assert music_file.read_bytes() == b"old"
    outside = tmp_path / "outside"
    outside.write_bytes(b"protected")
    (root / "link").symlink_to(outside)
    with pytest.raises(ValueError, match="symbolic"):
        file_transactions.edit_library_file(root, tmp_path, root / "link", lambda f: f.write(b"fail"))
    with pytest.raises(ValueError):
        file_transactions.edit_library_file(root, tmp_path, outside, lambda f: f.write(b"fail"))
    monkeypatch.setattr(file_transactions, "atomic_json", lambda *_: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        file_transactions.edit_library_file(root, tmp_path, music_file, lambda f: f.write(b"fail"))
    assert music_file.read_bytes() == b"old"
    assert outside.read_bytes() == b"protected"
    assert not list(root.glob(".roon-edit-*"))


def test_lyric_candidate_timing_translation_and_restore(tmp_path, monkeypatch):
    music = tmp_path / "library"
    music.mkdir()
    media = music / "example.mp3"
    media.write_bytes(b"synthetic audio payload")
    tag = ID3()
    tag.add(TIT2(encoding=3, text="Example Song"))
    tag.add(USLT(encoding=3, lang="eng", text="[00:05.00]Here we go\\n[00:10.00]Across the water".replace("\\n", "\n")))
    tag.save(media)
    original = media.read_bytes()
    config = Config(state_dir=tmp_path, music_root=music)
    bridge, _ = fake_player(config)
    app = create_app(config, bridge)
    identity = {"title": "Example Song", "artist": "Example Artist", "album": "Example Album"}
    indexed_track(bridge.db, media)
    monkeypatch.setattr(bridge.db, "rebuild_index_background", lambda **_: None)
    monkeypatch.setattr(bridge.db.lyric_editor, "ai_settings", lambda: {"enabled": True})
    monkeypatch.setattr("roon_companion.lyric_editing.call_ai", lambda *_a, **_kw: {
        "ok": True, "text": json.dumps({"0":"我们出发", "1":"越过水面"}),
    })
    monkeypatch.setattr("roon_companion.lyric_editing.requests.get", lambda *_a, **_kw: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: [
            {"trackName": identity["title"], "artistName": identity["artist"], "duration":180,
             "syncedLyrics":"[00:06.00]Here we go\n[00:11.00]Across the water"},
            {"trackName": identity["title"], "artistName":"Different Artist", "duration":180,
             "syncedLyrics":"[00:06.00]Ignore this"},
        ],
    ))
    with TestClient(app, base_url="http://localhost") as client:
        initial = client.get("/api/lyrics", params=identity).json()
        assert initial["lines"][0]["t"] == 5.0
        candidates = client.get("/api/lyrics/candidates", params={**identity, "duration": 180}).json()
        [candidate] = candidates["candidates"]
        preview = client.get("/api/lyrics/preview", params={"candidate": candidate["id"]}).json()
        payload = {**identity, "selection_revision": 0, "candidate": candidate["id"],
                   "preview_hash": preview["preview_hash"]}
        adopted = client.post("/api/lyrics/correct", json=payload).json()
        assert adopted["storage_target"] == "file"
        assert "[00:06.00]" in extract_lyrics_from_file(str(media))
        assert ID3(media)["TIT2"].text == ["Example Song"]
        assert client.post("/api/lyrics/correct", json=payload).status_code == 409
        tuned = client.post("/api/lyrics/timing", json={
            **identity, "selection_revision": 1, "original_hash": adopted["original_hash"], "offset_ms":100,
        }).json()
        assert tuned["lines"][0]["t"] == 6.1
        assert "[00:06.10]" in extract_lyrics_from_file(str(media))
        translated = client.post("/api/lyrics/assist", json={
            **identity, "selection_revision": 2, "original_hash": tuned["original_hash"],
        }).json()
        assert translated["lines"][0]["trans"] == "我们出发"
        assert client.get("/api/lyrics", params=identity).json()["lines"] == translated["lines"]
        restored = client.post("/api/lyrics/restore", json={**identity, "selection_revision":3}).json()
        assert restored["lines"] == initial["lines"]
        assert media.read_bytes() == original


def test_verified_legacy_lyric_cache_migrates_and_mismatch_is_purged(tmp_path, monkeypatch):
    db = CompanionDB(str(tmp_path / "lyrics.sqlite"))
    media = tmp_path / "example.mp3"
    media.write_text("fixture")
    indexed_track(db, media, title="Correct Track")
    good = [{"t": 5.0, "text": "Original"}]
    for title in ("Correct Track", "Wrong Track"):
        key = "|".join(map(norm_key, (title, "Example Artist", "Example Album")))
        with db._lock, db._conn() as conn:
            conn.execute("INSERT INTO track_lyrics_cache VALUES (?, 1, ?, ?, ?, ?, 1)",
                         (key, media.name, json.dumps(good), str(media), media.stat().st_mtime))
    monkeypatch.setattr("roon_companion.lyrics_db.extract_lyrics_from_file", lambda _: "[00:05.00]Original")
    monkeypatch.setattr(db, "_fetch_online_lyrics_fallback", lambda *_: None)
    assert db.find_lyrics("Correct Track", "Example Artist", "Example Album")["lines"] == good
    db.find_lyrics("Wrong Track", "Example Artist", "Example Album")
    with db._lock, db._conn() as conn:
        assert all(row[0].startswith("[") for row in conn.execute("SELECT cache_key FROM track_lyrics_cache"))


def test_strict_lossless_filter_rebuilds_legacy_profiles(tmp_path):
    db = CompanionDB(str(tmp_path / "catalogue.sqlite"))
    for title, ext in (("Lossless", "flac"), ("Lossy", "mp3"), ("Unknown", "ogg")):
        indexed_track(db, tmp_path / title / ("song." + ext), album=title)
    (tmp_path / "album_profiles.json").write_text(json.dumps({"old": {"roon_title": "Old"}}))
    bridge = SimpleNamespace(albums_cache=[])
    radio = SmartRadioEngine(db, bridge, None, music_root=str(tmp_path), state_dir=str(tmp_path))
    assert radio.needs_profile_refresh
    features = CompanionFeaturesEngine(Config(music_root=tmp_path, state_dir=tmp_path), db, bridge, radio, None)
    response = features.run_filter_bookmark({"lossless_only": True})
    assert [album["album"] for album in response["albums"]] == ["Lossless"]
    assert not radio.needs_profile_refresh
    assert {profile["lossless_status"] for profile in radio.profiles.values()} == {"lossless", "lossy", "unknown"}


def test_booklet_rfc5987_and_bookmarks(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path)
    bridge, _ = fake_player(config)
    booklet = tmp_path / "随碟册 «版» .pdf"
    booklet.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(CompanionFeaturesEngine, "resolve_booklet_file",
                        lambda *_: (booklet, "application/pdf", '随碟册 "版".pdf'))
    app = create_app(config, bridge)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.get("/api/booklet/example")
        assert response.content == b"%PDF-1.4"
        header = response.headers["content-disposition"]
        assert header.startswith("inline; filename*=UTF-8''%E9")
        assert "%22" in header and '"' not in header
        item = client.post("/api/bookmarks", json={"title":"Example Song", "position_sec":20}).json()["item"]
        assert client.get("/api/bookmarks").json()["items"][0] == item
        assert client.post(f"/api/bookmarks/{item['id']}/resume", json={"zone_id":"gone"}).status_code == 409
        assert client.delete(f"/api/bookmarks/{item['id']}").json()["items"] == []


def test_vinyl_numbering_truncated_titles_and_classical_act():
    assert match_display_track("A3. Song…", [{"title":"3. Song Before Dawn"}])["title"] == "3. Song Before Dawn"
    assert match_display_track("02. 81", [{"title":"2. 81"}])
    assert match_display_track("A3. Song…", [{"title":"3. Song A"}, {"title":"3. Song B"}]) is None
    for query in ("卡门 第三幕 间奏曲", "Carmen Entr'acte III"):
        movement = parse_classical_query(query)["movement"]
        assert _movement_score(movement, "Entr’acte III", "Carmen") == 110
        assert _movement_score(movement, "Entr’acte II", "Carmen") == 0


def test_radio_preview_preflight_and_failed_first_play_have_no_queue_side_effects(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path)
    player, _ = fake_player(config)
    modes = []

    def validate(zone, requested, mode):
        modes.append((zone, mode, requested))
        return [{"album":"Unavailable", "message":"Unavailable"}] if len(modes) == 1 else []

    actions = []

    def play(zone, album, action, **identity):
        actions.append((zone, album, action, identity))
        return False, "The player refused to start"

    monkeypatch.setattr(player, "validate_radio_preview", validate)
    monkeypatch.setattr(player, "play_album_by_title", play)
    request = {
        "zone_id":"a", "mode":"Play Now",
        "albums":[{"album":"Chosen", "album_artist":"Release Artist", "image_key":"cover"},
                  {"album":"Unavailable", "release_key":"edition-key"}],
    }
    with TestClient(create_app(config, player), base_url="http://localhost") as client:
        result = client.post("/api/radio/play_preview", json=request).json()
        assert not result["started"] and result["queued_count"] == 0
        assert not actions and result["failed"][0]["album"] == "Unavailable"
        result = client.post("/api/radio/play_preview", json=request).json()
        assert not result["ok"] and not result["started"] and result["queued_count"] == 0
        assert len(result["failed"]) == 2
        assert actions == [("a", "Chosen", "Play Now", {"artist":"Release Artist", "image_key":"cover"})]


def test_lyric_write_readonly_and_bearer_guards(tmp_path):
    settings = Config(state_dir=tmp_path, settings_readonly=True, access_token=secrets.token_urlsafe(24))
    bridge, _ = fake_player(settings)
    with TestClient(create_app(settings, bridge), base_url="http://localhost") as client:
        data = {"title":"Example Song", "selection_revision":0, "offset_ms":100}
        assert client.post("/api/lyrics/timing", json=data).status_code == 401
        assert client.post("/api/lyrics/timing", json=data, params={"token":settings.access_token}).status_code == 401
        assert client.post("/api/lyrics/timing", json=data,
                           headers={"Authorization":"Bearer " + settings.access_token}).status_code == 403
