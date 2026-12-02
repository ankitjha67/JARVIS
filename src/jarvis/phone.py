"""Phone access over the home network: a small paired web app, separate from the HUD.

The core itself listens on this computer only. When the user turns phone access on, a second, much smaller
server listens on the computer's private network address. It serves one mobile page and a handful of JSON
routes; nothing of the main app (the HUD, its WebSocket, run downloads) is reachable through it.

What protects it, given that it is plain HTTP on a shared network:
- off unless `phone.lan_enabled` is set, and bound to the one private address rather than every interface;
- a phone must be paired with an eight-digit code that the user starts on the computer; the code is single
  use, lasts two minutes, is cancelled after five wrong tries and attempts are rate limited;
- a paired phone holds a random 256-bit token in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is
  stored. The cookie cannot be marked Secure because there is no TLS: anyone who can read the network's
  traffic can copy it. That is the residual risk the user accepts by turning this on;
- every request must carry the bound address as its Host (stops DNS rebinding) and come from a private
  address; every change needs the cookie and a custom header no cross-site page can send; no CORS headers
  are ever sent;
- approvals are never given from the phone. A request that needs one waits on the computer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import os
import secrets as pysecrets
import socket
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import phone_page
from .config import DATA_DIR
from .errors import ToolError

log = logging.getLogger(__name__)

DEFAULT_PORT = 47822
COOKIE = "jarvis_phone"
CSRF_HEADER = "x-jarvis-phone"
CODE_TTL_S = 120
CODE_MAX_WRONG = 5
MAX_DEVICES = 5
ATTEMPTS_PER_IP = 10
ATTEMPTS_OVERALL = 30
ATTEMPT_WINDOW_S = 600
ASKS_PER_DEVICE = 30
ASK_WINDOW_S = 300
ASK_TIMEOUT_S = 150
BODY_CAP = 16_384
HEALTH_BODY_CAP = 262_144
COOKIE_MAX_AGE = 180 * 86400

Ask = Callable[[str], Awaitable[str]]

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'self'; "
                                "frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Permissions-Policy": "geolocation=(), camera=(), payment=()",
    "Cross-Origin-Resource-Policy": "same-origin",
}


# Named ranges rather than `ip.is_private`, which also counts documentation, benchmarking and reserved blocks.
_HOME_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
    "fc00::/7", "fe80::/10", "::1/128"))
_RFC1918 = _HOME_NETWORKS[:3]


def is_private(address: str) -> bool:
    """A client on this computer or its own network (RFC 1918, link-local, unique-local IPv6)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _HOME_NETWORKS)


