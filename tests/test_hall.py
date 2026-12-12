import json
import secrets
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.bridge import RoonBridge
from roon_companion.config import Config
from roon_companion.hall import (
    _HallUserState,
    _normalize_chinese_act,
    _parse_catalogue,
    create_hall_router,
)


def _write_catalogue(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "albums": [
                    {
                        "id": "album-1",
                        "title": "A <safe> title",
                        "artist": "Synthetic Artist",
                        "genre": "Classical",
                        "year": 2020,
                        "tracks": [
                            {"title": "Opening", "duration_seconds": 123},
                        ],
                        "private_note": "must not be public",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _client_for(path: Path, calls: list[tuple[str, str]]) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_hall_router(
            path,
            lambda album_id, zone_id: calls.append((album_id, zone_id)) or True,
        )
    )
    return TestClient(app)


def test_catalogue_route_returns_only_validated_public_fields(tmp_path: Path) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    _write_catalogue(catalogue_path)

    with _client_for(catalogue_path, []) as client:
        response = client.get("/hall-app/api/catalogue")

    assert response.status_code == 200
    assert response.json() == {
        "albums": [
            {
                "id": "album-1",
                "title": "A <safe> title",
                "artist": "Synthetic Artist",
                "genre": "Classical",
                "year": 2020,
                "tracks": [{"title": "Opening", "duration_seconds": 123}],
            }
        ]
    }


def test_play_route_accepts_known_album_and_rejects_unknown_album(
    tmp_path: Path,
) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    _write_catalogue(catalogue_path)
    calls: list[tuple[str, str]] = []

    with _client_for(catalogue_path, calls) as client:
        known = client.post(
            "/hall-app/api/play",
            json={"album_id": "album-1", "zone_id": "living-room"},
        )
        unknown = client.post(
            "/hall-app/api/play",
            json={"album_id": "not-loaded", "zone_id": "living-room"},
        )
        missing = client.post("/hall-app/api/play", json={"album_id": "album-1"})

    assert known.status_code == 200
    assert known.json() == {"ok": True}
    assert unknown.status_code == 404
    assert missing.status_code == 422
    assert calls == [("album-1", "living-room")]


def test_missing_invalid_and_symlink_catalogues_fail_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    calls: list[tuple[str, str]] = []
    with _client_for(missing, calls) as client:
        assert client.get("/hall-app/api/catalogue").json() == {"albums": []}

    invalid = tmp_path / "invalid.json"
    invalid.write_text('{"albums": [{"id": "bad"}]}', encoding="utf-8")
    with _client_for(invalid, calls) as client:
        assert client.get("/hall-app/api/catalogue").json() == {"albums": []}

    target = tmp_path / "target.json"
    _write_catalogue(target)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with _client_for(link, calls) as client:
        assert client.get("/hall-app/api/catalogue").json() == {"albums": []}


def test_index_is_static_and_uses_text_content_for_catalogue_values(
    tmp_path: Path,
) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    _write_catalogue(catalogue_path)

    with _client_for(catalogue_path, []) as client:
        response = client.get("/hall-app/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "textContent" in response.text
    assert "innerHTML" not in response.text
    assert "A <safe> title" not in response.text
    assert 'sessionStorage.getItem("roonCompanionToken")' in response.text
    assert 'sessionStorage.getItem("roonCompanionZone")' in response.text
    assert '"Bearer " + token' in response.text
    assert (
        'headers: authenticatedHeaders({ "Content-Type": "application/json" })'
        in response.text
    )
    assert (
        'headers: authenticatedHeaders({ "Accept": "application/json" })'
        in response.text
    )
    assert 'value="default"' not in response.text


def test_classical_guide_integration_is_opt_in_and_rejects_unknown_albums(
    tmp_path: Path,
) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    _write_catalogue(catalogue_path)

    standalone = FastAPI()
    standalone.include_router(
        create_hall_router(catalogue_path, lambda _album_id, _zone_id: True)
    )
    with TestClient(standalone) as client:
        standalone_html = client.get("/hall-app/").text
        assert "/static/active-guide.js" not in standalone_html
        assert "./api/classical-guide?" not in standalone_html
        assert client.get("/hall-app/api/classical-guide", params={"album_id": "album-1"}).status_code == 404

    callback_ids: list[str] = []

    def guide_for_album(album: object) -> dict:
        callback_ids.append(album.album_id)  # type: ignore[attr-defined]
        return {
            "matched": True,
            "guide_id": "guide-1",
            "guide": {"track": {}, "work": {}, "sections": []},
        }

    integrated = FastAPI()
    integrated.include_router(
        create_hall_router(
            catalogue_path,
            lambda _album_id, _zone_id: True,
            classical_guide_for_album=guide_for_album,
        )
    )
    with TestClient(integrated) as client:
        integrated_html = client.get("/hall-app/").text
        matched = client.get(
            "/hall-app/api/classical-guide", params={"album_id": "album-1"}
        )
        unknown = client.get(
            "/hall-app/api/classical-guide", params={"album_id": "unknown"}
        )

    assert "/static/active-guide.js" in integrated_html
    assert "./api/classical-guide?" in integrated_html
    assert "onPlayTrack" in integrated_html
    assert "onOpenGuide" in integrated_html
    assert "返回导聆摘要" in integrated_html
    assert matched.status_code == 200
    assert matched.json() == {
        "matched": True,
        "guide_id": "guide-1",
        "guide": {"track": {}, "work": {}, "sections": []},
    }
    assert unknown.status_code == 404
    assert callback_ids == ["album-1"]


def test_catalogue_track_identity_is_private_and_fails_closed() -> None:
    parsed = _parse_catalogue(
        {
            "albums": [
                {
                    "id": "album-1",
                    "title": "Album",
                    "artist": "Artist",
                    "genre": "Classical",
                    "year": 2024,
                    "tracks": [
                        {
                            "title": "Track",
                            "duration_seconds": 60,
                            "release_track_id": " release-1 ",
                            "relative_path": r"Records\First\01.flac",
                        },
                        {
                            "title": "Unsafe release",
                            "duration_seconds": 60,
                            "release_track_id": "../release-2",
                            "path": "../outside.flac",
                        },
                    ],
                }
            ]
        }
    )

    assert len(parsed) == 1
    assert parsed[0].tracks[0].release_track_id == "release-1"
    assert parsed[0].tracks[0].relative_path == "Records/First/01.flac"
    assert parsed[0].tracks[1].release_track_id == ""
    assert parsed[0].tracks[1].relative_path == ""
    assert parsed[0].as_public_dict()["tracks"] == [
        {"title": "Track", "duration_seconds": 60},
        {"title": "Unsafe release", "duration_seconds": 60},
    ]


def test_v110_guide_fallback_normalizes_chinese_act_and_caches_availability(
    tmp_path: Path,
) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(
        json.dumps(
            {
                "albums": [
                    {
                        "id": "opera-1",
                        "title": "A safe opera",
                        "artist": "Synthetic Artist",
                        "genre": "Classical",
                        "year": 2020,
                        "tracks": [
                            {"title": "Act II: Finale", "duration_seconds": 123},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    availability_calls: list[tuple[str, ...]] = []

    def confirm(*args: str) -> bool:
        availability_calls.append(args)
        return True

    app = FastAPI()
    app.include_router(
        create_hall_router(
            catalogue_path,
            lambda _album_id, _zone_id: True,
            availability_checker=confirm,
        )
    )

    assert _normalize_chinese_act("Act II: Finale") == "第二幕: Finale"
    assert _normalize_chinese_act("Entr'acte III") == "第三幕间奏曲"
    with TestClient(app) as client:
        catalogue = client.get("/hall-app/api/catalogue")
        first = client.get("/hall-app/api/availability", params={"album_id": "opera-1"})
        second = client.get("/hall-app/api/availability", params={"album_id": "opera-1"})
        enriched = client.get(
            "/hall-app/api/catalogue",
            params={"include_availability": "true", "album_id": "opera-1"},
        )
        guide = client.post("/hall-app/api/ai/guide", json={"album_id": "opera-1"})

    assert catalogue.json()["albums"][0]["tracks"][0]["title"] == "第二幕: Finale"
    assert first.json()["albums"] == [
        {"id": "opera-1", "available": True, "cached": False, "reason": ""}
    ]
    assert second.json()["albums"][0]["cached"] is True
    assert enriched.json()["albums"][0]["available"] is True
    assert len(availability_calls) == 1
    assert guide.status_code == 200
    assert guide.json()["source"] == "local"
    assert "第二幕" in guide.json()["guide"]


def test_user_state_publishes_memory_only_after_atomic_disk_write(tmp_path: Path) -> None:
    state_path = tmp_path / "hall-user-state.json"
    state = _HallUserState(state_path)
    assert state.update_preferences({"theme": "light"}) == {"preferences": {"theme": "light"}}
    assert json.loads(state_path.read_text(encoding="utf-8"))["preferences"]["theme"] == "light"

    def fail_save(_candidate: object) -> None:
        raise OSError("disk full")

    state._save_locked = fail_save  # type: ignore[method-assign]
    with pytest.raises(OSError):
        state.update_preferences({"theme": "dark"})
    assert state.snapshot()["preferences"] == {"theme": "light"}


def test_index_pauses_status_polling_and_has_ios12_clearance_fallback(tmp_path: Path) -> None:
    catalogue_path = tmp_path / "catalogue.json"
    _write_catalogue(catalogue_path)
    with _client_for(catalogue_path, []) as client:
        html = client.get("/hall-app/").text

    assert 'ev.origin !== window.location.origin' in html
    assert 'data.type === "companion-hall-active"' in html
    assert "document.hidden" in html
    assert "@supports not (gap: 1px)" in html
    assert "padding-bottom: 5.5rem" in html


def test_hall_audio_is_authenticated_catalogue_only_and_supports_ranges(tmp_path):
    root = tmp_path / "audio"
    root.mkdir()
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"outside")
    (root / "alias.wav").symlink_to(outside)
    (root / "hidden.txt").write_bytes(b"other")
    (root / "one.wav").write_bytes(b"RIFFaudio")
    catalogue = tmp_path / "hall.json"
    _write_catalogue(catalogue)
    data = json.loads(catalogue.read_text())
    data["albums"][0]["tracks"] = [
        {"title": f"Piece {index}", "duration_seconds": 3, "relative_path": path}
        for index, path in enumerate(["one.wav", "../outside.wav", str(outside), "alias.wav", "hidden.txt", "missing.wav"])
    ]
    catalogue.write_text(json.dumps(data))
    cfg = Config(state_dir=tmp_path / "state", music_root=root, hall_enabled=True, hall_catalogue=catalogue,
                 access_token=secrets.token_urlsafe(32))
    client = TestClient(create_app(cfg), base_url="http://localhost")
    headers = {"Authorization": "Bearer " + cfg.access_token}
    endpoint = "/hall-app/api/audio/{}?album_id=album-1"
    assert 'value="local"' in client.get("/hall-app/").text
    assert client.get(endpoint.format(0)).status_code == 401
    assert client.get(endpoint.format(0) + "&token=unknown").status_code == 401
    media = client.get(endpoint.format(0), headers={**headers, "Range": "bytes=0-3"})
    assert media.status_code == 206 and media.content == b"RIFF"
    assert client.get(endpoint.format(0) + "&token=" + cfg.access_token).content == b"RIFFaudio"
    assert client.get("/hall-app/api/catalogue?token=" + cfg.access_token).status_code == 401
    public = client.get("/hall-app/api/catalogue", headers=headers)
    assert "relative_path" not in public.text and "one.wav" not in public.text
    for index in [-1, 1, 2, 3, 4, 5, 6]:
        assert client.get(endpoint.format(index), headers=headers).status_code == 404


def test_hall_remote_selection_uses_verified_suffix_and_ends_without_auto_radio(tmp_path):
    catalogue = tmp_path / "hall.json"
    _write_catalogue(catalogue)
    data = json.loads(catalogue.read_text())
    album = data["albums"][0]
    album["tracks"].append({"title": "Finale", "duration_seconds": 105})
    catalogue.write_text(json.dumps(data))
    cfg = Config(state_dir=tmp_path / "state", hall_enabled=True, hall_catalogue=catalogue)
    bridge = RoonBridge(cfg)
    bridge.api = SimpleNamespace(zones={"room": {"settings": {"shuffle": True}}}, shuffle=Mock(return_value=True))
    client = TestClient(create_app(cfg, bridge), base_url="http://localhost")
    bridge.albums_cache = [{"title": album["title"], "subtitle": album["artist"], "image_key": "art"}]
    bridge._browse_navigate_and_act = Mock(return_value=(True, "OK"))
    bridge.get_release_tracks = Mock(return_value=[
        {"title": "1. Opening", "track_variant": "opening"},
        {"title": "2. Finale", "track_variant": "ending"},
    ])
    endpoint = "/hall-app/api/play"
    body = {"album_id": "album-1", "zone_id": "room"}
    assert 'value="local"' not in client.get("/hall-app/").text
    for index in (-1, 2, True):
        assert client.post(endpoint, json={**body, "start": index}).status_code == 422
    assert client.post(endpoint, json={**body, "start": 1}).json()["ok"]
    bridge.api.shuffle.assert_called_once_with("room", False)
    action = bridge._browse_navigate_and_act.call_args
    assert action.args == ("room", [album["title"], "2. Finale"])
    assert action.kwargs["track_variant"] == "ending"
    assert action.kwargs["release_key"] and action.kwargs["image_key"] == "art"
    assert "room" in bridge._finite_zones
    bridge._finite_zones.clear()
    bridge.get_release_tracks.return_value.append({"title": "2. Finale", "track_variant": "duplicate"})
    assert not client.post(endpoint, json={**body, "start": 1}).json()["ok"]
    assert bridge._browse_navigate_and_act.call_count == 1
    assert client.post(endpoint, json=body).json()["ok"]
    assert bridge._browse_navigate_and_act.call_args.args == ("room", [album["title"]])
    assert "room" in bridge._finite_zones


def test_hall_cards_compare_the_same_movement_from_the_actual_catalogue(tmp_path):
    catalogue = tmp_path / "hall.json"
    _write_catalogue(catalogue)
    data = json.loads(catalogue.read_text())
    album = data["albums"][0]
    data["albums"].append({**album, "id": "other", "artist": "Second Group",
                           "tracks": [{"title": "Opening", "duration_seconds": 134}]})
    catalogue.write_text(json.dumps(data))
    with _client_for(catalogue, []) as client:
        result = client.post("/hall-app/api/ai/compare-card", json={"album_ids": ["album-1", "other"]}).json()
        guide = client.post("/hall-app/api/ai/guide", json={"album_id": "other"}).json()
    assert not result["ai_used"] and "Opening" in result["verdict"]
    assert "Synthetic Artist 2:03" in result["verdict"] and "Second Group 2:14" in result["verdict"]
    assert all(value in guide["guide"] for value in ["Second Group", "Opening", "2:14"])
