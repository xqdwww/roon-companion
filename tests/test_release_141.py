"""Live Radio regressions for the 1.4.1 release."""

from __future__ import annotations

import ctypes
import importlib.util
import io
import json
import sys
import urllib.request
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFont

from roon_companion.app import _merge_live_radio_stations, create_app
from roon_companion.bridge import RoonBridge
from roon_companion.config import Config

DEFAULT_COLORS = ["#14151c", "#26384d", "#e6bf67"]
ROOTS = [
    "My Live Radio",
    " my live radio ",
    "Internet Radio",
    " internet radio ",
    "我的网络电台",
    " 我的实时电台 ",
]


class BrowseFixture:
    def __init__(self, tree, actions=None):
        self.tree, self.actions = tree, actions or {}
        self.current, self.played = None, []
        self.zones = {
            "zone-1": {"state": "paused", "display_name": "Listening Room", "outputs": []}
        }

    def browse_browse(self, options):
        self.current = options.get("item_key") or options["hierarchy"]
        action = self.actions.get(self.current, "list")
        if action == "play":
            self.played.append((self.current, options.get("zone_or_output_id")))
        return {"action": action, "list": {"count": len(self.tree.get(self.current, []))}}

    def browse_load(self, options):
        items = self.tree.get(self.current, [])
        offset = int(options.get("offset", 0))
        return {"items": items[offset : offset + 100], "list": {"count": len(items)}}


def make_bridge(tmp_path, root_title, stations, station_actions=None, action_results=None):
    api = BrowseFixture(
        {
            "browse": [{"title": root_title, "item_key": "live-root"}],
            "live-root": stations,
            **(station_actions or {}),
        },
        action_results,
    )
    bridge = RoonBridge(Config(state_dir=tmp_path / "state"))
    bridge.connected, bridge.api = True, api
    return bridge, api


def client_for(tmp_path, bridge, configured=None):
    config = Config(state_dir=tmp_path / "state", live_radio_config=configured)
    bridge.config = config
    bridge.start_scheduler, bridge.close = Mock(), Mock()
    return TestClient(create_app(config, bridge), base_url="http://localhost")


@pytest.mark.parametrize("root_title", ROOTS)
def test_live_radio_discovery_accepts_localized_normalized_roots(tmp_path, root_title):
    bridge, _ = make_bridge(
        tmp_path,
        root_title,
        [{"title": "BBC Radio 3", "subtitle": "Classical", "image_key": "bbc"}],
    )
    assert bridge.get_live_radio_stations() == [
        {"title": "BBC Radio 3", "subtitle": "Classical", "image_key": "bbc", "hint": ""}
    ]


@pytest.mark.parametrize(
    "root,action_title,nested",
    [
        ("My Live Radio", "Play Now", False),
        ("Internet Radio", "Play", False),
        ("我的网络电台", "立即播放", False),
        (" 我的实时电台 ", "立即播放", True),
    ],
)
def test_live_radio_play_chooses_play_action_after_other_action(
    tmp_path, root, action_title, nested
):
    actions = [
        {"title": "Queue", "item_key": "queue", "hint": "action"},
        {"title": action_title, "item_key": "play", "hint": "action"},
    ]
    tree = {"bbc": actions}
    if nested:
        tree = {"bbc": [{"item_key": "more", "hint": "action_list"}], "more": actions}
    bridge, api = make_bridge(
        tmp_path,
        root,
        [{"title": "BBC Radio 3", "item_key": "bbc"}],
        tree,
        {"queue": "play", "play": "play"},
    )
    ok, _ = bridge.play_live_radio("zone-1", "BBC Radio 3")
    assert ok and api.played == [("play", "zone-1")]


def test_live_radio_never_chooses_an_unrelated_action(tmp_path):
    bridge, api = make_bridge(
        tmp_path,
        "My Live Radio",
        [{"title": "BBC Radio 3", "item_key": "bbc"}],
        {"bbc": [{"title": "Queue", "item_key": "queue", "hint": "action"}]},
        {"queue": "play"},
    )
    assert not bridge.play_live_radio("zone-1", "BBC Radio 3")[0]
    assert not api.played