def lan_address() -> str | None:
    """This computer's private IPv4 address on the network it reaches the internet through, if it has one."""
    candidates: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # no packet is sent; this only asks which interface would be used
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        candidates += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    for address in candidates:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.version == 4 and any(ip in net for net in _RFC1918):
            return address
    return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class DeviceStore:
    """Paired devices in a JSON file. Only the SHA-256 of each token is kept."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._devices: list[dict[str, Any]] = []
        self._touched = 0.0
        try:
            data = json.loads(path.read_text("utf-8"))
            self._devices = [d for d in data.get("devices", []) if isinstance(d, dict) and d.get("hash")]
        except (OSError, ValueError, AttributeError):
            pass

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"devices": self._devices}, ensure_ascii=False, indent=1), "utf-8")
        try:
            os.chmod(tmp, 0o600)  # best effort: Windows keeps the user profile's own access rules
        except OSError:
            pass
        os.replace(tmp, self._path)

    def add(self, name: str, kind: str = "phone") -> tuple[dict[str, Any], str]:
        """Returns (device, token). The token is shown or sent once and never stored."""
        token = pysecrets.token_urlsafe(32)  # 256 bits
        with self._lock:
            if len(self._devices) >= MAX_DEVICES:
                raise ToolError(f"{MAX_DEVICES} devices are already paired. Remove one on the computer first.")
            now = datetime.now().isoformat(timespec="seconds")
            device = {"id": pysecrets.token_hex(4), "name": " ".join(name.split())[:40] or "Phone", "kind": kind,
                      "hash": _hash(token), "paired_at": now, "last_seen": now}
            self._devices.append(device)
            self._save()
        return dict(device), token

    def find(self, token: str) -> dict[str, Any] | None:
        if not token or len(token) > 200:
            return None
        wanted = _hash(token)
        found = None
        with self._lock:
            for device in self._devices:  # every entry is compared, so timing does not reveal which one matched
                if hmac.compare_digest(device["hash"], wanted):
                    found = device
            if found is None:
                return None
            now = time.monotonic()
            found["last_seen"] = datetime.now().isoformat(timespec="seconds")
            if now - self._touched > 60:  # "last seen" is a convenience; do not rewrite the file on every request
                self._touched = now
                self._save()
            return dict(found)

    def revoke(self, device_id: str) -> bool:
        with self._lock:
            kept = [d for d in self._devices if d["id"] != device_id]
            if len(kept) == len(self._devices):
                return False
            self._devices = kept
            self._save()
        return True

    def revoke_all(self) -> int:
        with self._lock:
            count = len(self._devices)
            self._devices = []
            self._save()
        return count

    def listing(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{k: d.get(k, "") for k in ("id", "name", "kind", "paired_at", "last_seen")} for d in self._devices]


class RateLimit:
    """At most `limit` events per key in `window` seconds."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self._events: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        events = self._events.setdefault(key, deque())
        while events and now - events[0] > self.window:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(now)
        if len(self._events) > 500:  # never grows without bound, whatever addresses turn up
            for stale in [k for k, v in self._events.items() if not v or now - v[-1] > self.window]:
                self._events.pop(stale, None)
        return True


class PhoneState:
    """Everything the phone routes need: paired devices, the pairing in progress, limits, and the way to ask."""

    def __init__(self, hub: Any, ask: Ask | None = None, *, host: str = "", data_dir: Path | None = None) -> None:
        self.hub = hub
        self.ask = ask
        self.host = host  # "address:port" the server is bound to; requests naming any other Host are refused
        self.devices = DeviceStore((data_dir or DATA_DIR) / "phone_devices.json")
        self._pairing: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self.pair_by_ip = RateLimit(ATTEMPTS_PER_IP, ATTEMPT_WINDOW_S)
        self.pair_overall = RateLimit(ATTEMPTS_OVERALL, ATTEMPT_WINDOW_S)
        self.asks = RateLimit(ASKS_PER_DEVICE, ASK_WINDOW_S)
        self.ask_lock = asyncio.Lock()
        self.background: set[asyncio.Task[Any]] = set()
        self.clock: Callable[[], float] = time.monotonic

    def begin_pairing(self) -> dict[str, Any]:
        """Called on the computer. A new code replaces any earlier one."""
        code = f"{pysecrets.randbelow(10 ** 8):08d}"
        with self._lock:
            self._pairing = {"code": code, "until": self.clock() + CODE_TTL_S, "wrong": 0}
        return {"code": code, "expires_in": CODE_TTL_S}

    def cancel_pairing(self) -> None:
        with self._lock:
            self._pairing = None

    def pairing_status(self) -> dict[str, Any]:
        with self._lock:
            pairing = self._pairing
            left = int(pairing["until"] - self.clock()) if pairing else 0
            if pairing and left <= 0:
                self._pairing, pairing = None, None
            return {"active": pairing is not None, "expires_in": max(0, left)}

    def redeem(self, code: str) -> bool:
        """True exactly once for the right code while it is valid. Wrong tries count against the pairing."""
        with self._lock:
            pairing = self._pairing
            if pairing is None:
                return False
            if self.clock() >= pairing["until"]:
                self._pairing = None
                return False
            if hmac.compare_digest(pairing["code"].encode(), str(code).strip().encode("utf-8", "replace")):
                self._pairing = None  # single use
                return True
            pairing["wrong"] += 1
            if pairing["wrong"] >= CODE_MAX_WRONG:
                self._pairing = None
                log.warning("phone pairing cancelled after %d wrong codes", CODE_MAX_WRONG)
            return False

    def create_push_token(self, name: str = "Health push") -> dict[str, Any]:
        """A token for an automation app that can only post health readings. Shown once, on the computer."""
        device, token = self.devices.add(name, kind="push")
        return {"id": device["id"], "name": device["name"], "token": token}


