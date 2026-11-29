"""Unit & API tests for unified v1.0 Settings Center, multi-provider AI, and 8-platform music catalog."""

from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from roon_companion import ai_client, music_catalog
from roon_companion.app import create_app
from roon_companion.config import Config
from roon_companion.settings_manager import (
    SettingsManager,
    SettingsValidationError,
    mask_secret,
    validate_external_url,
)


class _DummyResp:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload or {}
        self.content = json.dumps(self._payload).encode("utf-8")

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeBridge:
    connected = False
    albums_cache: list[dict[str, Any]] = []
    artists_cache: list[dict[str, Any]] = []
    genres_cache: list[dict[str, Any]] = []
    composers_cache: list[dict[str, Any]] = []
    auto_radio_enabled = True
    playlist_rotation_days = 7
    playlist_random_start = True

    def state(self) -> dict[str, Any]:
        return {
            "connected": False,
            "zones": [{"zone_id": "z-main", "id": "z-main", "name": "Living Room"}],
        }

    def control(self, zone_id: str, action: str) -> bool:
        return True

    def volume(self, output_id: str, percent: int) -> bool:
        return True

    def play_album(self, album_id: str, zone_id: str) -> bool:
        return True

    def image_url(self, image_key: str, width: int = 480, height: int = 480) -> None:
        return None

    def set_auto_radio(self, enabled: bool) -> bool:
        self.auto_radio_enabled = bool(enabled)
        return self.auto_radio_enabled

    def close(self) -> None:
        pass


def test_mask_secret_and_ssrf_url_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    tok = "sk-demo-" + "9" * 16
    masked = mask_secret(tok)
    assert masked.startswith("sk-") and masked.endswith("9999")
    assert tok not in masked
    assert mask_secret("short") == "••••••"
    assert mask_secret("") == ""

    # Cloud metadata, non-HTTP schemes, and embedded userinfo must always fail closed
    with pytest.raises(SettingsValidationError):
        validate_external_url("http://169.254.169.254/latest/meta-data", allow_private=True)
    with pytest.raises(SettingsValidationError):
        validate_external_url("file:///etc/passwd", allow_private=True)
    with pytest.raises(SettingsValidationError):
        validate_external_url("https://user:pass@api.openai.com/v1", allow_private=False)
    with pytest.raises(SettingsValidationError):
        validate_external_url("http://127.0.0.1:11434/v1", allow_private=False)

    # RFC1918 private host blocked when allow_private=False, allowed for self-hosted presets
    priv_host = ".".join(["192", "168", "1", "50"])
    with pytest.raises(SettingsValidationError):
        validate_external_url(f"http://{priv_host}:11434/v1", allow_private=False)
    assert validate_external_url(f"http://{priv_host}:11434/v1", allow_private=True).startswith("http://")
    assert validate_external_url("http://127.0.0.1:11434/v1", allow_private=True) == "http://127.0.0.1:11434/v1"

    # Proxy Fake-IP (198.18.0.0/15): allowed for resolved public FQDNs, still blocked as direct IP literal
    with pytest.raises(SettingsValidationError):
        validate_external_url("http://198.18.1.132/v1", allow_private=False)

    import socket as _sock

    from roon_companion import settings_manager as sm_mod

    monkeypatch.setattr(
        sm_mod.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("198.18.1.132", port))],
    )
    assert validate_external_url("https://api.openai.com/v1", allow_private=False) == "https://api.openai.com/v1"

    # DNS rebinding to metadata or loopback must remain blocked even for public FQDNs
    monkeypatch.setattr(
        sm_mod.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("169.254.169.254", port))],
    )
    with pytest.raises(SettingsValidationError):
        validate_external_url("https://rebind.example/v1", allow_private=False)