def test_live_radio_play_prefers_exact_then_containment(tmp_path):
    stations = [
        {"title": "Radio Paradise Main", "item_key": "main"},
        {"title": "Radio Paradise", "item_key": "plain"},
    ]
    bridge, api = make_bridge(
        tmp_path,
        "My Live Radio",
        stations,
        action_results={"main": "play", "plain": "play"},
    )
    assert bridge.play_live_radio("zone-1", "radio paradise")[0]
    assert bridge.play_live_radio("zone-1", "radio paradise ma")[0]
    assert bridge.play_live_radio("zone-1", "Radio Paradise Main Extended")[0]
    ok, message = bridge.play_live_radio("zone-1", "Missing Station")
    assert not ok and "Missing Station" in message
    assert api.played == [("plain", "zone-1"), ("main", "zone-1"), ("main", "zone-1")]


def test_live_radio_current_merges_builtin_presets_and_discovered_stations(tmp_path):
    live = [
        {"title": "BBC Radio 3", "subtitle": "Classical live", "image_key": "bbc", "hint": ""},
        {
            "title": "KEXP 90.3 FM",
            "subtitle": "Seattle independent",
            "image_key": "kexp",
            "hint": "",
        },
        {"title": "Main Mix · Radio Paradise", "subtitle": "Main", "image_key": "main", "hint": ""},
        {
            "title": "Mellow Mix · Radio Paradise",
            "subtitle": "Mellow",
            "image_key": "mellow",
            "hint": "",
        },
        {"title": "Radio Paradise", "subtitle": "Plain", "image_key": "plain", "hint": ""},
    ]
    bridge, _ = make_bridge(tmp_path, "My Live Radio", live)
    with client_for(tmp_path, bridge) as client:
        payload = client.get("/api/live_radio/current").json()

    assert payload["live"] == live and len(payload["configured"]) == 11
    stations = payload["stations"]
    assert payload["ready_count"] == 5 and len(stations) == 14
    assert all(row["in_roon"] for row in stations[: payload["ready_count"]])
    assert all(not row["in_roon"] for row in stations[payload["ready_count"] :])
    by_roon_title = {row["roon_title"]: row for row in stations if row["in_roon"]}
    for title, key, subtitle in [
        ("BBC Radio 3", "bbc", "Classical live"),
        ("KEXP 90.3 FM", "kexp", "Seattle independent"),
        ("Radio Paradise", "plain", "Plain"),
    ]:
        card = by_roon_title[title]
        assert (
            card["title"] == card["roon_title"] == card["display_title"] == card["brand"] == title
        )
        assert card["tagline"] == subtitle and card["badge"] == "MY LIVE RADIO"
        assert card["colors"] == DEFAULT_COLORS and card["image_key"] == key
        assert card["cover_url"] == f"/api/cover/{key}?size=240"
        assert card["id"] == card["url"] == "" and card["from_roon"] is True
    for mix in ("Main", "Mellow"):
        card = by_roon_title[f"{mix} Mix · Radio Paradise"]
        assert card["id"] == f"rp_{mix.lower()}" and card["brand"] == "RADIO PARADISE"
        assert card["image_key"] == mix.lower()
        assert card["cover_url"] == f"/api/cover/{mix.lower()}?size=240"
    configured_by_id = {row["id"]: row for row in payload["configured"]}
    for card in stations[payload["ready_count"] :]:
        assert card["url"] == configured_by_id[card["id"]]["url"]


