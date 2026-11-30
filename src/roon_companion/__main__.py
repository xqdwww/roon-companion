"""Command line entry point for Roon Companion server and Concert Hall scanner."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

from . import __version__
from .app import create_app
from .config import load_config
from .hall import scan_catalogue_dir


def main(argv: list[str] | None = None) -> None:
    args_list = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="roon-companion", description="Start the Roon Companion web remote."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    scan = commands.add_parser("scan-hall", help="Generate a Concert Hall catalogue from local music.")
    scan.add_argument("music_dir", help="Local folder containing Classical or Jazz albums")
    scan.add_argument("-o", "--output", default="catalogue.json", help="Output path for catalogue.json")
    scan.add_argument(
        "--genre", default="Classical", choices=["Classical", "Jazz"],
        help="Fallback genre when folder/tags do not specify Classical or Jazz",
    )
    ns = parser.parse_args(args_list)
    if ns.command == "scan-hall":
        res = scan_catalogue_dir(Path(ns.music_dir), Path(ns.output), default_genre=ns.genre)
        print(f"Scanned {res['albums']} albums -> {res['output']}")
        return

    config = load_config()
    uvicorn.run(create_app(config), host=config.bind, port=config.port)


if __name__ == "__main__":
    main()
