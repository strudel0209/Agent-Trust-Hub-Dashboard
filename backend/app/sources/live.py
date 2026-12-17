"""Live data: Foundry, Microsoft Graph, Azure Resource Manager, Log Analytics and Cost Management.

Only Foundry is required. Every other source is optional: when it is not configured or the caller
lacks access, the dashboard still shows the agents and marks that source in the status panel.

Credentials
  user_credential (on-behalf-of, or az login locally): Foundry, Resource Graph, Log Analytics, Cost Management
  app_credential: Microsoft Graph directory reads and approval writes
"""
from __future__ import annotations

import logging
from functools import cached_property
from time import perf_counter

from ..auth import User, app_credential, user_credential
from ..config import settings
from . import azure_rm, foundry, monitor
from .graph import GraphReader

log = logging.getLogger("trusthub.sources")

SOURCES = {
    "foundry": "Foundry agents and versions",
    "graph": "Entra agent identities, owners, permissions (Microsoft Graph)",
    "approval": "Approval attributes (custom security attributes)",
    "rbac": "Azure role assignments (Resource Graph)",
    "guardrails": "Guardrail policies (Azure Resource Manager)",
    "deployments": "Model deployment policies (Azure Resource Manager)",
    "telemetry": "Traces and logs (Log Analytics)",
    "cost": "Actual cost (Cost Management)",
    "agent365": "Agent 365 registry (Microsoft Graph)",
}