def test_live_radio_matching_reserves_names_before_display_titles_and_nfc(tmp_path):
    configured = tmp_path / "live-radio.json"
    presets = [
        {"id": "display-first", "name": "Main", "display_title": "Radio Paradise"},
        {"id": "plain", "name": "RADIO PARADISE"},
        {"id": "accent", "name": "Café", "display_title": "Cafe\u0301 Live"},
        {"id": "same-display", "name": "Other", "display_title": "Café Live"},
    ]
    configured.write_text(json.dumps(presets), encoding="utf-8")
    live = [{"title": "Radio Paradise"}, {"title": "CAFÉ LIVE"}]
    bridge, _ = make_bridge(tmp_path, "My Live Radio", live)
    with client_for(tmp_path, bridge, configured) as client:
        stations = client.get("/api/live_radio/current").json()["stations"]
    ready = {row["id"]: row for row in stations if row["in_roon"]}
    assert set(ready) == {"plain", "accent"} and len(ready) == len(live)
    assert ready["plain"]["roon_title"] == "Radio Paradise"
    assert ready["accent"]["roon_title"] == "CAFÉ LIVE"
    assert [row["id"] for row in stations if not row["in_roon"]] == [
        "display-first",
        "same-display",
    ]


def test_live_radio_play_route_uses_selected_card_roon_title(tmp_path):
    title = "MAIN Mix · Radio Paradise"
    bridge, api = make_bridge(
        tmp_path,
        "Internet Radio",
        [{"title": title, "item_key": "main"}],
        action_results={"main": "play"},
    )
    bridge.play_live_radio = Mock(wraps=bridge.play_live_radio)
    with client_for(tmp_path, bridge) as client:
        cards = client.get("/api/live_radio/current").json()["stations"]
        card = cards[0]
        assert card["id"] == "rp_main" and card["title"] != card["roon_title"] == title
        assert all(not row["in_roon"] for row in cards[1:])
        response = client.post(
            "/api/live_radio/play", json={"zone_id": "zone-1", "title": card["roon_title"]}
        )
    assert response.json()["ok"] and api.played == [("main", "zone-1")]
    bridge.play_live_radio.assert_called_once_with("zone-1", title)


@pytest.fixture
def manager(monkeypatch):
    # Import as a standalone script, including on macOS CI where an eager load would succeed.
    script = Path(__file__).parents[1] / "tools" / "roon_radio_manager.py"
    spec = importlib.util.spec_from_file_location("roon_radio_manager", script)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(ctypes, "CDLL", Mock(side_effect=AssertionError("eager framework load")))
    spec.loader.exec_module(module)
    return module


def test_public_presets_and_package_fallback(manager, monkeypatch, tmp_path):
    stations = manager.load_stations()
    assert len(stations) == 11
    for key in ("id", "name", "url"):
        values = [s[key] for s in stations]
        assert all(values) and len(set(values)) == 11
    assert [s["id"] for s in stations[:3]] == ["rp_main", "rp_mellow", "rp_global"]
    assert stations[2]["url"] == "http://stream.radioparadise.com/global-flacm"
    assert stations[2]["display_title"] == "Global Mix · Radio Paradise"
    monkeypatch.setattr(manager, "REPO_STATIONS", tmp_path / "missing.json")
    assert manager.load_stations() == stations


@pytest.mark.parametrize("mix", ["main", "mellow", "global"])
@pytest.mark.parametrize("field", ["name", "display_title"])
def test_radio_paradise_mixes_never_cross_match(manager, mix, field):
    stations = manager.load_stations()
    preset = next(s for s in stations if s["id"] == f"rp_{mix}")
    live = [{"title": preset[field].upper()}]
    cards = _merge_live_radio_stations(stations, live)
    assert len(cards) == 11
    assert [card["id"] for card in cards if card["in_roon"]] == [preset["id"]]


def test_manager_help_needs_no_frameworks_or_service(manager, capsys):
    with pytest.raises(SystemExit) as result:
        manager.main(["--help"])
    output = capsys.readouterr()
    assert result.value.code == 0 and not output.err
    assert "--gen-covers" in output.out and "--add-all" in output.out


