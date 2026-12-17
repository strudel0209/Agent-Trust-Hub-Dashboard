"""KQL queries against the Log Analytics workspace behind Application Insights (azure-monitor-query)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..config import Project, settings
from . import azure_rm, foundry

QUERIES = Path(__file__).resolve().parents[2] / "queries"
_SAFE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
_APP_INSIGHTS_ID = re.compile(r"/subscriptions/[0-9a-f-]{36}/resourceGroups/[\w.()-]+/providers/Microsoft\.Insights/components/[\w.()-]+", re.I)
_PROJECT_ID = re.compile(r"/subscriptions/[0-9a-f-]{36}/resourceGroups/[\w.()-]+/providers/Microsoft\.CognitiveServices/accounts/[\w.-]+/projects/[\w.-]+", re.I)


@dataclass(frozen=True)
class Telemetry:
    project_id: str
    insights_id: str
    workspace_id: str


def discover(credential, project: Project | None) -> Telemetry | None:
    endpoint = project.endpoint if project else settings.foundry_project_endpoint
    if project:
        project_id = project.id
    else:
        matches = [p["id"] for p in azure_rm.foundry_projects(credential)
                   if p["endpoint"].rstrip("/") == endpoint.rstrip("/")]
        if len(matches) != 1:
            raise LookupError("Cannot establish the Foundry project ID")
        project_id = matches[0]
    if (not project or project.configured) and settings.app_insights_resource_id and settings.log_analytics_workspace_id:
        return Telemetry(project_id, settings.app_insights_resource_id, settings.log_analytics_workspace_id)
    component = foundry.insights_component(credential, endpoint)
    if not component:
        return None
    return Telemetry(project_id, component, azure_rm.linked_workspace(credential, component))


def load_query(name: str, **params: str) -> str:
    text = (QUERIES / f"{name}.kql").read_text(encoding="utf-8")
    params.setdefault("lookback", settings.lookback)
    if "{insights_id}" in text and not {"insights_id", "project_id"} <= params.keys():
        raise ValueError("Trace queries require both component and project IDs")
    for key, value in params.items():
        pattern = {"insights_id": _APP_INSIGHTS_ID, "project_id": _PROJECT_ID}.get(key, _SAFE)
        if not pattern.fullmatch(value):
            raise ValueError(f"Unsafe value for {key}")
        text = text.replace("{" + key + "}", value)
    return text


def run_kql(credential, name: str, target: Telemetry, **params: str) -> list[dict]:
    from azure.monitor.query import LogsQueryClient, LogsQueryStatus

    query = load_query(name, insights_id=target.insights_id, project_id=target.project_id, **params)
    with LogsQueryClient(credential) as client:
        response = client.query_workspace(target.workspace_id, query, timespan=None)
    if response.status != LogsQueryStatus.SUCCESS:
        raise RuntimeError(f"Incomplete Log Analytics result: {response.partial_error.code}")
    tables = response.tables
    rows = []
    for table in tables:
        cols = [c if isinstance(c, str) else c.name for c in table.columns]
        rows.extend(dict(zip(cols, r)) for r in table.rows)
    return rows
