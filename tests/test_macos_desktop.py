"""Drives a real macOS desktop: opens TextEdit, moves its window, types into it, reads its controls, and
starts the HUD window.

Off by default because it takes over the screen and keyboard for a minute. CI turns it on with
JARVIS_DESKTOP_TESTS=1; to run it on your own Mac:

    JARVIS_DESKTOP_TESTS=1 uv run pytest tests/test_macos_desktop.py -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("JARVIS_DESKTOP_TESTS") != "1",
    reason="needs a macOS desktop session and JARVIS_DESKTOP_TESTS=1",
)

from jarvis import host  # noqa: E402
from jarvis.host import _macos as mac  # noqa: E402
from jarvis.tools.registry import REGISTRY  # noqa: E402


def _wait(predicate, timeout: float = 30.0, every: float = 0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(every)
    return None


def _textedit_windows() -> list[dict]:
    rows, _ = mac.list_windows()
    return [w for w in rows if w["process"] == "TextEdit"]


def _document_text() -> str:
    """The text area's content, read the way Jarvis reads it (no scripting of TextEdit itself)."""
    for element in mac.ui_snapshot()["elements"]:
        if element["type"] == "edit":
            return str(element.get("value", ""))
    return "<no text area>"


@pytest.fixture(scope="module")
def textedit(tmp_path_factory):
    if mac.accessibility_granted() is False:
        pytest.skip("Accessibility permission is not granted to this process")
    document = tmp_path_factory.mktemp("desktop") / "jarvis-desktop-test.txt"
    document.write_text("", encoding="utf-8")
    subprocess.run(["/usr/bin/open", "-a", "TextEdit", str(document)], check=True, timeout=60)
    assert _wait(_textedit_windows, timeout=90, every=2), "TextEdit never showed a window"
    yield document.parent
    subprocess.run(["/usr/bin/killall", "TextEdit"], check=False, timeout=30)


def test_window_list_shows_the_app_with_full_detail(textedit):
    rows, note = mac.list_windows()
    assert note == "", "the Accessibility list was expected, not the fallback"
    win = next(w for w in rows if w["process"] == "TextEdit")
    assert win["id"] == win["pid"] * 1000 + 1 and win["rect"][2] > 100 and win["rect"][3] > 100
    assert not win["minimized"]


def test_focus_makes_it_the_foreground_app(textedit):
    mac.window_action(_textedit_windows()[0], "focus")
    assert _wait(lambda: (host.foreground_app() or {}).get("process") == "TextEdit", timeout=10)


def test_minimize_and_restore_round_trip(textedit):
    win = _textedit_windows()[0]
    mac.window_action(win, "minimize")
    assert _wait(lambda: any(w["minimized"] for w in _textedit_windows()), timeout=15), "window did not minimize"
    mac.window_action(win, "restore")
    assert _wait(lambda: not any(w["minimized"] for w in _textedit_windows()), timeout=15), "window did not restore"
    mac.window_action(_textedit_windows()[0], "focus")


def test_typing_reaches_the_document(textedit):
    mac.window_action(_textedit_windows()[0], "focus")
    time.sleep(0.5)
    assert mac.type_text("Hello from Jarvis", clear=True) == "TextEdit"
    assert _wait(lambda: _document_text() == "Hello from Jarvis", timeout=10), _document_text()


def test_typing_non_ascii_and_multiple_lines_keeps_the_clipboard(textedit):
    host.clipboard_set("keep me")
    mac.window_action(_textedit_windows()[0], "focus")
    time.sleep(0.5)
    mac.type_text("café ✓ 日本", clear=True)
    assert _wait(lambda: _document_text() == "café ✓ 日本", timeout=10), _document_text()
    assert host.clipboard_get() == "keep me"
    mac.type_text("one\ntwo", clear=True)
    # TextEdit auto-capitalises the first letter once the line is ended, so compare without case.
    assert _wait(lambda: _document_text().lower() == "one\ntwo", timeout=10), repr(_document_text())


def test_shortcut_selects_all_so_typing_replaces(textedit):
    mac.window_action(_textedit_windows()[0], "focus")
    time.sleep(0.5)
    mac.type_text("first", clear=True)
    mac.send_hotkey("cmd+a")
    mac.type_text("second")
    assert _wait(lambda: _document_text().lower() == "second", timeout=10), _document_text()


def test_snapshot_lists_controls_and_a_click_lands(textedit):
    mac.window_action(_textedit_windows()[0], "focus")
    time.sleep(0.5)
    mac.type_text("snapshot me", clear=True)
    snap = mac.ui_snapshot()
    assert snap["app"] == "TextEdit"
    edits = [e for e in snap["elements"] if e["type"] == "edit"]
    assert edits, f"no text area among {[e['type'] for e in snap['elements']]}"
    assert any("snapshot me" in str(e.get("value", "")).lower() for e in edits), edits
    mac.click_at(edits[0]["x"], edits[0]["y"])
    assert (host.foreground_app() or {}).get("process") == "TextEdit"


