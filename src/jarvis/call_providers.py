"""Telephony providers for calling the user's phone and speaking a message.

Several services can place the call; which is best depends on the country being called (Exotel and Plivo for
India, Twilio and Telnyx for North America, Vonage and Sinch elsewhere). Each provider reads its credentials
from the key vault, reports whether it is set up, and says honestly what it can do: some speak any text sent
with the request, others can only start a call flow the user built in the provider's console.

Credentials are never logged or returned. Error messages are built from the status code alone because several
providers carry credentials in the address.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Any

from . import secrets
from .errors import ToolError

log = logging.getLogger(__name__)

TIMEOUT_S = 20.0
_TRANSPORT: Any = None  # tests put an httpx.MockTransport here
GATHER_PROMPT = "Press 1 to approve. Press 2 to deny."
E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def escape_xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _check_number(number: str) -> str:
    if not E164.fullmatch(number or ""):
        raise ToolError("Phone numbers must be in international format, for example +919812345678.")
    return number


class CallProvider:
    id = ""
    label = ""
    key_names: tuple[str, ...] = ()
    optional_keys: tuple[str, ...] = ()
    key_help = ""
    regions = "worldwide"
    verified = False
    doc = ""
    speaks_any_text = True  # False: the call starts a flow built in the provider's console
    note = ""

    def stored(self) -> dict[str, bool]:
        """Which of this provider's keys are stored (never their values)."""
        return {name: bool(secrets.get_key(name)) for name in (*self.key_names, *self.optional_keys)}

    def configured(self) -> bool:
        return all(secrets.get_key(name) for name in self.key_names)

    def _need(self, name: str) -> str:
        value = secrets.get_key(name)
        if not value:
            raise ToolError(f"{self.label} is missing {name}. Add it in Settings → Keys.")
        return value

    def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        import httpx

        try:
            with httpx.Client(timeout=TIMEOUT_S, transport=_TRANSPORT) as client:
                response = client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError(f"{self.label} could not be reached ({type(exc).__name__}).") from None
        if response.status_code in (401, 403):
            raise ToolError(f"{self.label} refused the credentials. Check them in Settings → Keys.")
        if response.status_code >= 400:
            raise ToolError(f"{self.label} refused the call ({response.status_code}).")
        try:
            return response.json()
        except ValueError:
            return {}

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    def status(self, call_id: str) -> dict[str, Any]:
        raise ToolError(f"{self.label} does not report call status here.")

    def _result(self, call_id: Any, status: Any, spoken: bool = True, note: str = "") -> dict[str, Any]:
        return {"provider": self.id, "call_id": str(call_id or ""), "status": str(status or "queued"),
                "message_spoken": spoken, "note": note}


