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
