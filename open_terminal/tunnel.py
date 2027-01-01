"""A tunnel Open WebUI opens to this machine, so programs here reach Open WebUI at a local address.

Open WebUI connects to ``/tunnel``. This side listens on 127.0.0.1 and sends each local HTTP request back
over that socket, in the packets Tether uses: a 4-byte header length, a JSON header, then up to one chunk
of body. Open WebUI answers as the machine's user, so nothing here needs a route to Open WebUI or an
Open WebUI credential.
"""

import asyncio
import contextlib
import hmac
import json
import os
import struct
import sysconfig
from pathlib import Path
from uuid import uuid4

import h11
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from open_terminal.dependencies import matches_api_key
from open_terminal.env import API_KEY

router = APIRouter()

# Tether's packet limits.
CHUNK = 65536
# A stream buffers up to Tether's 4 MiB window before its reader waits.
QUEUE = 4 * 1024 * 1024 // CHUNK
HOP_BY_HOP = {
    "authorization",
    "connection",
    "host",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
}

tunnels = {}

# The `owui` command's skill, linked where agents look for skills. Open Terminal lists all of these folders and
# keeps the first skill of each name, so it shows once.
SKILL = Path(__file__).parent / "skills" / "owui"
SKILL_DIRS = (".agents/skills", ".claude/skills", ".codex/skills")


# Where this server's `owui` command is installed. It needn't be on PATH, as in Tether's bundled Python or
# Open WebUI's managed install, so processes that get the tunnel get it first on PATH.
SCRIPTS = sysconfig.get_path("scripts")


def scripts_path(path):
    """PATH with this server's scripts first."""
    return (
        os.pathsep.join([SCRIPTS, *(path or "").split(os.pathsep)]) if SCRIPTS else path
    )


def environ(owner, headers, tunnel_id=None):
    """What a process started for this request needs to reach Open WebUI; nothing without the caller's tunnel.

    Any of the owner's tunnels answers as them, so the newest one does, unless the caller names one. An agent
    does: its turn's tools live in the Open WebUI process that opened that tunnel.
    """
    if tunnel_id:
        tunnel = tunnels.get(tunnel_id)
    else:
        tunnel = next((t for t in reversed(tunnels.values()) if t.owner == owner), None)
    if tunnel is None or tunnel.owner != owner:
        return {}
    env = tunnel.environ()
    for header, name in (
        ("x-chat-id", "OPEN_WEBUI_CHAT_ID"),
        ("x-folder-id", "OPEN_WEBUI_FOLDER_ID"),
    ):
        if headers.get(header):
            env[name] = headers[header]
    return env


def install_skill(home, username=None):
    """Link the `owui` skill into the user's skill folders, leaving any `owui` skill of their own."""
    account = None
    if username and hasattr(os, "getuid") and os.getuid() == 0:
        import pwd

        account = pwd.getpwnam(username)
    for folder in SKILL_DIRS:
        link = Path(home) / folder / "owui"
        try:
            if link.exists() or link.is_symlink():
                continue
            created = [p for p in reversed(link.parents) if not p.exists()]
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(SKILL, target_is_directory=True)
            if account:
                # Created as root in another user's home: hand it to them.
                for path in created:
                    os.chown(path, account.pw_uid, account.pw_gid)
                os.lchown(link, account.pw_uid, account.pw_gid)
        except OSError:
            # A home this server can't write to, or no symlinks: agents just won't find the skill.
            pass


def encode(header, data=b""):
    raw = json.dumps(header, separators=(",", ":")).encode()
    if len(raw) > 4096 or len(data) > CHUNK:
        raise ValueError("Tunnel packet too large")
    return struct.pack("!I", len(raw)) + raw + data


def decode(raw):
    length = struct.unpack("!I", raw[:4])[0]
    if length > 4096 or length > len(raw) - 4:
        raise ValueError("Invalid tunnel header")
    header = json.loads(raw[4 : 4 + length])
    if not isinstance(header, dict) or not isinstance(header.get("stream"), str):
        raise ValueError("Invalid tunnel header")
    return header, raw[4 + length :]


async def next_event(connection, reader):
    while True:
        event = connection.next_event()
        if event is not h11.NEED_DATA:
            return event
        connection.receive_data(await reader.read(CHUNK))


