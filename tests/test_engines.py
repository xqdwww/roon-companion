"""Tests for offline companion engines, Concert Hall features, and extended routes."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.classical_search import ClassicalSearchIndex
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config
from roon_companion.hall import create_hall_router, scan_catalogue_dir
from roon_companion.lyrics_db import CompanionDB, parse_lrc
from roon_companion.radio_playlists import NativeRadioManager
from roon_companion.smart_radio import SmartRadioEngine
from roon_companion.taste_analyzer import TasteAnalyzerEngine


def test_parse_lrc_bilingual_offset_and_corrupt_filter():
    raw = (
        "[ti:Test]\n"
        "[offset:500]\n"
        "[00:10.50]Hello world\n"
        "[00:10.50]你好世界\n"
        "[00:20.00]Second line（第二行翻译）\n"
    )
    parsed = parse_lrc(raw)
    assert parsed["synced"] is True
    assert len(parsed["lines"]) == 2
    assert parsed["lines"][0]["t"] == 10.0
    assert parsed["lines"][0]["text"] == "Hello world"
    assert parsed["lines"][0]["trans"] == "你好世界"
    assert parsed["lines"][1]["text"] == "Second line"
    assert parsed["lines"][1]["trans"] == "第二行翻译"

    corrupt = parse_lrc("<html><body>404 Not Found</body></html>")
    assert corrupt == {"synced": False, "lines": []}


def test_classical_bilingual_shorthand_search():
    idx = ClassicalSearchIndex()
    albums = [
        {"title": "Beethoven: Symphony No. 9 in D Minor, Op. 125", "subtitle": "Karajan", "image_key": "k1"},
        {"title": "Dvorak: Symphony No. 9 'From the New World'", "subtitle": "Kubelik", "image_key": "k2"},
        {"title": "Mozart: Piano Concerto No. 20 in D Minor, K. 466", "subtitle": "Uchida", "image_key": "k3"},
        {"title": "Kind of Blue", "subtitle": "Miles Davis", "image_key": "k4"},
    ]
    exact = {a["title"].lower(): a for a in albums}
    norm = {a["title"].lower().replace(" ", ""): a for a in albums}

    r1 = idx.search("贝多芬第九", albums, exact, norm, {})
    assert any("Beethoven" in a["title"] for a in r1["albums"])

    r2 = idx.search("自新大陆", albums, exact, norm, {})
    assert any("New World" in a["title"] for a in r2["albums"])

    r3 = idx.search("莫扎特20", albums, exact, norm, {})
    assert any("No. 20" in a["title"] for a in r3["albums"])


def test_companion_features_booklet_jail_and_preview_lock(tmp_path: Path):
    music_dir = tmp_path / "music"
    alb_dir = music_dir / "Jazz" / "Artist A" / "Midnight Session"
    alb_dir.mkdir(parents=True)
    booklet = alb_dir / "liner_notes.txt"
    booklet.write_text("Synthetic session notes", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("must stay private", encoding="utf-8")
    evil_link = alb_dir / "escape.txt"
    evil_link.symlink_to(outside)

    state_dir = tmp_path / "state_out"
    state_dir.mkdir()
    cfg = Config(state_dir=state_dir, music_root=music_dir)
    db = CompanionDB(str(state_dir / "companion.db"), music_root=str(music_dir), zones=["Jazz"])

    class DummyBridge:
        albums_cache = [
            {"title": "Midnight Session", "subtitle": "Artist A", "image_key": "k1"},
            {"title": "Blue Morning", "subtitle": "Artist B", "image_key": "k2"},
            {"title": "Late Ballads", "subtitle": "Artist C", "image_key": "k3"},
            {"title": "Trio Live", "subtitle": "Artist D", "image_key": "k4"},
            {"title": "Cool Quartet", "subtitle": "Artist E", "image_key": "k5"},
            {"title": "Quiet Piano", "subtitle": "Artist F", "image_key": "k6"},
        ]

        def state(self):
            return {"connected": True, "zones": []}

    bridge = DummyBridge()
    radio_mgr = NativeRadioManager(db, bridge, music_root=str(music_dir), state_dir=str(state_dir))
    smart_radio = SmartRadioEngine(db, bridge, radio_mgr, music_root=str(music_dir), state_dir=str(state_dir))
    smart_radio.profiles = {
        a["title"].lower().replace(" ", ""): {
            "key": a["title"].lower().replace(" ", ""),
            "roon_title": a["title"],
            "artist": a["subtitle"],
            "norm_artist": a["subtitle"].lower().replace(" ", ""),
            "genres": ["Jazz"],
            "zone": "Jazz",
            "lang": "west",
            "year": 1965 + i,
            "track_count": 6,
            "dir": str(alb_dir),
        }
        for i, a in enumerate(bridge.albums_cache)
    }
    taste = TasteAnalyzerEngine(db, bridge, smart_radio, state_dir=str(state_dir))
    taste.analyze = lambda force=False: {"ok": False, "recommendations": []}
    engine = CompanionFeaturesEngine(cfg, db, bridge, smart_radio, taste)

    # Booklet realpath jail: legitimate file served, symlink outside root rejected
    found = engine._scan_album_booklets(str(alb_dir / "01_opening.flac"))
    names = [b["name"] for b in found]
    assert "liner_notes.txt" in names
    assert "escape.txt" not in names
    tok = found[0]["url"].rsplit("/", 1)[-1]
    resolved = engine.resolve_booklet_file(tok)
    assert resolved is not None
    assert Path(resolved[0]).name == "liner_notes.txt"
    assert engine.resolve_booklet_file("nonexistent-token") is None

    # Pre-listen radio preview & lock-to-reroll
    p1 = engine.preview_local_radio(mood_id="jazz_night", genre="", mode="album")
    assert len(p1["items"]) == 5
    lock_key = p1["items"][0]["key"]
    p2 = engine.preview_local_radio(
        mood_id="jazz_night",
        genre="",
        mode="album",
        locked_keys=[lock_key],
        exclude_keys=[it["key"] for it in p1["items"][1:]],
    )
    assert any(it["key"] == lock_key for it in p2["items"])

    # 3-step library discovery trail (offline deterministic fallback)
    trail = engine.build_discovery_trail("Track 1", "Artist A", "Midnight Session", use_ai=False)
    assert len(trail["steps"]) >= 1
    assert trail["source"] == "local"

    # Weekly clues & filter bookmarks
    clues = engine.get_weekly_three_clues(force=True)
    assert "clues" in clues
    fb = db.add_filter_bookmark("Test Jazz", {"genre": "Jazz"})
    assert fb is not None
    hit = engine.run_filter_bookmark({"genre": "Jazz"})
    assert hit["total"] == 6


def test_hall_compare_dual_swap_and_scan(tmp_path: Path):
    cat = tmp_path / "hall_cat.json"
    cat.write_text(
        json.dumps(
            {
                "albums": [
                    {
                        "id": "alb-1",
                        "title": "Symphony No. 9",
                        "artist": "Ensemble Alpha",
                        "genre": "Classical",
                        "year": 1977,
                        "tracks": [{"title": "I. Allegro", "duration_seconds": 960}],
                    },
                    {
                        "id": "alb-2",
                        "title": "Symphony No. 9 (Live)",
                        "artist": "Ensemble Beta",
                        "genre": "Classical",
                        "year": 1995,
                        "tracks": [{"title": "I. Allegro", "duration_seconds": 900}],
                    },
                    {
                        "id": "alb-3",
                        "title": "Midnight Trio",
                        "artist": "Trio Gamma",
                        "genre": "Jazz",
                        "year": 1962,
                        "tracks": [{"title": "Opening", "duration_seconds": 480}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_hall_router(cat, lambda _a, _z: True))
    with TestClient(app) as client:
        cmp_res = client.post("/hall-app/api/ai/compare-card", json={"album_ids": ["alb-1", "alb-2"]})
        assert cmp_res.status_code == 200
        assert len(cmp_res.json()["items"]) == 2
        assert cmp_res.json()["ai_used"] is False

        dual = client.post("/hall-app/api/ai/curate-dual", json={"mood": "symphony", "minutes": 60})
        assert dual.status_code == 200
        plans = dual.json()["plans"]
        assert len(plans) == 2

        swap = client.post(
            "/hall-app/api/ai/swap-unit",
            json={"current_ids": ["alb-1", "alb-2"], "replace_id": "alb-2"},
        )
        assert swap.status_code == 200
        assert swap.json()["unit"]["id"] == "alb-3"

    # scan_catalogue_dir on synthetic audio folder
    scan_root = tmp_path / "scan_lib"
    alb_dir = scan_root / "Composer X" / "Sonatas"
    alb_dir.mkdir(parents=True)
    (alb_dir / "01 Prelude.flac").write_bytes(b"")
    out_cat = tmp_path / "generated_hall.json"
    summary = scan_catalogue_dir(scan_root, out_cat, default_genre="Classical")
    assert summary["ok"] is True
    assert summary["albums"] == 1
    generated = json.loads(out_cat.read_text(encoding="utf-8"))
    assert generated["albums"][0]["genre"] == "Classical"
    assert generated["albums"][0]["tracks"][0]["title"] == "Prelude"


def test_app_pwa_manifest_and_extended_endpoints():
    class MinimalBridge:
        def state(self):
            return {"connected": True, "zones": [{"id": "z1", "zone_id": "z1", "name": "Desk"}]}

        def control(self, zone_id, action):
            return zone_id == "z1"

        def volume(self, output_id, percent):
            return output_id == "o1"

        def image_url(self, _key):
            return None

        def play_album(self, _album_id, _zone_id):
            return True

        def close(self):
            pass

    app = create_app(Config(), MinimalBridge())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/manifest.json").status_code == 200
        icon = client.get("/static/icon-512.png")
        assert icon.status_code == 200
        assert icon.headers["content-type"] == "image/png"
        assert icon.content[:8] == b"\x89PNG\r\n\x1a\n"

        info = client.get("/api/info")
        assert info.status_code == 200
        assert info.json()["hall_enabled"] is False
        assert len(info.json()["moods"]) == 6

        live = client.get("/api/live_radio/current")
        assert live.status_code == 200
        assert len(live.json()["stations"]) == 10

        native = client.get("/api/native_radio/status")
        assert native.status_code == 200
        assert len(native.json()["stations"]) == 12
        assert native.json()["stations"][0]["id"] == "favorites"

        fb = client.post("/api/filter_bookmarks", json={"name": "Night Jazz", "criteria": {"genre": "Jazz"}})
        assert fb.status_code == 200
        fb_id = fb.json()["item"]["id"]
        assert client.delete(f"/api/filter_bookmarks/{fb_id}").status_code == 200
