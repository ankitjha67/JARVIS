"""MiroFish prediction engine: multi-agent simulation for forecasting scenarios.

Wraps the MiroFish Flask backend (vendor/mirofish) as Jarvis tools so the agent
can build graphs from seed material, run swarm simulations, and retrieve reports.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from pydantic import Field

from ..policy import Tier
from .registry import Args, ToolError, tool

log = logging.getLogger(__name__)

MIROFISH_DIR = Path(__file__).resolve().parents[3] / "vendor" / "mirofish"
MIROFISH_BACKEND = MIROFISH_DIR / "backend"
MIROFISH_URL = "http://127.0.0.1:5001"

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(base_url=MIROFISH_URL, timeout=120)
    return _client


async def _mirofish_post(endpoint: str, data: dict) -> dict:
    client = _get_client()
    try:
        resp = await client.post(endpoint, json=data)
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError:
        raise ToolError("MiroFish backend is not running. Start it with: cd vendor/mirofish && npm run dev")
    except httpx.HTTPStatusError as e:
        raise ToolError(f"MiroFish error {e.response.status_code}: {e.response.text[:300]}")


async def _mirofish_get(endpoint: str, params: dict | None = None) -> dict:
    client = _get_client()
    try:
        resp = await client.get(endpoint, params=params)
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError:
        raise ToolError("MiroFish backend is not running. Start it with: cd vendor/mirofish && npm run dev")
    except httpx.HTTPStatusError as e:
        raise ToolError(f"MiroFish error {e.response.status_code}: {e.response.text[:300]}")


# ---------------------------------------------------------------------------
# Tool: Build Graph
# ---------------------------------------------------------------------------

class BuildGraphArgs(Args):
    seed_text: str = Field(..., max_length=10000, description="Seed material: news, policy, scenario text")
    project_name: str = Field("jarvis-sim", max_length=100, description="Project/simulation name")


@tool("mirofish_build_graph",
      "Build a MiroFish knowledge graph from seed text for multi-agent simulation.",
      BuildGraphArgs, Tier.T2, sensitive=True,
      summary=lambda a: f"MiroFish graph: {a.project_name}")
async def mirofish_build_graph(a: BuildGraphArgs) -> dict:
    return await _mirofish_post("/api/graph/build", {
        "text": a.seed_text,
        "project_name": a.project_name,
    })


# ---------------------------------------------------------------------------
# Tool: Run Simulation
# ---------------------------------------------------------------------------

class RunSimulationArgs(Args):
    project_name: str = Field(..., max_length=100, description="Project name from build_graph")
    num_agents: int = Field(50, ge=5, le=5000, description="Number of simulated agents")
    num_steps: int = Field(10, ge=1, le=100, description="Simulation steps")
    variables: str = Field("", max_length=2000, description="Scenario variables to inject (JSON or natural language)")


@tool("mirofish_simulate",
      "Run a MiroFish multi-agent swarm simulation to predict outcomes.",
      RunSimulationArgs, Tier.T2, sensitive=True,
      summary=lambda a: f"MiroFish sim: {a.project_name} ({a.num_agents} agents, {a.num_steps} steps)")
async def mirofish_simulate(a: RunSimulationArgs) -> dict:
    return await _mirofish_post("/api/simulation/run", {
        "project_name": a.project_name,
        "num_agents": a.num_agents,
        "num_steps": a.num_steps,
        "variables": a.variables,
    })


# ---------------------------------------------------------------------------
# Tool: Get Simulation Status
# ---------------------------------------------------------------------------

class SimStatusArgs(Args):
    simulation_id: str = Field(..., max_length=100, description="Simulation ID")


@tool("mirofish_status",
      "Check the status of a running MiroFish simulation.",
      SimStatusArgs, Tier.T0,
      summary=lambda a: f"MiroFish status: {a.simulation_id}")
async def mirofish_status(a: SimStatusArgs) -> dict:
    return await _mirofish_get(f"/api/simulation/{a.simulation_id}/status")


# ---------------------------------------------------------------------------
# Tool: Get Report
# ---------------------------------------------------------------------------

class GetReportArgs(Args):
    simulation_id: str = Field(..., max_length=100, description="Simulation ID")


@tool("mirofish_report",
      "Get the prediction report from a completed MiroFish simulation.",
      GetReportArgs, Tier.T0, taints=True,
      summary=lambda a: f"MiroFish report: {a.simulation_id}")
async def mirofish_report(a: GetReportArgs) -> dict:
    return await _mirofish_get(f"/api/report/{a.simulation_id}")


# ---------------------------------------------------------------------------
# Tool: Chat with Agent
# ---------------------------------------------------------------------------

class ChatAgentArgs(Args):
    simulation_id: str = Field(..., max_length=100, description="Simulation ID")
    agent_id: str = Field(..., max_length=100, description="Agent ID within the simulation")
    message: str = Field(..., max_length=2000, description="Message to send to the simulated agent")


@tool("mirofish_chat",
      "Chat with a specific simulated agent in a MiroFish simulation.",
      ChatAgentArgs, Tier.T1, taints=True,
      summary=lambda a: f"MiroFish chat: agent {a.agent_id}")
async def mirofish_chat(a: ChatAgentArgs) -> dict:
    return await _mirofish_post(f"/api/report/{a.simulation_id}/chat", {
        "agent_id": a.agent_id,
        "message": a.message,
    })
