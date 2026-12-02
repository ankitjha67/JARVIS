"""Telephony providers: request construction, escaping, ordering by calling code, and no secrets in results."""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs

import httpx
import pytest

from jarvis import call_providers
from jarvis.tools import REGISTRY, voice_call_tools
from jarvis.tools.registry import ToolError

NASTY = 'Approve <payment> & "transfer" now'
SECRETS = {
    "twilio_sid": "AC" + "a" * 32, "twilio_token": "TWILIO-SECRET", "twilio_number": "+15005550006",
    "plivo_auth_id": "MA" + "B" * 18, "plivo_auth_token": "PLIVO-SECRET", "plivo_number": "+918031234567",
    "plivo_phlo_id": "12345678-1234-1234-1234-123456789abc",
    "exotel_sid": "acme1", "exotel_key": "EXOKEY", "exotel_token": "EXOTEL-SECRET", "exotel_number": "08039591111",
    "exotel_app_id": "4242",
    "vonage_app_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "vonage_number": "+447700900000",
    "telnyx_key": "TELNYX-SECRET", "telnyx_connection_id": "1293384261075731499", "telnyx_number": "+13125550100",
    "sinch_key": "sinchkey", "sinch_secret": "SINCH-SECRET", "sinch_number": "+14045001000",
}


@pytest.fixture
def keys(monkeypatch):
    stored: dict[str, str] = {}
    monkeypatch.setattr(call_providers.secrets, "get_key", lambda name: stored.get(name))
    monkeypatch.setattr(voice_call_tools, "_recent", {})
    return stored


def serve(monkeypatch, body, status=200):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(call_providers, "_TRANSPORT", httpx.MockTransport(handler))
    return seen


def give(keys, *prefixes):
    keys.update({k: v for k, v in SECRETS.items() if k.startswith(prefixes)})


def test_twilio_sends_escaped_twiml_with_basic_auth(keys, monkeypatch):
    give(keys, "twilio_")
    seen = serve(monkeypatch, {"sid": "CA" + "1" * 32, "status": "queued"})
    result = call_providers.PROVIDERS["twilio"].call("+919812345678", NASTY, gather=True)
    assert result == {"provider": "twilio", "call_id": "CA" + "1" * 32, "status": "queued", "message_spoken": True, "note": ""}
    request = seen[0]
    assert request.url.path == f"/2010-04-01/Accounts/{SECRETS['twilio_sid']}/Calls.json" and request.url.host == "api.twilio.com"
    assert request.headers["authorization"].startswith("Basic ")
    form = parse_qs(request.content.decode())
    assert form["To"] == ["+919812345678"] and form["From"] == ["+15005550006"]
    twiml = form["Twiml"][0]
    assert "Approve &lt;payment&gt; &amp; &quot;transfer&quot; now" in twiml and "<payment>" not in twiml
    assert twiml.startswith('<Response><Gather numDigits="1"') and "Press 1 to approve" in twiml
    plain = call_providers.Twilio.twiml("Hello", False)
    assert plain == '<Response><Say voice="alice">Hello</Say></Response>'
    assert voice_call_tools._escape_xml(NASTY) == "Approve &lt;payment&gt; &amp; &quot;transfer&quot; now"


def test_twilio_status_and_bad_ids(keys, monkeypatch):
    give(keys, "twilio_")
    seen = serve(monkeypatch, {"sid": "CA" + "1" * 32, "status": "completed", "duration": "12", "to": "+91981", "direction": "outbound-api"})
    status = call_providers.PROVIDERS["twilio"].status("CA" + "1" * 32)
    assert status["status"] == "completed" and seen[0].method == "GET"
    with pytest.raises(ToolError, match="not a Twilio call id"):
        call_providers.PROVIDERS["twilio"].status("../../Accounts")
    with pytest.raises(ToolError, match="international format"):
        call_providers.PROVIDERS["twilio"].call("09812345678", "hi")


def test_plivo_starts_the_flow_with_the_message_as_json(keys, monkeypatch):
    give(keys, "plivo_")
    seen = serve(monkeypatch, {"api_id": "ff25223a", "message": "phlo run"})
    result = call_providers.PROVIDERS["plivo"].call("+919812345678", NASTY)
    assert result["call_id"] == "ff25223a" and result["message_spoken"] is True
    request = seen[0]
    assert str(request.url) == f"https://phlorunner.plivo.com/v1/account/{SECRETS['plivo_auth_id']}/phlo/{SECRETS['plivo_phlo_id']}"
    assert json.loads(request.content) == {"from": "+918031234567", "to": "+919812345678", "message": NASTY, "gather": False}


