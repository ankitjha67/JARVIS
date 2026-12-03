"""Choosing and switching language models by voice or text.

The router already tests each provider's models with a real tool call and measures their speed. These tools let
the user see that ranking for a kind of request, check the providers for new models, and switch: to a model by
name ("use Claude Opus"), to a leaning ("the fastest model"), or back to automatic.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Literal

from pydantic import Field

from ..policy import Tier
from ..providers import selector
from .registry import Args, ToolError, tool

UseCase = Literal["agent", "quick", "code", "reasoning", "vision", "long"]
_WORD = re.compile(r"[a-z]+|\d+")
# What people say for each leaning, mapped to (routing mode, focus). None keeps the current value.
_LEANINGS: dict[str, tuple[str | None, str | None]] = {
    "auto": ("auto", "balanced"), "automatic": ("auto", "balanced"), "default": ("auto", "balanced"),
    "best": ("best", "balanced"), "balanced": ("best", "balanced"),
    "fastest": ("best", "fastest"), "fast": ("best", "fastest"), "quickest": ("best", "fastest"),
    "smartest": ("best", "smartest"), "strongest": ("best", "smartest"), "most capable": ("best", "smartest"),
    "most powerful": ("best", "smartest"),
    "latest": ("best", "latest"), "newest": ("best", "latest"), "most recent": ("best", "latest"),
}
_FILLER = re.compile(r"(?i)\b(the|a|an|model|models|llm|one|please|to|using|use|switch|version|by|from|on)\b")


def _hub() -> Any:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is None:
        raise ToolError("Jarvis core not available.")
    return hub


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _rows(hub: Any, use_case: str, focus: str) -> list[dict[str, Any]]:
    """Every tested, tool-capable model across ready providers, best first for this use."""
    settings = hub.store.get_settings()
    privacy = settings["privacy_mode"]
    rows: list[dict[str, Any]] = []
    now = time.time()
    for st in hub.router.statuses():
        if st.state != "ok" or (privacy == "local" and not st.local) or (privacy == "cloud" and st.local):
            continue
        details = hub.router.model_details(st.id)
        results = hub.router.bench_results(st.id)
        if results:
            by_model = {b.model: b for b in results}
            for value, model in selector.ranking(results, use_case, focus, details, now):
                when = selector.released(model, (details.get(model) or {}).get("created"))
                rows.append({"provider": st.id, "provider_label": st.label, "model": model, "score": value,
                             "latency_ms": by_model[model].latency_ms, "tested": True,
                             "released": time.strftime("%Y-%m-%d", time.gmtime(when)) if when else None,
                             "context": (details.get(model) or {}).get("context")})
        elif st.model:  # a local runtime or a model fixed in Settings: not speed-tested
            rows.append({"provider": st.id, "provider_label": st.label, "model": st.model,
                         "score": st.pick_scores.get(use_case, 0.0), "latency_ms": None, "tested": False,
                         "released": None, "context": (details.get(st.model) or {}).get("context")})
    rows.sort(key=lambda r: -r["score"])
    return rows


def _current(hub: Any) -> dict[str, Any]:
    routing = hub.store.get_settings()["routing"]
    in_use = {}
    for use_case in selector.USE_CASES:
        routes = hub.router.candidates("fast" if use_case == "quick" else "smart", use_case)
        in_use[use_case] = ({"provider": hub.router.label(routes[0].provider), "model": routes[0].model,
                             "for": selector.USE_CASE_LABEL[use_case]} if routes else None)
    main, quick = in_use.get("agent"), in_use.get("quick")
    mode, focus = routing.get("mode", "auto"), routing.get("focus", "balanced")
    how = ("a model you asked for" if routing.get("pins") else "automatic, in your provider order" if mode == "auto"
           else "one provider only" if mode == "manual" else f"the {focus if focus != 'balanced' else 'best'} across providers")
    if main:
        summary = f"Using {main['model']} from {main['provider']}"
        if quick and quick["model"] != main["model"]:
            summary += f", and {quick['model']} for short commands"
        summary += f". Choosing: {how}."
    else:
        summary = "No model is ready. Add a provider key or start a local runtime in Settings."
    return {"summary": summary, "mode": mode, "focus": focus,
            "asked_for_by_name": routing.get("pins") or {}, "in_use": in_use}


def find_model(hub: Any, wanted: str) -> tuple[str, str]:
    """(provider id, model id) for a name as a person says it: 'claude opus', 'gpt 5 mini', 'groq', 'local'."""
    words = [w for w in _tokens(_FILLER.sub(" ", wanted)) if w]
    if not words:
        raise ToolError("Say which model, for example 'Claude Opus', 'Gemini Flash' or 'the fastest model'.")
    privacy = hub.store.get_settings()["privacy_mode"]
    # A local server with several models and none loaded is waiting for exactly this choice.
    statuses = [st for st in hub.router.statuses()
                if st.state == "ok" or (st.local and st.state == "no_model" and st.models)]
    if words in (["local"], ["offline"], ["on", "device"]):
        local = [st for st in statuses if st.local and st.model]
        if not local:
            raise ToolError("No local model is ready. Start LM Studio or Ollama and load a model first.")
        return local[0].id, str(local[0].model)
    candidates: list[tuple[float, str, str]] = []
    blocked = False
    for st in statuses:
        provider_words = set(_tokens(f"{st.id} {st.label}"))
        tested = {b.model: b for b in hub.router.bench_results(st.id)}
        for model in st.models or ([st.model] if st.model else []):
            have = set(_tokens(model)) | provider_words
            if not all(w in have or any(h.startswith(w) for h in have if len(w) >= 3) for w in words):
                continue
            if (privacy == "local" and not st.local) or (privacy == "cloud" and st.local):
                blocked = True
                continue
            bench = tested.get(model)
            if bench is not None and not bench.tool_ok:
                continue  # it answered the test without calling the tool: no use for acting on the computer
            # Prefer a model that passed the tool test, then the more capable, then the provider's own choice.
            rank = (2.0 if bench is not None else 0.0) + selector.quality(model) / 10 + (0.5 if model == st.model else 0)
            candidates.append((rank, st.id, model))
    if not candidates:
        if blocked:
            raise ToolError(f"A model matching “{wanted}” exists, but the privacy mode ({privacy}) does not allow "
                            "that provider. Change the privacy mode in Settings first.")
        ready = ", ".join(f"{st.label}" for st in statuses) or "none"
        raise ToolError(f"No ready model matches “{wanted}”. Providers ready now: {ready}. "
                        "Call model_list to see the models, or add the provider's key in Settings.")
    candidates.sort(reverse=True)
    return candidates[0][1], candidates[0][2]


async def _save_routing(hub: Any, patch: dict[str, Any]) -> None:
    from ..gateway import validate_settings_patch
    from ..protocol import msg

    routing = {**hub.store.get_settings()["routing"], **patch}
    validate_settings_patch({"routing": routing})
    # Replaced whole: a merge could never remove a model that was asked for by name.
    await asyncio.to_thread(hub.store.replace_setting, "routing", routing)
    settings = await asyncio.to_thread(hub.store.get_settings)
    await hub.broadcast(msg("settings", settings=settings))
    await hub.refresh_providers()


class ModelCurrentArgs(Args):
    pass


@tool("model_current", "Which language model Jarvis is using for each kind of request, and how it is choosing "
      "(automatic, best across providers, or a model the user asked for).",
      ModelCurrentArgs, Tier.T0, summary=lambda a: "Which model is in use")
async def model_current(a: ModelCurrentArgs) -> dict:
    return _current(_hub())


class ModelListArgs(Args):
    use_case: UseCase = Field("agent", description="Rank for: agent (acting with tools), quick, code, reasoning, vision, long")
    focus: Literal["balanced", "fastest", "smartest", "latest"] | None = Field(
        None, description="Lean the ranking; leave empty to use the current setting")
    limit: int = Field(12, ge=1, le=40)


@tool("model_list", "The language models available right now across all connected providers, ranked for a kind "
      "of request from live tests: whether each handles tool calls, how fast it answered, and when it was released.",
      ModelListArgs, Tier.T0, summary=lambda a: f"Rank models for {a.use_case}")
async def model_list(a: ModelListArgs) -> dict:
    hub = _hub()
    focus = a.focus or str(hub.store.get_settings()["routing"].get("focus") or "balanced")
    rows = _rows(hub, a.use_case, focus)
    untested = sum(max(0, len(st.models) - len(hub.router.bench_results(st.id)))
                   for st in hub.router.statuses() if st.state == "ok" and not st.local)
    return {"use_case": a.use_case, "for": selector.USE_CASE_LABEL[a.use_case], "focus": focus,
            "models": rows[: a.limit], "ready_models": len(rows), "listed_but_not_tested": untested,
            "note": "Only models that passed a real tool-call test are ranked; the rest cannot act on the computer."
            if rows else "No tested model is ready yet. Add a provider key in Settings, or call model_refresh."}


class ModelSwitchArgs(Args):
    target: str = Field(..., min_length=2, max_length=80, description=(
        "A model or provider as the user said it ('claude opus', 'gemini flash', 'groq', 'local'), or a leaning: "
        "'fastest', 'smartest', 'latest', 'best', or 'auto' to go back to automatic."))
    use_case: UseCase | Literal["all"] = Field("all", description="Switch only for one kind of request, or all")


@tool("model_switch", "Switch the language model Jarvis uses: to a named model or provider, to the fastest, "
      "smartest or latest available, to the best for each kind of request, or back to automatic. Use when the "
      "user says 'switch to …', 'use … model' or 'go back to automatic'.",
      ModelSwitchArgs, Tier.T1, summary=lambda a: f"Switch model: {a.target}"
      + ("" if a.use_case == "all" else f" for {a.use_case}"))
async def model_switch(a: ModelSwitchArgs) -> dict:
    hub = _hub()
    routing = hub.store.get_settings()["routing"]
    pins = dict(routing.get("pins") or {})
    key = "*" if a.use_case == "all" else a.use_case
    said = " ".join(_FILLER.sub(" ", a.target.lower()).split())
    if said in _LEANINGS:
        mode, focus = _LEANINGS[said]
        # A leaning replaces any model asked for by name, for this use or for all of them.
        pins = {} if key == "*" else {k: v for k, v in pins.items() if k != key}
        await _save_routing(hub, {"mode": mode, "focus": focus, "pins": pins})
        what = "Back to automatic: the first ready provider in your order." if mode == "auto" else \
            f"Now choosing the {said if said not in ('best', 'balanced') else 'best'} model for each kind of request."
    else:
        provider, model = find_model(hub, a.target)
        chosen = next((st for st in hub.router.statuses() if st.id == provider), None)
        if chosen is not None and chosen.state == "no_model":
            # Nothing was loaded on that server, so this becomes its model (the same as picking it in Settings).
            from ..gateway import validate_settings_patch

            await asyncio.to_thread(hub.store.update_settings, validate_settings_patch({"models": {provider: model}}))
        if key == "*":
            pins = {"*": {"provider": provider, "model": model}}
        else:
            pins[key] = {"provider": provider, "model": model}
        await _save_routing(hub, {"pins": pins})
        tested = {b.model for b in hub.router.bench_results(provider)}
        what = f"Now using {model} from {hub.router.label(provider)}" + (
            "" if key == "*" else f" for {selector.USE_CASE_LABEL[key]}") + "."
        if model not in tested and not hub.router.spec(provider).local:
            what += " It has not been through the tool-call test yet, so watch whether it can act."
        what += " If it stops answering, Jarvis falls back to the next ready model."
    return {**_current(hub), "summary": what, "switched": what}


class ModelRefreshArgs(Args):
    retest: bool = Field(True, description="Also re-run the tool-call and speed test on each provider's models")


@tool("model_refresh", "Ask every connected provider for its current models, find new ones, and (by default) "
      "re-test them for tool use and speed so the best can be chosen. Takes up to a minute.",
      ModelRefreshArgs, Tier.T0, summary=lambda a: "Check providers for new models")
async def model_refresh(a: ModelRefreshArgs) -> dict:
    hub = _hub()
    await hub.refresh_providers(retest=a.retest)
    waited = True
    try:
        await asyncio.wait_for(hub.router.wait_for_tests(), timeout=75)
        await hub.refresh_providers()
    except TimeoutError:
        waited = False
    providers = []
    for st in hub.router.statuses():
        if st.state in ("ok", "testing"):
            results = hub.router.bench_results(st.id)
            providers.append({"provider": st.label, "models_listed": len(st.models), "new_since_last_check": st.new_models,
                              "tested": len(results), "handle_tools": sum(b.tool_ok for b in results),
                              "chosen": st.picks or ({"all": st.model} if st.model else {})})
    current = _current(hub)
    fresh = sum(len(p["new_since_last_check"]) for p in providers)
    current["summary"] = (f"Checked {len(providers)} provider{'s' if len(providers) != 1 else ''}; "
                          f"{fresh} new model{'s' if fresh != 1 else ''}. " + current["summary"])
    return {"providers": providers, "tests_finished": waited,
            "note": "" if waited else "Some tests are still running; ask again in a minute.", **current}