class Twilio(CallProvider):
    """Twilio Programmable Voice over REST with inline TwiML.
    Docs: https://www.twilio.com/docs/voice/api/call-resource (the Call resource page; the request is the one
    Twilio's own SDK sends, made directly so no extra package is needed)."""

    id, label = "twilio", "Twilio"
    key_names = ("twilio_sid", "twilio_token", "twilio_number")
    key_help = "twilio.com → Console → Account SID, Auth Token and a voice-capable number (free trial credit)"
    regions = "worldwide; strongest in North America and Europe"
    verified = True
    doc = "https://www.twilio.com/docs/voice/api/call-resource"

    @staticmethod
    def twiml(message: str, gather: bool) -> str:
        if gather:
            parts = ['<Gather numDigits="1" action="" method="POST">',
                     f'  <Say voice="alice">{escape_xml(message)}</Say>',
                     f'  <Say voice="alice">{GATHER_PROMPT}</Say>',
                     "</Gather>",
                     '<Say voice="alice">No input received. Goodbye.</Say>']
        else:
            parts = [f'<Say voice="alice">{escape_xml(message)}</Say>']
        return "<Response>" + "".join(parts) + "</Response>"

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        sid, token = self._need("twilio_sid"), self._need("twilio_token")
        if not re.fullmatch(r"AC[0-9a-fA-F]{32}", sid):
            raise ToolError("The Twilio Account SID should start with AC followed by 32 characters.")
        data = self._send("POST", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", auth=(sid, token),
                          data={"To": _check_number(to), "From": self._need("twilio_number"),
                                "Twiml": self.twiml(message, gather)})
        return self._result(data.get("sid"), data.get("status"))

    def status(self, call_id: str) -> dict[str, Any]:
        sid, token = self._need("twilio_sid"), self._need("twilio_token")
        if not re.fullmatch(r"CA[0-9a-fA-F]{32}", call_id):
            raise ToolError("That is not a Twilio call id.")
        data = self._send("GET", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls/{call_id}.json", auth=(sid, token))
        return {"sid": data.get("sid", call_id), "status": data.get("status", ""), "duration": data.get("duration"),
                "to": data.get("to", ""), "direction": data.get("direction", "")}


class Plivo(CallProvider):
    """Plivo. A PHLO (a call flow built in the Plivo console) is started with the message as a payload variable,
    or, when `plivo_answer_url` is stored instead, the Call API is used with that address returning Plivo XML.
    Docs: https://www.plivo.com/docs/voice/api/call/ and the PHLO runner (pages could not be read this session)."""

    id, label = "plivo", "Plivo"
    key_names = ("plivo_auth_id", "plivo_auth_token", "plivo_number")
    optional_keys = ("plivo_phlo_id", "plivo_answer_url")
    key_help = ("console.plivo.com → Auth ID, Auth Token and a number; then either build a PHLO that speaks the "
                "{{Start.http.params.message}} variable and store its id as plivo_phlo_id, or store plivo_answer_url")
    regions = "worldwide; local numbers and good rates in India"
    speaks_any_text = False
    doc = "https://www.plivo.com/docs/voice/api/call/"
    note = "Needs a PHLO (plivo_phlo_id) or an answer address (plivo_answer_url): Plivo cannot take the words inline."

    def configured(self) -> bool:
        return super().configured() and bool(secrets.get_key("plivo_phlo_id") or secrets.get_key("plivo_answer_url"))

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        auth_id, token = self._need("plivo_auth_id"), self._need("plivo_auth_token")
        if not re.fullmatch(r"[A-Z0-9]{20}", auth_id):
            raise ToolError("The Plivo Auth ID should be 20 capital letters and digits.")
        number, phlo = self._need("plivo_number"), secrets.get_key("plivo_phlo_id")
        if phlo:
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", phlo):
                raise ToolError("plivo_phlo_id should be the PHLO's id from the Plivo console.")
            data = self._send("POST", f"https://phlorunner.plivo.com/v1/account/{auth_id}/phlo/{phlo}",
                              auth=(auth_id, token),
                              json={"from": number, "to": _check_number(to), "message": message, "gather": gather})
            return self._result(data.get("api_id"), "queued", note="Started your Plivo call flow with the message.")
        answer = self._need("plivo_answer_url")
        if not answer.startswith("https://"):
            raise ToolError("plivo_answer_url must be an https:// address.")
        data = self._send("POST", f"https://api.plivo.com/v1/Account/{auth_id}/Call/", auth=(auth_id, token),
                          json={"from": number.lstrip("+"), "to": _check_number(to).lstrip("+"), "answer_url": answer,
                                "answer_method": "GET"})
        return self._result(data.get("request_uuid"), "queued", spoken=False,
                            note="The call plays whatever your answer address returns, not this message.")


class Exotel(CallProvider):
    """Exotel (India). Calls the number and connects it to a call flow built in the Exotel dashboard; the message
    travels as the call's custom field (128 characters) for the flow to read out.
    Docs: https://developer.exotel.com/api/make-a-call-api (the connect endpoint and its parameters were confirmed;
    the call-flow form with `Url` was not)."""

    id, label = "exotel", "Exotel"
    key_names = ("exotel_sid", "exotel_key", "exotel_token", "exotel_number", "exotel_app_id")
    optional_keys = ("exotel_subdomain",)
    key_help = ("my.exotel.com → Settings → API: account SID, API key and token; your ExoPhone as exotel_number; the "
                "id of a call flow that greets with the custom field as exotel_app_id; exotel_subdomain is "
                "api.exotel.com (Singapore, default) or api.in.exotel.com (Mumbai)")
    regions = "India"
    speaks_any_text = False
    doc = "https://developer.exotel.com/api/make-a-call-api"
    note = "Starts your Exotel call flow; the flow must read the custom field aloud, and only 128 characters fit."
    HOSTS = ("api.exotel.com", "api.in.exotel.com")

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        sid, app = self._need("exotel_sid"), self._need("exotel_app_id")
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", sid) or not re.fullmatch(r"\d{1,12}", app):
            raise ToolError("The Exotel account SID or call-flow id does not look right.")
        host = (secrets.get_key("exotel_subdomain") or self.HOSTS[0]).strip().lower()
        if host not in self.HOSTS:  # credentials are only ever sent to Exotel itself
            raise ToolError("exotel_subdomain must be api.exotel.com or api.in.exotel.com.")
        data = self._send("POST", f"https://{host}/v1/Accounts/{sid}/Calls/connect.json",
                          auth=(self._need("exotel_key"), self._need("exotel_token")),
                          data={"From": _check_number(to), "CallerId": self._need("exotel_number"),
                                "Url": f"http://my.exotel.com/{sid}/exoml/start_voice/{app}", "CallType": "trans",
                                "CustomField": message[:128]})
        call = data.get("Call") or {}
        return self._result(call.get("Sid"), call.get("Status"), spoken=len(message) <= 128,
                            note="Started your Exotel call flow." + ("" if len(message) <= 128 else
                                                                     " The message was cut to 128 characters."))

    def status(self, call_id: str) -> dict[str, Any]:
        sid = self._need("exotel_sid")
        if not re.fullmatch(r"[A-Za-z0-9]{8,64}", call_id):
            raise ToolError("That is not an Exotel call id.")
        host = (secrets.get_key("exotel_subdomain") or self.HOSTS[0]).strip().lower()
        if host not in self.HOSTS:
            raise ToolError("exotel_subdomain must be api.exotel.com or api.in.exotel.com.")
        data = self._send("GET", f"https://{host}/v1/Accounts/{sid}/Calls/{call_id}.json",
                          auth=(self._need("exotel_key"), self._need("exotel_token")))
        call = data.get("Call") or {}
        return {"sid": call.get("Sid", call_id), "status": call.get("Status", ""), "duration": call.get("Duration"),
                "to": call.get("To", ""), "direction": call.get("Direction", "")}


class Vonage(CallProvider):
    """Vonage Voice API with an inline NCCO (no answer server needed).
    Docs: https://developer.vonage.com/en/voice/voice-api/code-snippets/making-calls/make-an-outbound-call-with-ncco"""

    id, label = "vonage", "Vonage"
    key_names = ("vonage_app_id", "vonage_private_key", "vonage_number")
    key_help = ("dashboard.vonage.com → Applications → create an application with Voice → copy its id, paste the "
                "private key file's text as vonage_private_key, and link a number")
    regions = "worldwide; strong in Europe and Asia-Pacific"
    verified = True
    doc = "https://developer.vonage.com/en/voice/voice-api/code-snippets/making-calls/make-an-outbound-call-with-ncco"

    @staticmethod
    def _signer() -> Any:
        try:
            import jwt  # PyJWT with the cryptography backend

            return jwt
        except ImportError:
            return None

    def configured(self) -> bool:
        return super().configured() and self._signer() is not None

    def _token(self) -> str:
        signer = self._signer()
        if signer is None:
            raise ToolError("Vonage needs the PyJWT and cryptography packages, which are not installed.")
        app = self._need("vonage_app_id")
        key = self._need("vonage_private_key").replace("\\n", "\n")
        now = int(time.time())
        try:
            return signer.encode({"application_id": app, "iat": now, "exp": now + 300, "jti": uuid.uuid4().hex},
                                 key, algorithm="RS256")
        except Exception:  # noqa: BLE001 - never echo key material
            raise ToolError("vonage_private_key is not a valid private key. Paste the whole key file.") from None

    @staticmethod
    def ncco(message: str, gather: bool) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = [{"action": "talk", "text": message}]
        if gather:
            actions += [{"action": "talk", "text": GATHER_PROMPT, "bargeIn": True},
                        {"action": "input", "type": ["dtmf"], "dtmf": {"maxDigits": 1, "timeOut": 8}}]
        return actions

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        data = self._send("POST", "https://api.nexmo.com/v1/calls", headers={"Authorization": f"Bearer {self._token()}"},
                          json={"to": [{"type": "phone", "number": _check_number(to).lstrip("+")}],
                                "from": {"type": "phone", "number": self._need("vonage_number").lstrip("+")},
                                "ncco": self.ncco(message, gather)})
        return self._result(data.get("uuid"), data.get("status"))

    def status(self, call_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", call_id):
            raise ToolError("That is not a Vonage call id.")
        data = self._send("GET", f"https://api.nexmo.com/v1/calls/{call_id}",
                          headers={"Authorization": f"Bearer {self._token()}"})
        return {"sid": data.get("uuid", call_id), "status": data.get("status", ""), "duration": data.get("duration"),
                "to": ((data.get("to") or {}).get("number") or ""), "direction": data.get("direction", "")}


class Telnyx(CallProvider):
    """Telnyx TeXML call: starts the instructions of a TeXML application, optionally from `telnyx_texml_url`
    with the message as a `Message` query parameter.
    Docs: https://developers.telnyx.com (the TeXML call page returned "not found"; unconfirmed)."""

    id, label = "telnyx", "Telnyx"
    key_names = ("telnyx_key", "telnyx_connection_id", "telnyx_number")
    optional_keys = ("telnyx_texml_url",)
    key_help = ("portal.telnyx.com → API Keys; a TeXML application's id as telnyx_connection_id; a number; and "
                "optionally telnyx_texml_url, an https address returning TeXML that says the Message parameter")
    regions = "North America and Europe"
    speaks_any_text = False
    doc = "https://developers.telnyx.com"
    note = "Speaks the message only if your TeXML instructions read the Message parameter."

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        import urllib.parse

        app = self._need("telnyx_connection_id")
        if not re.fullmatch(r"[0-9A-Za-z-]{6,64}", app):
            raise ToolError("telnyx_connection_id should be the TeXML application's id.")
        body: dict[str, Any] = {"To": _check_number(to), "From": self._need("telnyx_number")}
        url = secrets.get_key("telnyx_texml_url")
        if url:
            if not url.startswith("https://"):
                raise ToolError("telnyx_texml_url must be an https:// address.")
            joiner = "&" if "?" in url else "?"
            body["Url"] = f"{url}{joiner}{urllib.parse.urlencode({'Message': message, 'Gather': int(gather)})}"
        data = self._send("POST", f"https://api.telnyx.com/v2/texml/calls/{app}",
                          headers={"Authorization": f"Bearer {self._need('telnyx_key')}"}, json=body)
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        return self._result(inner.get("call_sid") or inner.get("sid"), inner.get("status"), spoken=bool(url),
                            note="" if url else "The call plays your TeXML application's own instructions.")


class Sinch(CallProvider):
    """Sinch text-to-speech callout.
    Docs: https://developers.sinch.com/docs/voice/api-reference/voice/callouts/callouts"""

    id, label = "sinch", "Sinch"
    key_names = ("sinch_key", "sinch_secret", "sinch_number")
    key_help = "dashboard.sinch.com → Voice → Apps → application key and secret, and a voice number"
    regions = "worldwide"
    verified = True
    doc = "https://developers.sinch.com/docs/voice/api-reference/voice/callouts/callouts"
    note = "Speaks the message; it cannot collect a key press."

    def call(self, to: str, message: str, gather: bool = False) -> dict[str, Any]:
        data = self._send("POST", "https://calling.api.sinch.com/calling/v1/callouts",
                          auth=(self._need("sinch_key"), self._need("sinch_secret")),
                          json={"method": "ttsCallout", "ttsCallout": {
                              "cli": self._need("sinch_number"),
                              "destination": {"type": "number", "endpoint": _check_number(to)},
                              "locale": "en-US", "text": message}})
        return self._result(data.get("callId"), "queued",
                            note="Sinch cannot collect a key press, so no approval was gathered." if gather else "")


PROVIDERS: dict[str, CallProvider] = {p.id: p for p in (Twilio(), Plivo(), Exotel(), Vonage(), Telnyx(), Sinch())}

# Calling-code prefix → providers, best first. Longest matching prefix wins.
_BY_CODE: dict[str, tuple[str, ...]] = {
    "+91": ("exotel", "plivo", "twilio", "vonage", "sinch", "telnyx"),
    "+1": ("twilio", "telnyx", "plivo", "vonage", "sinch", "exotel"),
    "+44": ("vonage", "twilio", "sinch", "telnyx", "plivo", "exotel"),
    "+49": ("vonage", "sinch", "twilio", "telnyx", "plivo", "exotel"),
    "+33": ("vonage", "sinch", "twilio", "telnyx", "plivo", "exotel"),
    "+46": ("sinch", "vonage", "twilio", "telnyx", "plivo", "exotel"),
    "+65": ("vonage", "twilio", "plivo", "sinch", "telnyx", "exotel"),
    "+971": ("twilio", "vonage", "plivo", "sinch", "telnyx", "exotel"),
    "+61": ("twilio", "vonage", "sinch", "telnyx", "plivo", "exotel"),
}
_DEFAULT = ("twilio", "vonage", "plivo", "sinch", "telnyx", "exotel")


def order_for(number: str) -> list[str]:
    """Provider ids for the country being called, by the number's calling code."""
    for length in (4, 3, 2):
        order = _BY_CODE.get((number or "")[:length])
        if order:
            return list(order)
    return list(_DEFAULT)


def status() -> list[dict[str, Any]]:
    """Every provider: whether it is set up, which keys are stored (yes/no only), and what it can do."""
    return [{"id": p.id, "label": p.label, "configured": p.configured(), "verified": p.verified, "regions": p.regions,
             "speaks_any_text": p.speaks_any_text, "keys": p.stored(), "key_help": p.key_help, "note": p.note}
            for p in PROVIDERS.values()]


def choose(number: str, provider: str = "") -> CallProvider | None:
    """The named provider, or the first configured one suited to the number. None when nothing is set up."""
    if provider:
        chosen = PROVIDERS.get(provider)
        if chosen is None:
            raise ToolError(f"There is no call provider called {provider}. Choose from: {', '.join(PROVIDERS)}.")
        if not chosen.configured():
            raise ToolError(f"{chosen.label} is not set up. {chosen.key_help}")
        return chosen
    return next((PROVIDERS[i] for i in order_for(number) if PROVIDERS[i].configured()), None)