@pytest.mark.parametrize(
    "options,expected", [([], "Bearer env-value"), (["--token", "explicit"], "Bearer explicit")]
)
def test_manager_list_matches_both_titles_and_authenticates(
    manager, monkeypatch, capsys, options, expected
):
    main, mellow, global_mix = manager.load_stations()[:3]
    live = [{"title": main["name"]}, {"title": f" {mellow['display_title'].lower()} "}]
    response = {"live": live, "configured": [global_mix]}
    request = Mock(return_value=io.BytesIO(json.dumps(response).encode()))
    monkeypatch.setattr(urllib.request, "urlopen", request)
    monkeypatch.setenv("ROON_COMPANION_TOKEN", "env-value")
    assert manager.main(["--api", "http://localhost:8899/", "--list", *options]) == 0
    sent = request.call_args.args[0]
    assert sent.full_url == "http://localhost:8899/api/live_radio/current"
    assert sent.get_header("Authorization") == expected
    output = capsys.readouterr()
    assert not output.err and expected not in output.out
    assert f"[saved] {main['name']}" in output.out
    assert f"[saved] {mellow['name']}" in output.out
    assert f"[missing] {global_mix['name']}" in output.out


def test_manager_offline_list_does_not_claim_every_station_is_missing(manager, monkeypatch, capsys):
    monkeypatch.delenv("ROON_COMPANION_TOKEN", raising=False)
    request = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(urllib.request, "urlopen", request)
    assert manager.main(["--list"]) == 0
    assert not request.call_args.args[0].has_header("Authorization")
    output = capsys.readouterr()
    assert output.out.count("[unknown]") == 11 and "Cannot reach" in output.err


def test_manager_generates_jpegs_without_system_fonts(manager, monkeypatch, tmp_path):
    subset = tmp_path / "stations.json"
    subset.write_text(json.dumps(manager.load_stations()[1:3]), encoding="utf-8")
    original = ImageFont.truetype

    def without_system_fonts(font, *args, **kwargs):
        if isinstance(font, str):
            raise OSError("No system fonts")
        return original(font, *args, **kwargs)  # Pillow's embedded default font

    monkeypatch.setattr(ImageFont, "truetype", without_system_fonts)
    state = tmp_path / "output"
    assert manager.main(["--gen-covers", "--stations", str(subset), "--state-dir", str(state)]) == 0
    covers = sorted((state / "covers").iterdir())
    assert [path.name for path in covers] == ["rp_global.jpg", "rp_mellow.jpg"]
    for path in covers:
        with Image.open(path) as image:
            image.load()
            assert image.format == "JPEG" and image.size == (800, 800) and image.mode == "RGB"
            assert len(image.resize((16, 16)).getcolors()) > 100


@pytest.mark.parametrize(
    "action",
    [
        ["--record"],
        ["--record-cover"],
        ["--add-all"],
        ["--add", "Test", "https://example.org"],
        ["--record-delete"],
        ["--delete", "Test"],
    ],
)
def test_gui_commands_fail_cleanly_off_macos(manager, monkeypatch, capsys, action):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SystemExit) as result:
        manager.main(action)
    error = capsys.readouterr().err
    assert result.value.code == 2
    assert "GUI automation requires macOS" in error and "Traceback" not in error


def test_manager_calibration_and_import_skip_saved_before_limit(manager, monkeypatch, tmp_path):
    ui = Mock()
    ui.record_point.side_effect = [[i, 100] for i in range(5)]
    monkeypatch.setattr(manager, "RoonDesktop", Mock(return_value=ui))
    common = ["--state-dir", str(tmp_path), "--no-cover"]
    assert manager.main(["--record", *common]) == 0
    points = json.loads((tmp_path / "calibration.json").read_text(encoding="utf-8"))
    assert len(points) == 5
    main, mellow, global_mix = manager.load_stations()[:3]
    titles = [main["display_title"], mellow["name"]]
    monkeypatch.setattr(manager, "live_titles", lambda args: titles)
    log = tmp_path / "desktop.log"
    log.touch()
    assert (
        manager.main(
            ["--add-all", "--limit", "1", "--probe-wait", "7", "--roon-log", str(log), *common]
        )
        == 0
    )
    assert ui.paste.call_args_list == [call(global_mix["url"]), call(global_mix["name"])]
    assert ui.click_until.call_args_list == [
        call(points["add"], "AddTopLevel: dialog_add_or_browse"),
        call(points["probe"], "AddTopLevel: dialog_edit_channel", 7),
        call(points["save"], "AddTopLevel: win_spinner"),
    ]


