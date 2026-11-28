"""Command line entry point."""

from __future__ import annotations

import uvicorn

from .app import create_app
from .config import load_config


def main() -> None:
    config = load_config()
    uvicorn.run(create_app(config), host=config.bind, port=config.port)


if __name__ == "__main__":
    main()