async def test_the_tools_themselves_work_end_to_end(textedit):
    listing = await REGISTRY["windows_list"].handler(REGISTRY["windows_list"].args_model())
    rows = listing["windows"] if isinstance(listing, dict) else listing
    assert any(w["process"] == "TextEdit" for w in rows)
    focus = REGISTRY["window_focus"]
    assert "focused" in await focus.handler(focus.args_model(title_contains="TextEdit"))
    snapshot = await REGISTRY["ui_snapshot"].handler(REGISTRY["ui_snapshot"].args_model())
    ref = next(e["ref"] for e in snapshot["elements"] if e["type"] == "edit")
    typed = await REGISTRY["ui_type"].handler(REGISTRY["ui_type"].args_model(text="via tools", ref=ref, clear=True))
    assert typed["typed_chars"] == 9
    landed = _wait(lambda: _document_text().lower() == "via tools", timeout=10)
    if not landed:  # leave evidence for CI: what is on screen, and what the window contains
        shot = os.path.join(os.environ.get("JARVIS_DATA_DIR") or ".", "desktop-failure.png")
        os.makedirs(os.path.dirname(shot) or ".", exist_ok=True)
        subprocess.run(["/usr/sbin/screencapture", "-x", shot], check=False, timeout=30)
        tree = subprocess.run(["/usr/bin/osascript", "-e", 'tell application "System Events" to tell process "TextEdit" '
                               'to get {role, subrole, description, name} of every UI element of window 1'],
                              capture_output=True, text=True, timeout=30)
        print("WINDOW CONTENTS:", tree.stdout.strip()[:1500], tree.stderr.strip()[:300])
        print("TYPED:", typed, "| SNAPSHOT:", [e for e in snapshot["elements"]][:12])
    assert landed, _document_text()
    hotkey = REGISTRY["ui_hotkey"]
    assert (await hotkey.handler(hotkey.args_model(keys="cmd+a")))["sent"] == "cmd+a"
    apps = await REGISTRY["apps_search"].handler(REGISTRY["apps_search"].args_model(name="textedit"))
    assert "TextEdit" in apps


def _leave_evidence(label: str) -> str:
    """For CI: a screenshot (uploaded as an artifact) and the windows TextEdit has, so a failure can be explained."""
    shot = os.path.join(os.environ.get("JARVIS_DATA_DIR") or ".", "desktop-failure.png")
    os.makedirs(os.path.dirname(shot) or ".", exist_ok=True)
    subprocess.run(["/usr/sbin/screencapture", "-x", shot], check=False, timeout=30)
    rows = [(w["title"], w["rect"], w["minimized"]) for w in _textedit_windows()]
    print(f"{label}: TextEdit windows = {rows}")
    return f"{label}; TextEdit windows: {rows}"


def test_close_removes_the_window_and_zoom_changes_the_frame(textedit):
    # Close first, zoom last. On current macOS the green button makes a window full screen, and a document opened
    # while the app is full screen joins that window as a tab instead of getting a window of its own.
    # The window closed is one with nothing unsaved: an edited document would, rightly, ask before closing.
    untouched = textedit / "untouched.txt"
    untouched.write_text("nothing to save", encoding="utf-8")

    def fresh() -> list[dict]:
        return [w for w in _textedit_windows() if "untouched" in w["title"]]

    opened = None
    for _ in range(3):  # a busy machine can drop the request to open; asking again is harmless
        subprocess.run(["/usr/bin/open", "-a", "TextEdit", str(untouched)], check=True, timeout=60)
        opened = _wait(fresh, timeout=30, every=1)
        if opened:
            break
    assert opened, _leave_evidence("the second document never got a window")

    closed = False
    for _ in range(3):
        time.sleep(1.5)  # let the window settle: one that is still animating can ignore a click on its buttons
        still = fresh()
        if not still:
            closed = True
            break
        mac.window_action(still[0], "close")  # the row is re-read each time, so its position is never stale
        if _wait(lambda: not fresh(), timeout=10):
            closed = True
            break
    assert closed, _leave_evidence("the window did not close")

    win = _wait(_textedit_windows, timeout=15)
    assert win, _leave_evidence("the first document's window is gone")
    before = win[0]["rect"]
    mac.window_action(win[0], "maximize")
    changed = _wait(lambda: any(w["rect"] != before for w in _textedit_windows()), timeout=15)
    assert changed, _leave_evidence("zoom did not change the frame")


def test_volume_can_be_set_and_read_back():
    before = mac.volume(None, 0, None)
    try:
        assert mac.volume(20, None, None)["volume_percent"] == 20
        assert mac.volume(None, 10, None)["volume_percent"] == 30
        assert mac.volume(None, None, True)["muted"] is True
    finally:
        mac.volume(before["volume_percent"], None, before["muted"])


def test_startup_audit_and_spotlight_and_services_answer():
    assert isinstance(mac.startup_items(), list)
    assert isinstance(mac.find_files("TextEdit", 5), list)
    assert mac.service_status("com.apple.Finder")["state"] in ("RUNNING", "LOADED_NOT_RUNNING")
    assert isinstance(mac.recent_errors(5), list)


def test_the_hud_window_opens(tmp_path):
    """Start the whole app and wait for its window; proves WKWebView, the frameless window and hotkeys boot."""
    from jarvis.config import UI_DIST

    if not (UI_DIST / "index.html").exists():
        pytest.skip("the HUD is not built")
    env = {**os.environ, "JARVIS_PORT": "47899", "JARVIS_DATA_DIR": str(tmp_path / "data")}
    log = tmp_path / "jarvis.out"
    with log.open("w") as out:
        proc = subprocess.Popen([sys.executable, "-m", "jarvis"], env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        def healthy() -> bool:
            try:
                with urllib.request.urlopen("http://127.0.0.1:47899/api/health", timeout=2) as r:
                    return r.status == 200
            except OSError:
                return False

        assert _wait(healthy, timeout=60), f"core did not start:\n{log.read_text()[-2000:]}"
        window = _wait(lambda: [w for w in mac.visible_windows() if w["pid"] == proc.pid], timeout=45)
        assert window, f"no HUD window appeared:\n{log.read_text()[-2000:]}"
        assert window[0]["rect"][2] >= 1000 and window[0]["rect"][3] >= 600
        assert proc.poll() is None, f"Jarvis exited early:\n{log.read_text()[-2000:]}"
        assert "could not be registered" not in log.read_text()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
