#!/usr/bin/env python3
"""Read-only Roon Extension API audit for missing Artist, Composer, and Album artwork.

Connects to your Roon Core via the official Roon Extension API, inspects the live
Artists, Composers, and Albums hierarchies, and writes a JSON report listing items
with and without an assigned ``image_key``.

First run requires enabling "Roon Image Audit" under Roon -> Settings -> Extensions.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
import unicodedata
from pathlib import Path

APP_INFO = {
    "extension_id": "org.rooncompanion.image_audit",
    "display_name": "Roon Image Audit",
    "display_version": "1.2.0",
    "publisher": "roon-companion contributors",
    "email": "noreply@example.invalid",
}


def nfc(value: str | None) -> str:
    return unicodedata.normalize("NFC", value or "")


def _read_token_secure(token_file: Path) -> str | None:
    if token_file.is_symlink():
        raise ValueError("Token file must not be a symlink")
    if token_file.exists():
        if not token_file.is_file() or stat.S_IMODE(token_file.stat().st_mode) & 0o077:
            raise ValueError("Token file must be owner-only (chmod 600)")
        return token_file.read_text(encoding="utf-8").strip() or None
    return None


def _write_token_secure(token_file: Path, token: str) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = token_file.with_suffix(f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, token_file)
        os.chmod(token_file, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def connect(host: str, port: int, token_file: Path, timeout_sec: int = 300):
    from roonapi import RoonApi, RoonDiscovery

    token = _read_token_secure(token_file)
    if not host:
        disc = RoonDiscovery(None)
        try:
            host, port = disc.first()
        finally:
            disc.stop()
        if not host:
            raise RuntimeError("No Roon Core discovered on LAN (pass --host explicitly)")
    print(f"Connecting to Roon Core at {host}:{port}", flush=True)
    api = RoonApi(APP_INFO, token, host, int(port), blocking_init=False)
    t0 = time.time()
    if not token:
        print(
            "Enable 'Roon Image Audit' in Roon -> Settings -> Extensions to authorize...",
            flush=True,
        )
    while not api.token and time.time() - t0 < timeout_sec:
        time.sleep(1)
    if not api.token:
        api.stop()
        raise TimeoutError("Timed out waiting for Roon extension authorization")
    if api.token != token:
        _write_token_secure(token_file, api.token)
    while not api.ready and time.time() - t0 < timeout_sec + 20:
        time.sleep(0.5)
    return api


def load_all(api, hierarchy: str) -> list[dict]:
    items: list[dict] = []
    offset = 0
    while True:
        res = api.browse_load({"hierarchy": hierarchy, "offset": offset, "count": 100})
        batch = (res or {}).get("items", []) or []
        items.extend(batch)
        total = (res or {}).get("list", {}).get("count", len(items))
        offset += len(batch)
        if not batch or offset >= total:
            break
    return items


def fetch_hierarchy(api, hierarchy: str) -> list[dict]:
    api.browse_browse({"hierarchy": hierarchy, "pop_all": True})
    items = load_all(api, hierarchy)
    target_map = {"artists": "Artists", "composers": "Composers", "albums": "Albums"}
    if items and len(items) <= 5 and any(x.get("title") in ("Artists", "Composers", "Albums", "Library") for x in items):
        want = target_map.get(hierarchy, "")
        hit = next((x for x in items if x.get("title") == want), None)
        if not hit:
            lib = next((x for x in items if x.get("title") == "Library"), None)
            if lib and lib.get("item_key"):
                api.browse_browse({"hierarchy": hierarchy, "item_key": lib["item_key"]})
                sub = load_all(api, hierarchy)
                hit = next((x for x in sub if x.get("title") == want), None)
        if hit and hit.get("item_key"):
            api.browse_browse({"hierarchy": hierarchy, "item_key": hit["item_key"]})
            items = load_all(api, hierarchy)
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only Roon Core audit for missing Artist, Composer, and Album images."
    )
    parser.add_argument("--host", default="", help="Roon Core hostname/IP (empty = LAN discovery)")
    parser.add_argument("--port", type=int, default=9100, help="Roon Core API port (default: 9100)")
    parser.add_argument(
        "--token-file",
        default=str(Path.home() / ".local" / "state" / "roon-companion" / "roon_audit_token.txt"),
        help="Owner-only path to store Roon extension token",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="roon_live_audit.json",
        help="Output JSON report path (default: ./roon_live_audit.json)",
    )
    args = parser.parse_args(argv)

    api = connect(args.host, args.port, Path(args.token_file).expanduser())
    try:
        result = {}
        for hier in ("artists", "composers", "albums"):
            try:
                items = fetch_hierarchy(api, hier)
            except Exception as exc:
                print(f"[{hier}] read warning: {exc}", file=sys.stderr)
                items = []
            rows = [
                {
                    "title": nfc(x.get("title")),
                    "subtitle": nfc(x.get("subtitle")),
                    "has_image": bool(x.get("image_key")),
                    "image_key": x.get("image_key") or "",
                }
                for x in items
                if nfc(x.get("title"))
            ]
            missing = sorted((r["title"] for r in rows if not r["has_image"]), key=str.lower)
            with_img = [r["title"] for r in rows if r["has_image"]]
            result[hier] = {
                "total": len(rows),
                "with_image_count": len(with_img),
                "missing_count": len(missing),
                "missing": missing,
                "all_items": rows,
            }
            print(
                f"[{hier:10s}] total={len(rows):4d} | with_image={len(with_img):4d} | missing={len(missing):4d}",
                flush=True,
            )
        out = Path(args.output).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved audit report -> {out}")
    finally:
        api.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
