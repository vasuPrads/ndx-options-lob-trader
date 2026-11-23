"""FastAPI app: serves the dashboard, streams engine snapshots over a WebSocket."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from .config import Config
from .engine import Engine
from .store import Store

log = logging.getLogger("server")
UI_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui")


def create_app(cfg: Config, ib_port: int | None = None) -> FastAPI:
    if cfg.mode == "ib":
        from .ib_gateway import IBGateway
        gw = IBGateway(cfg, ib_port)
    else:
        from .sim_gateway import SimGateway
        gw = SimGateway(cfg)
    store = Store(cfg.db_path)
    engine = Engine(cfg, gw, store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(engine.run())
        yield
        await engine.shutdown()
        task.cancel()
        store.close()

    app = FastAPI(title="NDX options LOB trader", lifespan=lifespan)
    app.state.engine = engine

    @app.get("/")
    async def index():
        return FileResponse(os.path.join(UI_DIR, "index.html"), headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    async def state():
        return JSONResponse(engine.snapshot_data or {})

    @app.get("/api/trades")
    async def trades(limit: int = 200):
        return JSONResponse(store.recent_trades(min(limit, 1000)))

    @app.get("/api/config")
    async def config():
        return JSONResponse(cfg.public())

    @app.post("/api/kill")
    async def kill():
        engine.kill("manual kill switch")
        return {"ok": True}

    @app.post("/api/flatten")
    async def flatten():
        engine.note("manual flatten")
        engine.flatten("FLATTEN")
        return {"ok": True}

    @app.post("/api/resume")
    async def resume():
        err = engine.resume()
        return JSONResponse({"ok": err is None, "error": err}, status_code=200 if err is None else 409)

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        try:
            while True:
                if engine.snapshot_data:
                    await sock.send_text(json.dumps(engine.snapshot_data))
                await asyncio.sleep(0.25)
        except (WebSocketDisconnect, RuntimeError):
            pass

    return app
