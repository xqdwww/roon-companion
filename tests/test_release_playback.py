from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.bridge import BrowseFailure, RoonBridge
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.lyrics_db import CompanionDB


class _NaturalDB:
    def __init__(self, rows=None):
        self.rows = rows or []

    def search_indexed_tracks(self, _query, limit=25):
        return list(self.rows)[:limit]


def _natural_bridge(db):
    bridge = object.__new__(RoonBridge)
    bridge.api = SimpleNamespace(zones={"zone": {}})
    bridge.db = db
    bridge.albums_cache = []
    bridge.resolve_zone_id = lambda _zone: "zone"
    bridge.moods = []
    bridge.play_mood = lambda _zone, scene, mode="album": (bridge.moods.append((scene, mode)) or (True, "mood"))
    bridge.play_track_in_album = lambda *_args, **_kwargs: (False, "track failure")
    bridge.play_album_by_title = lambda *_args, **_kwargs: (False, "album failure")
    return bridge


def test_natural_dj_does_not_turn_unmatched_named_requests_into_moods():
    bridge = _natural_bridge(_NaturalDB())

    ok, message = bridge.natural_dj("zone", "肖邦钢琴")
    assert not ok
    assert bridge.moods == []
    assert "未找到" in message

    ok, message = bridge.natural_dj("zone", "久石让")
    assert not ok
    assert bridge.moods == []
    assert "未找到" in message

    ok, message = bridge.natural_dj("zone", "蓝鲸作曲家钢琴")
    assert not ok
    assert bridge.moods == []
    assert "未找到" in message

    bridge = _natural_bridge(
        _NaturalDB([{"title": "钢琴", "artist": "其他艺人", "album": "Other Album"}])
    )
    ok, message = bridge.natural_dj("zone", "虚构艺人钢琴")
    assert not ok
    assert bridge.moods == []
    assert "未找到" in message

    ok, _ = bridge.natural_dj("zone", "古典钢琴")
    assert ok
    assert bridge.moods == [("classical_hall", "album")]

    ok, _ = bridge.natural_dj("zone", "来点轻松的爵士")
    assert ok
    assert bridge.moods[-1] == ("jazz_night", "album")


def test_natural_dj_keeps_selected_album_identity():
    bridge = _natural_bridge(_NaturalDB())
    bridge.albums_cache = [
        {
            "title": "Selected Album",
            "subtitle": "Selected Artist",
            "image_key": "cover-selected",
            "release_key": "rk-selected",
        }
    ]
    calls = []

    def play(*args, **kwargs):
        calls.append((args, kwargs))
        return True, "OK"

    bridge.play_album_by_title = play
    ok, _ = bridge.natural_dj("zone", "Selected Album")

    assert ok
    assert calls == [
        (
            ("zone", "Selected Album"),
            {
                "action": "Play Now",
                "artist": "Selected Artist",
                "image_key": "cover-selected",
                "release_key": "rk-selected",
            },
        )
    ]


def test_natural_dj_does_not_randomly_choose_duplicate_album_title():
    bridge = _natural_bridge(_NaturalDB())
    bridge.albums_cache = [
        {"title": "Same Album", "subtitle": "Artist", "image_key": "a"},
        {"title": "Same Album", "subtitle": "Artist", "image_key": "b"},
    ]
    calls = []
    bridge.play_album_by_title = lambda *args, **kwargs: calls.append((args, kwargs)) or (True, "OK")

    ok, message = bridge.natural_dj("zone", "Same Album")

    assert not ok
    assert "多个匹配版本" in message
    assert calls == []


def test_natural_dj_refuses_ambiguous_duplicate_track_title():
    bridge = _natural_bridge(
        _NaturalDB(
            [
                {"title": "Same Track", "artist": "Artist A", "album": "Album A"},
                {"title": "Same Track", "artist": "Artist B", "album": "Album B"},
            ]
        )
    )
    calls = []
    bridge.play_track_in_album = lambda *args, **kwargs: calls.append((args, kwargs)) or (True, "OK")

    ok, message = bridge.natural_dj("zone", "Same Track")

    assert not ok
    assert "多个匹配版本" in message
    assert calls == []


def test_start_album_radio_keeps_selected_album_identity(monkeypatch):
    bridge = object.__new__(RoonBridge)
    bridge.api = SimpleNamespace(zones={"zone": {}}, shuffle=lambda *_args: None)
    bridge.albums_cache = [
        {
            "title": "Radio Album",
            "subtitle": "Radio Artist",
            "image_key": "radio-cover",
            "release_key": "rk-radio",
        }
    ]
    bridge.album_radio = {}
    bridge.resolve_zone_id = lambda _zone: "zone"
    bridge._emit_state = lambda: None
    calls = []

    def play(*args, **kwargs):
        calls.append((args, kwargs))
        return True, "OK"

    bridge.play_album_by_title = play
    monkeypatch.setattr("roon_companion.bridge.random.choice", lambda values: values[0])
    ok, _ = bridge.start_album_radio("zone", ["ALL"], action="Queue")

    assert ok
    assert calls == [
        (
            ("zone", "Radio Album"),
            {
                "action": "Queue",
                "keep_radio": True,
                "artist": "Radio Artist",
                "image_key": "radio-cover",
                "release_key": "rk-radio",
            },
        )
    ]


