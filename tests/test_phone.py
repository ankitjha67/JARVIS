"""Phone access: pairing, the request guard, the reduced Desk, and the Telegram data commands."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from jarvis import desk, phone, telegram_bot
from jarvis.tools import todo_tools

HOST = "192.168.1.10:47822"
PHONE_IP = "192.168.1.20"
H = {"X-Jarvis-Phone": "1"}

SNAP = {
    "now": "2026-12-02T10:00:00", "greeting": "Good morning", "briefing": "Good morning. Two things today.",
    "weather": {"error": "", "report": {
        "place": {"name": "Pune, India"}, "units": {"temperature": "°C"}, "summary": "Clear in Pune, 24°C.",
        "current": {"condition": "Clear sky", "temperature": 24.0, "feels_like": 25.0, "humidity": 40},
        "daily": [{"low": 14.0, "high": 29.0, "precip_chance": 5}],
        "air": {"us_aqi": 162, "category": "Unhealthy", "advice": "Limit time outdoors."},
        "advisories": [{"level": "warning", "title": "Air quality: Unhealthy", "text": "Limit time outdoors."},
                       {"level": "caution", "title": "UV index 9 (Very high)", "text": "Use sunscreen."}]}},
    "todos": {"count": 1, "overdue": 1, "due_today": 0, "items": [
        {"id": "abc12345", "title": "Call the bank", "due": "2026-12-01T09:00", "state": "overdue",
         "priority": "high", "notes": "account 99-secret"}]},
    "agenda": [{"kind": "reminder", "title": "Dentist", "time": "2026-12-02T16:30"}],
    "inbox": {"counts": {"total_unread": 2, "urgent_unread": 1, "unread_by_channel": {"email": 2}, "total_messages": 9},
              "sources": ["email"], "last_sync": {"at": 1.0},
              "latest": [{"id": "m1", "channel": "email", "sender": "Bank", "subject": "Payment due",
                          "preview": "PRIVATE-BODY-TEXT your card ending 4421", "priority": "high", "read": False,
                          "time": "2026-12-02T09:00"},
                         {"id": "m2", "channel": "email", "sender": "Asha", "subject": "", "preview": "PRIVATE-BODY-TEXT",
                          "priority": "normal", "read": True, "time": "2026-12-02T08:00"}]},
    "news": {"feeds": 1, "items": [{"id": "n1", "title": "Roads closed after rain", "source": "City", "severity": "caution",
                                    "kind": "traffic", "time": "2026-12-02T08:30", "url": "https://news.example/a",
                                    "summary": "long summary"}]},
    "memos": {"recording": False, "seconds": 0, "items": [{"id": "memo_1", "title": "x", "audio_path": "C:/secret/a.wav"}]},
    "health": {"today": [{"activity": "steps", "total": 3500.0, "unit": "steps"}], "week": {}, "source": ""},
    "widgets": [],
}


class FakeHub:
    def __init__(self):
        self.store = SimpleNamespace(get_settings=lambda: {"assistant_name": "J.A.R.V.I.S"})
        self.pending: list[dict] = []
        self.orchestrator = SimpleNamespace(pending_approvals=lambda: self.pending)
        self.changed = 0

    def desk_changed(self):
        self.changed += 1


@pytest.fixture
def setup(monkeypatch, tmp_path):
    async def snapshot(hub, fresh=False):
        return json.loads(json.dumps(SNAP))

    monkeypatch.setattr(desk, "snapshot", snapshot)
    monkeypatch.setattr(todo_tools, "_FILE", tmp_path / "todos.json")
    hub = FakeHub()
    asked: list[str] = []

    async def ask(text: str) -> str:
        asked.append(text)
        return f"You said: {text}"

    state = phone.PhoneState(hub, ask, host=HOST, data_dir=tmp_path)
    app = phone.create_phone_app(hub, state=state)
    return SimpleNamespace(hub=hub, state=state, app=app, asked=asked, dir=tmp_path)


def client_for(app, ip: str = PHONE_IP, host: str = HOST) -> TestClient:
    return TestClient(app, base_url=f"http://{host}", client=(ip, 50000))


def pair(setup, client: TestClient, name: str = "Pixel"):
    code = setup.state.begin_pairing()["code"]
    return client.post("/api/pair", json={"code": code, "name": name}, headers=H)


# -- pairing ---------------------------------------------------------------------------------------------

def test_pairing_gives_a_cookie_and_the_file_never_holds_the_token(setup):
    c = client_for(setup.app)
    assert c.get("/api/hello").json() == {"name": "JARVIS", "paired": False}
    assert c.get("/api/desk").status_code == 401
    r = pair(setup, c)
    assert r.status_code == 200 and r.json() == {"ok": True, "device": "Pixel"}
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower() and "secure" not in cookie.lower()
    token = c.cookies.get(phone.COOKIE)
    assert token and len(token) >= 43
    saved = (setup.dir / "phone_devices.json").read_text("utf-8")
    assert token not in saved and phone._hash(token) in saved
    assert c.get("/api/hello").json()["paired"] is True
    assert c.get("/api/desk").status_code == 200
    assert setup.state.devices.listing()[0]["name"] == "Pixel"
    assert "hash" not in setup.state.devices.listing()[0]


def test_a_code_works_once_only(setup):
    code = setup.state.begin_pairing()["code"]
    assert len(code) == 8 and code.isdigit()
    first, second = client_for(setup.app), client_for(setup.app, ip="192.168.1.21")
    assert first.post("/api/pair", json={"code": code, "name": "A"}, headers=H).status_code == 200
    assert second.post("/api/pair", json={"code": code, "name": "B"}, headers=H).status_code == 403
    assert len(setup.state.devices.listing()) == 1


def test_five_wrong_codes_cancel_the_pairing(setup):
    code = setup.state.begin_pairing()["code"]
    wrong = "00000000" if code != "00000000" else "11111111"
    c = client_for(setup.app)
    for _ in range(phone.CODE_MAX_WRONG):
        assert c.post("/api/pair", json={"code": wrong}, headers=H).status_code == 403
    assert setup.state.pairing_status()["active"] is False
    assert c.post("/api/pair", json={"code": code}, headers=H).status_code == 403  # the right code is dead too


def test_an_expired_code_is_refused(setup):
    now = [1000.0]
    setup.state.clock = lambda: now[0]
    code = setup.state.begin_pairing()["code"]
    assert setup.state.pairing_status() == {"active": True, "expires_in": phone.CODE_TTL_S}
    now[0] += phone.CODE_TTL_S + 1
    assert client_for(setup.app).post("/api/pair", json={"code": code}, headers=H).status_code == 403
    assert setup.state.pairing_status()["active"] is False


def test_pairing_attempts_are_rate_limited_per_address(setup):
    c = client_for(setup.app)
    for _ in range(phone.ATTEMPTS_PER_IP):
        assert c.post("/api/pair", json={"code": "12345678"}, headers=H).status_code == 403
    code = setup.state.begin_pairing()["code"]
    assert c.post("/api/pair", json={"code": code}, headers=H).status_code == 429
    assert setup.state.pairing_status()["active"] is True  # a blocked attempt does not burn the code
    assert client_for(setup.app, ip="192.168.1.99").post("/api/pair", json={"code": code}, headers=H).status_code == 200


def test_pairing_needs_the_page_header_and_json(setup):
    c = client_for(setup.app)
    code = setup.state.begin_pairing()["code"]
    assert c.post("/api/pair", json={"code": code}).status_code == 403
    assert c.post("/api/pair", data={"code": code}, headers=H).status_code == 415
    assert c.post("/api/pair", content=b"[1]", headers={**H, "Content-Type": "application/json"}).status_code == 400
    assert c.post("/api/pair", json={"code": code}, headers=H).status_code == 200


def test_at_most_five_devices(setup):
    for i in range(phone.MAX_DEVICES):
        assert pair(setup, client_for(setup.app, ip=f"192.168.1.{30 + i}"), f"P{i}").status_code == 200
    r = pair(setup, client_for(setup.app, ip="192.168.1.60"), "one too many")
    assert r.status_code == 409 and "already paired" in r.json()["error"]


# -- the guard on every request ------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["evil.example", "192.168.1.10", "192.168.1.10:8080", "localhost:47822"])
def test_any_other_host_header_is_refused(setup, host):
    r = client_for(setup.app, host=host).get("/api/hello")
    assert r.status_code == 421


@pytest.mark.parametrize("ip, allowed", [("192.168.1.20", True), ("10.0.0.7", True), ("172.16.5.5", True),
                                         ("169.254.3.4", True), ("8.8.8.8", False), ("100.64.0.9", False),
                                         ("203.0.113.5", False), ("not-an-address", False)])
def test_only_home_network_clients(setup, ip, allowed):
    assert (client_for(setup.app, ip=ip).get("/api/hello").status_code == 200) is allowed
    assert phone.is_private(ip) is allowed


def test_security_headers_on_every_answer_including_refusals(setup):
    for r in (client_for(setup.app).get("/"), client_for(setup.app).get("/api/desk"),
              client_for(setup.app, host="evil.example").get("/")):
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert "access-control-allow-origin" not in r.headers


def test_the_page_has_no_inline_script_or_outside_resources(setup):
    c = client_for(setup.app)
    html = c.get("/").text
    assert "<script src=\"/app.js\" defer></script>" in html and html.count("<script") == 1
    assert "onclick" not in html and "style=" not in html and "http://" not in html and "https://" not in html
    js = c.get("/app.js")
    assert js.headers["content-type"].startswith("text/javascript") and "innerHTML" not in js.text
    assert c.get("/app.css").headers["content-type"].startswith("text/css")
    manifest = c.get("/manifest.webmanifest").json()
    assert manifest["name"] == "JARVIS" and manifest["display"] == "standalone"
    assert c.get("/icon.svg").status_code == 200
    assert c.get("/api/runs/1/workbook").status_code == 404 and c.get("/ws").status_code == 404
    assert c.put("/api/todo", json={}).status_code == 405


# -- paired routes ---------------------------------------------------------------------------------------

def test_changes_need_both_the_cookie_and_the_header(setup):
    paired, stranger = client_for(setup.app), client_for(setup.app, ip="192.168.1.77")
    pair(setup, paired)
    body = {"action": "add", "text": "Buy milk"}
    assert stranger.post("/api/todo", json=body, headers=H).status_code == 401
    assert paired.post("/api/todo", json=body).status_code == 403
    assert todo_tools.load() == []
    assert paired.post("/api/todo", json=body, headers=H).status_code == 200
    assert [i["title"] for i in todo_tools.load()] == ["Buy milk"] and todo_tools.load()[0]["source"] == "phone"
    assert setup.hub.changed == 1
    item = todo_tools.load()[0]["id"]
    assert paired.post("/api/todo", json={"action": "done", "id": item}, headers=H).status_code == 200
    assert todo_tools.load()[0]["done"] is True
    assert paired.post("/api/todo", json={"action": "done", "id": "nope"}, headers=H).status_code == 400
    assert paired.post("/api/todo", json={"action": "wipe"}, headers=H).status_code == 400
    assert paired.post("/api/todo", json={"action": "add", "text": "x" * 20000}, headers=H).status_code == 413


def test_the_phone_sees_subjects_but_never_message_text_or_paths(setup):
    c = client_for(setup.app)
    pair(setup, c)
    raw = c.get("/api/desk").text
    data = json.loads(raw)
    assert "PRIVATE-BODY-TEXT" not in raw and "secret" not in raw and "news.example" not in raw
    assert [m["subject"] for m in data["inbox"]["latest"]] == ["Payment due", "(no subject)"]
    assert data["inbox"]["total_unread"] == 2 and data["inbox"]["by_channel"] == {"email": 2}
    assert data["weather"]["aqi"] == 162 and data["weather"]["high"] == 29.0 and data["weather"]["place"] == "Pune, India"
    assert data["todos"]["items"][0] == {"id": "abc12345", "title": "Call the bank", "due": "2026-12-01T09:00",
                                         "state": "overdue", "priority": "high"}
    assert data["agenda"][0]["title"] == "Dentist" and data["news"][0]["title"] == "Roads closed after rain"
    assert set(data) == {"now", "greeting", "briefing", "weather", "weather_error", "todos", "agenda", "inbox",
                         "news", "health"}


def test_ask_relays_text_and_never_approves(setup):
    c = client_for(setup.app)
    assert c.post("/api/ask", json={"text": "hello"}, headers=H).status_code == 401
    pair(setup, c)
    assert c.post("/api/ask", json={"text": "what is next"}, headers=H).json() == {
        "reply": "You said: what is next", "waiting_approval": False}
    assert setup.asked == ["what is next"]
    assert c.post("/api/ask", json={"text": ""}, headers=H).status_code == 400
    assert c.post("/api/ask", json={"text": "x" * 2001}, headers=H).status_code == 400

    async def needs_approval(text: str) -> str:
        setup.hub.pending.append({"approval_id": "a1"})
        await asyncio.sleep(30)
        return "never reached in this test"

    setup.state.ask = needs_approval
    answer = c.post("/api/ask", json={"text": "delete everything"}, headers=H).json()
    assert answer["waiting_approval"] is True and "on the computer" in answer["reply"]
    routes = {r.path for r in setup.app.routes}
    assert not any("approv" in path for path in routes)


def test_asks_are_rate_limited_per_device(setup):
    c = client_for(setup.app)
    pair(setup, c)
    setup.state.asks = phone.RateLimit(2, 300)
    assert [c.post("/api/ask", json={"text": "hi"}, headers=H).status_code for _ in range(3)] == [200, 200, 429]


def test_a_revoked_or_unpaired_phone_is_refused(setup):
    a, b = client_for(setup.app), client_for(setup.app, ip="192.168.1.21")
    pair(setup, a, "A")
    pair(setup, b, "B")
    first = next(d for d in setup.state.devices.listing() if d["name"] == "A")
    assert setup.state.devices.revoke(first["id"]) and not setup.state.devices.revoke(first["id"])
    assert a.get("/api/desk").status_code == 401 and b.get("/api/desk").status_code == 200
    assert b.post("/api/unpair", json={}, headers=H).status_code == 200
    assert b.get("/api/desk").status_code == 401 and setup.state.devices.listing() == []


def test_devices_survive_a_restart(setup):
    c = client_for(setup.app)
    pair(setup, c)
    token = c.cookies.get(phone.COOKIE)
    again = phone.PhoneState(setup.hub, host=HOST, data_dir=setup.dir)
    assert again.devices.find(token)["name"] == "Pixel" and again.devices.find("wrong") is None
    assert again.devices.revoke_all() == 1 and again.devices.find(token) is None


# -- health push -----------------------------------------------------------------------------------------

def test_a_push_token_posts_health_and_nothing_else(setup, monkeypatch):
    import sys
    import types

    received: list[dict] = []
    fake = types.ModuleType("jarvis.health")
    fake.ingest_push = lambda payload: received.append(payload) or {"stored": 1}
    monkeypatch.setitem(sys.modules, "jarvis.health", fake)
    monkeypatch.setattr("jarvis.health", fake, raising=False)

    push = setup.state.create_push_token("Tasker")
    assert push["name"] == "Tasker" and len(push["token"]) >= 43
    auth = {"Authorization": f"Bearer {push['token']}"}
    c = client_for(setup.app)
    r = c.post("/api/health", json={"steps": 4200, "date": "2026-12-02"}, headers=auth)
    assert r.status_code == 200 and r.json() == {"ok": True, "result": {"stored": 1}}
    assert received == [{"steps": 4200, "date": "2026-12-02"}]
    assert c.post("/api/health", json={"steps": 1}, headers={"Authorization": "Bearer nope"}).status_code == 403
    # The same token opens nothing else, as a bearer or as a cookie.
    assert c.get("/api/desk", headers=auth).status_code == 401
    assert c.post("/api/todo", json={"action": "add", "text": "x"}, headers={**auth, **H}).status_code == 401
    assert c.post("/api/ask", json={"text": "hi"}, headers={**auth, **H}).status_code == 401
    c.cookies.set(phone.COOKIE, push["token"])
    assert c.get("/api/desk").status_code == 401
    assert c.post("/api/todo", json={"action": "add", "text": "x"}, headers=H).status_code == 401
    # A paired phone may push too, with its cookie and the page header.
    paired = client_for(setup.app, ip="192.168.1.40")
    pair(setup, paired)
    assert paired.post("/api/health", json={"steps": 9}, headers=H).status_code == 200
    assert paired.post("/api/health", json={"steps": 9}).status_code == 403


# -- the server wrapper ----------------------------------------------------------------------------------

def test_server_status_and_pairing_need_it_running(setup, tmp_path):
    server = phone.PhoneServer(setup.hub, data_dir=tmp_path / "srv")
    status = server.status()
    assert status["running"] is False and status["url"] == "" and status["devices"] == []
    assert status["pairing"] == {"active": False, "expires_in": 0}
    with pytest.raises(phone.ToolError):
        server.begin_pairing()
    asyncio.run(server.apply({"phone": {"lan_enabled": False}}))
    assert server.status()["enabled"] is False


def test_server_listens_on_the_private_address_only(setup, tmp_path, monkeypatch):
    import socket

    monkeypatch.setattr(phone, "lan_address", lambda: "127.0.0.1")  # stands in for the private address here

    async def run() -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = phone.PhoneServer(setup.hub, data_dir=tmp_path / "srv")
        assert await server.start(port) is True
        try:
            assert server.status()["url"] == f"http://127.0.0.1:{port}"
            assert server.begin_pairing()["url"] == f"http://127.0.0.1:{port}"
            second = phone.PhoneServer(setup.hub, data_dir=tmp_path / "srv2")
            assert await second.start(port) is False and "could not be opened" in second.error
        finally:
            await server.stop()
        assert server.status()["running"] is False and server.status()["pairing"]["active"] is False

    asyncio.run(run())


def test_no_private_address_means_no_listener(setup, tmp_path, monkeypatch):
    monkeypatch.setattr(phone, "lan_address", lambda: None)
    server = phone.PhoneServer(setup.hub, data_dir=tmp_path / "srv")
    assert asyncio.run(server.start()) is False and "no home-network address" in server.error


# -- Telegram data commands ------------------------------------------------------------------------------

def test_telegram_commands_answer_from_the_stores(setup):
    reply = lambda command, arg="": asyncio.run(telegram_bot.command_reply(setup.hub, command, arg))
    assert reply("brief") == "Good morning. Two things today."
    weather = reply("weather")
    assert "Clear in Pune" in weather and "Limit time outdoors." in weather and "UV index 9" in weather
    assert weather.count("Limit time outdoors.") == 1
    assert "1 open, 1 past due" in reply("todo") and "! (past due) Call the bank" in reply("todo")
    inbox = reply("inbox")
    assert "2 unread (2 email), 1 urgent" in inbox and "Bank: Payment due" in inbox and "PRIVATE-BODY-TEXT" not in inbox
    assert "Dentist" in reply("next") and "/brief" in reply("help")
    assert reply("todo", "Renew passport @ 2030-01-05") == "Added: Renew passport (due 05 Jan)"
    assert todo_tools.load()[0]["source"] == "telegram"
    assert reply("done", "renew pass") == "Done: Renew passport"
    assert "No to-do matches" in reply("done", "nothing like this")
    assert "Say which one" in reply("done") and "still starting" in asyncio.run(telegram_bot.command_reply(None, "brief"))


def test_telegram_data_commands_answer_the_owner_only_and_in_plain_text(setup):
    bot = telegram_bot.TelegramBot("token", ["owner", "42"], on_message=None, hub=setup.hub)  # type: ignore[arg-type]
    sent: list[tuple[str, dict]] = []

    async def reply_text(text, **kwargs):
        sent.append((text, kwargs))

    def update(user, text):
        return SimpleNamespace(effective_user=user, message=SimpleNamespace(text=text, reply_text=reply_text, chat_id=1))

    stranger = SimpleNamespace(id=7, username="someone")
    owner = SimpleNamespace(id=42, username=None)
    asyncio.run(bot.data_command(update(stranger, "/brief"), "brief"))
    asyncio.run(bot.data_command(update(None, "/brief"), "brief"))
    assert sent == []
    asyncio.run(bot.data_command(update(owner, "/todo Water the *plants* @ tomorrow"), "todo"))
    asyncio.run(bot.data_command(update(owner, "/inbox"), "inbox"))
    assert sent[0][0].startswith("Added: Water the *plants*") and "Bank: Payment due" in sent[1][0]
    assert all(kwargs == {} for _, kwargs in sent)  # no parse mode: outside text is never read as formatting