def test_settings_manager_persistence_0600_and_host_exfil_guard(tmp_path: Path) -> None:
    demo_key = "sk-alpha-" + "a" * 16
    mgr = SettingsManager(tmp_path, hard_max_volume=85)

    snap = mgr.update(
        {
            "ai": {
                "enabled": True,
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": demo_key,
                "model": "gpt-4o-mini",
            },
            "music": {
                "provider": "netease",
                "country": "CN",
                "open_mode": "app_uri",
            },
            "playback": {"max_volume": 75, "playlist_rotation_days": 14},
        }
    )
    assert snap["settings"]["ai"]["has_api_key"] is True
    assert "api_key" not in snap["settings"]["ai"]
    assert demo_key not in json.dumps(snap)

    # Persisted file must be owner-only 0600
    assert mgr.file_path.is_file()
    assert stat.S_IMODE(mgr.file_path.stat().st_mode) == 0o600

    # Reload from disk preserves runtime overrides
    mgr2 = SettingsManager(tmp_path, hard_max_volume=85)
    assert mgr2.get_ai()["api_key"] == demo_key
    assert mgr2.get_music()["provider"] == "netease"
    assert mgr2.get_playback()["max_volume"] == 75

    # Anti-exfiltration guard: changing host without re-entering or clearing api_key must raise 400
    with pytest.raises(SettingsValidationError) as exc_info:
        mgr2.update({"ai": {"provider": "openai_compat", "base_url": "https://evil.example/v1"}})
    assert exc_info.value.status_code == 400

    # Clearing key explicitly allows changing host safely
    snap2 = mgr2.update(
        {
            "ai": {
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "clear_api_key": True,
            }
        }
    )
    assert snap2["settings"]["ai"]["has_api_key"] is False

    # Hard volume ceiling cannot be exceeded
    with pytest.raises(SettingsValidationError):
        mgr2.update({"playback": {"max_volume": 95}})


def test_settings_manager_locks_and_symlink_rejection(tmp_path: Path) -> None:
    mgr_ro = SettingsManager(tmp_path / "ro", settings_readonly=True)
    with pytest.raises(SettingsValidationError) as e_ro:
        mgr_ro.update({"playback": {"playlist_rotation_days": 5}})
    assert e_ro.value.status_code == 403

    mgr_lan = SettingsManager(tmp_path / "lan", lan_sensitive_locked=True)
    with pytest.raises(SettingsValidationError) as e_lan:
        mgr_lan.update({"ai": {"enabled": True, "provider": "openai"}})
    assert e_lan.value.status_code == 403
    # Non-sensitive playback/music provider selection remains allowed
    ok_snap = mgr_lan.update({"music": {"provider": "deezer", "country": "GB", "open_mode": "web"}})
    assert ok_snap["settings"]["music"]["provider"] == "deezer"

    mgr_env = SettingsManager(
        tmp_path / "env",
        bootstrap={"ai": {"model": "pinned-model"}},
        env_locks={"ai.model"},
    )
    with pytest.raises(SettingsValidationError) as e_env:
        mgr_env.update({"ai": {"model": "other-model"}})
    assert e_env.value.status_code == 403

    # Symlink runtime_settings.json must fail closed
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    real_target = tmp_path / "outside.json"
    real_target.write_text('{"music":{"provider":"deezer"}}', encoding="utf-8")
    (sym_dir / "runtime_settings.json").symlink_to(real_target)
    mgr_sym = SettingsManager(sym_dir)
    assert mgr_sym.get_music()["provider"] == "apple_music"
    with pytest.raises(SettingsValidationError) as e_sym:
        mgr_sym.update({"playback": {"playlist_rotation_days": 3}})
    assert e_sym.value.status_code == 500


