#!/usr/bin/env python3
"""List and illustrate Live Radio presets, or import them through Roon Desktop on macOS."""

from __future__ import annotations

import argparse
import ctypes as ct
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request
from contextlib import contextmanager
from functools import lru_cache
from importlib import resources
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

DEFAULT_API = "http://127.0.0.1:8899"
DEFAULT_STATE = Path.home() / ".local" / "state" / "roon-companion" / "live_radio"
DEFAULT_LOG = Path.home() / "Library" / "Roon" / "Logs" / "Roon_log.txt"
STATION_FILE = "live_radio_stations.json"
REPO_STATIONS = (
    Path(__file__).resolve().parents[1] / "src" / "roon_companion" / "static" / STATION_FILE
)


def load_stations(path: Path | None = None) -> list[dict]:
    source = path or REPO_STATIONS
    if path is None and not source.is_file():
        try:
            source = resources.files("roon_companion").joinpath("static", STATION_FILE)
        except ModuleNotFoundError:
            raise ValueError("Install roon-companion or supply --stations FILE.") from None
    stations = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(stations, list) or not stations:
        raise ValueError("Expected a nonempty JSON array of stations.")
    for station in stations:
        if not isinstance(station, dict) or not all(
            isinstance(station.get(k), str) and station[k].strip() for k in ("name", "url")
        ):
            raise ValueError("Each station needs a name and a stream URL.")
    return stations


def title_key(title: str) -> str:
    return unicodedata.normalize("NFC", title).strip().casefold()


def is_saved(station: dict, titles: set[str]) -> bool:
    return any(title_key(station.get(k) or "") in titles for k in ("name", "display_title"))


def companion_get(args, endpoint: str) -> dict:
    if urlsplit(args.api).scheme not in {"http", "https"}:
        raise ValueError("--api needs an HTTP or HTTPS base URL.")
    request = urllib.request.Request(f"{args.api.rstrip('/')}/api/{endpoint}")
    if args.token:
        if not args.token.isascii() or not args.token.isprintable():
            raise ValueError("Check the Companion token for invalid characters.")
        # Do not forward the credential to a redirect target.
        request.add_unredirected_header("Authorization", f"Bearer {args.token}")
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise ValueError(f"Companion returned HTTP {exc.code}. Check --api and --token.") from None
    except OSError:
        raise ValueError("Cannot reach Companion. Check --api and start Companion.") from None
    if not isinstance(data, dict):
        raise ValueError("Unexpected Companion response.")
    return data


def live_titles(args) -> list[str]:
    live = companion_get(args, "live_radio/current").get("live")
    if not isinstance(live, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("title"), str) for row in live
    ):
        raise ValueError("Companion did not return a valid My Live Radio list.")
    return [row["title"] for row in live if row["title"].strip()]


def list_stations(args, stations: list[dict]) -> None:
    try:
        live = live_titles(args)
    except ValueError as exc:
        print(f"Warning: {exc} Saved status unknown.", file=sys.stderr)
        live = None
    titles = {title_key(t) for t in live or []}
    print(f"Presets ({len(stations)})")
    for station in stations:
        status = "unknown"
        if live is not None:
            status = "saved" if is_saved(station, titles) else "missing"
        title = station.get("display_title")
        label = f"{station['name']} ({title})" if title else station["name"]
        print(f"[{status}] {label}  {station['url']}")
    if live is not None:
        print(f"My Live Radio ({len(live)})")
        for title in live:
            print(f"  {title}")


@lru_cache(maxsize=1)
def _studio_gradient():
    """A diagonal fade with a soft light behind the waveform, shared by all palettes."""
    from PIL import Image

    mask = Image.new("L", (160, 160))
    pixels = []
    for y in range(mask.height):
        for x in range(mask.width):
            u, v = x / mask.width, y / mask.height
            radius = math.hypot(u - 0.5, v - 0.42)
            glow = max(0, 1 - 1.45 * radius) ** 1.8
            pixels.append(round(255 * min(1, 0.34 * u + 0.41 * v + 0.48 * glow)))
    mask.putdata(pixels)
    return mask.resize((800, 800), Image.Resampling.BICUBIC)