# -- what a phone is shown ---------------------------------------------------------------------------

def reduce_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """The Desk for a phone: headlines of the day only. No message text, no file paths, no account details."""
    weather = None
    report = (snap.get("weather") or {}).get("report")
    if report:
        current, air = report.get("current") or {}, report.get("air") or {}
        today = (report.get("daily") or [{}])[0]
        weather = {
            "place": (report.get("place") or {}).get("name", ""), "condition": current.get("condition", ""),
            "temperature": current.get("temperature"), "feels_like": current.get("feels_like"),
            "humidity": current.get("humidity"), "unit": (report.get("units") or {}).get("temperature", "°C"),
            "aqi": air.get("us_aqi"), "aqi_category": air.get("category", ""),
            "low": today.get("low"), "high": today.get("high"), "rain_chance": today.get("precip_chance"),
            "advisories": [{"level": a.get("level", "info"), "title": a.get("title", "")}
                           for a in (report.get("advisories") or [])[:3]],
        }
    todos = snap.get("todos") or {}
    inbox = snap.get("inbox") or {}
    counts = inbox.get("counts") or {}
    health = snap.get("health") or {}
    return {
        "now": snap.get("now", ""), "greeting": snap.get("greeting", ""), "briefing": snap.get("briefing", ""),
        "weather": weather, "weather_error": "" if weather else (snap.get("weather") or {}).get("error", ""),
        "todos": {"count": todos.get("count", 0), "overdue": todos.get("overdue", 0),
                  "due_today": todos.get("due_today", 0),
                  "items": [{"id": i.get("id", ""), "title": i.get("title", ""), "due": i.get("due", ""),
                             "state": i.get("state", "none"), "priority": i.get("priority", "normal")}
                            for i in (todos.get("items") or [])[:20]]},
        "agenda": [{"kind": e.get("kind", ""), "title": e.get("title", ""), "time": e.get("time", "")}
                   for e in (snap.get("agenda") or [])[:12]],
        "inbox": {"total_unread": counts.get("total_unread", 0), "urgent_unread": counts.get("urgent_unread", 0),
                  "by_channel": dict(counts.get("unread_by_channel") or {}),
                  "connected": list(inbox.get("sources") or []),
                  "latest": [{"channel": m.get("channel", ""), "sender": m.get("sender", ""),
                              "subject": m.get("subject") or "(no subject)", "time": m.get("time", ""),
                              "read": bool(m.get("read")), "urgent": m.get("priority") == "high"}
                             for m in (inbox.get("latest") or [])[:8]]},
        "news": [{"title": n.get("title", ""), "source": n.get("source", ""), "severity": n.get("severity", "info"),
                  "time": n.get("time", "")} for n in ((snap.get("news") or {}).get("items") or [])[:8]],
        "health": [{"activity": a.get("activity", ""), "total": a.get("total"), "unit": a.get("unit", "")}
                   for a in (health.get("today") or [])[:8] if isinstance(a, dict)],
    }


# -- the app -------------------------------------------------------------------------------------------

def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _json_body(request: Request, cap: int = BODY_CAP) -> dict[str, Any] | JSONResponse:
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        return _error(415, "Send JSON.")
    try:
        if int(request.headers.get("content-length") or 0) > cap:
            return _error(413, "That is too large.")
    except ValueError:
        return _error(400, "Bad request.")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            return _error(413, "That is too large.")
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks) or b"{}")
    except ValueError:
        return _error(400, "That is not valid JSON.")
    if not isinstance(data, dict):
        return _error(400, "Send a JSON object.")
    return data


