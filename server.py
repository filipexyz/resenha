"""Servidor: front estático, sinalização WebRTC e WebSocket de controle.

    uv run server.py            # http://localhost:7860
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
from urllib.parse import urlparse
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

import uvicorn  # noqa: E402
from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from loguru import logger  # noqa: E402
from livekit import api as lk_api  # noqa: E402
from pipecat.transports.base_transport import TransportParams  # noqa: E402
from pipecat.transports.livekit.transport import LiveKitParams, LiveKitTransport  # noqa: E402
from pipecat.transports.smallwebrtc.request_handler import (  # noqa: E402
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport  # noqa: E402

from room.config import (  # noqa: E402
    DEFAULT_SETTINGS,
    LIVE_COST_PER_MIN,
    LIVE_MODEL,
    SETTINGS_SPEC,
    clean_players,
    clean_settings,
    default_players,
)
from room.director import Director  # noqa: E402
from room import spend  # noqa: E402
from room.room import Room  # noqa: E402

STATIC_DIR = Path(__file__).parent / "static"

# Padrões do `livekit-server --dev`; troque no .env pra usar LiveKit Cloud.
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "ws://localhost:7880")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "devkey")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "secret")
LIVEKIT_ROOM = os.getenv("LIVEKIT_ROOM", "bate-papo")
BOT_IDENTITY = "sala-mix"


def livekit_token(identity: str, name: str, room: str) -> str:
    return (
        lk_api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(name)
        .with_grants(lk_api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )


def livekit_reachable() -> bool:
    url = urlparse(LIVEKIT_URL)
    port = url.port or (443 if url.scheme in ("wss", "https") else 80)
    try:
        with socket.create_connection((url.hostname, port), timeout=1.5):
            return True
    except OSError:
        return False


class Hub:
    """Estado que sobrevive entre conexões de áudio: config, log e clientes do front."""

    def __init__(self) -> None:
        self.settings: dict = dict(DEFAULT_SETTINGS)
        self.players_cfg: list[dict] = default_players()
        self.sim: bool = not os.getenv("OPENAI_API_KEY")
        self.clients: set[WebSocket] = set()
        self.room: Room | None = None
        self.director = Director()
        self.entries: list[dict] = []
        self.timeline: list[dict] = []  # entradas + logs, em ordem, pro replay no front

    def snapshot(self) -> dict:
        return {
            "type": "snapshot",
            "settings": self.settings,
            "spec": {
                k: (v[1] if isinstance(v[1], list) else list(v[1]) if v[1] else None)
                for k, v in SETTINGS_SPEC.items()
            },
            "players_cfg": self.players_cfg,
            "sim": self.sim,
            "keys": {
                "openai": bool(os.getenv("OPENAI_API_KEY")),
                "anthropic": self.director.has_key,
            },
            "live_model": os.getenv("LIVE_MODEL", LIVE_MODEL),
            "livekit_url": LIVEKIT_URL,
            "spend": spend.summary(),
            "cost_per_min": LIVE_COST_PER_MIN,
            "room": self.room.public() if self.room else None,
            "timeline": self.timeline[-300:],
        }

    def emit(self, message: dict) -> None:
        """Broadcast sem esperar (pode ser chamado de código síncrono)."""
        asyncio.get_running_loop().create_task(self.broadcast(message))

    async def broadcast(self, message: dict) -> None:
        if not self.clients:
            return
        payload = json.dumps(message, ensure_ascii=False)
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:
                self.clients.discard(ws)

    def add_entry(self, entry: dict) -> None:
        self.entries.append(entry)
        del self.entries[:-200]
        item = {"type": "entry", "entry": entry}
        self._remember(item)
        self.emit(item)

    def add_log(self, log: dict) -> None:
        logger.info(f"[{log['kind']}] {log['text']}")
        item = {"type": "log", "log": log}
        self._remember(item)
        self.emit(item)

    def _remember(self, item: dict) -> None:
        self.timeline.append(item)
        del self.timeline[:-600]


hub = Hub()
webrtc = SmallWebRTCRequestHandler()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    if hub.room:
        await hub.room.stop()
    await webrtc.close()


app = FastAPI(lifespan=lifespan)


async def close_current_room() -> None:
    if hub.room:
        await hub.room.stop()
        for _ in range(50):  # espera a sala anterior fechar
            if hub.room is None:
                break
            await asyncio.sleep(0.1)


def open_room(transport, kind: str, room_name: str = "") -> Room:
    sim = hub.sim or not os.getenv("OPENAI_API_KEY")
    hub.entries.clear()
    room = Room(hub, transport, sim=sim, kind=kind, room_name=room_name)
    hub.room = room
    asyncio.create_task(room.run())
    return room


@app.post("/api/offer")
async def offer(body: dict):
    """WebRTC direto: o navegador manda a oferta; abrimos a sala e devolvemos a resposta."""
    if not any(p["enabled"] for p in hub.players_cfg):
        return JSONResponse({"error": "Ative pelo menos um player."}, status_code=400)
    await close_current_room()

    async def on_connection(connection):
        transport = SmallWebRTCTransport(
            webrtc_connection=connection,
            params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
        )
        open_room(transport, "webrtc")

    answer = await webrtc.handle_web_request(
        request=SmallWebRTCRequest.from_dict(body), webrtc_connection_callback=on_connection
    )
    return answer


@app.post("/api/livekit/join")
async def livekit_join(body: dict):
    """LiveKit: garante a sala aberta (o servidor entra como participante que publica o
    mix) e devolve URL + token pro navegador. Quem chegar depois entra na mesma sala."""
    if not any(p["enabled"] for p in hub.players_cfg):
        return JSONResponse({"error": "Ative pelo menos um player."}, status_code=400)
    if not livekit_reachable():
        return JSONResponse(
            {
                "error": f"LiveKit fora do ar em {LIVEKIT_URL}. "
                "Rode `livekit-server --dev` ou configure LIVEKIT_URL/KEY/SECRET no .env."
            },
            status_code=503,
        )
    room = hub.room
    if not (room and room.running and room.kind == "livekit"):
        await close_current_room()
        transport = LiveKitTransport(
            url=LIVEKIT_URL,
            token=livekit_token(BOT_IDENTITY, "Sala (mix dos players)", LIVEKIT_ROOM),
            room_name=LIVEKIT_ROOM,
            params=LiveKitParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                # todos os humanos da sala mixados numa entrada só (um VAD, um STT)
                audio_in_user_tracks=False,
            ),
        )
        room = open_room(transport, "livekit", LIVEKIT_ROOM)
    name = re.sub(r"[^\w \-]", "", str(body.get("name") or "humano"))[:24].strip() or "humano"
    identity = f"{name}-{secrets.token_hex(2)}"
    return {
        "url": LIVEKIT_URL,
        "room": LIVEKIT_ROOM,
        "identity": identity,
        "token": livekit_token(identity, name, LIVEKIT_ROOM),
    }


@app.patch("/api/offer")
async def ice_candidates(body: dict):
    await webrtc.handle_patch_request(SmallWebRTCPatchRequest(**body))
    return {"status": "ok"}


@app.websocket("/ws")
async def control(ws: WebSocket):
    await ws.accept()
    hub.clients.add(ws)
    try:
        await ws.send_text(json.dumps(hub.snapshot(), ensure_ascii=False))
        while True:
            message = json.loads(await ws.receive_text())
            kind = message.get("type")
            if kind == "settings":
                old = hub.settings
                hub.settings = clean_settings(old, message.get("settings") or {})
                if hub.room:
                    await hub.room.on_settings_changed(old, hub.settings)
                await hub.broadcast({"type": "settings", "settings": hub.settings})
            elif kind == "players":
                hub.players_cfg = clean_players(message.get("players") or [])
                await hub.broadcast({"type": "players_cfg", "players_cfg": hub.players_cfg})
            elif kind == "sim":
                hub.sim = bool(message.get("sim")) or not os.getenv("OPENAI_API_KEY")
                await hub.broadcast({"type": "sim", "sim": hub.sim})
            elif kind == "action" and hub.room:
                await hub.room.action(str(message.get("name")), message.get("data") or {})
            elif kind == "clear":
                hub.timeline.clear()
                hub.entries.clear()
                await hub.broadcast(hub.snapshot())
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("erro no websocket de controle")
    finally:
        hub.clients.discard(ws)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    logger.info(f"Bate-papo multiplayer em http://localhost:{port}")
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=port, log_level="warning")