@lru_cache(maxsize=32)
def _font(size: int, bold: bool, cjk: bool):
    from PIL import ImageFont

    if cjk:
        fonts = ("Hiragino Sans GB.ttc", "msyh.ttc", "NotoSansCJK-Regular.ttc", "wqy-zenhei.ttc")
    elif bold:
        fonts = ("Arial Bold.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "HelveticaNeue.ttc")
    else:
        fonts = ("HelveticaNeue.ttc", "arial.ttf", "DejaVuSans.ttf")
    for font in fonts:
        try:
            return ImageFont.truetype(font, size, index=int(bold and font == "HelveticaNeue.ttc"))
        except OSError:
            continue
    if cjk:
        return None
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow 10.0 only provides a fixed-size bitmap font.
        return ImageFont.load_default()


def _label(draw, text, size, *, bold=False, fallback=""):
    for point_size in range(size, 9, -2):
        font = _font(point_size, bold, any(ord(c) > 255 for c in text))
        if font is None:
            # Avoid missing-glyph boxes on systems without an East Asian font.
            text = fallback or text.encode("latin-1", "ignore").decode("latin-1").strip(" ·")
            text = text or "LIVE RADIO"
            font = _font(point_size, bold, False)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        if right - left <= 670:
            break
    return text, font, (left, top, right, bottom)


def generate_station_cover(station: dict, state_dir: Path = DEFAULT_STATE) -> Path:
    """Render station artwork locally. No image or font downloads are required."""
    from PIL import ImageColor, ImageDraw, ImageOps

    sid = station.get("id") or hashlib.sha256(station["url"].encode()).hexdigest()[:16]
    if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", sid):
        raise ValueError("Use only letters, digits, underscores and hyphens in station IDs.")
    path = state_dir / "covers" / f"{sid}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    colors = station.get("colors") or ["#14151c", "#26384d", "#e6bf67"]
    dark, light, accent = (ImageColor.getrgb(color) for color in colors)
    image = ImageOps.colorize(_studio_gradient(), dark, light)
    draw = ImageDraw.Draw(image, "RGBA")
    draw.rounded_rectangle((28, 28, 772, 772), 34, outline=(255, 255, 255, 32), width=2)
    cx, cy = 400, 325
    for i, r in enumerate(range(110, 340, 18)):
        draw.ellipse(
            (cx - r, cy - r, cx + r, cy + r), outline=(*accent, 14 + 10 * (i % 2)), width=2
        )
    draw.ellipse((312, 237, 488, 413), (12, 13, 18, 210), (*accent, 215), width=4)
    draw.ellipse((346, 271, 454, 379), outline=(*accent, 110), width=2)
    for i, height in enumerate((26, 48, 66, 42, 58, 34, 22)):
        x = cx + (i - 3) * 22
        draw.rounded_rectangle(
            (x - 4, cy - height // 2, x + 4, cy + height // 2), 4, fill=(*accent, 240)
        )

    labels = [
        (510, station.get("brand") or station["name"], 58, (248, 248, 250), True),
        (580, station.get("tagline") or station["name"], 30, accent, False),
        (677, station.get("badge") or "HI-FI RADIO", 22, accent, True),
    ]
    for y, text, size, color, bold in labels:
        fallback = station.get("display_title", "") if y == 580 else ""
        text, font, bounds = _label(draw, text, size, bold=bold, fallback=fallback)
        left, top, right, bottom = bounds
        if y == 677:
            half = (right - left) / 2 + 28
            draw.rounded_rectangle(
                (cx - half, y - 26, cx + half, y + 26), 26, (*accent, 36), (*accent, 180), width=2
            )
        origin = (cx - (left + right) / 2, y - (top + bottom) / 2)
        draw.text(origin, text, font=font, fill=color)
    image.save(path, "JPEG", quality=94)
    return path


def generate_all_covers(stations: list[dict], state_dir: Path = DEFAULT_STATE) -> list[Path]:
    return [generate_station_cover(station, state_dir) for station in stations]


@contextmanager
def staged_cover(station: dict, state_dir: Path):
    """The calibrated first file row must contain exactly this cover."""
    cover = generate_station_cover(station, state_dir)
    stage = state_dir / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    if any(p.name != ".DS_Store" for p in stage.iterdir()):
        raise ValueError(f"Use an empty folder for the Roon file picker: {stage}")
    staged = stage / cover.name
    target = staged.open("xb")
    try:
        with target, cover.open("rb") as source:
            shutil.copyfileobj(source, target)
        yield staged
    finally:
        staged.unlink(missing_ok=True)


class Point(ct.Structure):
    _fields_ = [("x", ct.c_double), ("y", ct.c_double)]


def mac_frameworks():
    if sys.platform != "darwin":
        raise ValueError(
            "Roon Desktop GUI automation requires macOS. "
            "Use --list or --gen-covers on this platform."
        )
    cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    services = ct.CDLL(
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    )
    services.AXIsProcessTrusted.argtypes = []
    services.AXIsProcessTrusted.restype = ct.c_bool
    if not services.AXIsProcessTrusted():
        raise ValueError(
            "Allow your terminal in System Settings → Privacy & Security → Accessibility."
        )

    def bind(name, result, *arguments):
        function = getattr(cg, name)
        function.restype = result
        function.argtypes = arguments

    ptr, uint = ct.c_void_p, ct.c_uint32
    bind("CGEventCreate", ptr, ptr)
    bind("CGEventGetLocation", Point, ptr)
    bind("CGEventCreateMouseEvent", ptr, ptr, uint, Point, uint)
    bind("CGEventCreateKeyboardEvent", ptr, ptr, ct.c_uint16, ct.c_bool)
    bind("CGEventSetFlags", None, ptr, ct.c_uint64)
    bind("CGEventPost", None, uint, ptr)
    bind("CGEventSourceKeyState", ct.c_bool, ct.c_int32, ct.c_uint16)
    bind("CFRelease", None, ptr)
    return cg


class RoonDesktop:
    """Send calibrated UI events and wait for the corresponding new client log entries."""

    def __init__(self, log: Path):
        self.cg = mac_frameworks()
        self.log = log

    def activate(self):
        subprocess.run(["osascript", "-e", 'tell application "Roon" to activate'], check=True)
        self.pause(0.5)

    def position(self):
        event = self.cg.CGEventCreate(None)
        if not event:
            raise RuntimeError("Cannot read the pointer. Check Accessibility access.")
        try:
            point = self.cg.CGEventGetLocation(event)
        finally:
            self.cg.CFRelease(event)
        if 0 <= point.x <= 15 and 0 <= point.y <= 15:
            raise KeyboardInterrupt("Pointer at (0,0).")
        return [round(point.x, 1), round(point.y, 1)]

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.position()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.08, remaining))

    def record_point(self, prompt, optional=False):
        print(prompt, flush=True)

        def pressed(left, right):
            return any(self.cg.CGEventSourceKeyState(1, key) for key in (left, right))

        while pressed(59, 62) or pressed(56, 60):
            self.pause(0.03)
        while True:
            point = self.position()
            if pressed(59, 62):  # Either Control key
                while pressed(59, 62):
                    self.pause(0.03)
                return point
            if optional and pressed(56, 60):  # Either Shift key
                return None
            time.sleep(0.03)

    def post(self, event, flags=0):
        if not event:
            raise RuntimeError("Cannot create a macOS input event.")
        try:
            self.cg.CGEventSetFlags(event, flags)
            self.cg.CGEventPost(0, event)
        finally:
            self.cg.CFRelease(event)

    def click(self, point):
        self.position()
        location = Point(*point)
        for kind in (5, 1, 2):  # move, left down, left up
            self.post(self.cg.CGEventCreateMouseEvent(None, kind, location, 0))
            time.sleep(0.05)
        self.pause(0.25)

    def paste(self, text):
        self.position()
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
        for key in (0, 9):  # Command-A, Command-V
            self.position()
            for down in (True, False):
                self.post(self.cg.CGEventCreateKeyboardEvent(None, key, down), 1 << 20)
                time.sleep(0.03)
            self.pause(0.1)
        self.pause(0.4)

    def click_until(self, point, marker, timeout=6.0, *, folder=None):
        # Take the offset before clicking. A previous dialog must never satisfy this wait.
        with self.log.open("rb") as log:
            log.seek(0, os.SEEK_END)
            self.click(point)
            end = time.monotonic() + timeout
            tail = b""
            while time.monotonic() < end:
                tail += log.read()
                *lines, tail = tail.split(b"\n")
                for line in lines:
                    event = line.decode("utf-8", errors="replace").rstrip()
                    if marker not in event:
                        continue
                    # Roon remembers its last folder. Another picker may have changed it.
                    if folder and not unicodedata.normalize("NFC", event).endswith(
                        unicodedata.normalize("NFC", str(folder.resolve()))
                    ):
                        raise RuntimeError(f"Open {folder} in the Roon picker and try again.")
                    self.pause(0.55)
                    return
                self.pause(0.1)
        raise RuntimeError(f"Timed out waiting for {marker}. Check Roon and --roon-log.")


