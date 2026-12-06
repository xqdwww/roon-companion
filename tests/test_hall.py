import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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
