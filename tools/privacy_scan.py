"""Fail closed before publishing a candidate tree or reachable Git history."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLOCKED_EXTENSIONS = {".db", ".sqlite", ".flac", ".mp3", ".m4a", ".dsf", ".pdf", ".jpg", ".jpeg", ".png", ".webp", ".ncm"}
BLOCKED_NAMES = {"roon_token.txt", "catalogue.json", "config.json", ".env"}
BLOCKED_DIRS = {"data", "logs", "state"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PATTERNS = {
    "home path": re.compile("/" + "Users/" + r"[A-Za-z0-9_.-]+/"),
    "mounted library": re.compile("/" + "Volumes/" + r"[A-Za-z0-9_.-]+"),
    "private network": re.compile(r"\b(?:10\.(?:\d{1,3}\.){2}\d{1,3}|192\.168\.(?:\d{1,3}\.)\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.(?:\d{1,3}\.)\d{1,3})\b"),
    "private key": re.compile("BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY"),
    "literal credential": re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*['\"][^'\"]{12,}['\"]"),
    "unquoted credential": re.compile(r"(?im)^\s*[A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*[A-Za-z0-9_-]{16,}"),
}


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(ROOT), *args], stderr=subprocess.DEVNULL)


def _is_curated_readme_screenshot(label: str, data: bytes) -> bool:
    """Allow only audited, compact PNG screenshots directly under docs/screenshots/."""
    rel = label[len("history:") :] if label.startswith("history:") else label
    path = Path(rel)
    return (
        len(path.parts) == 3
        and path.parts[:2] == ("docs", "screenshots")
        and path.suffix.lower() == ".png"
        and data.startswith(PNG_SIGNATURE)
    )


def inspect(label: str, data: bytes) -> list[str]:
    problems = []
    rel = label[len("history:") :] if label.startswith("history:") else label
    path = Path(rel)
    if _is_curated_readme_screenshot(label, data):
        if len(data) > 1_000_000:
            problems.append(f"{label}: file exceeds 1 MiB")
        text_view = data.decode("latin-1", "ignore")
        for name, pattern in PATTERNS.items():
            if pattern.search(text_view):
                problems.append(f"{label}: {name}")
        return problems
    if (
        path.suffix.lower() in BLOCKED_EXTENSIONS
        or path.name in BLOCKED_NAMES
        or set(path.parts) & BLOCKED_DIRS
    ):
        problems.append(f"{label}: prohibited artifact")
    if len(data) > 1_000_000:
        problems.append(f"{label}: file exceeds 1 MiB")
    if b"\x00" in data[:4096]:
        problems.append(f"{label}: binary content")
        return problems
    value = data.decode("utf-8", "replace")
    for name, pattern in PATTERNS.items():
        if pattern.search(value):
            problems.append(f"{label}: {name}")
    return problems


def main() -> int:
    problems = []
    if (ROOT / ".git").exists():
        names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\x00")
        paths = sorted({name.decode() for name in names if name})
    else:
        ignored = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__", "dist", "build"}
        paths = [
            str(path.relative_to(ROOT))
            for path in ROOT.rglob("*")
            if path.is_file() and not (set(path.relative_to(ROOT).parts) & ignored)
        ]
    for relative in paths:
        path = ROOT / relative
        if path.is_symlink():
            problems.append(f"{relative}: symlink")
        elif path.is_file():
            problems.extend(inspect(relative, path.read_bytes()))
    if (ROOT / ".git").exists():
        for entry in git("rev-list", "--objects", "--all").decode().splitlines():
            oid, _, label = entry.partition(" ")
            if git("cat-file", "-t", oid).strip() != b"blob":
                continue
            problems.extend(inspect(f"history:{label or oid[:12]}", git("cat-file", "-p", oid)))
        for oid in git("rev-list", "--all").decode().splitlines():
            problems.extend(inspect(f"commit:{oid[:12]}", git("cat-file", "-p", oid)))
    for problem in sorted(set(problems)):
        print(problem, file=sys.stderr)
    if problems:
        print(f"Privacy gate failed: {len(set(problems))} finding(s)", file=sys.stderr)
        return 1
    print(f"Privacy gate passed: {len(paths)} current files and reachable history")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