def test_manager_log_wait_ignores_stale_dialog_and_observes_new_event(
    manager, monkeypatch, tmp_path
):
    monkeypatch.setattr(manager, "mac_frameworks", Mock())
    log = tmp_path / "desktop.log"
    marker = "AddTopLevel: dialog_edit_channel"
    log.write_text(marker + "\n", encoding="utf-8")
    ui = manager.RoonDesktop(log)
    ui.pause = Mock()
    ui.click = Mock()
    with pytest.raises(RuntimeError, match="Timed out"):
        ui.click_until([10, 20], marker, timeout=0.001)

    def append_event(point):
        with log.open("a", encoding="utf-8") as stream:
            stream.write(marker + "\n")

    ui.click = append_event
    ui.click_until([10, 20], marker)
    ui.cg.CGEventGetLocation.return_value = manager.Point(0, 0)
    with pytest.raises(KeyboardInterrupt):
        ui.position()


def test_manager_stops_if_roon_picker_changed_folders(manager, monkeypatch, tmp_path):
    monkeypatch.setattr(manager, "mac_frameworks", Mock())
    log = tmp_path / "desktop.log"
    log.touch()
    ui = manager.RoonDesktop(log)
    ui.pause = Mock()
    marker = "GetEntries: doing LsDir"
    stage = tmp_path / "stage"

    def refresh(folder):
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"{marker} of disk, {folder.resolve()}\n")

    ui.click = refresh
    with pytest.raises(RuntimeError, match="Roon picker"):
        ui.click_until(tmp_path, marker, folder=stage)
    ui.click_until(stage, marker, folder=stage)


def test_manager_default_setup_imports_with_staged_cover(manager, monkeypatch, tmp_path):
    ui = Mock()
    ui.record_point.return_value = [100, 200]
    monkeypatch.setattr(manager, "RoonDesktop", Mock(return_value=ui))
    monkeypatch.setattr(manager, "live_titles", lambda args: ["Other station"])
    log = tmp_path / "desktop.log"
    log.touch()
    common = ["--state-dir", str(tmp_path), "--roon-log", str(log)]
    assert manager.main(["--record", *common]) == 0
    stage = tmp_path / "stage"
    assert not list(stage.iterdir())
    selected = []

    def check_picker(point, marker, *args, **kwargs):
        if marker == "GetEntries: doing LsDir":
            assert kwargs["folder"] == stage
            (sample,) = stage.iterdir()
            selected.append(sample.name)
            assert sample.read_bytes() == (tmp_path / "covers" / sample.name).read_bytes()

    ui.click_until.side_effect = check_picker
    assert manager.main(["--add-all", "--limit", "1", *common]) == 0
    assert selected == ["rp_main.jpg"] and not list(stage.iterdir())


def test_manager_will_not_delete_an_ambiguous_title(manager, tmp_path, monkeypatch):
    ui = Mock()
    ui.record_point.return_value = [100, 200]
    monkeypatch.setattr(manager, "RoonDesktop", Mock(return_value=ui))
    common = ["--state-dir", str(tmp_path)]
    assert manager.main(["--record-delete", *common]) == 0
    monkeypatch.setattr(manager, "live_titles", lambda args: ["Radio", "Radio Mix"])
    with pytest.raises(SystemExit):
        manager.main(["--delete", "Radio", *common])
    ui.click.assert_not_called()
    ui.click_until.assert_not_called()
