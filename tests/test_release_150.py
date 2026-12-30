"""Release 1.5.0 contracts with synthetic metadata and isolated local storage."""

import base64
import io
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import APIC, ID3, TIT2, USLT
from PIL import Image

from roon_companion import __version__
from roon_companion.app import create_app
from roon_companion.bridge import CompanionRoonApi, CompanionRoonSocket, RoonBridge
from roon_companion.classical_search import ClassicalSearchIndex
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.daily_album import GENRE_ZH, DailyAlbumCurator
from roon_companion.library import Library, RecordingIndex, read_albums
from roon_companion.lyrics_db import CompanionDB, norm_key
from roon_companion.smart_dj import SmartDJ, local_request
from roon_companion.smart_radio import classify_radio_tracks, usable_radio_title
from roon_companion.taste_analyzer import TasteAnalyzerEngine


def album(image="art", title="Air", credit="Ensemble", **metadata):
    return dict(title=title, subtitle=credit, image_key=image, **metadata)


def track(label="1. Dawn", credit="Solo", image="single"):
    return dict(title=label, subtitle=credit, image_key=image, length=150)


def indexed(db, path, title="Dawn", artist="Solo", release="单曲", genre="Library"):
    with closing(db._conn()) as conn, conn:
        conn.execute(
            """INSERT INTO tracks_index(title,artist,album,path,norm_title,norm_artist,
                     norm_album,genre,duration_sec) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                title,
                artist,
                release,
                str(path),
                norm_key(title),
                norm_key(artist),
                norm_key(release),
                genre,
                150,
            ),
        )


def library(player, *pairs):
    player.albums_cache = [r for r, _ in pairs]
    player.recordings = RecordingIndex(pairs)


@pytest.fixture
def remote(tmp_path):
    cfg = Config(state_dir=tmp_path / "state", music_root=tmp_path / "audio", access_token="x" * 32)
    cfg.music_root.mkdir()
    player = RoonBridge(cfg)
    player.connected = True
    player.api = SimpleNamespace(zones={"alpha": {"state": "paused"}, "beta": {"state": "paused"}})
    library(player, (album(), [track(), track("2. Twilight")]))
    client = TestClient(create_app(cfg, player), base_url="http://localhost")
    client.headers["Authorization"] = "Bearer " + cfg.access_token
    yield player, client
    client.close()


def test_legacy_wantlist_selectors_survive_reopen(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TABLE wantlist(id INTEGER PRIMARY KEY,want_key TEXT UNIQUE,
          kind TEXT,title TEXT,artist TEXT,album TEXT,cover_url TEXT,provider TEXT,external_id TEXT,
          album_id TEXT,web_url TEXT,album_web_url TEXT,source_note TEXT,created_at INTEGER)""")
        conn.execute("""INSERT INTO wantlist(id,want_key,kind,title,artist,album,created_at)
                     VALUES(9,'album|solo|air','album','Air','Solo','Air',7)""")
    db = CompanionDB(path)
    (row,) = db.list_wantlist()
    assert row["created_at"] == 7 and row["image_key"] == "" and row["size"] == 0
    payload = dict(title="Air", kind="album", artist="Solo")
    selectors = dict(album_artist="Ensemble", image_key="a", release_key="b")
    db.add_wantlist_item(dict(payload, **selectors))
    db = CompanionDB(path)
    assert selectors.items() <= db.add_wantlist_item(payload).items()
    assert db.add_wantlist_item(dict(payload, image_key="c"))["release_key"] == ""
    assert db.list_wantlist()[0]["id"] == 9
    db.add_wantlist_item(dict(payload, title="Air (Live)"))
    assert len(db.list_wantlist()) == 2


def test_wantlist_ownership_and_transport_are_independent(remote):
    player, client = remote
    path = player.config.music_root / "track.mp3"
    path.touch()
    indexed(player.db, path, artist="Ensemble", release="Air")
    body = dict(title="Air", artist="Solo", track_title="Dawn", kind="album", image_key="single")
    for size, expected in ((0, False), (2, False), (1, True)):
        response = client.post("/api/wantlist", json=dict(body, size=size)).json()
        item = response["item"]
        assert item["image_key"] == "art" and item["album_artist"] == "Ensemble"
        (row,) = response["items"]
        assert row["in_library"] is expected
        assert (
            row["local_image_key"] == "art"
            and row["local_match"]["release_key"] == item["release_key"]
        )
    player.connected = False
    (row,) = client.get("/api/wantlist").json()["items"]
    assert row["in_library"] and row["local_match"]["status"] == "unverified"
    player.connected = True
    player.albums_cache = [album("changed")]
    (row,) = client.get("/api/wantlist").json()["items"]
    assert row["in_library"] and row["local_match"]["status"] == "missing"