ADD_STEPS = {
    "add": "Point to + Add station in My Live Radio.",
    "url": "Click + Add station. Point to the option to enter a stream URL.",
    "probe": "Click there, paste the test URL, then point to Add station without clicking.",
    "name": "Click Add station, wait for the details and point to Station Name.",
    "save": "Point to the final Add station / Save button. Do not save.",
}
COVER_STEPS = {
    "image": "In station details, point to Add image.",
    "browse": "Click Add image. Point to Browse for image, or tap Shift if already in the picker.",
    "refresh": "Open the folder printed above in the Roon picker. Point to Refresh.",
    "file": "Point to the first file row (the sample JPEG).",
    "select": "Select that row and point to Select.",
}
DELETE_STEPS = {
    "filter": "Point to the closed Filter icon in My Live Radio.",
    "query": "Open Filter and point to its text field.",
    "card": "Point to the first station card.",
    "menu": "Open that station and point to its … menu.",
    "remove": "Open the menu and point to Remove from My Live Radio. Do not click.",
}


def calibrate(ui, args, points, path):
    def record(steps):
        for index, (key, prompt) in enumerate(steps.items(), 1):
            point = ui.record_point(f"[{index}/{len(steps)}] {prompt}", optional=key == "browse")
            if point is None:
                points.pop(key, None)
            else:
                points[key] = point

    print("Hover over each target and tap Control. Keep the Roon window in place.", flush=True)
    if args.record_delete:
        record(DELETE_STEPS)
    else:
        sample = load_stations(args.stations)[0]
        if args.record:
            print(f"Test URL: {sample['url']}", flush=True)
            record(ADD_STEPS)
        if not args.no_cover:
            with staged_cover(sample, args.state_dir) as cover:
                print(f"File picker folder: {cover.parent.resolve()}", flush=True)
                record(COVER_STEPS)
                ui.record_point("Click Select. When the preview appears, tap Control to finish.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(points, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {path}. Cancel any open dialogs and return to the top of My Live Radio.")