def test_plivo_answer_address_form_and_configuration(keys, monkeypatch):
    give(keys, "plivo_auth", "plivo_number")
    assert call_providers.PROVIDERS["plivo"].configured() is False  # neither a flow nor an answer address yet
    keys["plivo_answer_url"] = "https://example.org/answer.xml"
    assert call_providers.PROVIDERS["plivo"].configured() is True
    seen = serve(monkeypatch, {"request_uuid": "9834029e", "message": "call fired"})
    result = call_providers.PROVIDERS["plivo"].call("+919812345678", "Hello")
    assert result["call_id"] == "9834029e" and result["message_spoken"] is False
    body = json.loads(seen[0].content)
    assert body == {"from": "918031234567", "to": "919812345678", "answer_url": "https://example.org/answer.xml", "answer_method": "GET"}
    keys["plivo_answer_url"] = "http://example.org/answer.xml"
    with pytest.raises(ToolError, match="https://"):
        call_providers.PROVIDERS["plivo"].call("+919812345678", "Hello")


def test_exotel_connects_the_number_to_the_flow(keys, monkeypatch):
    give(keys, "exotel_")
    seen = serve(monkeypatch, {"Call": {"Sid": "c5797dcbaaeed7678c4062a4a3ed2f8a", "Status": "in-progress"}})
    long_message = NASTY + " " + "x" * 200
    result = call_providers.PROVIDERS["exotel"].call("+919812345678", long_message)
    assert result["call_id"] == "c5797dcbaaeed7678c4062a4a3ed2f8a" and result["message_spoken"] is False
    assert "cut to 128" in result["note"]
    request = seen[0]
    assert str(request.url) == "https://api.exotel.com/v1/Accounts/acme1/Calls/connect.json"
    form = parse_qs(request.content.decode())
    assert form["From"] == ["+919812345678"] and form["CallerId"] == ["08039591111"]
    assert form["Url"] == ["http://my.exotel.com/acme1/exoml/start_voice/4242"]
    assert form["CustomField"] == [long_message[:128]] and form["CustomField"][0].startswith(NASTY)
    keys["exotel_subdomain"] = "api.in.exotel.com"
    call_providers.PROVIDERS["exotel"].call("+919812345678", "short")
    assert seen[1].url.host == "api.in.exotel.com"
    keys["exotel_subdomain"] = "evil.example"  # credentials must never be sent to another host
    with pytest.raises(ToolError, match="exotel_subdomain"):
        call_providers.PROVIDERS["exotel"].call("+919812345678", "short")
    assert len(seen) == 2


def test_vonage_signs_a_token_and_sends_an_inline_script(keys, monkeypatch):
    jwt = pytest.importorskip("jwt")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    give(keys, "vonage_")
    keys["vonage_private_key"] = pem.replace("\n", "\\n")  # pasted into a one-line field
    seen = serve(monkeypatch, {"uuid": "63f61863-4a51-4f6b-86e1-46edebcf9356", "status": "started"})
    result = call_providers.PROVIDERS["vonage"].call("+447700900002", NASTY, gather=True)
    assert result["call_id"] == "63f61863-4a51-4f6b-86e1-46edebcf9356" and result["status"] == "started"
    request = seen[0]
    assert str(request.url) == "https://api.nexmo.com/v1/calls"
    token = request.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, private.public_key(), algorithms=["RS256"])
    assert claims["application_id"] == SECRETS["vonage_app_id"] and claims["exp"] - claims["iat"] == 300 and claims["jti"]
    body = json.loads(request.content)
    assert body["to"] == [{"type": "phone", "number": "447700900002"}] and body["from"]["number"] == "447700900000"
    assert body["ncco"][0] == {"action": "talk", "text": NASTY} and body["ncco"][-1]["action"] == "input"
    assert "PRIVATE KEY" not in json.dumps(result)
    keys["vonage_private_key"] = "not a key"
    with pytest.raises(ToolError) as exc:
        call_providers.PROVIDERS["vonage"].call("+447700900002", "hi")
    assert "not a valid private key" in str(exc.value) and "not a key" not in str(exc.value)


def test_telnyx_passes_the_message_to_the_instructions_address(keys, monkeypatch):
    give(keys, "telnyx_")
    seen = serve(monkeypatch, {"data": {"call_sid": "v3:abc", "status": "queued"}})
    result = call_providers.PROVIDERS["telnyx"].call("+13125550111", NASTY)
    assert result["call_id"] == "v3:abc" and result["message_spoken"] is False
    assert "Url" not in json.loads(seen[0].content)
    assert seen[0].headers["authorization"] == "Bearer TELNYX-SECRET"
    assert str(seen[0].url) == "https://api.telnyx.com/v2/texml/calls/1293384261075731499"
    keys["telnyx_texml_url"] = "https://example.org/say.xml?voice=f"
    result = call_providers.PROVIDERS["telnyx"].call("+13125550111", NASTY, gather=True)
    url = json.loads(seen[1].content)["Url"]
    assert url.startswith("https://example.org/say.xml?voice=f&Message=Approve+%3Cpayment%3E+%26+%22transfer%22+now")
    assert url.endswith("&Gather=1") and result["message_spoken"] is True


def test_sinch_text_to_speech_callout(keys, monkeypatch):
    give(keys, "sinch_")
    seen = serve(monkeypatch, {"callId": "adf92089-df2a-4f14-a377-1e975f588fe4"})
    result = call_providers.PROVIDERS["sinch"].call("+14045005000", NASTY, gather=True)
    assert result["call_id"] == "adf92089-df2a-4f14-a377-1e975f588fe4" and "cannot collect" in result["note"]
    body = json.loads(seen[0].content)
    assert body == {"method": "ttsCallout", "ttsCallout": {"cli": "+14045001000", "locale": "en-US", "text": NASTY,
                                                          "destination": {"type": "number", "endpoint": "+14045005000"}}}
    assert str(seen[0].url) == "https://calling.api.sinch.com/calling/v1/callouts"