def test_version_match_never_pairs_by_position(remote):
    player, client = remote
    library(
        player,
        (album("a"), [track()]),
        (album("b"), [track()]),
        (album("b", "Air (Live)"), [track("1. Dawn (Live)")]),
    )
    body = dict(kind="song", title="Dawn", artist="Solo")
    match = client.post("/api/wantlist", json=body).json()["items"][0]["local_match"]
    assert match["ambiguous"] and len(match["versions"]) == 2
    a, b = match["versions"]
    assert a["play_track"] == "1. Dawn" and a["track_variant"]
    match = Library(player).match
    assert match(dict(body, image_key="b"))["release_key"] == b["release_key"]
    assert match(dict(body, image_key="b", release_key=a["release_key"]))["status"] == "missing"
    assert match(dict(body, artist="Sol"))["status"] == "missing"
    assert match(dict(body, album="Air (Live)"))["status"] == "missing"
    player.recordings = None
    assert Library(player).match(body)["status"] == "unverified"
    library(player, (album(), [track()]), (album(), [track(), track("2. Outro")]))
    versions = Library(player).match(body)["versions"]
    assert len({v["release_key"] for v in versions}) == 2
    assert len(versions) == 2 and all(v["release_key"].startswith("tracks_") for v in versions)
    player.albums_cache = [album(year=year) for year in (1999, 2024)]
    song = Library(player).match(dict(body, title="Outro"))
    assert song["play_track"] == "2. Outro" and not song.get("year")
    library(player, (album(), [track()]), (album(), [track()]))
    assert Library(player).match(body)["status"] == "unverified"
    versions = Library(player).match(dict(kind="album", title="Air", artist="Ensemble"))["versions"]
    assert len(versions) == 2 and not any(v["release_key"] for v in versions)
    library(player, (album(), [track()]))
    for kind, title in (("album", "Air"), ("song", "Dawn")):
        assert Library(player).match(dict(kind=kind, title=title))["status"] == "unverified"


def test_native_index_private_cursor_and_incomplete_result(remote):
    player, _ = remote
    pages = [[dict(album(), item_key="a")], [track(), {"hint": "action", "title": "Play Album"}]]
    calls = []

    def browse(params):
        calls.append(params)
        return {"list": {"level": 0, "count": 2 if params.get("item_key") else 1}}

    def load(params):
        calls.append(params)
        rows = pages.pop(0)
        return {"items": rows, "list": {"count": len(rows)}}

    api = SimpleNamespace(browse_browse=browse, browse_load=load)
    index = RecordingIndex(read_albums(api, lambda: True))
    assert len(index.by_id) == 1 and index.exact("Dawn")[0]["artist"] == "Solo"
    assert len({op["multi_session_key"] for op in calls}) == 1
    pages.append([])
    with pytest.raises(ValueError):
        list(read_albums(api, lambda: True))
    with pytest.raises(InterruptedError):
        list(read_albums(api, lambda: False))


def queue_row(i):
    return {"queue_item_id": i, "title": f"Song {i}", "album": "Air", "artist": "Solo"}


