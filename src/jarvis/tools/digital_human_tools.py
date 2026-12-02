"""Digital human / avatar state management: mood, pose, gesture, colorway,
and sphere-to-human transitions.

Inspired by K.A.R.A's 3D holographic avatar (400K points of light) that
transitions between a compact sphere and a full human form, with contextual
mood and gesture states that reflect the AI's current activity.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, tool

log = logging.getLogger(__name__)

_AVATAR_DIR = DATA_DIR / "avatar"

MOODS = ("neutral", "thinking", "happy", "concerned", "alert", "focused", "listening", "speaking", "sleeping")
POSES = ("idle", "greeting", "presenting", "pointing", "nodding", "shaking_head", "waving", "typing")
FORMS = ("sphere", "human", "transitioning")


def _avatar_dir() -> Path:
    _AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    return _AVATAR_DIR


def _state_path() -> Path:
    return _avatar_dir() / "state.json"


def _load_state() -> dict[str, Any]:
    path = _state_path()
    if path.exists():
        return json.loads(path.read_text("utf-8"))
    return {
        "mood": "neutral",
        "pose": "idle",
        "form": "sphere",
        "colorway": {"primary": "#00d4ff", "secondary": "#7b2ff7", "accent": "#ff6b35"},
        "opacity": 1.0,
        "particles": 400000,
        "animation_speed": 1.0,
        "last_updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _save_state(state: dict[str, Any]) -> None:
    state["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _state_path().write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")


# ---------------------------------------------------------------------------
# Get avatar state
# ---------------------------------------------------------------------------

class AvatarStateArgs(Args):
    pass


@tool("avatar_state", "Get the current digital human avatar state (mood, pose, form, colors).",
      AvatarStateArgs, Tier.T0,
      summary=lambda a: "Avatar state")
async def avatar_state(a: AvatarStateArgs) -> dict:
    return _load_state()


# ---------------------------------------------------------------------------
# Set mood
# ---------------------------------------------------------------------------

class AvatarMoodArgs(Args):
    mood: str = Field(..., description=f"Mood: {', '.join(MOODS)}")
    intensity: float = Field(1.0, ge=0.0, le=1.0, description="Mood intensity (0=subtle, 1=full)")


@tool("avatar_mood", "Set the avatar's emotional mood state.",
      AvatarMoodArgs, Tier.T0,
      summary=lambda a: f"Avatar mood: {a.mood}")
async def avatar_mood(a: AvatarMoodArgs) -> dict:
    state = _load_state()
    state["mood"] = a.mood
    state["mood_intensity"] = a.intensity
    _save_state(state)
    return {"mood": a.mood, "intensity": a.intensity}


# ---------------------------------------------------------------------------
# Set pose / gesture
# ---------------------------------------------------------------------------

class AvatarPoseArgs(Args):
    pose: str = Field(..., description=f"Pose: {', '.join(POSES)}")
    duration_ms: int = Field(0, ge=0, le=10000, description="Animation duration in ms (0 = hold indefinitely)")


@tool("avatar_pose", "Set the avatar's body pose or gesture.",
      AvatarPoseArgs, Tier.T0,
      summary=lambda a: f"Avatar pose: {a.pose}")
async def avatar_pose(a: AvatarPoseArgs) -> dict:
    state = _load_state()
    state["pose"] = a.pose
    state["pose_duration_ms"] = a.duration_ms
    _save_state(state)
    return {"pose": a.pose, "duration_ms": a.duration_ms}


# ---------------------------------------------------------------------------
# Form transition (sphere <-> human)
# ---------------------------------------------------------------------------

class AvatarFormArgs(Args):
    form: Literal["sphere", "human"] = Field(..., description="Target form: sphere or human")
    transition_ms: int = Field(1500, ge=200, le=5000, description="Transition animation duration in ms")


@tool("avatar_form", "Transition the avatar between sphere and human forms.",
      AvatarFormArgs, Tier.T1,
      summary=lambda a: f"Avatar → {a.form}")
async def avatar_form(a: AvatarFormArgs) -> dict:
    state = _load_state()
    old_form = state.get("form", "sphere")
    state["form"] = a.form
    state["transition_ms"] = a.transition_ms
    _save_state(state)

    history_file = _avatar_dir() / "transitions.jsonl"
    with history_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "from": old_form, "to": a.form,
            "duration_ms": a.transition_ms,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }) + "\n")

    return {"form": a.form, "from": old_form, "transition_ms": a.transition_ms}


# ---------------------------------------------------------------------------
# Colorway
# ---------------------------------------------------------------------------

class AvatarColorArgs(Args):
    primary: str = Field("#00d4ff", pattern=r"^#[0-9a-fA-F]{6}$", description="Primary color hex")
    secondary: str = Field("#7b2ff7", pattern=r"^#[0-9a-fA-F]{6}$", description="Secondary color hex")
    accent: str = Field("#ff6b35", pattern=r"^#[0-9a-fA-F]{6}$", description="Accent color hex")


@tool("avatar_colorway", "Set the avatar's particle colorway.",
      AvatarColorArgs, Tier.T0,
      summary=lambda a: f"Avatar colors: {a.primary}/{a.secondary}")
async def avatar_colorway(a: AvatarColorArgs) -> dict:
    state = _load_state()
    state["colorway"] = {"primary": a.primary, "secondary": a.secondary, "accent": a.accent}
    _save_state(state)
    return state["colorway"]


# ---------------------------------------------------------------------------
# Particle count / animation speed
# ---------------------------------------------------------------------------

class AvatarParticlesArgs(Args):
    particles: int = Field(400000, ge=1000, le=1000000, description="Number of particles")
    animation_speed: float = Field(1.0, ge=0.1, le=5.0, description="Animation speed multiplier")


@tool("avatar_particles", "Adjust the avatar's particle count and animation speed.",
      AvatarParticlesArgs, Tier.T0,
      summary=lambda a: f"Avatar: {a.particles} particles @ {a.animation_speed}x")
async def avatar_particles(a: AvatarParticlesArgs) -> dict:
    state = _load_state()
    state["particles"] = a.particles
    state["animation_speed"] = a.animation_speed
    _save_state(state)
    return {"particles": a.particles, "animation_speed": a.animation_speed}