def test_errors_name_the_provider_but_never_the_credentials(keys, monkeypatch, caplog):
    keys.update(SECRETS)
    serve(monkeypatch, {"message": "Authenticate"}, status=401)
    with caplog.at_level(logging.DEBUG):
        for ident in ("twilio", "plivo", "exotel", "telnyx", "sinch"):
            with pytest.raises(ToolError) as exc:
                call_providers.PROVIDERS[ident].call("+919812345678", "hi")
            assert "refused the credentials" in str(exc.value)
            assert not any(secret in str(exc.value) for secret in SECRETS.values())
    assert not any(secret in caplog.text for name, secret in SECRETS.items() if name.endswith(("token", "secret", "key")))
    serve(monkeypatch, {}, status=500)
    with pytest.raises(ToolError, match=r"refused the call \(500\)"):
        call_providers.PROVIDERS["sinch"].call("+14045005000", "hi")


@pytest.mark.parametrize("number, first", [
    ("+919812345678", ["exotel", "plivo"]), ("+14155550100", ["twilio", "telnyx"]), ("+447700900002", ["vonage", "twilio"]),
    ("+46701234567", ["sinch", "vonage"]), ("+971501234567", ["twilio", "vonage"]), ("+2348012345678", ["twilio", "vonage"]),
])
def test_order_follows_the_calling_code(number, first):
    order = call_providers.order_for(number)
    assert order[:2] == first and sorted(order) == sorted(call_providers.PROVIDERS)


def test_choice_prefers_the_regional_provider_that_is_set_up(keys):
    assert call_providers.choose("+919812345678") is None
    give(keys, "twilio_")
    assert call_providers.choose("+919812345678").id == "twilio"
    give(keys, "plivo_")
    assert call_providers.choose("+919812345678").id == "plivo"
    give(keys, "exotel_")
    assert call_providers.choose("+919812345678").id == "exotel"
    assert call_providers.choose("+14155550100").id == "twilio"
    assert call_providers.choose("+919812345678", "twilio").id == "twilio"
    with pytest.raises(ToolError, match="not set up"):
        call_providers.choose("+919812345678", "sinch")
    with pytest.raises(ToolError, match="no call provider"):
        call_providers.choose("+919812345678", "nope")


async def test_voice_call_tool_uses_the_chosen_provider_and_remembers_it(keys, monkeypatch):
    give(keys, "twilio_", "sinch_")
    seen = serve(monkeypatch, {"callId": "adf92089-df2a-4f14-a377-1e975f588fe4"})
    tool = REGISTRY["voice_call"]
    assert tool.sensitive is True and int(tool.tier) == 2
    result = await tool.handler(voice_call_tools.VoiceCallArgs(phone="+14045005000", message="Hello", provider="sinch"))
    assert result["provider"] == "sinch" and result["call_sid"] == result["call_id"] and result["to"] == "+14045005000"
    assert seen[0].url.host == "calling.api.sinch.com"
    assert voice_call_tools._recent == {"adf92089-df2a-4f14-a377-1e975f588fe4": "sinch"}
    with pytest.raises(ToolError, match="does not report call status"):
        await REGISTRY["voice_call_status"].handler(voice_call_tools.CallStatusArgs(call_sid=result["call_id"]))
    with pytest.raises(Exception):  # noqa: B017 - pydantic rejects a number that is not E.164
        voice_call_tools.VoiceCallArgs(phone="12345", message="x")


async def test_voice_call_falls_back_to_the_calling_app_when_nothing_is_set_up(keys, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(voice_call_tools.host, "open_uri", opened.append)
    result = await REGISTRY["voice_call"].handler(voice_call_tools.VoiceCallArgs(phone="+919812345678", message="Hello"))
    assert opened == ["tel:+919812345678"] and result["provider"] == "phone_link" and result["message_spoken"] is False


async def test_config_lists_every_provider_with_booleans_only(keys):
    keys.update(SECRETS)
    config = await REGISTRY["voice_call_config"].handler(voice_call_tools.VoiceConfigArgs())
    assert [p["id"] for p in config["providers"]] == ["twilio", "plivo", "exotel", "vonage", "telnyx", "sinch"]
    assert config["twilio_configured"] is True and config["twilio_token_stored"] is True and config["fallback"] is None
    for provider in config["providers"]:
        assert all(isinstance(v, bool) for v in provider["keys"].values()) and provider["regions"]
    text = json.dumps(config)
    assert not any(secret in text for secret in SECRETS.values())
    keys.clear()
    empty = await REGISTRY["voice_call_config"].handler(voice_call_tools.VoiceConfigArgs())
    assert empty["configured"] == [] and empty["fallback"] == "phone_link" and "Exotel or Plivo" in empty["setup_instructions"]