class LiveSources:
    def __init__(self, user: User):
        self.project = user.project
        self.account_id = user.project.account_id if user.project else settings.foundry_account_resource_id
        self.endpoint = user.project.endpoint if user.project else settings.foundry_project_endpoint
        self._user_cred = user_credential(user)
        self._graph = GraphReader(app_credential())
        self._directory_loaded = False
        self.status: dict[str, dict] = {}
        self.timings: dict[str, float] = {}
        self._mark_config()

    # -- status ---------------------------------------------------------
    def _mark_config(self):
        missing = {
            "graph": not settings.graph_enabled and "GRAPH_ENABLED is false",
            "approval": not settings.graph_enabled and "GRAPH_ENABLED is false",
            "rbac": not settings.subscription_ids and "AZURE_SUBSCRIPTION_IDS not set",
            "deployments": not self.account_id and "FOUNDRY_ACCOUNT_RESOURCE_ID not set",
            "cost": not (settings.cost_scope and self.account_id)
                    and "Set COST_SCOPE and FOUNDRY_ACCOUNT_RESOURCE_ID",
            "agent365": not settings.agent365_enabled and "AGENT365_ENABLED is false",
        }
        for key, reason in missing.items():
            if reason:
                self.status[key] = {"state": "off", "detail": reason}

    def _safe(self, key: str, fn, default):
        if self.status.get(key, {}).get("state") == "off":
            return default
        start = perf_counter()
        try:
            result = fn()
        except Exception as e:  # keep the dashboard usable; report the gap
            log.warning("%s failed: %s", key, e)
            self.status[key] = {"state": "error", "detail": _short(e)}
            return default
        finally:
            self.timings[key] = self.timings.get(key, 0) + perf_counter() - start
        self.status.setdefault(key, {"state": "ok", "detail": ""})
        return result

    def source_status(self) -> list[dict]:
        return [{"source": k, "label": v, **self.status.get(k, {"state": "not used", "detail": ""})} for k, v in SOURCES.items()]

    # -- Foundry (required) --------------------------------------------
    def agent_versions(self):
        start = perf_counter()
        try:
            versions = foundry.list_agent_versions(self._user_cred, self.endpoint)
        except Exception as e:
            self.status["foundry"] = {"state": "error", "detail": _short(e)}
            raise
        finally:
            self.timings["foundry"] = perf_counter() - start
        self.status["foundry"] = {"state": "ok", "detail": f"{len(versions)} agent versions"}
        return versions

    # -- Microsoft Graph -----------------------------------------------
    def agent_identities(self, principal_ids):
        self._directory_loaded = False
        if not principal_ids or self.status.get("graph", {}).get("state") == "off":
            return []
        self._safe("graph", lambda: self._graph.load_directory(principal_ids), None)
        if self.status["graph"]["state"] == "error":
            self.status["approval"] = self.status["graph"].copy()
            return []
        self._directory_loaded = True
        self.status["graph"]["detail"] = (
            f"{self._graph.read_count} reads in {self._graph.batch_count} batches, {self.timings['graph']:.2f}s"
        )
        return [identity for pid in principal_ids
                if (identity := self._safe("graph", lambda: self._graph.identity(pid), None))]

    def _directory_read(self, lookup, sp_id, source="graph"):
        if not self._directory_loaded:
            return None
        return self._safe(source, lambda: lookup(sp_id), None)

    def sponsors(self, sp_id):
        return self._directory_read(self._graph.sponsors, sp_id)

    def owners(self, sp_id):
        return self._directory_read(self._graph.owners, sp_id)

    def entra_permissions(self, sp_id):
        return self._directory_read(self._graph.permissions, sp_id)

    def approval(self, sp_id):
        return self._directory_read(self._graph.approval, sp_id, "approval")

    def set_approval(self, sp_id, status, version):
        if not settings.graph_enabled:
            raise PermissionError("Graph approval writes are disabled")
        self._graph.set_approval(sp_id, status, version)  # errors go back to the caller

    def agent365_packages(self):
        return self._safe("agent365", self._graph.agent365_packages, None)

    # -- Azure Resource Manager ----------------------------------------
    def azure_roles(self, principal_ids):
        return self._safe("rbac", lambda: azure_rm.azure_role_assignments(self._user_cred, principal_ids), None)

    def deployment_policies(self):
        return self._safe("deployments", lambda: azure_rm.deployment_policies(self._user_cred, self.account_id), {})

    def guardrail(self, present, policy_id):
        fallback = {"state": "unknown", "label": "Could not check the policy", "policy": policy_id}
        return self._safe("guardrails", lambda: azure_rm.check_rai_policy(self._user_cred, present, policy_id), fallback)

    def cost(self):
        return self._safe("cost", lambda: azure_rm.actual_cost(self._user_cred, self.account_id), None)

    def agent_costs(self):
        return self._safe("cost", lambda: azure_rm.agent_costs(self._user_cred, self.account_id, self.endpoint), None)

    # -- Log Analytics -------------------------------------------------
    @cached_property
    def telemetry(self) -> monitor.Telemetry | None:
        target = self._safe("telemetry", lambda: monitor.discover(self._user_cred, self.project), None)
        status = self.status["telemetry"]
        if target is None and status["state"] == "ok":
            self.status["telemetry"] = {"state": "off", "detail": "No Application Insights connection"}
        elif target is None:
            status["detail"] = "Telemetry discovery failed: " + status["detail"]
        else:
            status["detail"] = "Application Insights: " + target.insights_id.rsplit("/", 1)[-1]
        return target

    def _kql(self, name, **params):
        target = self.telemetry
        if not target:
            return None
        return self._safe("telemetry", lambda: monitor.run_kql(self._user_cred, name, target, **params), None)

    def activity(self):
        return self._kql("agent_activity")

    def runs(self, agent_name):
        return self._kql("agent_runs", agent_name=agent_name)

    def run_detail(self, operation_id, agent_name):
        return self._kql("run_detail", operation_id=operation_id, agent_name=agent_name)

    def identity_signins(self, sp_id):
        return self._kql("entra_agent_signins", principal_id=sp_id)

    def identity_changes(self, sp_id):
        return self._kql("entra_agent_changes", principal_id=sp_id)

    def guardrail_events(self):
        return self._kql("guardrail_events")


def _short(e: Exception) -> str:
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} (HTTP {status})" if status else type(e).__name__
