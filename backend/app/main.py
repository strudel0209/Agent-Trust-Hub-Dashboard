"""Genix Agent Trust Hub - demo API and dashboard host.

Run:  uvicorn app.main:app --reload   (from the backend folder)
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.types import Scope

from .auth import User, resolve_user, user_credential
from .catalog import CatalogService, read_evidence
from .config import Project, settings
from .sources.azure_rm import foundry_projects

DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"

app = FastAPI(title="Genix Agent Trust Hub (demo)", version="0.1.0")
catalog = CatalogService()


def current_user(request: Request) -> User:
    if settings.auth_mode == "off" and not settings.demo_mode:
        local = {"127.0.0.1", "::1", "localhost"}
        if not request.client or request.client.host not in local or request.url.hostname not in local:
            raise HTTPException(403, "Live auth-off mode is for a private localhost session only. Configure Entra sign-in for hosting.")
    user = resolve_user(dict(request.headers))
    if user is None:
        raise HTTPException(401, "Sign-in required")
    return user


def require(role: str):
    def check(user: User = Depends(current_user)) -> User:
        if not user.has(role):
            raise HTTPException(403, f"Requires the {role} app role")
        return user

    return check


reader = require(settings.reader_role)
approver = require(settings.approver_role)


class ApprovalRequest(BaseModel):
    status: str
    reason: str


@app.get("/api/config")
def get_config(user: User = Depends(reader)):
    return {
        "demoMode": settings.demo_mode,
        "authMode": settings.auth_mode,
        "tenant": settings.tenant_label,
        "project": settings.project_label,
        "approvalValues": settings.approval_values,
        "approvalWrites": settings.demo_mode or (settings.graph_enabled and settings.auth_mode != "off"),
        "approvedValue": settings.approved_value,
        "lookback": settings.lookback,
        "foundryProject": settings.foundry_project_endpoint,
    }


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return {"name": user.name, "roles": sorted(user.roles)}


@app.get("/api/projects")
def list_projects(user: User = Depends(reader)):
    if settings.demo_mode:
        raise HTTPException(400, "Project discovery requires live mode")
    from azure.core.exceptions import AzureError

    try:
        return foundry_projects(user_credential(user))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (AzureError, RuntimeError) as exc:
        raise HTTPException(502, f"Could not discover Foundry projects: {exc}") from exc


def visible_projects(user: User) -> list[Project]:
    return [Project(p["id"], f"{p['account']}/{p['name']}", p["endpoint"]) for p in list_projects(user)]


def scoped(role_check):
    def resolve(project: str | None = None, user: User = Depends(role_check)) -> User:
        if project is None:
            if not settings.demo_mode and not settings.foundry_project_endpoint:
                raise HTTPException(400, "Select a Foundry project or set FOUNDRY_PROJECT_ENDPOINT")
            return user
        # Only Resource Graph supplies endpoints, never the caller.
        selected = next((p for p in visible_projects(user) if p.id == project), None)
        if not selected:
            raise HTTPException(404, "Foundry project not found or inaccessible")
        if not selected.endpoint:
            raise HTTPException(503, "No Foundry API endpoint reported for this project")
        return replace(user, project=selected)

    return resolve


project_reader = scoped(reader)
project_approver = scoped(approver)


@app.get("/api/inventory")
def inventory(refresh: bool = False, user: User = Depends(reader)):
    return catalog.inventory(user, visible_projects(user), refresh)


@app.get("/api/agents")
def list_agents(refresh: bool = False, user: User = Depends(project_reader)):
    try:
        return catalog.get(user, refresh=refresh)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Could not read the Foundry project: {e}")


@app.get("/api/agents/{name}/versions/{version}")
def get_agent(name: str, version: str, user: User = Depends(project_reader)):
    entry = catalog.find(user, name, version)
    if not entry:
        raise HTTPException(404, "Agent version not found")
    return entry


@app.get("/api/agents/{name}/versions/{version}/activity")
def agent_activity(name: str, version: str, user: User = Depends(project_reader)):
    try:
        return catalog.agent_activity(user, name, version)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))


@app.get("/api/agents/{name}/versions/{version}/runs/{operation_id}")
def run_detail(name: str, version: str, operation_id: str, user: User = Depends(project_reader)):
    try:
        return catalog.run_detail(user, name, version, operation_id, include_content=user.has(settings.content_role))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ConnectionError as e:
        raise HTTPException(503, str(e))


@app.get("/api/monitoring")
def monitoring(user: User = Depends(project_reader)):
    return catalog.monitoring(user)


@app.post("/api/agents/{name}/versions/{version}/approval")
def set_approval(name: str, version: str, body: ApprovalRequest, user: User = Depends(project_approver)):
    if not body.reason.strip():
        raise HTTPException(400, "A reason is required")
    try:
        return catalog.set_approval(user, name, version, body.status, body.reason.strip())
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))


@app.get("/api/evidence")
def get_evidence(user: User = Depends(project_reader)):
    records, intact = read_evidence(catalog.get(user)["agents"], user.has(settings.content_role), user.project)
    return {"records": records[::-1], "chain_intact": intact}


@app.get("/api/evidence/export")
def export_evidence(user: User = Depends(project_reader)):
    """Point-in-time evidence pack: catalog snapshot plus the approval log."""
    snapshot = catalog.get(user, refresh=True)
    approvals, intact = read_evidence(snapshot["agents"], user.has(settings.content_role), user.project)
    return {
        "exported_by": user.name,
        "catalog": snapshot,
        "approvals": approvals,
        "chain_intact": intact,
    }


class DashboardFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        # Asset names are stable across releases; revalidate before reusing a cached copy.
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", DashboardFiles(directory=DASHBOARD, html=True), name="dashboard")