def create_phone_app(hub: Any, ask: Ask | None = None, *, host: str = "", data_dir: Path | None = None,
                     state: PhoneState | None = None) -> FastAPI:
    """The phone's server. `ask` takes the user's text and returns the reply; `host` is the bound address:port."""
    state = state or PhoneState(hub, ask, host=host, data_dir=data_dir)
    app = FastAPI(title="Jarvis phone", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.phone = state

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        client = request.client.host if request.client else ""
        if not state.host or request.headers.get("host", "") != state.host:
            response: Response = _error(421, "Open this page at the address shown on the computer.")
        elif not is_private(client):
            response = _error(403, "Only devices on the home network can connect.")
        elif request.method not in ("GET", "POST"):
            response = _error(405, "Not allowed.")
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response

    def cookie_device(request: Request) -> dict[str, Any] | None:
        device = state.devices.find(request.cookies.get(COOKIE, ""))
        return device if device and device.get("kind", "phone") == "phone" else None

    def bearer_device(request: Request) -> dict[str, Any] | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return state.devices.find(token.strip()) if scheme.lower() == "bearer" else None

    def changer(request: Request) -> dict[str, Any] | JSONResponse:
        """The paired phone making a change: its cookie, plus the header a cross-site page cannot send."""
        if request.headers.get(CSRF_HEADER) != "1":
            return _error(403, "This request did not come from the Jarvis page.")
        device = cookie_device(request)
        return device or _error(401, "This phone is not paired.")

    async def settings() -> dict[str, Any]:
        try:
            return await asyncio.to_thread(hub.store.get_settings)
        except Exception:  # noqa: BLE001 - the page still works without the name
            return {}

    # -- the page and its three files ------------------------------------------------------------

    @app.get("/")
    async def page() -> Response:
        return Response(phone_page.HTML, media_type="text/html; charset=utf-8")

    @app.get("/app.js")
    async def script() -> Response:
        return Response(phone_page.JS, media_type="text/javascript; charset=utf-8")

    @app.get("/app.css")
    async def style() -> Response:
        return Response(phone_page.CSS, media_type="text/css; charset=utf-8")

    @app.get("/icon.svg")
    async def icon() -> Response:
        return Response(phone_page.ICON, media_type="image/svg+xml")

    @app.get("/manifest.webmanifest")
    async def manifest() -> Response:
        name = str((await settings()).get("assistant_name") or "J.A.R.V.I.S").replace(".", "")
        return Response(json.dumps(phone_page.manifest(name)), media_type="application/manifest+json")

    # -- pairing -----------------------------------------------------------------------------------

    @app.get("/api/hello")
    async def hello(request: Request) -> JSONResponse:
        name = str((await settings()).get("assistant_name") or "J.A.R.V.I.S").replace(".", "")
        return JSONResponse({"name": name, "paired": cookie_device(request) is not None})

    @app.post("/api/pair")
    async def pair(request: Request) -> Response:
        if request.headers.get(CSRF_HEADER) != "1":
            return _error(403, "This request did not come from the Jarvis page.")
        client = request.client.host if request.client else "?"
        if not state.pair_by_ip.allow(client) or not state.pair_overall.allow("all"):
            return _error(429, "Too many attempts. Wait ten minutes, then start pairing again on the computer.")
        body = await _json_body(request)
        if isinstance(body, JSONResponse):
            return body
        if not state.redeem(str(body.get("code", ""))[:16]):
            return _error(403, "That code is not right, or it has expired. Start pairing again on the computer.")
        try:
            device, token = state.devices.add(str(body.get("name") or "Phone"))
        except ToolError as exc:
            return _error(409, str(exc))
        log.info("phone paired: %s (%s)", device["name"], device["id"])
        response = JSONResponse({"ok": True, "device": device["name"]})
        # No Secure flag: this server is plain HTTP, and a Secure cookie would never be sent back.
        response.set_cookie(COOKIE, token, max_age=COOKIE_MAX_AGE, httponly=True, samesite="strict", path="/")
        return response

    @app.post("/api/unpair")
    async def unpair(request: Request) -> Response:
        device = changer(request)
        if isinstance(device, JSONResponse):
            return device
        state.devices.revoke(device["id"])
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response

    # -- the day -----------------------------------------------------------------------------------

    async def desk_snapshot() -> dict[str, Any]:
        from . import desk

        return reduce_snapshot(await desk.snapshot(hub))

    @app.get("/api/desk")
    async def get_desk(request: Request) -> Response:
        if cookie_device(request) is None:
            return _error(401, "This phone is not paired.")
        try:
            return JSONResponse(await desk_snapshot())
        except Exception:
            log.exception("phone desk failed")
            return _error(500, "The day could not be loaded.")

    @app.post("/api/todo")
    async def todo(request: Request) -> Response:
        device = changer(request)
        if isinstance(device, JSONResponse):
            return device
        body = await _json_body(request)
        if isinstance(body, JSONResponse):
            return body
        from .tools import todo_tools

        try:
            if body.get("action") == "add":
                title, _, due = str(body.get("text", ""))[:300].partition("@")
                if not title.strip():
                    return _error(400, "Type what needs doing.")
                await asyncio.to_thread(todo_tools.add, title, due, "normal", "", "phone")
            elif body.get("action") == "done":
                await asyncio.to_thread(todo_tools.complete, str(body.get("id", ""))[:40])
            else:
                return _error(400, "Unknown action.")
        except ToolError as exc:
            return _error(400, str(exc))
        if hasattr(hub, "desk_changed"):
            hub.desk_changed()
        return JSONResponse({"ok": True, "desk": await desk_snapshot()})

    @app.post("/api/ask")
    async def ask_route(request: Request) -> Response:
        device = changer(request)
        if isinstance(device, JSONResponse):
            return device
        body = await _json_body(request)
        if isinstance(body, JSONResponse):
            return body
        text = str(body.get("text", "")).strip()
        if not text or len(text) > 2000:
            return _error(400, "Type a request of up to 2000 characters.")
        if state.ask is None:
            return _error(503, "Asking is not available right now.")
        if not state.asks.allow(device["id"]):
            return _error(429, "That is a lot of requests. Try again in a few minutes.")
        if state.ask_lock.locked():
            return _error(409, "Still working on the previous request.")
        async with state.ask_lock:
            task = asyncio.ensure_future(state.ask(text))
            state.background.add(task)
            task.add_done_callback(state.background.discard)
            deadline = time.monotonic() + ASK_TIMEOUT_S
            while not task.done() and time.monotonic() < deadline:
                await asyncio.wait({task}, timeout=0.5)
                if not task.done() and _awaiting_approval(hub):
                    # Approvals are given at the computer, never here. The run carries on there once approved.
                    return JSONResponse({"reply": "This needs your approval, and it is waiting on the computer. "
                                                  "Nothing happens until you approve it there.",
                                         "waiting_approval": True})
            if not task.done():
                return JSONResponse({"reply": "This is taking a while. It is still running on the computer.",
                                     "waiting_approval": False})
            try:
                reply = str(task.result() or "Done.")
            except Exception:
                log.exception("phone ask failed")
                return _error(500, "Something went wrong on the computer.")
        return JSONResponse({"reply": reply[:6000], "waiting_approval": False})

    @app.post("/api/health")
    async def health_push(request: Request) -> Response:
        # An automation app cannot hold a cookie, so this one route also takes the device token as a bearer.
        device = bearer_device(request)
        if device is None:
            device = changer(request)
            if isinstance(device, JSONResponse):
                return device
        body = await _json_body(request, HEALTH_BODY_CAP)
        if isinstance(body, JSONResponse):
            return body
        try:
            from . import health
        except ImportError:
            return _error(503, "Health data is not set up on this computer.")
        ingest = getattr(health, "ingest_push", None)
        if ingest is None:
            return _error(503, "Health data is not set up on this computer.")
        try:
            result = ingest(body)
            if inspect.isawaitable(result):
                result = await result
        except (ToolError, ValueError) as exc:
            return _error(400, str(exc)[:300])
        except Exception:
            log.exception("health push failed")
            return _error(500, "The readings could not be saved.")
        if hasattr(hub, "desk_changed"):
            hub.desk_changed()
        return JSONResponse({"ok": True, "result": result if isinstance(result, (dict, int, str)) else None})

    return app


def _awaiting_approval(hub: Any) -> bool:
    try:
        return bool(hub.orchestrator.pending_approvals())
    except Exception:  # noqa: BLE001 - a hub without an orchestrator (tests) has nothing pending
        return False


class PhoneServer:
    """Owns the phone app's listener. Start and stop it from the core's event loop."""

    def __init__(self, hub: Any, ask: Ask | None = None, *, data_dir: Path | None = None) -> None:
        self.hub = hub
        self.state = PhoneState(hub, ask, data_dir=data_dir)
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None
        self._enabled = False
        self.error = ""

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, port: int = DEFAULT_PORT) -> bool:
        """Listen on the private address. False (with `error` set) when there is none or the port is taken."""
        import uvicorn

        await self.stop()
        self._enabled, self.error = True, ""
        address = lan_address()
        if address is None:
            self.error = "This computer has no home-network address to listen on."
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Bound here rather than by the server, which would exit the whole process if the port were taken.
            sock.bind((address, int(port)))
        except OSError as exc:
            sock.close()
            self.error = f"Port {port} on {address} could not be opened ({exc.strerror or type(exc).__name__})."
            return False
        self.state.host = f"{address}:{port}"
        app = create_phone_app(self.hub, state=self.state)
        self._server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, server_header=False,
                                                     h11_max_incomplete_event_size=32_768, limit_concurrency=32))
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        log.info("phone access listening on http://%s", self.state.host)
        return True

    async def stop(self) -> None:
        self._enabled = False
        server, task = self._server, self._task
        self._server = self._task = None
        self.state.cancel_pairing()
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
            except Exception:
                log.debug("phone server stopped with an error", exc_info=True)
        self.state.host = ""

    async def apply(self, settings: dict[str, Any]) -> None:
        """Match the listener to the `phone` setting: {"lan_enabled": bool, "port": int}."""
        cfg = settings.get("phone") or {}
        port = int(cfg.get("port") or DEFAULT_PORT)
        if not cfg.get("lan_enabled"):
            if self.running:
                await self.stop()
            self._enabled, self.error = False, ""
        elif not self.running or self.state.host.rsplit(":", 1)[-1] != str(port):
            await self.start(port)

    def begin_pairing(self) -> dict[str, Any]:
        if not self.running:
            raise ToolError("Turn phone access on first.")
        return {**self.state.begin_pairing(), "url": f"http://{self.state.host}"}

    def create_push_token(self, name: str = "Health push") -> dict[str, Any]:
        return {**self.state.create_push_token(name),
                "url": f"http://{self.state.host}/api/health" if self.state.host else ""}

    def revoke(self, device_id: str) -> bool:
        return self.state.devices.revoke(device_id)

    def revoke_all(self) -> int:
        self.state.cancel_pairing()
        return self.state.devices.revoke_all()

    def status(self) -> dict[str, Any]:
        return {"enabled": self._enabled, "running": self.running,
                "url": f"http://{self.state.host}" if self.running else "", "error": self.error,
                "devices": self.state.devices.listing(), "pairing": self.state.pairing_status()}
