from threading import Event

from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.config import Config


class FakeBridge:
    def __init__(self):
        self.calls = []

    def state(self):
        return {"connected": True, "zones": [{"id": "zone-1", "name": "Desk"}]}

    def control(self, zone_id, action):
        self.calls.append((zone_id, action))
        return zone_id == "zone-1"

    def volume(self, output_id, percent):
        self.calls.append((output_id, percent))
        return output_id == "output-1"

    def image_url(self, _key):
        return None

    def play_album(self, album_id, zone_id):
        self.calls.append((album_id, zone_id))
        return True

    def close(self):
        pass


def test_core_routes_and_guard():
    bridge = FakeBridge()
    app = create_app(Config(access_token="a" * 32), bridge)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        assert client.get("/display").status_code == 200
        assert client.get("/api/state").status_code == 401
        headers = {"Authorization": "Bearer " + "a" * 32}
        assert client.get("/api/state", headers=headers).json()["zones"][0]["name"] == "Desk"
        assert client.post("/api/control", headers=headers, json={"zone_id":"zone-1", "action":"next"}).json() == {"ok": True}
        assert client.post("/api/control", headers=headers, json={"zone_id":"zone-1", "action":"erase"}).status_code == 400
        assert client.post("/api/volume", headers=headers, json={"output_id":"output-1", "percent":81}).status_code == 400
        assert client.post("/api/volume", headers=headers, json={"output_id":"output-1", "percent":70}).json() == {"ok": True}
        assert bridge.calls == [("zone-1", "next"), ("output-1", 70)]


def test_disabled_hall_is_absent():
    with TestClient(create_app(Config(), FakeBridge()), base_url="http://127.0.0.1") as client:
        assert client.get("/hall-app/").status_code == 404
        assert client.get("/api/state").json()["hall_enabled"] is False


def test_loopback_rejects_untrusted_host():
    with TestClient(create_app(Config(), FakeBridge())) as client:
        assert client.get("/api/state").status_code == 403


def test_enabled_hall_routes_share_access_guard(tmp_path):
    catalogue = tmp_path / "catalogue.json"
    catalogue.write_text(
        '{"albums":[{"id":"album-1","title":"Example","artist":"Ensemble",'
        '"genre":"Jazz","year":2020,"tracks":[]}]}'
    )
    bridge = FakeBridge()
    cfg = Config(hall_enabled=True, hall_catalogue=catalogue, access_token="a" * 32)
    with TestClient(create_app(cfg, bridge), base_url="http://127.0.0.1") as client:
        assert client.get("/hall-app/").status_code == 200
        assert client.get("/hall-app/api/catalogue").status_code == 401
        headers = {"Authorization": "Bearer " + "a" * 32}
        assert client.get("/hall-app/api/catalogue", headers=headers).json()["albums"][0]["id"] == "album-1"
        assert client.post(
            "/hall-app/api/play",
            headers=headers,
            json={"album_id": "album-1", "zone_id": "zone-1"},
        ).json() == {"ok": True}
        assert bridge.calls == [("album-1", "zone-1")]


def test_core_starts_while_roon_pairing_waits():
    waiting = Event()

    class PairingBridge(FakeBridge):
        def connect(self):
            waiting.wait(2)

        def close(self):
            waiting.set()

    with TestClient(
        create_app(Config(roon_host="example.invalid"), PairingBridge()),
        base_url="http://127.0.0.1",
    ) as client:
        assert client.get("/api/state").status_code == 200


def test_release_identity_and_queue_action_reach_provider(tmp_path):
    from roon_companion.bridge import select_browse_item

    album_rows = [
        {"title": "Greatest Hits", "subtitle": "Artist", "image_key": "a"},
        {"title": "Greatest Hits", "subtitle": "Artist", "image_key": "b"},
    ]

    class ReleaseBridge(FakeBridge):
        def get_release_tracks(self, zone, album, artist, image_key):
            selected = select_browse_item(album_rows, album, artist=artist, image_key=image_key)
            return [{"title": selected["image_key"]}]

        def play_track_in_album(self, zone, album, track, action, **identity):
            self.calls.append((zone, album, track, action, identity))
            return False, "Requested action unavailable"

    player = ReleaseBridge()
    with TestClient(create_app(Config(state_dir=tmp_path), player), base_url="http://127.0.0.1") as client:
        params = {"album": "Greatest Hits", "artist": "Artist"}
        assert client.get("/api/library/album_tracks", params=params).status_code == 409
        result = client.get("/api/library/album_tracks", params=dict(params, image_key="b"))
        assert result.json()["tracks"][0]["title"] == "b"
        response = client.post("/api/library/play_track", json={
            "zone_id": "zone", "album": "Greatest Hits", "track": "Song", "action": "Add Next",
            "album_artist": "Artist", "album_image_key": "b",
        })
        assert response.json()["ok"] is False
        assert player.calls[-1] == ("zone", "Greatest Hits", "Song", "Add Next", {"artist": "Artist", "image_key": "b"})


def test_fresh_connection_config_matches_http_and_websocket(tmp_path):
    for host in ("", "auto"):
        app = create_app(Config(state_dir=tmp_path, roon_host=host), FakeBridge())
        with TestClient(app, base_url="http://127.0.0.1") as client:
            state = client.get("/api/state").json()
            assert state["core_configured"] is bool(host)
            with client.websocket_connect("/ws", headers={"host": "127.0.0.1"}) as ws:
                assert ws.receive_json()["data"]["core_configured"] == state["core_configured"]


def test_openapi_has_a_unique_operation_for_each_http_method(tmp_path):
    app = create_app(Config(state_dir=tmp_path), FakeBridge())
    paths = app.openapi()["paths"]
    assert {"get", "post"}.issubset(paths["/api/quick/status"])
    assert {"patch", "post"}.issubset(paths["/api/settings"])
    operations = [op["operationId"] for methods in paths.values() for op in methods.values()]
    assert len(operations) == len(set(operations))
