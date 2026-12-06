"""Public release regression cases using a synthetic listening-guide store."""

import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from roon_companion.app import create_app
from roon_companion.bridge import RoonBridge, select_browse_item
from roon_companion.classical_guides import ClassicalGuideStore
from roon_companion.companion_features import CompanionFeaturesEngine
from roon_companion.config import Config, load_config
from roon_companion.lyrics_db import CompanionDB, norm_key

GUIDES = "/api/music-library/companion/"
ALBUM = "Evening Suite"
TITLE = "II. Lento"


def app_client(config, bridge=None):
    return TestClient(create_app(config, bridge), base_url="http://localhost")


def setup_store(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE tracks(id TEXT PRIMARY KEY, album_id, disc, track, details, base);
            CREATE TABLE aliases(key TEXT, id TEXT, PRIMARY KEY(key,id));
            CREATE TABLE comparisons(id TEXT PRIMARY KEY, payload);
            CREATE TABLE file_manifest(relative_path TEXT PRIMARY KEY, track_id);
            CREATE TABLE track_keys(id TEXT PRIMARY KEY, nas_id, release_track_id, path, local_relative_path);
        """)
        for index, (gid, duration, relative) in enumerate([
            ("guide-a", 120, "Records/First/01 Lento.flac"),
            ("guide-b", 186, "Records/Second/01 Lento.flac"),
            ("guide-c", 90, "Records/Second/02 Scherzo.flac"),
        ], 1):
            title = TITLE if index < 3 else "Scherzo"
            base = {
                "track": {"movement": title, "subtitle": "Example ensemble"},
                "work": {"id": "suite", "title": ALBUM},
                "matched_work": True, "current_recording_review": index == 2,
                "sections": [{"kind": "listening", "items": [{"text": f"Cue {index}.",
                              "sources": [{"title": "Example liner notes", "quote": "Unused quotation"}]}]}],
                "private_path": relative,
            }
            db.execute("INSERT INTO tracks VALUES(?,?,?,?,?,?)", (
                gid, "edition", 1, 1 if index < 3 else 2,
                json.dumps({"duration": duration, "performer": "Example ensemble", "title": title}),
                json.dumps(base),
            ))
            db.execute("INSERT INTO file_manifest VALUES(?,?)", (relative, gid))
            db.executemany("INSERT INTO aliases VALUES(?,?)", [
                (f"nas-{index}", gid), (f"release-{index}", gid), ("path:" + relative.lower(), gid),
            ])
        db.executemany("INSERT INTO aliases VALUES(?,?)", [
            ("shared-release", "guide-a"), ("shared-release", "guide-b"),
            ("path:Shared/File.flac", "guide-a"), ("path:shared/file.flac", "guide-b"),
        ])
        db.execute("INSERT INTO comparisons VALUES(?,?)", ("guide-a", json.dumps([
            {"track_id": "guide-b", "label": "Second recording", "collection": "Playable"},
            {"track_id": "missing", "label": "Unknown"},
        ])))


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    store_path = tmp_path / "guide store #1.sqlite"
    setup_store(store_path)
    cfg = Config(music_root=root, state_dir=state, classical_guides_store=store_path)
    db = CompanionDB(str(state / "companion.db"), str(root))
    with closing(db._conn()) as con, con:
        for title, rel in [(TITLE, "Records/First/01 Lento.flac"), (TITLE, "Records/Second/01 Lento.flac"),
                           ("Scherzo", "Records/Second/02 Scherzo.flac")]:
            con.execute(
                "INSERT INTO tracks_index(title,artist,album,norm_title,norm_artist,norm_album,path) VALUES(?,?,?,?,?,?,?)",
                (title, "Example ensemble", ALBUM, norm_key(title), norm_key("Example ensemble"),
                 norm_key(ALBUM), str(root / rel)),
            )
    return cfg, db


def test_classical_store_config_accepts_json_env_override_and_empty(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"classical_guides_store": "library/guides.sqlite"}))
    monkeypatch.delenv("CLASSICAL_GUIDES_STORE", raising=False)
    assert load_config(path).classical_guides_store.as_posix() == "library/guides.sqlite"
    monkeypatch.setenv("CLASSICAL_GUIDES_STORE", str(tmp_path / "override.sqlite"))
    assert load_config(path).classical_guides_store == tmp_path / "override.sqlite"
    monkeypatch.setenv("CLASSICAL_GUIDES_STORE", "")
    assert load_config(path).classical_guides_store is None


@pytest.mark.parametrize("kind", ["unconfigured", "missing", "malformed"])
def test_inactive_guide_routes(tmp_path, kind):
    store = None if kind == "unconfigured" else tmp_path / "absent.sqlite"
    if kind == "malformed":
        store.write_text("invalid SQLite")
    client = app_client(Config(state_dir=tmp_path / "state", classical_guides_store=store))
    assert client.get(GUIDES + "now_guide", params={"title": TITLE}).json() == {"matched": False}
    assert client.get(GUIDES + "album_guides", params={"album": ALBUM}).json()["matched"] is False
    assert client.post(GUIDES + "album_guides", json={}).json()["matched"] is False
    assert client.get(GUIDES + "hall_resolve", params={"release_track_id": "release-1"}).json() == {"matched": False}
    assert client.post(GUIDES + "hall_album_lead", json={}).json() == {"matched": False}
    assert client.get("/api/music-library/active/guide-a").status_code == 404
    assert client.get(GUIDES + "playable_meta/guide-a").status_code == 404
    assert client.post(GUIDES + "play_guide_track", json={"guide_id": "guide-a"}).json()["ok"] is False
    if kind == "missing":
        assert not store.exists()


def test_store_resolves_agreement_and_rejects_shared_keys(library):
    cfg, db = library
    store = ClassicalGuideStore(cfg.classical_guides_store, cfg.music_root)
    path = "Records/First/01 Lento.flac"
    assert store.resolve_guide_id(release_track_id="release-1", path=path) == "guide-a"
    assert store.resolve_guide_id(release_track_id="release-2", path=path) == ""
    assert store.resolve_guide_id(release_track_id="missing", path=path) == ""
    assert store.resolve_guide_id(path="Shared/File.flac") == ""
    assert store.resolve_guide_id(release_track_id="shared-release", path=path) == ""
    assert store.load_active_guide_payload("shared-release") is None
    assert store.resolve_local_guide_id(1, str(cfg.music_root / "Records/Unknown/Lento.flac")) == ""
    assert store.lookup_playable_meta("guide-a")["relative_path"] == path
    guide = store.load_active_guide_payload("guide-a")
    assert "private_path" not in guide
    assert "quote" not in guide["sections"][0]["items"][0]["sources"][0]
    assert guide["sections"][-1]["items"] == [
        {"track_id": "guide-b", "label": "Second recording", "collection": "Playable"}
    ]
    assert store.disambiguate_candidate_nas_ids([1, 2], length=186) == (2, True)
    assert store.disambiguate_candidate_nas_ids([1, 2]) == (None, False)


def test_now_guide_resolves_duration_and_rejects_tie_and_wrong_title(library):
    cfg, db = library
    client = app_client(cfg)
    params = {"title": TITLE, "album": ALBUM}
    assert client.get(GUIDES + "now_guide", params={**params, "length": 120}).json()["guide_id"] == "guide-a"
    assert client.get(GUIDES + "now_guide", params={**params, "length": 186}).json()["guide_id"] == "guide-b"
    assert client.get(GUIDES + "now_guide", params=params).json() == {"matched": False}
    assert client.get(GUIDES + "now_guide", params={**params, "title": "Unrelated"}).json() == {"matched": False}
    engine = CompanionFeaturesEngine(cfg, db, None, None, None)
    assert engine._find_nas_track_row("Unrelated", album=ALBUM) is None
    assert engine._find_nas_track_row(TITLE, album=ALBUM, strict_classical=True) is None


def test_album_guides_only_bind_visible_rows_and_hall_chooses_review(library):
    cfg, _ = library
    client = app_client(cfg)
    result = client.post(GUIDES + "album_guides", json={"album": ALBUM, "tracks": [
        {"idx": 2, "title": "1-1 " + TITLE, "duration_text": "3:06"},
        {"idx": 3, "title": "Unrelated"},
    ]}).json()
    assert result["row_guides"] == {"2": {"guide_id": "guide-b", "has_review": True, "has_work_evidence": True}}
    assert result["summary"] == {"matched_tracks": 1, "reviewed_tracks": 1, "evidence_tracks": 1,
                                 "lead_idx": 2, "lead_guide_id": "guide-b"}
    assert client.get(GUIDES + "album_guides", params={"album": ALBUM}).json()["row_guides"] == {}
    assert not client.post(GUIDES + "album_guides", json={"album": ALBUM}).json()["matched"]
    hello = {"release_track_id": "release-1", "path": "Records/First/01 Lento.flac"}
    result = client.get(GUIDES + "hall_resolve", params=hello).json()
    assert result["guide_id"] == "guide-a"
    assert client.get(GUIDES + "hall_resolve", params={**hello, "release_track_id": "release-2"}).json() == {"matched": False}
    assert client.post(GUIDES + "hall_album_lead", json={"tracks": [hello, {"release_track_id": "release-2"}]}).json()["guide_id"] == "guide-b"


def test_comparison_plays_only_a_unique_album_and_track(library):
    cfg, db = library
    bridge = RoonBridge(cfg, db=db)
    bridge.resolve_zone_id = lambda z=None: "room" if not z or z == "room" else None
    bridge.albums_cache = [{"title": ALBUM, "subtitle": "Example ensemble", "image_key": "art"}]
    bridge.get_release_tracks = Mock(return_value=[{"title": "1-1 " + TITLE, "play_track": "1-1 " + TITLE,
                                                   "track_variant": "selected"}])
    bridge.play_track_in_album = Mock(return_value=(True, "OK"))
    client = app_client(cfg, bridge)
    body = {"guide_id": "guide-a", "zone_id": "room"}
    assert client.post(GUIDES + "play_guide_track", json=body).json()["ok"]
    args, kwargs = bridge.play_track_in_album.call_args
    assert args == ("room", ALBUM, "1-1 " + TITLE, "Play Now")
    assert kwargs["track_variant"] == "selected" and kwargs["release_key"].startswith("rk_")
    bridge.get_release_tracks.return_value *= 2
    assert not client.post(GUIDES + "play_guide_track", json=body).json()["ok"]
    bridge.albums_cache.append(dict(bridge.albums_cache[0], image_key="other"))
    assert not client.post(GUIDES + "play_guide_track", json=body).json()["ok"]
    assert client.post(GUIDES + "play_guide_track", json={**body, "zone_id": "absent"}).status_code == 409
    assert bridge.play_track_in_album.call_count == 1


def test_new_routes_require_bearer_including_read_only_methods(library):
    from dataclasses import replace

    cfg, _ = library
    credential = "example-" * 4
    client = app_client(replace(cfg, access_token=credential))
    for method, url, payload in [
        ("GET", "/api/music-library/active/guide-a", None),
        ("GET", GUIDES + "now_guide", None),
        ("GET", GUIDES + "album_guides", None),
        ("POST", GUIDES + "album_guides", {}),
        ("GET", GUIDES + "hall_resolve", None),
        ("POST", GUIDES + "hall_album_lead", {}),
        ("GET", GUIDES + "playable_meta/guide-a", None),
        ("POST", GUIDES + "play_guide_track", {"guide_id": "guide-a"}),
    ]:
        assert client.request(method, url, json=payload).status_code == 401
        assert client.request(method, url, params={"token": credential}, json=payload).status_code == 401
        assert client.request(method, url, json=payload, headers={"Authorization": f"Bearer {credential}"}).status_code == 200


def test_grounded_display_cue_skips_probing_and_refreshes_on_store_update(library, monkeypatch):
    cfg, db = library
    engine = CompanionFeaturesEngine(cfg, db, SimpleNamespace(), None, None)
    before = cfg.classical_guides_store.read_bytes()
    fallback = Mock(side_effect=AssertionError("No file probing when a grounded cue is available"))
    monkeypatch.setattr(CompanionFeaturesEngine, "_track_specs", fallback)
    client = app_client(cfg)
    args = {"title": TITLE, "album": ALBUM, "length": 186}
    response = client.get("/api/display/instrumental_cue", params=args)
    assert response.json()["cue"] == "Cue 2."
    assert engine.get_instrumental_cue(TITLE, album=ALBUM, length=120)["cue"] == "Cue 1."
    assert cfg.classical_guides_store.read_bytes() == before
    with closing(sqlite3.connect(cfg.classical_guides_store)) as con, con:
        base = con.execute("SELECT base FROM tracks WHERE id='guide-a'").fetchone()[0]
        con.execute("UPDATE tracks SET base=? WHERE id='guide-a'", (base.replace("Cue 1.", "New cue."),))
    mtime = cfg.classical_guides_store.stat().st_mtime_ns + 1_000_000
    os.utime(cfg.classical_guides_store, ns=(mtime, mtime))
    assert engine.get_instrumental_cue(TITLE, album=ALBUM, length=120)["cue"] == "New cue."
    fallback.assert_not_called()


def test_classical_search_catalogue_and_movement_qualifiers(tmp_path):
    cfg = Config(state_dir=tmp_path)
    db = CompanionDB(str(tmp_path / "companion.db"))
    tracks = [
        ("Bach: Suite BWV 1007: II. Courante", "Example ensemble", "Suites"),
        ("Bach: Suite BWV 1007: III. Sarabande", "Example ensemble", "Suites"),
        ("Bach: Suite BWV 10070: II. Courante", "Example ensemble", "Other suites"),
    ]
    with closing(db._conn()) as con, con:
        con.executemany("INSERT INTO tracks_index(title,artist,album,path) VALUES(?,?,?,?)",
                        [(*track, f"track-{idx}") for idx, track in enumerate(tracks)])
    client = app_client(cfg)
    def search(q):
        return [row["title"] for row in client.get("/api/library/omni_search", params={"q": q}).json()["tracks"]]
    assert search("Bach BWV 1007 second movement") == [tracks[0][0]]
    assert search("Bach BWV 1007 nonexistent") == []
    assert search("Bach BWV 1007x") == []


def test_numbered_browse_ignores_actions_and_preserves_artist_filter():
    items = [{"title": "1-2 Lento", "subtitle": "Example ensemble"},
             {"title": "1-2", "hint": "action"}]
    assert select_browse_item(items, "1-2", track=True) == items[0]
    assert select_browse_item(items, "Lento", track=True, artist="Other") is None


def test_specs_retains_file_metadata_and_matches_the_grounded_guide(library, monkeypatch):
    cfg, db = library
    second_file = cfg.music_root / "Records/Second/01 Lento.flac"
    second_file.parent.mkdir(parents=True)
    second_file.touch()
    probe = Mock(return_value={"format": "FLAC"})
    monkeypatch.setattr(CompanionFeaturesEngine, "_probe_track_file", probe)
    assert db.indexed_count == 0
    client = app_client(cfg)
    result = client.get("/api/track/specs", params={"title": TITLE, "album": ALBUM, "length": 186}).json()
    assert result["guide_note"]["text"] == "Cue 2."
    assert result["active_guide_id"] == "guide-b"
    assert result["file_specs"]["format"] == "FLAC"
    probe.assert_called_once_with(str(second_file))


def test_embedded_hall_matches_private_catalogue_identifiers_and_requires_bearer(library, tmp_path):
    from dataclasses import replace

    cfg, _ = library
    catalogue = tmp_path / "hall.json"
    catalogue.write_text(json.dumps({"albums": [{"id": "example", "title": ALBUM, "artist": "Example ensemble",
        "genre": "Classical", "year": 2000, "tracks": [{"title": TITLE, "duration_seconds": 0,
        "release_track_id": "release-2", "relative_path": "Records/Second/01 Lento.flac"}]}]}))
    credential = "example-" * 4
    client = app_client(replace(cfg, access_token=credential, hall_enabled=True, hall_catalogue=catalogue))
    url = "/hall-app/api/classical-guide?album_id=example"
    headers = {"Authorization": "Bearer " + credential}
    assert client.get(url).status_code == 401
    assert client.get(url, headers=headers).json()["guide_id"] == "guide-b"
    response = client.get("/hall-app/?embed=1")
    assert 'src="/static/active-guide.js"' in response.text
    tracks = client.get("/hall-app/api/catalogue", headers=headers).json()["albums"][0]["tracks"]
    assert tracks == [{"title": TITLE, "duration_seconds": 0}]


def test_playback_rejects_live_release_duplicates_even_with_a_cache_release_key(tmp_path):
    from roon_companion.bridge import _release_identity, _release_key

    bridge = RoonBridge(Config(state_dir=tmp_path))
    bridge.api = SimpleNamespace(browse_browse=Mock())
    approved = {"title": ALBUM, "subtitle": "Example ensemble", "image_key": "art"}
    bridge._load_all_browse = Mock(return_value=[approved, dict(approved, image_key="other")])
    result, message = bridge._browse_navigate_and_act(
        "room", [ALBUM, TITLE], hierarchy="albums", artist=approved["subtitle"],
        release_key=_release_key(_release_identity(approved)), require_unique_release=True,
    )
    assert not result and "多个匹配版本" in message
    bridge.api.browse_browse.assert_called_once_with({"hierarchy": "albums", "pop_all": True, "zone_or_output_id": "room"})


def test_recording_title_keeps_mix_and_disc_identity():
    from roon_companion.recording import match_display_track

    wrong_mix = {"title": "2-3. Theme (Live)"}
    wanted = {"title": "2-3. Theme (Studio)"}
    assert match_display_track("2-3 Theme (Studio)", [wrong_mix]) is None
    assert match_display_track("2-3 Theme (Studio)", [wrong_mix, wanted]) == wanted


def test_lyric_cache_keeps_newer_edited_revision_and_replaces_an_online_fallback(tmp_path):
    cfg = Config(state_dir=tmp_path)
    db = CompanionDB(str(tmp_path / "companion.db"))
    bridge = RoonBridge(cfg, db=db)
    identity = ("Song", "Artist", "Album")
    bridge.lyrics_cache[identity] = {"lines": [{"text": "Online"}], "source": "LRCLIB"}
    new_lyrics = {"lines": [{"text": "Local", "trans": "本地"}], "selection_revision": 2}
    bridge.publish_lyrics(identity, new_lyrics, fill_only=True)
    bridge.publish_lyrics(identity, {"lines": [{"text": "Older"}], "selection_revision": 1})
    assert bridge.lyrics_cache[identity]["lines"] == new_lyrics["lines"]
