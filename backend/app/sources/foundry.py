"""Foundry agents and versions via the Azure AI Projects SDK.

Every update to a Foundry agent creates a new immutable version. Each version carries its definition
(kind, model, instructions, tools, rai_config) and the Entra agent identity assigned to it.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from math import ceil

from ..config import settings

_WORKERS = 4
_VERSION_POOL = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="foundry-versions")


def insights_component(credential, endpoint: str) -> str | None:
    """Read connection metadata only. Multiple connections can reference the same component."""
    from azure.ai.projects import AIProjectClient
    from azure.ai.projects.models import ConnectionType

    with AIProjectClient(endpoint=endpoint, credential=credential) as client:
        components = {(c.metadata or {}).get("ResourceId", "").lower()
                      for c in client.connections.list(connection_type=ConnectionType.APPLICATION_INSIGHTS)}
    if not components:
        return None
    if len(components) != 1 or "" in components:
        raise ValueError("No unambiguous Application Insights component")
    return components.pop()


def list_agent_versions(credential, endpoint: str | None = None) -> list[tuple[dict, dict]]:
    """Return each SDK version with its parent agent, without changing their fields."""
    from azure.ai.projects import AIProjectClient

    if endpoint is None:
        endpoint = settings.foundry_project_endpoint
    with AIProjectClient(endpoint=endpoint, credential=credential) as client:
        agents = list(client.agents.list(limit=100))

    def versions_for(group):
        # The synchronous SDK transport isn't thread-safe. Reuse one client per group.
        out = []
        with AIProjectClient(endpoint=endpoint, credential=credential) as client:
            for agent in group:
                parent = agent.as_dict()
                for version in client.agents.list_versions(agent_name=agent.name, limit=100):
                    out.append((parent, version.as_dict()))
        return out

    groups = batched(agents, max(1, ceil(len(agents) / _WORKERS)))
    return [pair for group in _VERSION_POOL.map(versions_for, groups) for pair in group]