def _preview_engine(tmp_path, albums, profiles):
    db = CompanionDB(str(tmp_path / "preview.db"))
    bridge = SimpleNamespace(albums_cache=albums)
    radio = SimpleNamespace(profiles=profiles)
    engine = object.__new__(CompanionFeaturesEngine)
    engine.cfg = Config(state_dir=tmp_path)
    engine.db = db
    engine.bridge = bridge
    engine.smart_radio = radio
    return engine


def test_radio_preview_reports_actual_count_and_release_identity(tmp_path):
    albums = [
        {
            "title": "Piano Nights",
            "subtitle": "Artist A",
            "image_key": "cover-a",
            "year": 1998,
            "edition": "Original",
        }
    ]
    profiles = {
        "piano_nights": {
            "key": "piano_nights",
            "roon_title": "Piano Nights",
            "artist": "Artist A",
            "genres": ["Jazz"],
            "zone": "Jazz",
            "lang": "west",
            "track_count": 2,
        }
    }
    result = _preview_engine(tmp_path, albums, profiles).preview_local_radio(mood_id="jazz_night")

    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["artist"] == "Artist A"
    assert item["image_key"] == "cover-a"
    assert item["release_key"].startswith("rk_")


def test_radio_preview_refuses_to_choose_between_release_versions(tmp_path):
    albums = [
        {"title": "Same Album", "subtitle": "Artist", "image_key": "cover-a", "edition": "Original"},
        {"title": "Same Album", "subtitle": "Artist", "image_key": "cover-b", "edition": "Remaster"},
    ]
    profiles = {
        "same_album": {
            "key": "same_album",
            "roon_title": "Same Album",
            "artist": "Artist",
            "genres": ["Jazz"],
            "zone": "Jazz",
            "lang": "west",
            "track_count": 1,
        }
    }
    item = _preview_engine(tmp_path, albums, profiles).preview_local_radio(mood_id="jazz_night")["items"][0]

    assert item["artist"] == "Artist"
    assert item["image_key"] == ""
    assert item["release_key"] == ""
    assert {x["edition"] for x in item["release_options"]} == {"Original", "Remaster"}


class _PreviewBridge:
    supports_release_versions = True

    def __init__(self):
        self.calls = []

    def state(self):
        return {"connected": True, "zones": [{"id": "zone", "zone_id": "zone", "name": "Desk"}]}

    def play_album_by_title(self, zone, album, action="Play Now", **identity):
        self.calls.append((zone, album, action, identity))
        if album == "Ambiguous":
            return False, BrowseFailure(
                "《Ambiguous》有多个匹配版本，无法唯一定位",
                [{"title": album, "subtitle": "Artist", "release_key": ""}],
            )
        if album == "Broken":
            return False, "Roon 暂时拒绝播放"
        return True, "OK"

    def close(self):
        pass


def test_radio_preview_play_preserves_identity_and_reports_partial_failure(tmp_path):
    bridge = _PreviewBridge()
    app = create_app(Config(state_dir=tmp_path), bridge)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            "/api/radio/play_preview",
            json={
                "zone_id": "zone",
                "action": "Play Now",
                "albums": [
                    {"album": "Chosen", "artist": "Artist", "image_key": "cover", "release_key": "rk-chosen"},
                    {"album": "Ambiguous", "artist": "Artist"},
                ],
            },
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["queued_count"] == 1
    assert body["requested_count"] == 2
    assert body["albums"] == ["Chosen"]
    assert body["failures"][0]["album"] == "Ambiguous"
    assert body["failures"][0]["versions"]
    assert bridge.calls == [
        ("zone", "Chosen", "Play Now", {"artist": "Artist", "image_key": "cover", "release_key": "rk-chosen"}),
        ("zone", "Ambiguous", "Queue", {"artist": "Artist"}),
    ]


def test_radio_preview_keeps_legacy_string_payload_and_queue_action(tmp_path):
    bridge = _PreviewBridge()
    app = create_app(Config(state_dir=tmp_path), bridge)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            "/api/radio/play_preview",
            json={"zone_id": "zone", "action": "Queue", "albums": ["Legacy A", "Legacy B"]},
        )

    assert response.json()["ok"] is True
    assert response.json()["queued_count"] == 2
    assert bridge.calls == [
        ("zone", "Legacy A", "Queue", {}),
        ("zone", "Legacy B", "Queue", {}),
    ]
