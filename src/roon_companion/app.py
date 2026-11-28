"""HTTP application. Importing this module never connects to Roon or scans a library."""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Thread
from urllib.request import urlopen

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from .bridge import RoonBridge
from .config import Config, load_config

STATIC = Path(__file__).parent / "static"
ACTIONS = {"play", "pause", "playpause", "stop", "next", "previous"}


class ControlBody(BaseModel):
    zone_id: str = Field(min_length=1, max_length=200)
    action: str


class VolumeBody(BaseModel):
    output_id: str = Field(min_length=1, max_length=200)
    percent: int = Field(ge=0, le=100)


def create_app(config: Config | None = None, bridge: RoonBridge | None = None) -> FastAPI:
    cfg = config or load_config()
    cfg.validate()
    player = bridge or RoonBridge(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if cfg.roon_host:
            Thread(target=player.connect, daemon=True, name="roon-connection").start()
        yield
        player.close()

    app = FastAPI(title="Roon Companion", lifespan=lifespan)

    @app.middleware("http")
    async def access_guard(request: Request, call_next):
        if cfg.bind in {"127.0.0.1", "::1", "localhost"}:
            hostname = request.url.hostname
            if hostname not in {"127.0.0.1", "::1", "localhost"}:
                return Response(status_code=403, content="Invalid host")
        protected = request.url.path.startswith("/api/") or request.url.path.startswith(
            "/hall-app/api/"
        )
        if protected and cfg.access_token:
            supplied = request.headers.get("authorization", "")
            expected = "Bearer " + cfg.access_token
            if not secrets.compare_digest(supplied, expected):
                return Response(status_code=401, content="Access token required")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/display", include_in_schema=False)
    def display():
        return FileResponse(STATIC / "display.html")

    @app.get("/static/{asset}", include_in_schema=False)
    def static(asset: str):
        if asset not in {"app.css", "app.js", "display.js"}:
            raise HTTPException(404)
        return FileResponse(STATIC / asset)

    @app.get("/api/state")
    def state():
        return {**player.state(), "hall_enabled": cfg.hall_enabled}

    @app.post("/api/control")
    def control(body: ControlBody):
        if body.action not in ACTIONS:
            raise HTTPException(400, "Unsupported playback action")
        if not player.control(body.zone_id, body.action):
            raise HTTPException(404, "Zone unavailable")
        return {"ok": True}

    @app.post("/api/volume")
    def volume(body: VolumeBody):
        if body.percent > cfg.max_volume:
            raise HTTPException(400, "Configured volume limit exceeded")
        if not player.volume(body.output_id, body.percent):
            raise HTTPException(404, "Output unavailable or has fixed volume")
        return {"ok": True}

    @app.get("/api/art/{image_key}")
    def art(image_key: str):
        url = player.image_url(image_key)
        if url is None:
            raise HTTPException(404, "Artwork unavailable")
        try:
            with urlopen(url, timeout=3) as remote:
                media_type = remote.headers.get_content_type()
                if media_type not in {"image/jpeg", "image/png", "image/webp"}:
                    raise HTTPException(502, "Roon returned non-image content")
                data = remote.read(4_000_001)
                if len(data) > 4_000_000:
                    raise HTTPException(502, "Artwork exceeds size limit")
                return Response(data, media_type=media_type)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, "Artwork request failed") from exc

    if cfg.hall_enabled:
        from .hall import create_hall_router

        app.include_router(create_hall_router(cfg.hall_catalogue, player.play_album))

    return app
