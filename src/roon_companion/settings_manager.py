"""Thread-safe runtime settings store with secret masking, URL validation, and lock precedence.

Precedence (low -> high):
  1. Built-in defaults
  2. Bootstrap defaults (config.json / local defaults)
  3. state_dir/runtime_settings.json (owner-only 0600, atomic write, no symlinks)
  4. Environment variable locks (read-only in Web UI)
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import socket
import stat
import threading
import urllib.parse
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

VALID_AI_PROVIDERS = {
    "none",
    "openai",
    "openai_compat",
    "anthropic",
    "gemini",
    "deepseek",
    "openrouter",
    "ollama",
}

VALID_MUSIC_PROVIDERS = {
    "apple_music",
    "netease",
    "deezer",
    "spotify",
    "tidal",
    "qobuz",
    "qq_music",
    "custom",
}

VALID_COUNTRIES = {"US", "CN", "JP", "GB", "HK", "TW", "DE", "FR", "CA", "AU", "KR", "SG"}
VALID_OPEN_MODES = {"web", "app_uri"}
VALID_LYRICS_FALLBACK = {"auto", "lrclib_only", "netease_only", "off"}
VALID_TASTE_INTERVALS = {24, 72, 168, 336}

_PRIVATE_AI_PROVIDERS = {"ollama", "openai_compat"}
_PRIVATE_MUSIC_PROVIDERS = {"netease", "qq_music", "custom"}


class SettingsValidationError(ValueError):
    """Raised when a settings update violates validation or security policy."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def mask_secret(value: str) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) < 10:
        return "••••••"
    return f"{s[:3]}••••{s[-4:]}"


def url_origin_key(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if not scheme or not host:
            return raw.lower()
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return f"{scheme}://{host}:{port}"
    except Exception:
        return raw.lower()


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_blocked_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool,
    allow_fake_ip: bool = False,
) -> bool:
    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_reserved:
        return True
    # AWS/GCP/Azure metadata IPv6 or IPv4-mapped metadata
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_blocked_ip(
                ip_obj.ipv4_mapped,
                allow_private=allow_private,
                allow_fake_ip=allow_fake_ip,
            )
        if str(ip_obj).lower().startswith("fd00:ec2:"):
            return True
    if allow_fake_ip and isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NET:
        return False
    if not allow_private and (ip_obj.is_private or ip_obj.is_loopback):
        return True
    return False