def require_points(points, steps, command):
    for key in steps:
        if key == "browse" and key not in points:
            continue
        point = points.get(key)
        if not (
            isinstance(point, list)
            and len(point) == 2
            and all(isinstance(n, (float, int)) and math.isfinite(n) for n in point)
        ):
            raise ValueError(f"Missing or invalid {key} position. Run {command} first.")


def add_station(ui, args, points, station):
    print(f"Adding {station['name']}", flush=True)
    ui.click_until(points["add"], "AddTopLevel: dialog_add_or_browse")
    ui.click(points["url"])
    ui.paste(station["url"])
    ui.click_until(points["probe"], "AddTopLevel: dialog_edit_channel", args.probe_wait)
    ui.click(points["name"])
    ui.paste(station["name"])
    if not args.no_cover:
        with staged_cover(station, args.state_dir) as cover:
            picker = "AddTopLevel: dialog_filebrowser"
            if "browse" in points:
                ui.click_until(points["image"], "AddTopLevel: dialog_edit_image")
                ui.click_until(points["browse"], picker)
            else:
                ui.click_until(points["image"], picker)
            ui.click_until(points["refresh"], "GetEntries: doing LsDir", folder=cover.parent)
            ui.click(points["file"])
            ui.click_until(points["select"], "AddTopLevel: win_spinner")
            ui.pause(0.6)
    ui.click_until(points["save"], "AddTopLevel: win_spinner")
    ui.pause(0.8)


def delete_station(ui, args, points):
    require_points(points, DELETE_STEPS, "--record-delete")
    name = title_key(args.delete)
    matches = [title for title in live_titles(args) if name in title_key(title)]
    if not name or len(matches) != 1 or title_key(matches[0]) != name:
        raise ValueError("Use one unambiguous, exact My Live Radio title from --list.")
    ui.activate()
    ui.click(points["filter"])
    ui.click(points["query"])
    ui.paste(matches[0])
    ui.pause(0.5)
    ui.click_until(points["card"], "UI-NAV: radio details")
    ui.click_until(points["menu"], "AddTopLevel: add_menu")
    ui.click_until(points["remove"], "AddTopLevel: win_confirmation")
    print(f'Check that Roon shows "{matches[0]}", then confirm or cancel removal in Roon.')


