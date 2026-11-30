"""VoiceStudio local speech engine: catalogue, STT request shape, TTS request shape, privacy. No network."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from jarvis import speech

PCM = (np.sin(np.arange(16000) / 20) * 8000).astype(np.int16)
SETTINGS: dict[str, Any] = {"privacy_mode": "hybrid", "voice": {}}


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = content
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload


class _FakeHttp:
    def __init__(self, response: _FakeResponse | None = None):
        self.calls: list[tuple[str, dict]] = []
        self._response = response or _FakeResponse(payload={"text": "hello world"})

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        return self._response

    def close(self) -> None:
        pass


def test_voicestudio_stt_in_catalogue():
    """VoiceStudio appears in the STT catalogue as local and ready without a key."""
    cat = speech.catalogue(SETTINGS)
    row = next(r for r in cat["stt"] if r["id"] == "voicestudio")
    assert row["selectable"]
    assert row["ready"]  # local engine, no key needed
    assert "local" in row["note"].lower() or "646" in row["note"]


def test_voicestudio_tts_in_catalogue():
    """VoiceStudio appears in the TTS catalogue as selectable and ready."""
    cat = speech.catalogue(SETTINGS)
    row = next(r for r in cat["tts"] if r["id"] == "voicestudio")
    assert row["selectable"]
    assert row["ready"]


def test_voicestudio_stt_ready_in_local_privacy_mode():
    """VoiceStudio stays ready even in local-only privacy mode (it runs on the user's machine)."""
    cat = speech.catalogue({"privacy_mode": "local"})
    row = next(r for r in cat["stt"] if r["id"] == "voicestudio")
    assert row["ready"]


def test_voicestudio_stt_request_shape():
    """The STT request is a multipart POST to /v1/audio/transcriptions with no auth header."""
    http = _FakeHttp()
    result = speech.transcribe(PCM, "voicestudio", SETTINGS, client=http)
    assert result == "hello world"
    assert len(http.calls) == 1
    url, kwargs = http.calls[0]
    assert url.endswith("/v1/audio/transcriptions")
    assert "127.0.0.1:3900" in url
    # Multipart file upload with a WAV
    assert "files" in kwargs
    fname, wav_bytes, mime = kwargs["files"]["file"]
    assert fname == "request.wav" and mime == "audio/wav"
    assert wav_bytes[:4] == b"RIFF"  # a real WAV was sent
    # No auth header (loopback)
    assert "headers" not in kwargs or "Authorization" not in kwargs.get("headers", {})


def test_voicestudio_stt_works_in_local_privacy_mode():
    """VoiceStudio transcription works in local-only mode (it never leaves the machine)."""
    http = _FakeHttp()
    result = speech.transcribe(PCM, "voicestudio", {"privacy_mode": "local"}, client=http)
    assert result == "hello world"


def test_voicestudio_stt_forwards_model():
    """When a model is specified, it is included in the form data."""
    http = _FakeHttp()
    speech.transcribe(PCM, "voicestudio", SETTINGS, model="whisper-large-v3", client=http)
    _, kwargs = http.calls[0]
    assert kwargs["data"]["model"] == "whisper-large-v3"


def test_voicestudio_stt_error_raises():
    """A non-200 response raises a RuntimeError."""
    http = _FakeHttp(_FakeResponse(status_code=503, payload={"error": "not running"}))
    with pytest.raises(RuntimeError, match="503"):
        speech.transcribe(PCM, "voicestudio", SETTINGS, client=http)


def test_voicestudio_tts_request_shape():
    """The TTS request is a JSON POST to /v1/audio/speech with no auth header."""
    wav_header = b"RIFF" + b"\x00" * 100
    http = _FakeHttp(_FakeResponse(content=wav_header))
    result = speech.synthesize("Hello", "voicestudio", SETTINGS, client=http)
    assert result == wav_header
    assert len(http.calls) == 1
    url, kwargs = http.calls[0]
    assert url.endswith("/v1/audio/speech")
    assert "127.0.0.1:3900" in url
    body = kwargs["json"]
    assert body["input"] == "Hello"
    assert body["response_format"] == "wav"


def test_voicestudio_url_override(monkeypatch):
    """VOICESTUDIO_URL env var overrides the default localhost:3900 address."""
    monkeypatch.setattr(speech, "VOICESTUDIO_URL", "http://192.168.1.50:4000")
    http = _FakeHttp()
    speech.transcribe(PCM, "voicestudio", SETTINGS, client=http)
    url, _ = http.calls[0]
    assert "192.168.1.50:4000" in url