class Tunnel:
    def __init__(self, ws, owner, token):
        self.id = uuid4().hex
        self.ws, self.owner, self.token = ws, owner, token
        self.url = None
        self.streams = {}
        self.lock = asyncio.Lock()

    def environ(self):
        return {"OPEN_WEBUI_URL": self.url, "OPEN_WEBUI_TOKEN": self.token}

    async def send(self, stream, kind, data=b"", **fields):
        async with self.lock:
            await self.ws.send_bytes(
                encode({**fields, "type": kind, "stream": stream}, data)
            )

    async def serve(self, reader, writer):
        """Answer one local HTTP request through Open WebUI, then close the connection."""
        connection = h11.Connection(h11.SERVER)
        stream = str(uuid4())
        queue = self.streams[stream] = asyncio.Queue(QUEUE)
        replied = False
        try:
            request = await next_event(connection, reader)
            if not isinstance(request, h11.Request):
                return
            headers = [
                (name.decode(), value.decode()) for name, value in request.headers
            ]
            given = next(
                (value for name, value in headers if name == "authorization"), ""
            )
            if not hmac.compare_digest(given.encode(), f"Bearer {self.token}".encode()):
                writer.write(
                    connection.send(
                        h11.Response(
                            status_code=401,
                            headers=[("content-length", "0"), ("connection", "close")],
                        )
                    )
                )
                writer.write(connection.send(h11.EndOfMessage()))
                return
            path, _, query = request.target.decode().partition("?")
            await self.send(
                stream,
                "http-open",
                method=request.method.decode(),
                path=path,
                query=query,
                headers=[
                    [name, value] for name, value in headers if name not in HOP_BY_HOP
                ],
            )
            while True:
                event = await next_event(connection, reader)
                if isinstance(event, h11.Data):
                    for offset in range(0, len(event.data), CHUNK):
                        await self.send(
                            stream, "data", event.data[offset : offset + CHUNK]
                        )
                elif isinstance(event, h11.EndOfMessage):
                    await self.send(stream, "end")
                    break
                else:
                    return
            while True:
                header, data = await queue.get()
                if header["type"] == "http-response" and not replied:
                    replied = True
                    response_headers = [
                        (name, value)
                        for name, value in header.get("headers", [])
                        if name.lower() not in HOP_BY_HOP
                    ]
                    writer.write(
                        connection.send(
                            h11.Response(
                                status_code=header["status"],
                                headers=[*response_headers, ("connection", "close")],
                            )
                        )
                    )
                elif header["type"] == "data" and replied:
                    writer.write(connection.send(h11.Data(data=data)))
                    await writer.drain()
                elif header["type"] == "end" and replied:
                    writer.write(connection.send(h11.EndOfMessage()))
                    return
                elif not replied:
                    message = (
                        header.get("message") or "Open WebUI did not answer"
                    ).encode()
                    writer.write(
                        connection.send(
                            h11.Response(
                                status_code=502,
                                headers=[
                                    ("content-length", str(len(message))),
                                    ("connection", "close"),
                                ],
                            )
                        )
                    )
                    writer.write(connection.send(h11.Data(data=message)))
                    writer.write(connection.send(h11.EndOfMessage()))
                    return
                else:
                    # Open WebUI failed mid-reply: dropping the connection tells the client it is incomplete.
                    return
        except (ConnectionError, h11.ProtocolError):
            pass
        finally:
            if self.streams.pop(stream, None) is not None:
                with contextlib.suppress(Exception):
                    await self.send(stream, "cancel")
            with contextlib.suppress(Exception):
                await writer.drain()
            writer.close()


@router.websocket("/tunnel")
async def connect(ws: WebSocket):
    await ws.accept()
    try:
        auth = await asyncio.wait_for(ws.receive_json(), 10)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        await ws.close(code=4400)
        return
    token = auth.get("local_token")
    if (
        auth.get("type") != "auth"
        or (API_KEY and not matches_api_key(auth.get("token")))
        or not isinstance(token, str)
        or len(token) < 32
    ):
        await ws.close(code=4401)
        return
    tunnel = Tunnel(ws, ws.headers.get("x-user-id") or "single", token)
    server = await asyncio.start_server(tunnel.serve, "127.0.0.1", 0)
    tunnel.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    tunnels[tunnel.id] = tunnel
    try:
        await ws.send_json({"type": "ready", "id": tunnel.id, "url": tunnel.url})
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is None:
                raise ValueError("Unknown tunnel frame")
            header, data = decode(message["bytes"])
            queue = tunnel.streams.get(header["stream"])
            if queue is not None:
                await queue.put((header, data))
    except Exception:
        with contextlib.suppress(Exception):
            await ws.close(code=4400)
    finally:
        tunnels.pop(tunnel.id, None)
        server.close()
        for queue in tunnel.streams.values():
            # Unread packets no longer matter: the request fails either way.
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(
                ({"type": "error", "message": "Open WebUI disconnected"}, b"")
            )
        tunnel.streams.clear()