def test_ai_client_protocols_and_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    ai_client.reset_ai_circuit()
    captured: list[dict[str, Any]] = []

    def fake_post(url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> _DummyResp:
        captured.append({"url": url, "headers": dict(headers), "json": json, "kwargs": kwargs})
        if "anthropic" in url:
            return _DummyResp(200, {"content": [{"type": "text", "text": "Claude OK"}]})
        if "generativelanguage" in url:
            return _DummyResp(
                200,
                {"candidates": [{"content": {"parts": [{"text": "Gemini OK"}]}}]},
            )
        return _DummyResp(200, {"choices": [{"message": {"content": "OpenAI OK"}}]})

    monkeypatch.setattr(ai_client.requests, "post", fake_post)
    demo_tok = "tok-" + "z" * 16

    r_oa = ai_client.call_ai(
        {
            "enabled": True,
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": demo_tok,
            "model": "gpt-4o-mini",
        },
        "ping",
    )
    assert r_oa["ok"] is True and r_oa["text"] == "OpenAI OK"
    assert captured[-1]["headers"]["Authorization"] == f"Bearer {demo_tok}"
    assert captured[-1]["kwargs"]["allow_redirects"] is False

    r_cl = ai_client.call_ai(
        {
            "enabled": True,
            "provider": "anthropic",
            "base_url": "https://api.anthropic.com/v1",
            "api_key": demo_tok,
            "model": "claude-3-5-haiku-latest",
        },
        "ping",
    )
    assert r_cl["ok"] is True and r_cl["text"] == "Claude OK"
    assert captured[-1]["headers"]["x-api-key"] == demo_tok
    assert captured[-1]["url"].endswith("/messages")

    r_gm = ai_client.call_ai(
        {
            "enabled": True,
            "provider": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "api_key": demo_tok,
            "model": "gemini-2.5-flash",
        },
        "ping",
    )
    assert r_gm["ok"] is True and r_gm["text"] == "Gemini OK"
    # Gemini key must travel in header, NEVER query string
    assert captured[-1]["headers"]["x-goog-api-key"] == demo_tok
    assert demo_tok not in captured[-1]["url"]

    # Circuit breaker opens after 2 consecutive transport failures
    def fail_post(*args: Any, **kwargs: Any) -> _DummyResp:
        raise ai_client.requests.Timeout("timed out")

    monkeypatch.setattr(ai_client.requests, "post", fail_post)
    cfg = {
        "enabled": True,
        "provider": "ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
    }
    assert ai_client.call_ai(cfg, "1")["error_code"] == "timeout"
    assert ai_client.call_ai(cfg, "2")["error_code"] == "timeout"
    assert ai_client.call_ai(cfg, "3")["error_code"] == "circuit_open"
    ai_client.reset_ai_circuit()


def test_music_catalog_netease_desktop3_base64_and_multiplatform(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: Any) -> _DummyResp:
        if "cloudsearch/pc" in url:
            return _DummyResp(
                200,
                {
                    "result": {
                        "songs": [
                            {
                                "id": 523526689,
                                "name": "Kind of Blue Track",
                                "ar": [{"name": "Miles Davis"}],
                                "al": {
                                    "id": 36958010,
                                    "name": "Kind of Blue",
                                    "picUrl": "http://p1.music.126.net/demo.jpg",
                                },
                                "dt": 321000,
                            }
                        ]
                    }
                },
            )
        return _DummyResp(404, {})

    def fake_get(url: str, **kwargs: Any) -> _DummyResp:
        if "music.163.com/api/search/get" in url:
            return _DummyResp(
                200,
                {
                    "result": {
                        "albums": [
                            {
                                "id": 36958010,
                                "name": "Kind of Blue",
                                "artist": {"name": "Miles Davis"},
                                "picUrl": "http://p1.music.126.net/demo.jpg",
                                "publishTime": 0,
                                "size": 5,
                            }
                        ]
                    }
                },
            )
        if "itunes.apple.com/search" in url:
            ent = (kwargs.get("params") or {}).get("entity")
            if ent == "song":
                return _DummyResp(
                    200,
                    {
                        "results": [
                            {
                                "trackId": 101,
                                "trackName": "So What",
                                "artistName": "Miles Davis",
                                "collectionName": "Kind of Blue",
                                "collectionId": 202,
                                "trackTimeMillis": 540000,
                                "artworkUrl100": "https://example.com/100.jpg",
                                "trackViewUrl": "https://music.apple.com/us/album/so-what/202?i=101",
                                "collectionViewUrl": "https://music.apple.com/us/album/kind-of-blue/202",
                            }
                        ]
                    },
                )
            return _DummyResp(
                200,
                {
                    "results": [
                        {
                            "collectionId": 202,
                            "collectionName": "Kind of Blue",
                            "artistName": "Miles Davis",
                            "releaseDate": "1959-08-17T00:00:00Z",
                            "trackCount": 5,
                            "artworkUrl100": "https://example.com/100.jpg",
                            "collectionViewUrl": "https://music.apple.com/us/album/kind-of-blue/202",
                        }
                    ]
                },
            )
        return _DummyResp(404, {})

    monkeypatch.setattr(music_catalog.requests, "post", fake_post)
    monkeypatch.setattr(music_catalog.requests, "get", fake_get)

    # NetEase: HTTPS cover URL + mobile orpheus://album/<id> + Desktop 3.x Base64 JSON download URI
    ne = music_catalog.search_music_catalog(
        {"provider": "netease", "country": "CN", "open_mode": "app_uri"},
        "Miles Davis",
    )
    assert ne["ok"] is True
    assert ne["songs"][0]["cover_url"].startswith("https://")
    assert ne["songs"][0]["album_app_url"] == "orpheus://album/36958010"
    desk_uri = ne["songs"][0]["album_desktop_app_url"]
    assert desk_uri.startswith("orpheus://")
    decoded = json.loads(base64.b64decode(desk_uri[len("orpheus://") :]).decode("utf-8"))
    assert decoded == {"type": "album", "id": "36958010", "cmd": "download"}
    assert ne["albums"][0]["desktop_app_url"] == desk_uri

    # Apple Music: music:// app_url + web_url
    am = music_catalog.search_music_catalog(
        {"provider": "apple_music", "country": "US", "open_mode": "web"},
        "Miles Davis",
    )
    assert am["ok"] is True
    assert am["songs"][0]["app_url"].startswith("music://")
    assert am["albums"][0]["web_url"].startswith("https://music.apple.com/")

    # Custom template search link
    cu = music_catalog.search_music_catalog(
        {
            "provider": "custom",
            "country": "US",
            "open_mode": "web",
            "search_url_template": "https://bandcamp.com/search?q={query}",
        },
        "Miles Davis",
    )
    assert cu["ok"] is True
    assert cu["search_web_url"] == "https://bandcamp.com/search?q=Miles%20Davis"


def test_settings_api_endpoints_auth_and_hot_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tok = "t" * 32
    cfg = Config(
        bind="127.0.0.1",
        state_dir=tmp_path / "state",
        max_volume=80,
        access_token=tok,
    )
    app = create_app(cfg, bridge=_FakeBridge())
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Unauthenticated settings access rejected
        assert client.get("/api/settings").status_code == 401
        assert client.patch("/api/settings", json={"playback": {"max_volume": 60}}).status_code == 401

        r_get = client.get("/api/settings", headers=headers)
        assert r_get.status_code == 200
        data = r_get.json()
        assert data["settings"]["music"]["provider"] == "apple_music"
        assert data["settings"]["ai"]["provider"] == "none"

        # Update music provider + volume cap + online toggles via PATCH
        r_upd = client.patch(
            "/api/settings",
            headers=headers,
            json={
                "music": {"provider": "netease", "country": "CN", "open_mode": "app_uri"},
                "online": {"lyrics_fallback": "off", "editorial_enrichment": False, "discovery_enabled": False},
                "playback": {"max_volume": 65, "playlist_rotation_days": 14},
            },
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["ok"] is True

        # /api/info reflects hot-updated provider immediately
        info = client.get("/api/info", headers=headers).json()
        assert info["music_provider"]["provider"] == "netease"
        assert info["music_provider"]["open_mode"] == "app_uri"
        assert info["max_volume"] == 65

        # /api/volume enforces lowered runtime max_volume (65)
        assert client.post("/api/volume", headers=headers, json={"output_id": "out-1", "percent": 70}).status_code == 400
        assert client.post("/api/volume", headers=headers, json={"output_id": "out-1", "percent": 60}).status_code == 200

        # Clear lyrics cache + reset runtime settings
        r_clr = client.post("/api/settings/clear_lyrics_cache", headers=headers, json={})
        assert r_clr.status_code == 200 and r_clr.json()["ok"] is True

        r_rst = client.post("/api/settings/reset", headers=headers, json={})
        assert r_rst.status_code == 200
        assert r_rst.json()["settings"]["music"]["provider"] == "apple_music"


def test_wantlist_crud_dedup_in_library_and_auth(tmp_path: Path) -> None:
    tok = "w" * 32
    bridge = _FakeBridge()
    bridge.albums_cache = [
        {"title": "Kind of Blue", "subtitle": "Miles Davis", "image_key": "k1"},
    ]
    cfg = Config(
        bind="127.0.0.1",
        state_dir=tmp_path / "state_want",
        max_volume=80,
        access_token=tok,
    )
    app = create_app(cfg, bridge=bridge)
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Unauthenticated rejected
        assert client.get("/api/wantlist").status_code == 401
        assert client.post("/api/wantlist", json={"title": "Demo"}).status_code == 401
        assert client.delete("/api/wantlist/1").status_code == 401

        # Empty initially
        r0 = client.get("/api/wantlist", headers=headers)
        assert r0.status_code == 200 and r0.json()["items"] == []

        # Save an unowned NetEase album -> gets Desktop 3.x explicit download URI + in_library=False
        r1 = client.post(
            "/api/wantlist",
            headers=headers,
            json={
                "kind": "album",
                "title": "A Love Supreme",
                "artist": "John Coltrane",
                "album": "A Love Supreme",
                "provider": "netease",
                "album_id": "36958010",
                "album_web_url": "https://music.163.com/#/album?id=36958010",
                "source_note": "Radio pin",
            },
        )
        assert r1.status_code == 200
        items1 = r1.json()["items"]
        assert len(items1) == 1
        assert items1[0]["in_library"] is False
        desk_uri = items1[0]["album_desktop_app_url"]
        assert desk_uri.startswith("orpheus://")
        decoded = json.loads(base64.b64decode(desk_uri[len("orpheus://") :]).decode("utf-8"))
        assert decoded == {"type": "album", "id": "36958010", "cmd": "download"}

        # Duplicate save upserts without creating duplicate rows
        r_dup = client.post(
            "/api/wantlist",
            headers=headers,
            json={
                "kind": "album",
                "title": "A Love Supreme",
                "artist": "John Coltrane",
                "album": "A Love Supreme",
                "provider": "netease",
                "album_id": "36958010",
                "source_note": "Updated note",
            },
        )
        assert r_dup.status_code == 200
        assert len(r_dup.json()["items"]) == 1
        assert r_dup.json()["items"][0]["source_note"] == "Updated note"

        # Save an album already in Roon library -> in_library=True
        r2 = client.post(
            "/api/wantlist",
            headers=headers,
            json={
                "kind": "album",
                "title": "Kind of Blue",
                "artist": "Miles Davis",
                "album": "Kind of Blue",
                "provider": "apple_music",
            },
        )
        assert r2.status_code == 200
        by_title = {it["title"]: it for it in r2.json()["items"]}
        assert len(by_title) == 2
        assert by_title["Kind of Blue"]["in_library"] is True
        assert by_title["A Love Supreme"]["in_library"] is False

        # Non-http(s) URLs (javascript:, orpheus://) must be stripped on write
        r_bad_url = client.post(
            "/api/wantlist",
            headers=headers,
            json={
                "kind": "song",
                "title": "Blue in Green",
                "artist": "Miles Davis",
                "album": "Kind of Blue",
                "provider": "netease",
                "web_url": "javascript:alert(1)",
                "album_web_url": "orpheus://album/12345",
            },
        )
        assert r_bad_url.status_code == 200
        bad_item = next(it for it in r_bad_url.json()["items"] if it["title"] == "Blue in Green")
        assert bad_item["web_url"] == ""
        assert bad_item["album_web_url"] == ""
        assert client.delete(f"/api/wantlist/{bad_item['id']}", headers=headers).status_code == 200

        # Delete item
        wid = by_title["A Love Supreme"]["id"]
        r_del = client.delete(f"/api/wantlist/{wid}", headers=headers)
        assert r_del.status_code == 200
        assert len(r_del.json()["items"]) == 1
        assert r_del.json()["items"][0]["title"] == "Kind of Blue"


def test_track_ai_brief_radio_parsing_and_caching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tok = "b" * 32
    cfg = Config(
        bind="127.0.0.1",
        state_dir=tmp_path / "state_brief",
        max_volume=80,
        access_token=tok,
    )
    app = create_app(cfg, bridge=_FakeBridge())
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Unauthenticated rejected
        assert client.get("/api/track/ai_brief?title=Demo").status_code == 401

        # AI disabled -> returns graceful ok=False reason=disabled + clean radio parsing
        r_off = client.get(
            "/api/track/ai_brief",
            params={"title": "Cinemix 电影原声配乐", "artist": "Craig Armstrong-Fanny and Troy-Far from the Madding Crowd"},
            headers=headers,
        )
        assert r_off.status_code == 200
        d_off = r_off.json()
        assert d_off["ok"] is False and d_off["reason"] == "disabled"
        assert d_off["is_radio"] is True
        assert "Craig Armstrong" in d_off["subject"] and "Far from the Madding Crowd" in d_off["subject"]

        # Enable Ollama local provider and mock ai_client.call_ai
        r_en = client.patch(
            "/api/settings",
            headers=headers,
            json={
                "ai": {
                    "enabled": True,
                    "provider": "ollama",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                }
            },
        )
        assert r_en.status_code == 200

        calls = {"n": 0}

        def fake_call_ai(ai_cfg: dict[str, Any], prompt: str, **kwargs: Any) -> dict[str, Any]:
            calls["n"] += 1
            return {
                "ok": True,
                "source": "ai",
                "model": ai_cfg.get("model", "qwen2.5:7b"),
                "text": json.dumps(
                    {
                        "subject": "Craig Armstrong《Far from the Madding Crowd》原声",
                        "headline": "2015年英伦田园弦乐配乐佳作",
                        "story": "克雷格·阿姆斯特朗为托马斯·哈代同名电影谱写的管弦配乐，克制而饱含情感张力。",
                        "listen_for": "留意中段弦乐与独奏钢琴交替推进的呼吸感。",
                    },
                    ensure_ascii=False,
                ),
            }

        import roon_companion.companion_features as cf_mod

        monkeypatch.setattr(cf_mod, "call_ai", fake_call_ai)

        r_ok = client.get(
            "/api/track/ai_brief",
            params={"title": "Cinemix 电影原声配乐", "artist": "Craig Armstrong-Fanny and Troy-Far from the Madding Crowd"},
            headers=headers,
        )
        assert r_ok.status_code == 200
        d_ok = r_ok.json()
        assert d_ok["ok"] is True
        assert d_ok["cached"] is False
        assert d_ok["model"] == "qwen2.5:7b"
        assert "克雷格" in d_ok["story"]
        assert calls["n"] == 1

        # Second call hits cache without invoking AI again
        r_cached = client.get(
            "/api/track/ai_brief",
            params={"title": "Cinemix 电影原声配乐", "artist": "Craig Armstrong-Fanny and Troy-Far from the Madding Crowd"},
            headers=headers,
        )
        assert r_cached.status_code == 200
        assert r_cached.json()["cached"] is True
        assert calls["n"] == 1

        # Bare radio station name with NO history must NOT call AI (returns station_no_track)
        r_st = client.get(
            "/api/track/ai_brief",
            params={"title": "Cinemix 电影原声配乐", "artist": "", "album": ""},
            headers=headers,
        )
        assert r_st.status_code == 200
        assert r_st.json()["ok"] is False
        assert r_st.json()["reason"] == "station_no_track"
        assert calls["n"] == 1

        # Distinct tracks on the SAME album must NOT share a single cache entry
        r_t1 = client.get(
            "/api/track/ai_brief",
            params={"title": "So What", "artist": "Miles Davis", "album": "Kind of Blue"},
            headers=headers,
        )
        assert r_t1.status_code == 200 and r_t1.json()["ok"] is True
        assert r_t1.json()["resolved_title"] == "So What"
        assert calls["n"] == 2

        r_t2 = client.get(
            "/api/track/ai_brief",
            params={"title": "Blue in Green", "artist": "Miles Davis", "album": "Kind of Blue"},
            headers=headers,
        )
        assert r_t2.status_code == 200 and r_t2.json()["ok"] is True
        assert r_t2.json()["cached"] is False
        assert r_t2.json()["resolved_title"] == "Blue in Green"
        assert calls["n"] == 3

        # Re-querying Track 2 hits cache and preserves Track 2's resolved_title
        r_t2_hit = client.get(
            "/api/track/ai_brief",
            params={"title": "Blue in Green", "artist": "Miles Davis", "album": "Kind of Blue"},
            headers=headers,
        )
        assert r_t2_hit.status_code == 200 and r_t2_hit.json()["cached"] is True
        assert r_t2_hit.json()["resolved_title"] == "Blue in Green"
        assert calls["n"] == 3


def test_album_tracks_enriches_duration_and_favorites(tmp_path: Path) -> None:
    from roon_companion.lyrics_db import CompanionDB, fmt_track_duration, strip_track_prefix

    assert strip_track_prefix("1. 仰葛煞") == "仰葛煞"
    assert strip_track_prefix("1-2 Allegro") == "Allegro"
    assert strip_track_prefix("21 Guns") == "21 Guns"
    assert strip_track_prefix("1. 21 Guns") == "21 Guns"
    assert fmt_track_duration(242) == "4:02"
    assert fmt_track_duration(3725) == "1:02:05"
    assert fmt_track_duration(0) == ""

    class _TracksBridge(_FakeBridge):
        def get_album_tracks(self, zone_id: str | None, album: str) -> list[dict[str, str]]:
            return [
                {"title": "1. Sultans of Swing", "subtitle": "Dire Straits, Mark Knopfler"},
                {"title": "2. Down to the Waterline", "subtitle": "Dire Straits"},
            ]

    tok = "a" * 32
    state_dir = tmp_path / "state_album_tracks"
    music_dir = tmp_path / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(bind="127.0.0.1", state_dir=state_dir, music_root=music_dir, max_volume=80, access_token=tok)
    app = create_app(cfg, bridge=_TracksBridge())
    headers = {"Authorization": f"Bearer {tok}"}

    # Seed cached track durations into tracks_index
    db = CompanionDB(str(state_dir / "companion.db"))
    with db._lock, db._conn() as c:
        c.execute(
            """INSERT INTO tracks_index
               (norm_title, norm_artist, norm_album, title, artist, album, genre, path, duration_sec)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("sultansofswing", "direstraits", "moneyfornothing", "Sultans of Swing", "Dire Straits", "Money For Nothing", "Rock", "/tmp/demo1.flac", 348),
        )
        c.execute(
            """INSERT INTO tracks_index
               (norm_title, norm_artist, norm_album, title, artist, album, genre, path, duration_sec)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("downtothewaterline", "direstraits", "moneyfornothing", "Down to the Waterline", "Dire Straits", "Money For Nothing", "Rock", "/tmp/demo2.flac", 241),
        )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Initially un-favorited, both durations + total duration populated
        r1 = client.get(
            "/api/library/album_tracks",
            params={"album": "Money For Nothing", "artist": "Dire Straits"},
            headers=headers,
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["track_count"] == 2
        assert d1["total_duration_sec"] == 589
        assert d1["total_duration_text"] == "9:49"
        assert d1["tracks"][0]["clean_title"] == "Sultans of Swing"
        assert d1["tracks"][0]["title"] == "1. Sultans of Swing"
        assert d1["tracks"][0]["artist"] == "Dire Straits"
        assert d1["tracks"][0]["subtitle"] == "Dire Straits, Mark Knopfler"
        assert d1["tracks"][0]["duration_text"] == "5:48"
        assert d1["tracks"][0]["favorited"] is False
        assert d1["tracks"][1]["duration_text"] == "4:01"

        # Toggle favorite on track 1 -> album_tracks immediately reflects favorited=True
        rf = client.post(
            "/api/favorite/toggle",
            headers=headers,
            json={"title": "Sultans of Swing", "artist": "Dire Straits", "album": "Money For Nothing"},
        )
        assert rf.status_code == 200 and rf.json()["favorited"] is True

        r2 = client.get(
            "/api/library/album_tracks",
            params={"album": "Money For Nothing", "artist": "Dire Straits"},
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json()["tracks"][0]["favorited"] is True
        assert r2.json()["tracks"][1]["favorited"] is False

        studio, live = db.attach_tracks_meta([
            {"title": "Sultans of Swing", "artist": "Dire Straits", "album": name}
            for name in ("Money For Nothing", "Live in London")
        ])
        assert (studio["duration_sec"], studio["favorited"]) == (348, True)
        assert (live["duration_sec"], live["favorited"]) == (0, False)


@pytest.mark.parametrize("cached_duration", [0, 999])
def test_album_tracks_self_heals_missing_cached_path_from_live_directory(
    tmp_path: Path, cached_duration: int
) -> None:
    import wave

    from roon_companion.lyrics_db import CompanionDB

    album_dir = tmp_path / "nas" / "Dire Straits" / "Money For Nothing"
    album_dir.mkdir(parents=True)
    live_path = album_dir / "01. Sultans of Swing.wav"
    with wave.open(str(live_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x00\x00" * (8000 * 2))

    old_cached_path = album_dir / "01. Sultans of Swing.flac"
    assert not old_cached_path.exists()

    db = CompanionDB(str(tmp_path / "companion.db"), music_root=str(tmp_path / "nas"))
    with db._lock, db._conn() as conn:
        conn.execute(
            """INSERT INTO tracks_index
               (norm_title, norm_artist, norm_album, title, artist, album, genre, path, duration_sec)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                "sultansofswing",
                "direstraits",
                "moneyfornothing",
                "Sultans of Swing",
                "Dire Straits",
                "Money For Nothing",
                "Rock",
                str(old_cached_path),
                cached_duration,
            ),
        )

    tracks = [{"title": "1. Sultans of Swing", "subtitle": "Dire Straits"}]
    first = db.enrich_album_tracks("Money For Nothing", tracks, album_artist="Dire Straits")
    assert first["tracks"][0]["duration_sec"] == 2
    assert first["tracks"][0]["duration_text"] == "0:02"
    assert first["total_duration_sec"] == 2

    with db._lock, db._conn() as conn:
        healed = conn.execute(
            "SELECT path, duration_sec, genre FROM tracks_index WHERE norm_title=? AND norm_album=?",
            ("sultansofswing", "moneyfornothing"),
        ).fetchall()
    assert len(healed) == 1
    healed = healed[0]
    assert healed["path"] == str(live_path)
    assert healed["duration_sec"] == 2
    assert healed["genre"] == "Rock"

    # The repaired duration remains usable from SQLite even after the live file is unavailable.
    live_path.unlink()
    second = db.enrich_album_tracks("Money For Nothing", tracks, album_artist="Dire Straits")
    assert second["tracks"][0]["duration_sec"] == 2
    assert second["total_duration_sec"] == 2
