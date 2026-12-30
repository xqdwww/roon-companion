"""Unified multi-provider AI text adapter with circuit breaker and safe connection test.

Supports 3 wire protocols without adding any extra third-party dependencies:
  - openai_compat (OpenAI, DeepSeek, OpenRouter, Ollama, LM Studio / OneAPI / local gateways)
  - anthropic     (Anthropic Messages API /v1/messages)
  - gemini        (Google Gemini Generative Language API via x-goog-api-key header)
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from typing import Any

import requests

try:
    from .settings_manager import SettingsValidationError, validate_external_url
except ImportError:
    from settings_manager import SettingsValidationError, validate_external_url

AI_PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "none",
        "label": "关闭（纯本地规则）",
        "protocol": "none",
        "default_base_url": "",
        "default_model": "",
        "requires_key": False,
        "allow_private": False,
        "hint": "完全离线，零外部 AI 请求；所有导聆、漫游与排单自动使用本地规则。",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "protocol": "openai_compat",
        "default_base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "requires_key": True,
        "allow_private": False,
        "hint": "OpenAI 官方接口（支持 gpt-4o-mini / gpt-4.1-mini 等）。",
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude",
        "protocol": "anthropic",
        "default_base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-3-5-haiku-latest",
        "requires_key": True,
        "allow_private": False,
        "hint": "原生 Anthropic Messages 接口（使用 x-api-key 请求头）。",
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "protocol": "gemini",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
        "requires_key": True,
        "allow_private": False,
        "hint": "原生 Gemini 接口（密钥通过 x-goog-api-key 请求头传递，绝不拼入 URL）。",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "protocol": "openai_compat",
        "default_base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "requires_key": True,
        "allow_private": False,
        "hint": "DeepSeek 官方 OpenAI 兼容接口。",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "protocol": "openai_compat",
        "default_base_url": "https://openrouter.ai/api/v1",
        "default_model": "openai/gpt-4o-mini",
        "requires_key": True,
        "allow_private": False,
        "hint": "多模型统一路由平台（可填 openai/gpt-4o-mini、anthropic/claude-3.5-haiku 等）。",
    },
    {
        "id": "ollama",
        "label": "Ollama（本机 / 局域网）",
        "protocol": "openai_compat",
        "default_base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:7b",
        "requires_key": False,
        "allow_private": True,
        "hint": "局域网自托管开源大模型，无需 API Key，100% 内网闭环。",
    },
    {
        "id": "openai_compat",
        "label": "通用 OpenAI 兼容网关",
        "protocol": "openai_compat",
        "default_base_url": "",
        "default_model": "gpt-4o-mini",
        "requires_key": False,
        "allow_private": True,
        "hint": "适配 LM Studio、vLLM、OneAPI、NewAPI 或自建反向代理。",
    },
]

_PRESET_MAP = {p["id"]: p for p in AI_PROVIDER_PRESETS}


def list_ai_presets(*, include_local: bool = False) -> list[dict[str, Any]]:
    return [
        dict(p)
        for p in AI_PROVIDER_PRESETS
        if include_local or not p.get("local_only")
    ]


class _CircuitBreaker:
    """Short 60s circuit breaker after 2 consecutive transport failures to keep UI snappy offline."""

    def __init__(self, fail_threshold: int = 2, cooldown_sec: float = 60.0):
        self._lock = threading.Lock()
        self._fails = 0
        self._open_until = 0.0
        self._threshold = fail_threshold
        self._cooldown = cooldown_sec

    def is_open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._open_until

    def record_success(self) -> None:
        with self._lock:
            self._fails = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._fails += 1
            if self._fails >= self._threshold:
                self._open_until = time.monotonic() + self._cooldown

    def reset(self) -> None:
        self.record_success()


_CIRCUIT = _CircuitBreaker()


def reset_ai_circuit() -> None:
    _CIRCUIT.reset()


def _read_bounded_json(resp: requests.Response, max_bytes: int = 131072) -> dict[str, Any]:
    raw = resp.content[:max_bytes]
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def call_ai(
    ai_cfg: dict[str, Any] | None,
    prompt: str,
    *,
    system: str = "",
    max_tokens: int = 420,
    temperature: float = 0.3,
    timeout: int | None = None,
    bypass_circuit: bool = False,
) -> dict[str, Any]:
    """Call the configured AI provider and return a structured result dict.

    Never raises on network/protocol failure; returns ok=False, source='local' cleanly.
    """
    t0 = time.monotonic()
    cfg = ai_cfg or {}
    prov = str(cfg.get("provider") or "none").strip().lower()
    enabled = bool(cfg.get("enabled", False))
    preset = _PRESET_MAP.get(prov)

    if not enabled or prov == "none" or not preset:
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": str(cfg.get("model") or ""),
            "latency_ms": 0,
            "error_code": "disabled",
            "message": "AI 接口未启用，已使用本地规则",
        }

    if not bypass_circuit and _CIRCUIT.is_open():
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": str(cfg.get("model") or ""),
            "latency_ms": 0,
            "error_code": "circuit_open",
            "message": "AI 接口短时熔断中，已自动回退本地规则",
        }

    protocol = preset["protocol"]
    allow_priv = bool(preset.get("allow_private", False))
    eff_timeout = max(4, min(30, int(timeout if timeout is not None else (cfg.get("timeout_sec") or 12))))

    base = (str(cfg.get("base_url") or "") or str(preset.get("default_base_url") or "")).strip()
    api_key = str(cfg.get("api_key") or "").strip()
    model = (str(cfg.get("model") or "") or str(preset.get("default_model") or "")).strip()

    if not base:
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": 0,
            "error_code": "missing_url",
            "message": "未配置 AI Base URL",
        }

    try:
        base = validate_external_url(base, allow_private=allow_priv, field_name="AI Base URL")
    except SettingsValidationError as exc:
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": 0,
            "error_code": "blocked_url",
            "message": str(exc),
        }

    if preset.get("requires_key") and not api_key:
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": 0,
            "error_code": "missing_key",
            "message": f"{preset['label']} 需要填写 API Key",
        }

    if not model:
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": "",
            "latency_ms": 0,
            "error_code": "missing_model",
            "message": "未指定模型名称",
        }

    base_clean = base.rstrip("/")
    req_kwargs: dict[str, Any] = {"timeout": eff_timeout, "allow_redirects": False}
    if allow_priv and urllib.parse.urlsplit(base_clean).hostname in {"127.0.0.1", "localhost", "::1"}:
        req_kwargs["proxies"] = {"http": None, "https": None}

    try:
        if protocol == "openai_compat":
            endpoint = base_clean if base_clean.endswith("/chat/completions") else f"{base_clean}/chat/completions"
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            if prov == "openrouter":
                headers["X-Title"] = "Roon Companion"
            resp = requests.post(
                endpoint,
                headers=headers,
                json={
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                },
                **req_kwargs,
            )
            ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                data = _read_bounded_json(resp)
                txt = (
                    ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                ).strip()
                if txt:
                    _CIRCUIT.record_success()
                    return {
                        "ok": True,
                        "text": txt,
                        "finish_reason": data["choices"][0].get("finish_reason"),
                        "source": "ai",
                        "provider": prov,
                        "model": model,
                        "latency_ms": ms,
                        "error_code": "",
                        "message": f"连接成功（{ms} ms）",
                    }
                return {
                    "ok": False,
                    "text": "",
                    "source": "local",
                    "provider": prov,
                    "model": model,
                    "latency_ms": ms,
                    "error_code": "empty_response",
                    "message": "接口返回空内容，请检查模型名称",
                }
        elif protocol == "anthropic":
            endpoint = base_clean if base_clean.endswith("/messages") else f"{base_clean}/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system:
                payload["system"] = system
            resp = requests.post(endpoint, headers=headers, json=payload, **req_kwargs)
            ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                data = _read_bounded_json(resp)
                parts = [
                    str(b.get("text") or "")
                    for b in (data.get("content") or [])
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                txt = "\n".join(p for p in parts if p).strip()
                if txt:
                    _CIRCUIT.record_success()
                    return {
                        "ok": True,
                        "text": txt,
                        "source": "ai",
                        "provider": prov,
                        "model": model,
                        "latency_ms": ms,
                        "error_code": "",
                        "message": f"连接成功（{ms} ms）",
                    }
                return {
                    "ok": False,
                    "text": "",
                    "source": "local",
                    "provider": prov,
                    "model": model,
                    "latency_ms": ms,
                    "error_code": "empty_response",
                    "message": "Anthropic 返回空内容",
                }
        elif protocol == "gemini":
            safe_model = urllib.parse.quote(model, safe=".-_:")
            if ":generateContent" in base_clean:
                endpoint = base_clean
            else:
                endpoint = f"{base_clean}/models/{safe_model}:generateContent"
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            }
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
            }
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            resp = requests.post(endpoint, headers=headers, json=payload, **req_kwargs)
            ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                data = _read_bounded_json(resp)
                cands = data.get("candidates") or []
                parts = (((cands[0] if cands else {}).get("content") or {}).get("parts") or [])
                txt = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                if txt:
                    _CIRCUIT.record_success()
                    return {
                        "ok": True,
                        "text": txt,
                        "source": "ai",
                        "provider": prov,
                        "model": model,
                        "latency_ms": ms,
                        "error_code": "",
                        "message": f"连接成功（{ms} ms）",
                    }
                return {
                    "ok": False,
                    "text": "",
                    "source": "local",
                    "provider": prov,
                    "model": model,
                    "latency_ms": ms,
                    "error_code": "empty_response",
                    "message": "Gemini 返回空内容",
                }
        else:
            return {
                "ok": False,
                "text": "",
                "source": "local",
                "provider": prov,
                "model": model,
                "latency_ms": 0,
                "error_code": "unsupported_provider",
                "message": f"不支持的 AI 协议：{protocol}",
            }

        # Non-200 HTTP handling (safe diagnostic, never echo raw upstream body)
        code = resp.status_code
        if code in (401, 403):
            err_code = "auth_failed"
            msg = f"鉴权失败（HTTP {code}），请核对 API Key 或权限"
        elif code == 404:
            err_code = "not_found"
            msg = "端点或模型不存在（HTTP 404），请核对 Base URL 与模型名"
        elif code == 429:
            err_code = "rate_limited"
            msg = "触发限流或配额不足（HTTP 429）"
        elif code >= 500:
            _CIRCUIT.record_failure()
            err_code = "upstream_5xx"
            msg = f"服务端异常（HTTP {code}）"
        else:
            err_code = "http_error"
            msg = f"请求失败（HTTP {code}）"
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": ms,
            "error_code": err_code,
            "message": msg,
        }
    except requests.Timeout:
        _CIRCUIT.record_failure()
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error_code": "timeout",
            "message": f"请求超时（>{eff_timeout}s），请检查网络或代理设置",
        }
    except requests.RequestException:
        _CIRCUIT.record_failure()
        return {
            "ok": False,
            "text": "",
            "source": "local",
            "provider": prov,
            "model": model,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error_code": "network_error",
            "message": "无法连接到 AI 接口地址，请检查服务是否启动或地址是否正确",
        }


def test_ai_connection(ai_cfg: dict[str, Any]) -> dict[str, Any]:
    """Run a tiny connectivity probe against draft or saved AI settings."""
    reset_ai_circuit()
    probe_cfg = dict(ai_cfg or {})
    if probe_cfg.get("provider") not in (None, "", "none"):
        probe_cfg["enabled"] = True
    res = call_ai(
        probe_cfg,
        "Reply with OK only.",
        max_tokens=10,
        temperature=0.0,
        timeout=min(8, int(probe_cfg.get("timeout_sec") or 8)),
        bypass_circuit=True,
    )
    return {
        "ok": bool(res.get("ok")),
        "provider": res.get("provider", ""),
        "model": res.get("model", ""),
        "latency_ms": int(res.get("latency_ms") or 0),
        "error_code": res.get("error_code", ""),
        "message": res.get("message", ""),
    }