def test_queue_add_next_reverse_insert_and_stale_zone(remote):
    player, client = remote
    player.queues["alpha"] = [queue_row(i) for i in range(1, 22)]
    player._queue_sessions["alpha"] = "new"
    calls = []

    def insert(zone, release, title, action, guard, **kwargs):
        assert zone == "alpha" and action == "Add Next" and guard()
        calls.insert(0, title)
        if title == "Song 1":
            player.queues["alpha"] = [r for r in player.queues["alpha"] if r["queue_item_id"] != 3]
        return True, "OK"

    player.play_track_in_album = insert
    url = "/api/queue/add_next"
    for ids in ([], [True], [2.0], [0], ["1"], list(range(1, 22))):
        assert client.post(url, json=dict(zone_id="alpha", queue_item_ids=ids)).status_code == 422
    assert client.post(url, json=dict(zone_id="gone", queue_item_id=2)).status_code == 409
    assert not client.post(url, json=dict(zone_id="beta", queue_item_id=1)).json()["ok"]
    assert not client.post(
        url, json=dict(zone_id="alpha", queue_session="old", queue_item_id=1)
    ).json()["ok"]
    assert not calls
    response = client.post(
        url, json=dict(zone_id="alpha", queue_session="new", queue_item_ids=[4, 3, 1, 2, 4])
    ).json()
    assert response["partial"] and response["added_ids"] == [4, 1, 2]
    assert [f["queue_item_id"] for f in response["failed"]] == [3]
    assert calls == ["Song 4", "Song 1", "Song 2"]
    assert client.post(url, json=dict(zone_id="alpha", queue_item_id=1)).json()["ok"]
    assert calls[0] == "Song 1"


def test_queue_repair_cooldown_and_connection_generation(remote, monkeypatch):
    player, _ = remote
    player.db = None
    player.broadcast_cb = None
    api = player.api
    api.zones.pop("beta")
    api._roonsocket = SimpleNamespace(connected=True)
    handlers = []
    api.register_queue_callback = lambda cb, zone: handlers.append(cb)
    now = [0]
    monkeypatch.setattr("roon_companion.bridge.time.monotonic", lambda: now[0])
    player._subscribe_queues()
    item = {"queue_item_id": 1, "three_line": {"line1": "Dawn"}, "length": 120}
    handlers[0]([item])
    handlers[0]({"changes": [{"operation": "remove", "index": 0, "count": 2}]})
    assert len(handlers) == 2 and not player.queues
    handlers[1]({"changes": []})
    player._maintain_queues()
    assert len(handlers) == 2
    now[0] = 5
    player._maintain_queues()
    handlers[2]([item])
    api.zones["alpha"].update(now_playing=dict(item, queue_item_id=2), queue_items_remaining=3)
    player._maintain_queues()
    now[0] = 10
    player._maintain_queues()
    assert len(handlers) == 4 and not player.queues
    api._roonsocket = SimpleNamespace(connected=True)
    player._subscribe_queues()
    handlers[3]([item])
    assert not player.queues
    handlers[4]([item])
    assert player.queues["alpha"][0]["queue_item_id"] == 1
    api._roonsocket.connected = False
    player._maintain_queues()
    assert not player.queues


def artwork(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = io.BytesIO()
    Image.new("RGB", (300, 200), "red").save(data, format="PNG")
    tags = ID3()
    tags.add(APIC(mime="image/png", type=3, data=data.getvalue()))
    tags.save(path)


def test_embedded_art_auth_and_media_jail(remote, tmp_path):
    player, client = remote
    root = player.config.music_root
    path = root / "单曲" / "Solo - Dawn.mp3"
    artwork(path)
    indexed(player.db, path)
    client.headers.clear()
    params = dict(title="Dawn", album="单曲", artist="Solo", size=180)
    url = "/api/track_cover"
    assert client.get(url, params=params).status_code == 401
    params["token"] = player.config.access_token
    response = client.get(url, params=params)
    assert response.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(response.content)).size == (180, 120)
    for title in ("Dawn (Live)", "../Dawn"):
        assert client.get(url, params=dict(params, title=title)).status_code == 404
    assert client.get(url, params=dict(params, album="Air")).status_code == 404
    outside = tmp_path / "outside.mp3"
    artwork(outside)
    link = root / "link.mp3"
    link.symlink_to(outside)
    for i, target in enumerate((outside, link, root / ".." / outside.name)):
        indexed(player.db, target, title=f"Outside{i}")
        assert client.get(url, params=dict(params, title=f"Outside{i}")).status_code == 404
    for method, endpoint in [
        ("post", "queue/add_next"),
        ("post", "dj/resolve"),
        ("post", "dj/play"),
        ("post", "dj/save"),
        ("get", "dj/saved"),
    ]:
        assert client.request(method, "/api/" + endpoint, params=params).status_code == 401


