from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import ID3, TIT2, USLT

from roon_companion.app import create_app
from roon_companion.bridge import BrowseFailure, RoonBridge
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.lyrics_db import norm_key


def _bridge(config: Config) -> RoonBridge:
    bridge = RoonBridge(config)
    output = {
        "output_id": "synthetic-output",
        "display_name": "Synthetic Output",
        "volume": {"type": "number", "value": 50, "min": 0, "max": 100, "step": 1},
    }
    bridge.api = SimpleNamespace(
        zones={
            "synthetic-zone": {
                "display_name": "Synthetic Zone",
                "state": "paused",
                "outputs": [output],
            }
        },
        outputs={"synthetic-output": output},
        stop=lambda: None,
    )
    bridge.start_scheduler = lambda: None
    return bridge


def _index_track(db, path: Path, *, album: str, title: str = "Synthetic Track") -> None:
    values = (title, "Synthetic Artist", album)
    with db._lock, db._conn() as conn:
        conn.execute(
            """INSERT INTO tracks_index
               (path,title,artist,album,norm_title,norm_artist,norm_album,duration_sec,genre)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (str(path), *values, *map(norm_key, values), 180, "Classical"),
        )


def _tagged_mp3(path: Path) -> bytes:
    path.write_bytes(b"synthetic audio payload")
    tag = ID3()
    tag.add(TIT2(encoding=3, text="Synthetic Song"))
    tag.add(USLT(encoding=3, lang="eng", text="[00:05.00]First line\n[00:10.00]Second line"))
    tag.save(path)
    return path.read_bytes()


@pytest.mark.parametrize("use_symlink", [False, True])
def test_lyric_timing_keeps_outside_audio_untouched(tmp_path, monkeypatch, use_symlink):
    music = tmp_path / "library"
    music.mkdir()
    outside = tmp_path / "protected.mp3"
    original = _tagged_mp3(outside)
    indexed = outside
    if use_symlink:
        indexed = music / "linked.mp3"
        indexed.symlink_to(outside)

    config = Config(state_dir=tmp_path / "state", music_root=music)
    bridge = _bridge(config)
    app = create_app(config, bridge)
    bridge.db.rebuild_index_background = lambda **_: None
    identity = {"title": "Synthetic Song", "artist": "Synthetic Artist", "album": "Synthetic Album"}
    _index_track(bridge.db, indexed, album=identity["album"], title=identity["title"])
    monkeypatch.setattr(bridge.db, "_fetch_online_lyrics_fallback", lambda *_: None)
    monkeypatch.setattr("roon_companion.lyric_editing.requests.get", lambda *_a, **_kw: SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: [{"trackName": identity["title"], "artistName": identity["artist"],
                       "duration": 180, "syncedLyrics": "[00:05.00]First line\n[00:10.00]Second line"}],
    ))
    with TestClient(app, base_url="http://localhost") as client:
        candidates = client.get("/api/lyrics/candidates", params={**identity, "duration": 180}).json()
        assert candidates["storage_target"] == "companion"
        [candidate] = candidates["candidates"]
        preview = client.get("/api/lyrics/preview", params={"candidate": candidate["id"]}).json()
        correction = {**identity, "selection_revision": 0, "candidate": candidate["id"],
                      "preview_hash": preview["preview_hash"]}
        assert client.post("/api/lyrics/correct", json={**correction, "expected_storage": "file"}).status_code == 409
        current = client.post("/api/lyrics/correct", json={**correction, "expected_storage": "companion"}).json()
        response = client.post(
            "/api/lyrics/timing",
            json={
                **identity, "selection_revision": 1,
                "original_hash": current["original_hash"], "offset_ms": 100,
            },
        )
        assert response.status_code == 200
        assert response.json()["storage_target"] == "companion"
        assert response.json()["lines"][0]["t"] == 5.1
    assert outside.read_bytes() == original
    assert not (config.state_dir / "file_transactions").exists()


def test_readonly_guard_blocks_settings_and_lyric_writes(tmp_path):
    music = tmp_path / "library"
    music.mkdir()
    config = Config(
        state_dir=tmp_path / "state", music_root=music, settings_readonly=True
    )
    bridge = _bridge(config)
    app = create_app(config, bridge)
    bridge.db.rebuild_index_background = lambda **_: None

    with TestClient(app, base_url="http://localhost") as client:
        settings = client.get("/api/settings")
        assert settings.status_code == 200
        assert settings.json()["meta"]["readonly"] is True
        update = client.patch("/api/settings", json={"playback": {"max_volume": 20}})
        assert update.status_code == 403
        reset = client.post("/api/settings/reset")
        assert reset.status_code == 403
        identity = {"title": "Synthetic Song", "selection_revision": 0}
        for action, fields in (
            ("timing", {"offset_ms": 100}),
            ("correct", {"candidate": "synthetic", "preview_hash": "0" * 64}),
            ("assist", {}),
            ("restore", {}),
        ):
            lyric = client.post(f"/api/lyrics/{action}", json={**identity, **fields})
            assert lyric.status_code == 403
            assert "disabled" in lyric.json()["detail"]


def test_lossless_filter_bookmark_api_excludes_lossy_and_unknown(tmp_path):
    music = tmp_path / "library"
    music.mkdir()
    paths = {}
    for album, extension in (("Lossless Album", ".flac"), ("Lossy Album", ".mp3"), ("Unknown Album", ".ogg")):
        album_dir = music / album
        album_dir.mkdir()
        media = album_dir / ("track" + extension)
        media.write_bytes(b"synthetic payload")
        paths[album] = media

    config = Config(state_dir=tmp_path / "state", music_root=music)
    bridge = _bridge(config)
    app = create_app(config, bridge)
    bridge.db.rebuild_index_background = lambda **_: None
    for album, media in paths.items():
        _index_track(bridge.db, media, album=album)

    with TestClient(app, base_url="http://localhost") as client:
        saved = client.post(
            "/api/filter_bookmarks",
            json={"name": "Synthetic lossless", "criteria": {"lossless_only": True}},
        )
        assert saved.status_code == 200
        assert saved.json()["item"]["criteria"]["lossless_only"] is True

        listed = client.get("/api/filter_bookmarks")
        assert any(item["name"] == "Synthetic lossless" for item in listed.json()["items"])
        result = client.post(
            "/api/filter_bookmarks/run", json={"criteria": {"lossless_only": True}}
        )
        assert result.status_code == 200
        assert [item["album"] for item in result.json()["albums"]] == ["Lossless Album"]


def test_radio_play_preview_validates_payload_and_reports_release_failures(tmp_path):
    config = Config(state_dir=tmp_path / "state")
    bridge = _bridge(config)
    app = create_app(config, bridge)
    bridge.db.rebuild_index_background = lambda **_: None

    with TestClient(app, base_url="http://localhost") as client:
        invalid_payloads = (
            ({"zone_id": "missing-zone", "albums": ["x"]}, 409),
            ({"zone_id": "synthetic-zone", "albums": []}, 422),
            ({"zone_id": "synthetic-zone", "albums": ["x"] * 6}, 422),
            ({"zone_id": "synthetic-zone", "albums": [{}]}, 422),
            ({"zone_id": "synthetic-zone", "albums": [1]}, 422),
            ({"zone_id": "synthetic-zone", "albums": ["x"], "mode": "Replace"}, 422),
        )
        for payload, expected_status in invalid_payloads:
            response = client.post("/api/radio/play_preview", json=payload)
            assert response.status_code == expected_status

        bridge.validate_radio_preview = lambda *_args: [
            {
                "album": "Missing Release",
                "message": "release unavailable",
                "versions": [{"title": "Missing Release", "release_key": "rk-other"}],
            }
        ]
        blocked = client.post(
            "/api/radio/play_preview",
            json={
                "zone_id": "synthetic-zone",
                "albums": [{"album": "Missing Release", "artist": "Synthetic Artist"}],
                "mode": "Queue",
            },
        )
        assert blocked.status_code == 200
        blocked_body = blocked.json()
        assert blocked_body["ok"] is False
        assert blocked_body["requested_count"] == 1
        assert blocked_body["failed"][0]["message"] == "release unavailable"
        assert blocked_body["failed"][0]["versions"][0]["release_key"] == "rk-other"

        bridge.validate_radio_preview = lambda *_args: []
        outcomes = iter(
            [
                (True, "OK"),
                (
                    False,
                    BrowseFailure(
                        "ambiguous release",
                        versions=[{"title": "Ambiguous Release", "release_key": "rk-choice"}],
                    ),
                ),
            ]
        )
        calls = []

        def play(*args, **kwargs):
            calls.append((args, kwargs))
            return next(outcomes)

        bridge.play_album_by_title = play
        partial = client.post(
            "/api/radio/play_preview",
            json={
                "zone_id": "synthetic-zone",
                "albums": [
                    {"album": "Playable Release", "artist": "Synthetic Artist", "release_key": "rk-play"},
                    {"album": "Ambiguous Release", "artist": "Synthetic Artist", "release_key": "rk-choice"},
                ],
                "mode": "Queue",
            },
        )
        assert partial.status_code == 200
        partial_body = partial.json()
        assert partial_body["ok"] is False
        assert partial_body["albums"] == ["Playable Release"]
        assert partial_body["failed"][0]["versions"][0]["release_key"] == "rk-choice"
        assert "Ambiguous Release" in partial_body["message"]
        assert calls[0][1]["release_key"] == "rk-play"


def test_booklet_uses_rfc5987_utf8_filename_header(tmp_path, monkeypatch):
    config = Config(state_dir=tmp_path / "state", music_root=tmp_path / "library")
    config.music_root.mkdir()
    bridge = _bridge(config)
    booklet = tmp_path / "library" / "synthetic.pdf"
    booklet.write_bytes(b"%PDF-synthetic")
    monkeypatch.setattr(
        CompanionFeaturesEngine,
        "resolve_booklet_file",
        lambda *_args: (booklet, "application/pdf", '曲目册 "版".pdf'),
    )
    app = create_app(config, bridge)
    bridge.db.rebuild_index_background = lambda **_: None

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get("/api/booklet/synthetic-token")
        assert response.status_code == 200
        assert response.content == b"%PDF-synthetic"
        assert response.headers["content-disposition"] == (
            "inline; filename*=UTF-8''%E6%9B%B2%E7%9B%AE%E5%86%8C%20%22%E7%89%88%22.pdf"
        )
        assert 'filename="' not in response.headers["content-disposition"]