def validate_external_url(
    url: str,
    *,
    allow_private: bool = False,
    allow_template_tokens: bool = False,
    field_name: str = "URL",
) -> str:
    """Validate an outbound HTTP(S) URL against scheme, credential, and SSRF risks."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if any(ch in raw for ch in ("\r", "\n", "\t", " ")):
        raise SettingsValidationError(f"{field_name} 不能包含空格或换行符")
    test_url = raw
    if allow_template_tokens:
        test_url = re.sub(r"\{(?:query|artist|album|title)\}", "sample", raw)
    try:
        parsed = urllib.parse.urlsplit(test_url)
    except Exception as exc:
        raise SettingsValidationError(f"{field_name} 格式无效") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise SettingsValidationError(f"{field_name} 仅支持 http:// 或 https://")
    if parsed.username or parsed.password:
        raise SettingsValidationError(f"{field_name} 不允许内嵌用户名或密码")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise SettingsValidationError(f"{field_name} 缺少主机名")
    if host in {"169.254.169.254", "metadata.google.internal", "metadata"}:
        raise SettingsValidationError(f"{field_name} 不允许访问云元数据地址")

    # Direct IP literal check (catch ValueError strictly around ip_address parsing so
    # SettingsValidationError — a ValueError subclass — is never swallowed)
    try:
        ip_lit = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip_lit = None
    if ip_lit is not None:
        if _is_blocked_ip(ip_lit, allow_private=allow_private, allow_fake_ip=False):
            raise SettingsValidationError(f"{field_name} 目标地址受安全策略限制")
        return raw

    if host in {"localhost", "localhost.localdomain"} and not allow_private:
        raise SettingsValidationError(f"{field_name} 当前预设不允许本机环回地址")

    # Best-effort DNS resolution check (do not fail offline save if DNS is unavailable).
    # Transparent proxies (Clash/Mihomo/Surge/Sing-box) map public FQDNs into 198.18.0.0/15 Fake-IPs.
    is_public_fqdn = "." in host and not host.endswith((".local", ".lan", ".home", ".internal", ".arpa"))
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
        for fam, _, _, _, sockaddr in infos:
            if fam in (socket.AF_INET, socket.AF_INET6) and sockaddr:
                ip_obj = ipaddress.ip_address(sockaddr[0].split("%")[0])
                if _is_blocked_ip(ip_obj, allow_private=allow_private, allow_fake_ip=is_public_fqdn):
                    raise SettingsValidationError(f"{field_name} 解析到受限内网或链路地址")
    except SettingsValidationError:
        raise
    except OSError:
        pass
    return raw


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _is_unsafe_symlink(file_path: Path, state_dir: Path) -> bool:
    """Reject symlinked runtime_settings.json or state_dir leaf without false-positiving
    on OS-level ancestors like macOS /var -> private/var or /tmp -> private/tmp."""
    if file_path.is_symlink() or state_dir.is_symlink():
        return True
    try:
        if file_path.exists() and file_path.resolve().parent != state_dir.resolve():
            return True
    except OSError:
        return True
    return False


class SettingsManager:
    """Unified thread-safe runtime settings store with secret masking and security locks."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        bootstrap: dict[str, Any] | None = None,
        env_locks: set[str] | None = None,
        settings_readonly: bool = False,
        lan_sensitive_locked: bool = False,
        hard_max_volume: int = 100,
        allow_antigravity_local: bool = False,
        legacy_db: Any = None,
    ):
        self.state_dir = Path(state_dir)
        self.file_path = self.state_dir / "runtime_settings.json"
        self._lock = threading.RLock()
        self.settings_readonly = bool(settings_readonly)
        self.lan_sensitive_locked = bool(lan_sensitive_locked)
        self.hard_max_volume = max(10, min(100, int(hard_max_volume or 100)))
        self.allow_antigravity_local = bool(allow_antigravity_local)
        self.env_locks: set[str] = set(env_locks or ())
        self._legacy_db = legacy_db

        self._defaults: dict[str, Any] = {
            "ai": {
                "enabled": False,
                "provider": "none",
                "base_url": "",
                "api_key": "",
                "model": "gpt-4o-mini",
                "timeout_sec": 12,
            },
            "music": {
                "provider": "apple_music",
                "country": "US",
                "open_mode": "web",
                "api_base_url": "",
                "client_id": "",
                "client_secret": "",
                "api_key": "",
                "search_url_template": "",
            },
            "online": {
                "lyrics_fallback": "auto",
                "editorial_enrichment": True,
                "discovery_enabled": True,
            },
            "playback": {
                "default_zone": "",
                "max_volume": self.hard_max_volume,
                "auto_radio_enabled": True,
                "playlist_rotation_days": 7,
                "playlist_random_start": True,
                "taste_interval_hours": 72,
            },
        }
        self._bootstrap = _deep_merge(self._defaults, bootstrap or {})
        self._overrides: dict[str, Any] = {}
        self._load_initial()

    def _load_initial(self) -> None:
        with self._lock:
            loaded = self._read_file_safe()
            if loaded is not None:
                self._overrides = loaded
            elif self._legacy_db is not None:
                # One-time gentle migration of legacy SQLite runtime knobs into overrides
                migrated_pb: dict[str, Any] = {}
                try:
                    ar = self._legacy_db.get_setting("auto_radio_enabled", None)
                    if ar is not None:
                        migrated_pb["auto_radio_enabled"] = bool(ar)
                    rd = self._legacy_db.get_setting("playlist_rotation_days", None)
                    if rd is not None:
                        migrated_pb["playlist_rotation_days"] = max(1, min(30, int(rd)))
                    rs = self._legacy_db.get_setting("playlist_random_start", None)
                    if rs is not None:
                        migrated_pb["playlist_random_start"] = bool(rs)
                    ti = self._legacy_db.get_setting("taste_interval_hours", None)
                    if ti is not None and int(ti) in VALID_TASTE_INTERVALS:
                        migrated_pb["taste_interval_hours"] = int(ti)
                except Exception:
                    pass
                if migrated_pb:
                    self._overrides = {"playback": migrated_pb}

    def _read_file_safe(self) -> dict[str, Any] | None:
        if not self.file_path.exists():
            return None
        if _is_unsafe_symlink(self.file_path, self.state_dir):
            return None
        try:
            mode = stat.S_IMODE(self.file_path.stat().st_mode)
            if mode & 0o077:
                try:
                    os.chmod(self.file_path, 0o600)
                except OSError:
                    pass
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k: v for k, v in raw.items() if k in self._defaults and isinstance(v, dict)}
        except Exception:
            pass
        return None

    def _save_file_atomic(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        if _is_unsafe_symlink(self.file_path, self.state_dir):
            raise SettingsValidationError("运行设置文件不允许为符号链接", status_code=500)
        payload = {"schema_version": SCHEMA_VERSION, **self._overrides}
        tmp = self.file_path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, self.file_path)
            os.chmod(self.file_path, 0o600)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def _apply_env_locks_on_effective(self, merged: dict[str, Any]) -> dict[str, Any]:
        for dotted in self.env_locks:
            parts = dotted.split(".", 1)
            if len(parts) == 2:
                sec, key = parts
                if sec in self._bootstrap and key in self._bootstrap[sec]:
                    merged[sec][key] = copy.deepcopy(self._bootstrap[sec][key])
        return merged

    def get_effective(self) -> dict[str, Any]:
        """Return full effective settings including raw secrets (INTERNAL USE ONLY)."""
        with self._lock:
            merged = _deep_merge(self._bootstrap, self._overrides)
            merged = self._apply_env_locks_on_effective(merged)
            # Enforce hard volume ceiling
            mv = int(merged["playback"].get("max_volume", self.hard_max_volume))
            merged["playback"]["max_volume"] = max(10, min(self.hard_max_volume, mv))
            return merged

    def get_ai(self) -> dict[str, Any]:
        return self.get_effective()["ai"]

    def get_music(self) -> dict[str, Any]:
        return self.get_effective()["music"]

    def get_online(self) -> dict[str, Any]:
        return self.get_effective()["online"]

    def get_playback(self) -> dict[str, Any]:
        return self.get_effective()["playback"]

    def get_public_snapshot(self) -> dict[str, Any]:
        """Return secret-masked settings safe to send to browsers."""
        eff = self.get_effective()
        ai = dict(eff["ai"])
        ai_key = str(ai.pop("api_key", "") or "")
        ai["has_api_key"] = bool(ai_key)
        ai["api_key_preview"] = mask_secret(ai_key)

        music = dict(eff["music"])
        cs = str(music.pop("client_secret", "") or "")
        mk = str(music.pop("api_key", "") or "")
        music["has_client_secret"] = bool(cs)
        music["client_secret_preview"] = mask_secret(cs)
        music["has_api_key"] = bool(mk)
        music["api_key_preview"] = mask_secret(mk)

        locks: dict[str, str] = {}
        for k in self.env_locks:
            locks[k] = "env"
        if self.lan_sensitive_locked:
            for k in (
                "ai.enabled",
                "ai.provider",
                "ai.base_url",
                "ai.api_key",
                "ai.model",
                "ai.timeout_sec",
                "music.api_base_url",
                "music.client_id",
                "music.client_secret",
                "music.api_key",
                "music.search_url_template",
            ):
                locks.setdefault(k, "lan_no_auth")
        if self.settings_readonly:
            locks["*"] = "readonly"

        return {
            "settings": {
                "ai": ai,
                "music": music,
                "online": dict(eff["online"]),
                "playback": dict(eff["playback"]),
            },
            "meta": {
                "readonly": self.settings_readonly,
                "lan_sensitive_locked": self.lan_sensitive_locked,
                "hard_max_volume": self.hard_max_volume,
                "locks": locks,
                "allow_antigravity_local": self.allow_antigravity_local,
            },
        }

    def _assert_writable(self, section: str, key: str, *, sensitive: bool = False) -> None:
        if self.settings_readonly:
            raise SettingsValidationError("当前实例已启用设置只读锁（ROON_SETTINGS_READONLY）", status_code=403)
        dotted = f"{section}.{key}"
        if dotted in self.env_locks:
            raise SettingsValidationError(f"配置项 {dotted} 已被环境变量锁定，无法在网页修改", status_code=403)
        if sensitive and self.lan_sensitive_locked:
            raise SettingsValidationError(
                "局域网免鉴权模式下已锁定敏感接口与密钥修改；请设置 ROON_ACCESS_TOKEN 或显式启用 ROON_ALLOW_LAN_SETTINGS_WRITE",
                status_code=403,
            )

    def resolve_ai_draft(self, draft: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge an unsaved AI test draft safely onto current effective AI config.

        Anti-exfiltration invariant: changing provider host/base_url NEVER reuses stored api_key.
        """
        if self.settings_readonly or self.lan_sensitive_locked:
            raise SettingsValidationError("当前运行模式下禁止测试或修改外部 AI 接口", status_code=403)
        cur = copy.deepcopy(self.get_ai())
        if not draft:
            return cur
        out = copy.deepcopy(cur)
        prov = str(draft.get("provider", out["provider"]) or "none").strip().lower()
        if prov not in VALID_AI_PROVIDERS or (prov == "antigravity_local" and not self.allow_antigravity_local):
            raise SettingsValidationError(f"不支持的 AI 服务商：{prov}")
        out["provider"] = prov
        if "enabled" in draft:
            out["enabled"] = bool(draft["enabled"])
        if "model" in draft:
            out["model"] = str(draft["model"] or "").strip()[:120]
        if "timeout_sec" in draft:
            out["timeout_sec"] = max(5, min(30, int(draft["timeout_sec"] or 12)))
        new_base = str(draft.get("base_url", out["base_url"]) or "").strip()
        allow_priv = prov in _PRIVATE_AI_PROVIDERS
        if new_base:
            new_base = validate_external_url(new_base, allow_private=allow_priv, field_name="AI Base URL")
        host_changed = (
            url_origin_key(new_base) != url_origin_key(cur.get("base_url", ""))
            or prov != cur.get("provider", "")
        )
        raw_key = draft.get("api_key")
        clear_key = bool(draft.get("clear_api_key", False))
        if clear_key:
            out["api_key"] = ""
        elif raw_key is not None and str(raw_key).strip() != "":
            out["api_key"] = str(raw_key).strip()
        elif host_changed and cur.get("api_key"):
            raise SettingsValidationError(
                "修改 AI 服务商或 Base URL 主机地址时，出于防密钥外泄保护必须重新填写 API Key 或勾选清除密钥"
            )
        out["base_url"] = new_base
        return out

    def resolve_music_draft(self, draft: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge an unsaved music provider draft safely onto current effective music config."""
        if self.settings_readonly:
            raise SettingsValidationError("当前运行模式下禁止测试或修改曲库接口", status_code=403)
        cur = copy.deepcopy(self.get_music())
        if not draft:
            return cur
        if self.lan_sensitive_locked and any(
            k in draft for k in ("api_base_url", "client_id", "client_secret", "api_key", "search_url_template")
        ):
            raise SettingsValidationError("局域网免鉴权模式下已锁定敏感曲库地址与凭据", status_code=403)

        out = copy.deepcopy(cur)
        prov = str(draft.get("provider", out["provider"]) or "apple_music").strip().lower()
        if prov not in VALID_MUSIC_PROVIDERS:
            raise SettingsValidationError(f"不支持的网络音乐库：{prov}")
        out["provider"] = prov

        if "country" in draft:
            cc = str(draft["country"] or "US").strip().upper()
            if cc not in VALID_COUNTRIES:
                raise SettingsValidationError(f"不支持的区服代码：{cc}")
            out["country"] = cc
        if "open_mode" in draft:
            om = str(draft["open_mode"] or "web").strip().lower()
            if om not in VALID_OPEN_MODES:
                raise SettingsValidationError(f"不支持的打开方式：{om}")
            out["open_mode"] = om

        new_base = str(draft.get("api_base_url", out["api_base_url"]) or "").strip()
        allow_priv = prov in _PRIVATE_MUSIC_PROVIDERS
        if new_base:
            new_base = validate_external_url(new_base, allow_private=allow_priv, field_name="曲库 API 地址")
        new_tpl = str(draft.get("search_url_template", out["search_url_template"]) or "").strip()
        if new_tpl:
            new_tpl = validate_external_url(
                new_tpl,
                allow_private=(prov == "custom"),
                allow_template_tokens=True,
                field_name="自定义搜索模板",
            )
        if "client_id" in draft:
            out["client_id"] = str(draft["client_id"] or "").strip()[:160]

        host_changed = (
            url_origin_key(new_base) != url_origin_key(cur.get("api_base_url", ""))
            or prov != cur.get("provider", "")
        )
        if bool(draft.get("clear_client_secret", False)):
            out["client_secret"] = ""
        elif draft.get("client_secret") is not None and str(draft.get("client_secret")).strip() != "":
            out["client_secret"] = str(draft["client_secret"]).strip()
        elif host_changed and cur.get("client_secret") and prov != cur.get("provider"):
            out["client_secret"] = ""

        if bool(draft.get("clear_api_key", False)):
            out["api_key"] = ""
        elif draft.get("api_key") is not None and str(draft.get("api_key")).strip() != "":
            out["api_key"] = str(draft["api_key"]).strip()
        elif host_changed and cur.get("api_key"):
            raise SettingsValidationError(
                "修改曲库 API 主机地址时，出于安全保护必须重新填写 API Key 或勾选清除密钥"
            )

        out["api_base_url"] = new_base
        out["search_url_template"] = new_tpl
        return out

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist a partial runtime settings patch atomically."""
        if not isinstance(patch, dict):
            raise SettingsValidationError("请求体必须为 JSON 对象")
        with self._lock:
            cur = self.get_effective()
            next_ov = copy.deepcopy(self._overrides)

            # 1. AI section
            if "ai" in patch and isinstance(patch["ai"], dict):
                p_ai = patch["ai"]
                for k in ("enabled", "provider", "base_url", "api_key", "model", "timeout_sec"):
                    if k in p_ai or (k == "api_key" and p_ai.get("clear_api_key")):
                        self._assert_writable("ai", k, sensitive=True)
                resolved_ai = self.resolve_ai_draft(p_ai)
                next_ov["ai"] = resolved_ai

            # 2. Music library section
            if "music" in patch and isinstance(patch["music"], dict):
                p_m = patch["music"]
                sensitive_keys = {"api_base_url", "client_id", "client_secret", "api_key", "search_url_template"}
                for k in (
                    "provider",
                    "country",
                    "open_mode",
                    "api_base_url",
                    "client_id",
                    "client_secret",
                    "api_key",
                    "search_url_template",
                ):
                    if k in p_m or (k == "client_secret" and p_m.get("clear_client_secret")) or (k == "api_key" and p_m.get("clear_api_key")):
                        self._assert_writable("music", k, sensitive=(k in sensitive_keys))
                resolved_m = self.resolve_music_draft(p_m)
                next_ov["music"] = resolved_m

            # 3. Online metadata / privacy toggles
            if "online" in patch and isinstance(patch["online"], dict):
                p_on = patch["online"]
                cur_on = copy.deepcopy(cur["online"])
                if "lyrics_fallback" in p_on:
                    self._assert_writable("online", "lyrics_fallback")
                    lf = str(p_on["lyrics_fallback"] or "auto").strip().lower()
                    if lf not in VALID_LYRICS_FALLBACK:
                        raise SettingsValidationError(f"不支持的歌词回退策略：{lf}")
                    cur_on["lyrics_fallback"] = lf
                if "editorial_enrichment" in p_on:
                    self._assert_writable("online", "editorial_enrichment")
                    cur_on["editorial_enrichment"] = bool(p_on["editorial_enrichment"])
                if "discovery_enabled" in p_on:
                    self._assert_writable("online", "discovery_enabled")
                    cur_on["discovery_enabled"] = bool(p_on["discovery_enabled"])
                next_ov["online"] = cur_on

            # 4. Playback & radio knobs
            if "playback" in patch and isinstance(patch["playback"], dict):
                p_pb = patch["playback"]
                cur_pb = copy.deepcopy(cur["playback"])
                if "default_zone" in p_pb:
                    self._assert_writable("playback", "default_zone")
                    cur_pb["default_zone"] = str(p_pb["default_zone"] or "").strip()[:160]
                if "max_volume" in p_pb:
                    self._assert_writable("playback", "max_volume")
                    mv = int(p_pb["max_volume"])
                    if mv < 10 or mv > self.hard_max_volume:
                        raise SettingsValidationError(f"全局音量上限须在 10 到 {self.hard_max_volume} 之间")
                    cur_pb["max_volume"] = mv
                if "auto_radio_enabled" in p_pb:
                    self._assert_writable("playback", "auto_radio_enabled")
                    cur_pb["auto_radio_enabled"] = bool(p_pb["auto_radio_enabled"])
                if "playlist_rotation_days" in p_pb:
                    self._assert_writable("playback", "playlist_rotation_days")
                    rd = int(p_pb["playlist_rotation_days"])
                    if rd < 1 or rd > 30:
                        raise SettingsValidationError("本地电台轮换天数须在 1 到 30 天之间")
                    cur_pb["playlist_rotation_days"] = rd
                if "playlist_random_start" in p_pb:
                    self._assert_writable("playback", "playlist_random_start")
                    cur_pb["playlist_random_start"] = bool(p_pb["playlist_random_start"])
                if "taste_interval_hours" in p_pb:
                    self._assert_writable("playback", "taste_interval_hours")
                    ti = int(p_pb["taste_interval_hours"])
                    if ti not in VALID_TASTE_INTERVALS:
                        raise SettingsValidationError("品味更新周期仅支持 24 / 72 / 168 / 336 小时")
                    cur_pb["taste_interval_hours"] = ti
                next_ov["playback"] = cur_pb

            self._overrides = next_ov
            self._save_file_atomic()
            return self.get_public_snapshot()

    def reset_runtime(self) -> dict[str, Any]:
        """Reset all web-modified runtime overrides back to bootstrap/default values."""
        if self.settings_readonly or self.lan_sensitive_locked:
            raise SettingsValidationError("当前运行模式下禁止重置系统设置", status_code=403)
        with self._lock:
            self._overrides = {}
            if self.file_path.exists() and not self.file_path.is_symlink():
                try:
                    self.file_path.unlink()
                except OSError:
                    pass
            return self.get_public_snapshot()