def test_dj_resolve_play_and_save_are_separate(remote):
    player, client = remote
    player.play_sequence = Mock(return_value={"ok": True, "queued_count": 2})
    for title in ("Dawn", "Twilight"):
        indexed(player.db, player.config.music_root / title, title, release="Air", genre="Cantopop")
    result = client.post("/api/dj/resolve", json={"query": "港乐"}).json()
    assert result["kind"] == "mix" and len(result["items"]) == 2
    assert client.post("/api/dj/resolve", json={"query": "Solo《Dawn》"}).json()["kind"] == "direct"
    assert (
        client.post("/api/dj/resolve", json={"query": "Solo《Absent》"}).json()["kind"] == "empty"
    )
    player.play_sequence.assert_not_called()
    assert str(player.config.music_root) not in json.dumps(result)
    ids = [r["id"] for r in result["items"]]
    assert client.post("/api/dj/play", json=dict(zone_id="alpha", ids=ids)).json()["ok"]
    assert player.play_sequence.call_args.args[1] == result["items"]
    assert client.get("/api/dj/saved").json()["lists"] == []
    assert client.post("/api/dj/save", json=dict(ids=ids, title="List")).json()["ok"]
    assert client.get("/api/dj/saved").json()["lists"][0]["items"] == result["items"]
    player.recordings = None
    assert not client.post("/api/dj/play", json=dict(ids=ids, zone_id="alpha")).json()["ok"]
    assert client.post("/api/dj/resolve", json={"query": "港乐"}).json()["kind"] == "empty"


@pytest.mark.parametrize(
    "answer",
    [
        TimeoutError(),
        {"ok": False},
        {"ok": True, "text": "bad"},
        {"ok": True, "text": '{"picks":[2]}', "finish_reason": "length"},
        {"ok": True, "text": '{"picks":[2,2,42,1]}'},
    ],
)
def test_dj_offline_rules_and_constrained_ranking(remote, monkeypatch, answer):
    player, _ = remote
    for tag, name in GENRE_ZH.items():
        assert local_request(name)[1] == local_request(tag)[1] == (tag,)
    model = Mock(side_effect=[answer])
    monkeypatch.setattr("roon_companion.smart_dj.call_ai", model)
    radio = SimpleNamespace(
        profiles={"air": dict(roon_title="Air", artist="Ensemble", genres=["Cantopop"])}
    )
    dj = SmartDJ(
        player.db,
        player,
        radio,
        lambda: dict(enabled=True, provider="openai_compat"),
        ClassicalSearchIndex(None),
        lambda q: [q],
    )
    result = dj.resolve("想听1首Solo的粤语歌")
    (row,) = result["items"]
    assert row["title"] == ("Twilight" if "42" in str(answer) else "Dawn")
    assert "image_key" not in model.call_args.args[1]


def test_lyrics_and_sidecar_refresh_within_one_second(remote, monkeypatch):
    player, _ = remote
    db = player.db
    monkeypatch.setattr(db, "_fetch_online_lyrics_fallback", lambda *args: None)
    path = player.config.music_root / "song.mp3"
    artwork(path)
    indexed(db, path)
    side = path.with_suffix(".lrc")
    side.write_text("[00:01.00]First", encoding="utf-8")
    identity = ("Dawn", "Solo", "单曲")
    assert db.find_lyrics(*identity)["lines"][0]["text"] == "First"
    before = side.stat().st_mtime_ns
    side.write_text("[00:02.00]Second", encoding="utf-8")
    os.utime(side, ns=(before, before + 1_000_000))
    assert db.find_lyrics(*identity)["lines"][0]["t"] == 2
    tags = ID3(path)
    tags.add(USLT(encoding=3, lang="eng", text="[00:03.00]Embedded"))
    tags.save(path)
    assert db.find_lyrics(*identity)["lines"][0]["text"] == "Embedded"


