"""Command line entry point for Roon Companion server and Concert Hall scanner."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

from .app import create_app
from .config import load_config
from .hall import scan_catalogue_dir


def main(argv: list[str] | None = None) -> None:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "scan-hall":
        parser = argparse.ArgumentParser(
            prog="roon-companion scan-hall",
            description="Scan a local Classical/Jazz folder into a Concert Hall catalogue.json.",
        )
        parser.add_argument("music_dir", help="Local folder containing Classical or Jazz albums")
        parser.add_argument(
            "-o",
            "--output",
            default="catalogue.json",
            help="Output path for catalogue.json (default: ./catalogue.json)",
        )
        parser.add_argument(
            "--genre",
            default="Classical",
            choices=["Classical", "Jazz"],
            help="Fallback genre when folder/tags do not specify Classical or Jazz",
        )
        ns = parser.parse_args(args_list[1:])
        res = scan_catalogue_dir(Path(ns.music_dir), Path(ns.output), default_genre=ns.genre)
        print(f"Scanned {res['albums']} albums -> {res['output']}")
        return

    config = load_config()
    uvicorn.run(create_app(config), host=config.bind, port=config.port)


if __name__ == "__main__":
    main()
