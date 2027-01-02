"""Owned browser sessions and capability-scoped stream endpoints."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
)
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator

from open_terminal.dependencies import get_filesystem, verify_api_key
from open_terminal.utils.fs import UserFS

router = APIRouter(prefix="/browser", tags=["browser"])


@dataclass
class Session:
    id: str
    token: str
    owner: str
    chat: str
    fs: UserFS
    url: str = ""
    title: str = ""
    active: bool = False
    last_used: float = 0
    chrome: object | None = None
    touched: float = field(default_factory=time.monotonic)
    peers: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


sessions: dict[str, Session] = {}
reaper: asyncio.Task | None = None
IDLE_TIMEOUT = 24 * 60 * 60


async def remove(session):
    sessions.pop(session.id, None)
    for peer in list(session.peers):
        with contextlib.suppress(Exception):
            await peer.close(code=4004)
    async with session.lock:
        if session.chrome:
            await session.chrome.close()


async def reap_idle():
    while True:
        await asyncio.sleep(60)
        for session in list(sessions.values()):
            if time.monotonic() - session.touched > IDLE_TIMEOUT:
                await remove(session)


def owner(request):
    return request.headers.get("x-user-id") or "single"


def in_chat(session, request):
    """Whether the session belongs to the chat, or to the workspace the chat is in."""
    workspace = request.headers.get("x-workspace-id")
    return session.chat == request.headers.get("x-session-id", "") or bool(
        workspace and session.chat == workspace
    )


def owned(request, sid):
    session = sessions.get(sid)
    if (
        not session
        or session.owner != owner(request)
        or not in_chat(session, request)
    ):
        raise HTTPException(404, "Browser session not found")
    session.touched = time.monotonic()
    return session


def capability(sid, token):
    session = sessions.get(sid)
    if not session or not hmac.compare_digest(session.token.encode(), token.encode()):
        raise HTTPException(404, "Browser session expired")
    session.touched = time.monotonic()
    return session


def payload(session):
    return {
        "id": session.id,
        "token": session.token,
        "url": session.url,
        "title": session.title,
        # Open WebUI picks the Browser view and its menu from these.
        "mode": "chrome",
        "chrome_available": True,
    }


class CreateSession(BaseModel):
    url: str = Field(default="", max_length=16384)


class UpdateSession(BaseModel):
    url: str | None = Field(default=None, max_length=16384)
    title: str | None = Field(default=None, max_length=512)
    active: bool | None = None
    chat_id: str | None = Field(default=None, min_length=1, max_length=128)


def valid_url(url):
    from .chrome import target_url

    try:
        return target_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/sessions", include_in_schema=False, dependencies=[Depends(verify_api_key)])
async def create(
    request: Request, body: CreateSession, fs: UserFS = Depends(get_filesystem)
):
    global reaper
    if reaper is None or reaper.done():
        reaper = asyncio.create_task(reap_idle())
    if sum(s.owner == owner(request) for s in sessions.values()) >= 16:
        raise HTTPException(409, "Close a browser tab before opening another")
    if body.url:
        valid_url(body.url)
    session = Session(
        secrets.token_hex(16),
        secrets.token_urlsafe(32),
        owner(request),
        request.headers.get("x-session-id", ""),
        fs,
        url=body.url,
    )
    from .chrome import Chrome

    try:
        session.chrome = await Chrome.create(session)
    except Exception as exc:
        raise HTTPException(409, str(exc)) from exc
    sessions[session.id] = session
    return payload(session)


@router.get("/sessions/{sid}", include_in_schema=False, dependencies=[Depends(verify_api_key)])
async def get_session(request: Request, sid: str):
    return payload(owned(request, sid))


@router.patch("/sessions/{sid}", include_in_schema=False, dependencies=[Depends(verify_api_key)])
async def update(request: Request, sid: str, body: UpdateSession):
    session = owned(request, sid)
    if body.url:
        valid_url(body.url)
    async with session.lock:
        if body.chat_id is not None:
            if session.chat and session.chat != body.chat_id:
                raise HTTPException(409, "Browser tab already belongs to a saved chat")
            session.chat = body.chat_id
        if body.active is not None:
            session.active = body.active
            if body.active:
                session.last_used = time.monotonic()
                for other in sessions.values():
                    if other is not session and (other.owner, other.chat) == (
                        session.owner,
                        session.chat,
                    ):
                        other.active = False
        if body.url is not None:
            session.url = body.url
        if body.title is not None:
            session.title = body.title
    return payload(session)


@router.delete("/sessions/{sid}", include_in_schema=False, dependencies=[Depends(verify_api_key)])
async def close(request: Request, sid: str):
    session = owned(request, sid)
    await remove(session)
    return {"status": "closed"}


async def shutdown():
    global reaper
    if reaper:
        reaper.cancel()
        await asyncio.gather(reaper, return_exceptions=True)
        reaper = None
    await asyncio.gather(
        *(s.chrome.close() for s in sessions.values() if s.chrome),
        return_exceptions=True,
    )
    sessions.clear()
    from .chrome import shutdown_hosts

    await shutdown_hosts()


@router.websocket("/view/{sid}/{token}/stream")
@router.websocket("/view/{sid}/{token}/vnc")
async def chrome_socket(ws: WebSocket, sid: str, token: str):
    try:
        session = capability(sid, token)
    except HTTPException:
        await ws.close(code=4004)
        return
    if not session.chrome or session.chrome.detached or session.chrome.host.reader.done():
        await ws.close(code=4004)
        return
    vnc = ws.url.path.endswith("/vnc")
    if vnc and not session.chrome.host.display:
        await ws.close(code=4004)
        return
    session.peers.add(ws)
    try:
        await (session.chrome.stream_vnc(ws) if vnc else session.chrome.stream(ws))
    finally:
        session.peers.discard(ws)


def visible_sessions(request):
    return [
        s
        for s in sessions.values()
        if s.owner == owner(request) and in_chat(s, request)
    ]


def current(request, session_id=None):
    if session_id:
        return owned(request, session_id)
    candidates = visible_sessions(request)
    if not candidates:
        raise HTTPException(
            404,
            "No Browser tab is open in this chat. Open one with create.",
        )
    selected = max(candidates, key=lambda s: (s.active, s.last_used, s.touched))
    return owned(request, selected.id)


@contextlib.asynccontextmanager
async def browser_page(request, session_id=None):
    session = current(request, session_id)
    async with session.lock:
        chrome = session.chrome
        if chrome.detached or chrome.host.reader.done():
            raise HTTPException(409, "Chrome tab disconnected. Reopen this browser tab.")
        async with chrome.host.view_lock:
            viewer = chrome.host.viewer if chrome.host.display and chrome.host.viewer is not chrome else None
            try:
                if viewer:
                    await viewer.set_view_only(True)
                # Headed Chrome cannot reliably capture background pages.
                if chrome.host.display:
                    await chrome.send("Page.bringToFront")
                    await asyncio.sleep(0.1)
                yield chrome
            finally:
                if viewer:
                    try:
                        if chrome.host.viewer is viewer:
                            with contextlib.suppress(RuntimeError):
                                await viewer.send("Page.bringToFront")
                    finally:
                        await viewer.set_view_only(False)


async def image(chrome):
    await chrome.state()
    result = await chrome.send(
        "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
    )
    return Response(base64.b64decode(result["data"]), media_type="image/png")


ActionType = Literal[
    "navigate",
    "back",
    "forward",
    "reload",
    "click",
    "double_click",
    "move",
    "drag",
    "scroll",
    "type",
    "key",
]


class Action(BaseModel):
    model_config = {"extra": "forbid"}

    action: ActionType
    ref: str | None = Field(
        default=None, pattern=r"^@?e[0-9]+$", max_length=64,
        description="Element ref from view, e.g. @e1",
    )
    x: int | None = Field(default=None, ge=0, le=16384)
    y: int | None = Field(default=None, ge=0, le=16384)
    to_x: int | None = Field(default=None, ge=0, le=16384)
    to_y: int | None = Field(default=None, ge=0, le=16384)
    button: Literal["left", "middle", "right"] = "left"
    direction: Literal["up", "down", "left", "right"] = "down"
    amount: int = Field(
        default=400, ge=1, le=10000, description="Scroll distance in pixels"
    )
    text: str | None = Field(default=None, max_length=20000)
    key: str | None = Field(
        default=None,
        max_length=100,
        pattern=r"^[A-Za-z0-9_+]+$",
        description="Key or combination, e.g. Enter, Tab, ArrowDown, ctrl+a, command+a",
    )
    url: str | None = Field(default=None, max_length=16384)

    @model_validator(mode="after")
    def required_fields(self):
        if (self.x is None) != (self.y is None):
            raise ValueError("Provide both x and y")
        if self.ref and (self.x is not None or self.action in ("navigate", "back", "forward", "reload")):
            raise ValueError("Use ref for an element action, without x and y")
        if self.action in ("click", "double_click", "move", "drag") and self.x is None and not self.ref:
            raise ValueError("This action requires an element ref or x and y")
        if self.action == "drag" and (self.to_x is None or self.to_y is None):
            raise ValueError("Drag requires to_x and to_y")
        if self.action == "type" and self.text is None:
            raise ValueError("Type requires text")
        if self.action == "key" and not self.key:
            raise ValueError("Key requires a key combination")
        if self.action == "navigate" and not self.url:
            raise ValueError("Navigate requires an HTTP or HTTPS URL")
        return self


class ManageBrowserRequest(BaseModel):
    model_config = {"extra": "forbid"}

    method: Literal["view", "screenshot", "create", "update", "delete"]
    session_id: str | None = Field(
        default=None,
        max_length=128,
        description="Browser tab from view or create. Required for delete; otherwise defaults to the active tab, or the last-used tab when hidden. Not for create.",
    )
    url: str | None = Field(
        default=None, max_length=16384, description="Page to open in the new tab, for create"
    )
    actions: list[Action] | None = Field(
        default=None,
        max_length=50,
        description="1-50 actions for update, run in order in one tab.",
    )


def key_event(value):
    parts = value.lower().split("+")
    modifiers = 0
    for part in parts[:-1]:
        flag = {
            "alt": 1,
            "ctrl": 2,
            "control": 2,
            "meta": 4,
            "cmd": 4,
            "command": 4,
            "shift": 8,
        }.get(part)
        if flag is None:
            raise HTTPException(400, "Unknown key modifier")
        modifiers |= flag
    key = parts[-1]
    special = {
        "enter": ("Enter", 13),
        "return": ("Enter", 13),
        "tab": ("Tab", 9),
        "escape": ("Escape", 27),
        "esc": ("Escape", 27),
        "backspace": ("Backspace", 8),
        "delete": ("Delete", 46),
        "space": (" ", 32),
        "arrowleft": ("ArrowLeft", 37),
        "arrowup": ("ArrowUp", 38),
        "arrowright": ("ArrowRight", 39),
        "arrowdown": ("ArrowDown", 40),
        "home": ("Home", 36),
        "end": ("End", 35),
        "pageup": ("PageUp", 33),
        "pagedown": ("PageDown", 34),
    }
    if key in special:
        name, code = special[key]
    elif len(key) == 1 and key.isascii() and key.isalnum():
        name, code = key, ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        name, code = key.upper(), 111 + int(key[1:])
    else:
        raise HTTPException(400, "Unknown key")
    event = {"key": name, "windowsVirtualKeyCode": code, "modifiers": modifiers}
    if modifiers & 6:
        command = {
            "a": "selectAll",
            "c": "copy",
            "x": "cut",
            "z": "redo" if modifiers & 8 else "undo",
        }.get(key)
        if command:
            event["commands"] = [command]
    elif name == "Enter":
        event["text"] = "\r"
    elif len(name) == 1:
        event["text"] = name.upper() if modifiers & 8 else name
    return event


async def perform_action(chrome, body):
    if body.ref:
        try:
            node = chrome.ref_node(body.ref)
            if body.action in ("type", "key"):
                await chrome.send("DOM.focus", node)
            else:
                body.x, body.y = await chrome.ref_position(node)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, f"Element ref unavailable: {exc}") from exc
    if body.action == "navigate":
        chrome.navigate(valid_url(body.url))
        await chrome.navigation
        if chrome.error:
            raise HTTPException(502, chrome.error)
    elif body.action in ("back", "forward"):
        history = await chrome.send("Page.getNavigationHistory")
        index = history["currentIndex"] + (-1 if body.action == "back" else 1)
        if 0 <= index < len(history["entries"]):
            await chrome.send(
                "Page.navigateToHistoryEntry",
                {"entryId": history["entries"][index]["id"]},
            )
    elif body.action == "reload":
        await chrome.send("Page.reload")
    elif body.action == "type":
        if body.ref:
            await chrome.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "modifiers": 2, "commands": ["selectAll"]})
            await chrome.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "modifiers": 2})
        await chrome.send("Input.insertText", {"text": body.text})
    elif body.action == "key":
        event = key_event(body.key)
        await chrome.send("Input.dispatchKeyEvent", {"type": "keyDown", **event})
        await chrome.send(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                **{k: v for k, v in event.items() if k not in ("text", "commands")},
            },
        )
    elif body.action == "scroll":
        delta = body.amount * (-1 if body.direction in ("up", "left") else 1)
        await chrome.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": body.x if body.x is not None else chrome.width // 2,
                "y": body.y if body.y is not None else chrome.height // 2,
                "deltaX": delta if body.direction in ("left", "right") else 0,
                "deltaY": delta if body.direction in ("up", "down") else 0,
            },
        )
    else:
        await chrome.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": body.x, "y": body.y},
        )
        if body.action != "move":
            for count in range(1, 3 if body.action == "double_click" else 2):
                try:
                    await chrome.send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mousePressed",
                            "x": body.x,
                            "y": body.y,
                            "button": body.button,
                            "clickCount": count,
                        },
                    )
                    if body.action == "drag":
                        await chrome.send(
                            "Input.dispatchMouseEvent",
                            {
                                "type": "mouseMoved",
                                "x": body.to_x,
                                "y": body.to_y,
                                "button": body.button,
                                "buttons": {"left": 1, "right": 2, "middle": 4}[
                                    body.button
                                ],
                            },
                        )
                finally:
                    await chrome.send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseReleased",
                            "x": body.to_x if body.action == "drag" else body.x,
                            "y": body.to_y if body.action == "drag" else body.y,
                            "button": body.button,
                            "clickCount": count,
                        },
                    )
    await asyncio.sleep(0.1)


async def run_actions(request, session_id, actions):
    async with browser_page(request, session_id) as chrome:
        # Reject invalid input anywhere in the batch before acting on the page.
        for item in actions:
            for x, y in ((item.x, item.y), (item.to_x, item.to_y)):
                if x is not None and (x >= chrome.width or y is None or y >= chrome.height):
                    raise HTTPException(400, "Coordinates are outside the Browser viewport")
            if item.action == "navigate":
                valid_url(item.url)
            elif item.action == "key":
                key_event(item.key)
        completed = 0
        try:
            for item in actions:
                await perform_action(chrome, item)
                completed += 1
            return await chrome.snapshot()
        except (HTTPException, OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                exc.status_code if isinstance(exc, HTTPException) else 502,
                {
                    "completed_actions": completed,
                    "failed_action_index": completed if completed < len(actions) else None,
                    "error": exc.detail if isinstance(exc, HTTPException) else str(exc),
                },
            ) from exc


@router.post(
    "/manage",
    operation_id="manage_browser",
    dependencies=[Depends(verify_api_key)],
    summary="Use the Browser tabs of this chat",
)
async def manage_browser(
    request: Request, body: ManageBrowserRequest, fs: UserFS = Depends(get_filesystem)
):
    """View, screenshot, create, update or delete a Browser tab: a Chrome tab shared with the user.

    view returns the page's accessibility tree with text, roles, values, states and element refs such as @e1, plus every tab open in this chat.
    screenshot returns a PNG for layouts, canvas and other page graphics. Action coordinates are pixels in that image.
    create opens a new tab, at url when given, and returns its session_id and page.
    update runs actions in an existing tab and returns the page once they finish. Each action can navigate, click, drag, scroll, type or press a key. Batch known steps in one call; stop when you need a fresh observation.
    delete closes the tab.

    Refs may expire after page changes. Typing with a ref replaces that input's contents; without a ref it types into the focused element.
    A batch stops on failure and reports completed_actions and failed_action_index (zero-based, null if only the final view failed). Completed actions are not rolled back, and the failed action may also have taken effect. View the page before retrying, and do not blindly replay the batch.
    """
    if body.method == "create":
        session = sessions[(await create(request, CreateSession(url=body.url or ""), fs))["id"]]
        # Later calls without a session_id mean the tab just opened.
        await update(request, session.id, UpdateSession(active=True))
        if session.chrome.navigation:
            await session.chrome.navigation
            await asyncio.sleep(0.1)
        async with browser_page(request, session.id) as chrome:
            page = await chrome.snapshot()
            return {**page, "error": chrome.error} if chrome.error else page

    if body.method == "delete":
        if not body.session_id:
            raise HTTPException(400, "Delete requires the session_id of the tab to close")
        return await close(request, body.session_id)

    if body.method == "update":
        if not body.actions:
            raise HTTPException(400, "Update requires actions")
        return await run_actions(request, body.session_id, body.actions)

    if body.method == "screenshot":
        async with browser_page(request, body.session_id) as chrome:
            return await image(chrome)

    open_tabs = visible_sessions(request)
    if not open_tabs:
        return {"tabs": []}
    async with browser_page(request, body.session_id) as chrome:
        page = await chrome.snapshot()
    for session in open_tabs:
        with contextlib.suppress(RuntimeError):
            await session.chrome.state()
    return {
        "tabs": [
            {"session_id": s.id, "url": s.url, "title": s.title, "active": s.active}
            for s in open_tabs
        ],
        **page,
    }