def test_radio_and_daily_use_current_metadata(remote):
    player, _ = remote
    scores = {
        "one": dict(title="夜の空", genres=["J-Pop"], artist="Solo"),
        "two": dict(title="MC 1", artist="Solo", album="Live!", duration_sec=20),
        "three": dict(
            title="Demo",
            album="Tour Deluxe",
            genres=["Electronic", "Ambient"],
            is_live=True,
            is_groove=True,
        ),
    }
    classify_radio_tracks(scores, {})
    assert scores["two"]["is_junk"] and scores["two"]["is_live"]
    assert not scores["three"]["is_groove"] and not scores["three"]["is_live"]
    assert not usable_radio_title("The Gift Ìì´Í") and usable_radio_title("Sì · Vénus")
    curator = DailyAlbumCurator(player.db, player, None, state_dir=str(player.config.state_dir))
    note = dict(album="Air", artist="Ensemble", tracks=[dict(title="Dawn"), dict(title="Unknown")])
    good, missing = curator._decorate_response(note, "2026-12-30", "Test")["tracks"]
    assert good["play_track"] == "1. Dawn" and good["track_variant"] and not missing["playable"]


def test_public_release_boundary():
    root = Path(__file__).parents[1]
    src = root / "src" / "roon_companion"
    assert __version__ == "1.5.0"
    assert 'version = "1.5.0"' in (root / "pyproject.toml").read_text()
    assert "## 1.5.0 · 2026-12-30" in (root / "CHANGELOG.md").read_text()
    for name in ("README.md", "README.zh-CN.md"):
        assert "1.5.0" in (root / name).read_text()
    denied = {
        "room" + "_tuning.py",
        "room" + "-tuning.js",
        "repair" + "_list.html",
        "lights_out" + "_curated.json",
        "scripts",
    }
    for path in src.rglob("*"):
        assert path.name not in denied
        assert not path.name.startswith(("ingest_", "netease_"))
        if path.suffix in {".py", ".html", ".js"}:
            text = path.read_text()
            for marker in ("127.0.0.1:" + "8045", "RIN" + "CON_", "co" + "dex", "的音" + "响"):
                assert marker not in text


def test_reconnect_initial_snapshots_and_outdated_frames(tmp_path, monkeypatch):
    bridge = RoonBridge(Config(state_dir=tmp_path))
    api = CompanionRoonApi.__new__(CompanionRoonApi)
    api._state_callbacks = []
    bridge.api = api
    api.register_state_callback(bridge._on_roon_state)
    monkeypatch.setattr(CompanionRoonSocket, "start", lambda socket: None)
    monkeypatch.setattr(bridge, "refresh_library_cache", lambda: None)
    credentials = dict(core_id="fixture", token="fixture", display_name="Fixture")
    room = {"zone_id": "alpha", "state": "paused"}

    def connect(number):
        api._server_setup("invalid.test", 80)
        socket = api._roonsocket
        socket.connected = True

        def send(data, opcode):
            header, body = data.decode().split("\n\n")
            request = header.splitlines()[1]
            if "/subscribe_zones" in header:
                frame = dict(zones=[room])
            elif "/subscribe_queue" in header:
                frame = dict(items=[dict(queue_item_id=number, three_line={"line1": "Song"})])
            else:
                return
            socket.on_message(
                f"MOO/1 CONTINUE Subscribed\n{request}\nContent-Type: application/json\n\n{json.dumps(frame)}"
            )

        monkeypatch.setattr(socket._socket, "send", send)
        api._server_registered(credentials)
        assert bridge.queues["alpha"][0]["queue_item_id"] == number
        return {v["endpoint"]: v["callback"] for v in socket._subscriptions.values()}

    old = connect(1)
    token = bridge._queue_sessions["alpha"]
    current = connect(2)
    assert token != bridge._queue_sessions["alpha"]
    old["zones"]({"zones_removed": ["alpha"]})
    old["queue"]([])
    assert "alpha" in api.zones and bridge.queues["alpha"][0]["queue_item_id"] == 2
    assert not bridge.play_queue_item("alpha", 2, session=token)
    current["zones"]({"zones_removed": ["alpha", "alpha"]})
    assert not bridge.queues and not bridge._queue_sessions
    assert {v["endpoint"] for v in api._roonsocket._subscriptions.values()} == {"zones", "outputs"}