def import_stations(ui, args, points):
    stations = load_stations(args.stations)
    if args.add:
        name, url = args.add
        if not name.strip() or not url.strip():
            raise ValueError("--add needs a name and a stream URL.")
        preset = next((s for s in stations if s["url"] == url), {})
        stations = [{**preset, "name": name, "url": url}]
    if not args.force:
        titles = {title_key(t) for t in live_titles(args)}
        if not titles and not companion_get(args, "state").get("connected"):
            raise ValueError("Connect Companion to Roon before importing stations.")
        stations = [s for s in stations if not is_saved(s, titles)]
    if args.limit:
        stations = stations[: args.limit]
    if not stations:
        print("All selected stations are already in My Live Radio.")
        return

    require_points(points, ADD_STEPS, "--record")
    if not args.no_cover:
        require_points(points, COVER_STEPS, "--record-cover")
    if not args.roon_log.is_file():
        raise ValueError("Cannot find the Roon Desktop log. Check --roon-log.")
    ui.activate()
    for station in stations:
        add_station(ui, args, points, station)
    print(f"Submitted {len(stations)} station(s). Refresh Live Radio in Companion to check.")


def run_gui(args):
    ui = RoonDesktop(args.roon_log)
    path = args.state_dir / "calibration.json"
    points = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(points, dict):
        raise ValueError("Invalid calibration.json. Choose a new --state-dir and run --record.")
    print("Move the pointer to the top-left corner (0,0) to stop.", flush=True)
    if args.record or args.record_cover or args.record_delete:
        ui.activate()
        calibrate(ui, args, points, path)
    elif args.delete is not None:
        delete_station(ui, args, points)
    else:
        import_stations(ui, args, points)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--list", action="store_true", help="list presets and saved Roon titles")
    actions.add_argument("--gen-covers", action="store_true", help="render 800x800 JPEG covers")
    actions.add_argument(
        "--record", action="store_true", help="calibrate five add points and covers"
    )
    actions.add_argument("--record-cover", action="store_true", help="calibrate the image picker")
    actions.add_argument("--add-all", action="store_true", help="import missing presets")
    actions.add_argument("--add", nargs=2, metavar=("NAME", "URL"), help="import one station")
    actions.add_argument("--record-delete", action="store_true", help="calibrate removal")
    actions.add_argument("--delete", metavar="NAME", help="remove an exact title, confirm in Roon")
    parser.add_argument("--api", default=DEFAULT_API, help=f"Companion base URL ({DEFAULT_API})")
    parser.add_argument(
        "--token",
        default=os.getenv("ROON_COMPANION_TOKEN"),
        help="Companion bearer token (defaults to ROON_COMPANION_TOKEN)",
    )
    parser.add_argument("--stations", type=Path, help="JSON file to use instead of bundled presets")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE,
        help="folder for calibration.json, covers/ and stage/",
    )
    parser.add_argument("--roon-log", type=Path, default=DEFAULT_LOG, help="Roon Desktop log file")
    parser.add_argument(
        "--no-cover", action="store_true", help="skip covers during setup or import"
    )
    parser.add_argument("--force", action="store_true", help="bypass the saved station check")
    parser.add_argument(
        "--limit", type=int, default=0, help="maximum stations to import (0 for all)"
    )
    parser.add_argument(
        "--probe-wait", type=float, default=18, help="stream probe timeout in seconds"
    )
    args = parser.parse_args(argv)
    if args.limit < 0 or not math.isfinite(args.probe_wait) or args.probe_wait <= 0:
        parser.error("Use a non-negative --limit and a positive --probe-wait.")
    if args.record_cover and args.no_cover:
        parser.error("--record-cover cannot be combined with --no-cover.")
    try:
        if args.list:
            list_stations(args, load_stations(args.stations))
        elif args.gen_covers:
            paths = generate_all_covers(load_stations(args.stations), args.state_dir)
            print(f"Generated {len(paths)} 800x800 JPEG covers in {args.state_dir / 'covers'}")
        else:
            run_gui(args)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        # Redirected Windows output otherwise uses the local legacy code page.
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
