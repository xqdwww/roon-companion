import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from roon_companion.hall import create_hall_router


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