def test_queue_revalidates_release_and_uses_only_add_next(remote):
    player, client = remote
    player.queues["alpha"] = [dict(queue_row(1), title="Dawn", image_key="single")]
    path = []
    responses = {
        None: [dict(album(), item_key="release")],
        "release": [
            dict(track(), item_key="recording"),
            dict(track(credit="Other"), item_key="wrong"),
        ],
        "recording": [dict(title="Play Now", item_key="wrong")],
    }

    def navigate(params):
        path.append(params.get("item_key"))
        return "MOO/1 COMPLETE Success"

    player.api.browse_browse = navigate
    player.api.browse_load = lambda params: dict(items=responses[path[-1]])
    payload = dict(zone_id="alpha", queue_item_id=1)
    assert not client.post("/api/queue/add_next", json=payload).json()["ok"]
    assert path == [None, "release", "recording"]
    responses["recording"].append(dict(title="Add Next", item_key="next"))
    assert client.post("/api/queue/add_next", json=payload).json()["ok"]
    assert path[-1] == "next"
    responses["release"][0]["image_key"] = "changed"
    assert not client.post("/api/queue/add_next", json=payload).json()["ok"]
    assert path[-1] == "release"


def test_classical_dj_requires_work_or_movement_evidence(remote):
    player, client = remote
    ninth = "Beethoven: Symphony No. 9 in D Minor, Op. 125"
    library(
        player,
        (album("a", ninth), [track("1. Allegro")]),
        (album("b", "Beethoven: Symphony No. 3"), [track("1. Allegro")]),
    )
    result = client.post("/api/dj/resolve", json={"query": "贝多芬第九"}).json()
    assert result["kind"] == "direct"
    (work,) = result["items"]
    assert work["type"] == "album" and work["album"] == ninth
    assert client.post("/api/dj/resolve", json={"query": "贝多芬第八"}).json()["kind"] == "empty"
    library(
        player, (album("a", "Various"), [track("1. " + ninth + " - I. Allegro"), track("2. Outro")])
    )
    result = client.post("/api/dj/resolve", json={"query": "贝多芬第九"}).json()
    (movement,) = result["items"]
    assert movement["type"] == "track" and movement["track_variant"]


def test_dj_duration_from_local_metadata_and_scene_filters(remote):
    player, client = remote
    library(
        player, (album(), [dict(track(), length=0), track("2. Dawn (Live)"), track("3. Night")])
    )
    for title, genre in [
        ("Dawn", "Instrumental"),
        ("Dawn (Live)", "Instrumental"),
        ("Night", "Rock"),
    ]:
        indexed(player.db, player.config.music_root / title, title, release="Air", genre=genre)
    result = client.post("/api/dj/resolve", json={"query": "雨夜治愈 3分钟"}).json()
    (pick,) = result["items"]
    assert pick["title"] == "Dawn" and pick["duration_sec"] == 150
    assert client.post("/api/dj/resolve", json={"query": "阅读 1分钟"}).json()["kind"] == "empty"
    assert (
        client.post("/api/dj/resolve", json={"query": "摇滚"}).json()["items"][0]["title"]
        == "Night"
    )


def test_readonly_dj_preview_and_art_fallback(tmp_path):
    cfg = Config(state_dir=tmp_path, settings_readonly=True, access_token="x" * 32)
    bridge = RoonBridge(cfg)
    bridge.connected = True
    bridge.api = SimpleNamespace(zones={})
    library(bridge, (album(), [track()]))
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="PNG")
    bridge.image_url = lambda *a, **kw: (
        "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    )
    client = TestClient(create_app(cfg, bridge), base_url="http://localhost")
    for url in ("/api/art/art", "/api/cover/art", "/api/track_cover?fallback_key=art"):
        assert client.get(url).status_code == 401
        assert (
            client.get(url, params={"token": cfg.access_token, "fallback_key": "art"}).content
            == buf.getvalue()
        )
    client.headers["Authorization"] = "Bearer " + cfg.access_token
    (pick,) = client.post("/api/dj/resolve", json={"query": "Dawn"}).json()["items"]
    assert (
        client.post("/api/dj/save", json={"title": "List", "ids": [pick["id"]]}).status_code == 403
    )
    assert client.get("/api/dj/saved").json()["lists"] == []
    client.close()


def test_single_partition_before_and_after_index_and_stale_art(remote):
    player, client = remote
    db = player.db
    db.zones = ["杂锦单曲"]
    path = player.config.music_root / db.zones[0] / "Solo - Dawn.mp3"
    artwork(path)
    params = dict(album=db.zones[0], title="Dawn", artist="Solo")
    url = "/api/track_cover"
    assert client.get(url, params=params).status_code == 200

    def scan():
        db.rebuild_index_background(force=True)
        deadline = time.monotonic() + 3
        while db.indexing and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not db.indexing and db.indexed_count == 1

    scan()
    with closing(db._conn()) as conn, conn:
        row = conn.execute("SELECT * FROM tracks_index").fetchone()
        assert params.items() <= dict(row).items()
        conn.execute("UPDATE tracks_index SET duration_sec=123")
    scan()
    with closing(db._conn()) as conn:
        assert conn.execute("SELECT duration_sec FROM tracks_index").fetchone()[0] == 123
    other = path.with_name("Another.mp3")
    artwork(other)
    indexed(db, other, release=db.zones[0])
    assert client.get(url, params=params).status_code == 404
    with closing(db._conn()) as conn, conn:
        conn.execute("UPDATE tracks_index SET title='Another' WHERE path=?", (str(other),))
    tags = ID3(path)
    tags.add(TIT2(encoding=3, text="Dawn (Live)"))
    tags.save(path)
    assert client.get(url, params=params).status_code == 404


def test_recent_and_weekly_recheck_current_album_credit(remote):
    player, client = remote
    root = player.config.music_root
    for name in ("Ensemble", "Other"):
        folder = root / name / "Air"
        folder.mkdir(parents=True)
        (folder / "Song.mp3").touch()
        player.smart_radio.profiles[name] = dict(
            schema_version=2,
            dir=str(folder),
            roon_title="Air",
            artist=name,
            first_seen=100,
            image_key="stale",
            lossless_status="lossy",
            roon_album="Air",
        )
    rows = client.get("/api/library/recent_albums").json()["albums"]
    mine, waiting = sorted(rows, key=lambda row: row["subtitle"])
    assert mine["in_roon"] and mine["image_key"] == "art"
    assert not waiting["in_roon"] and not waiting["image_key"]
    engine = CompanionFeaturesEngine(player.config, player.db, player, player.smart_radio, None)
    report = dict(clues=[dict(kind="heart_local", album="Air", title="Dawn", artist="Solo")])
    (clue,) = engine._bind_clues(report)["clues"]
    assert clue["playable"] and clue["play_track"] == "1. Dawn"
    library(player, (album("a"), [track()]), (album("b"), [track()]))
    (clue,) = engine._bind_clues(report)["clues"]
    assert not clue["playable"] and "release_key" not in clue


def test_taste_counts_distinct_releases_and_merges_duplicate_sources(remote, monkeypatch):
    player, _ = remote
    player.db.toggle_favorite("Dawn", "Solo", "Air")
    player.get_playlist_tracks = Mock(
        return_value=[
            dict(title="1. Dawn", artist="Solo"),
            dict(title="Dawn", artist="Solo", album="Air (Live)"),
        ]
    )
    player.get_tag_items = Mock(return_value=[dict(title="Dawn", artist="Solo", album="Air")])
    engine = TasteAnalyzerEngine(
        player.db, player, player.smart_radio, state_dir=str(player.config.state_dir)
    )
    monkeypatch.setattr(engine, "_discover_out_of_library_albums", lambda *a, **kw: [])
    assert engine.analyze(force=True)["summary_metrics"]["roon_favorites_count"] == 2
    assert player.get_playlist_tracks.call_args.kwargs["limit"] is None


def test_singles_ignore_resized_folder_images_and_unindexed_duplicates(remote):
    player, client = remote
    path = player.config.music_root / "单曲" / "Solo - Dawn.mp3"
    artwork(path)
    indexed(player.db, path)
    folder = path.with_name("cover.jpg")
    Image.new("RGB", (64, 64), "red").save(folder)
    params = dict(album="单曲", title="Dawn", artist="Solo")
    url = "/api/track_cover"
    assert client.get(url, params=params).status_code == 404
    Image.new("RGB", (128, 128), "blue").save(folder)
    assert client.get(url, params=params).status_code == 200
    path.with_suffix(".flac").touch()
    assert client.get(url, params=params).status_code == 404
