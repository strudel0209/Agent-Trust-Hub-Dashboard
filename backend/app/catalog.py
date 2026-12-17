"""Builds the agent catalog: one entry per Foundry agent version, joined to its Entra identity,
ownership, permissions, approval state, guardrail, Agent 365 registry status, usage and cost.

Catalog key: project ARM ID (or tenant/project labels) / agent name / version.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import cache

from . import evidence
from .config import Project, settings
from .sources import get_sources
from .sources.monitor import Telemetry

_SEVERITY = {"high": 0, "medium": 1, "low": 2, "info": 3}
_SOURCE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="catalog-source")
_PROJECT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="catalog-project")


def _vnum(version: str) -> float:
    try:
        return float(version)
    except (TypeError, ValueError):
        return 0.0


def _agent_usage(row: dict) -> dict:
    return {
        "scope": "agent",
        "runs": row.get("runs") or 0,
        "failedRuns": row.get("failedRuns") or 0,
        "toolCalls": row.get("toolCalls") or 0,
        "inputTokens": row.get("inputTokens") or 0,
        "outputTokens": row.get("outputTokens") or 0,
        "lastRun": row.get("lastRun"),
        "model": row.get("model"),
    }


def _guardrail_assessment(agent: dict, definition: dict, deployments: dict[str, str | None]) -> dict:
    model = definition.get("model")
    policy = deployments.get(model)
    result = {**agent, "agent_state": agent["state"], "agent_label": agent["label"],
              "model_policy": policy, "model_known": model in deployments}
    if agent["state"] != "none":
        return result
    if definition.get("kind") == "hosted":
        result["label"] = "No hosted-agent boundary policy"
    elif model not in deployments:
        result.update(state="unknown", label="No explicit agent policy; model protection unknown")
    elif policy:
        result.update(state="model", label=f"Model-level protection: {policy}")
    else:
        result["label"] = "No agent or model policy configured"
    return result


def findings_for(e: dict) -> list[dict]:
    out = []

    def add(severity, area, text):
        out.append({"severity": severity, "area": area, "text": text})

    if not e["identity"]["object_id"]:
        add("medium", "Identity", "No Entra agent identity reported for this version")
    if e["ownership"]["sponsors"] == []:
        add("high", "Ownership", "No sponsor recorded (no accountable person)")
    status = e["approval"]["status"]
    if e["approval"]["known"]:
        if status != settings.approved_value:
            add("high", "Approval", f"Not approved (status: {status or 'not set'})")
        elif not e["approval"]["matches_version"]:
            add("medium", "Approval", f"Version {e['version']} not reviewed (approved version: {e['approval']['approved_version'] or 'not recorded'})")
    g = e["guardrail"]["state"]
    if g in ("none", "missing", "invalid"):
        add("high", "Guardrails", e["guardrail"]["label"])
    elif g in ("unknown", "model"):
        add("info", "Guardrails", e["guardrail"]["label"])
    elif g == "default":
        add("info", "Guardrails", "Uses the default agent policy (Microsoft.DefaultV2)")
    for r in e["permissions"]["azure"] or []:
        if r.get("privileged"):
            add("high", "Permissions", f"Privileged Azure role '{r['role']}' on {r['scope']}")
        elif not r["role"]:
            add("info", "Permissions", f"Azure role name unavailable on {r['scope']}; privilege not assessed")
    for p in e["permissions"]["entra"] or []:
        if p["permission"].endswith(".All") and "Write" in p["permission"]:
            add("medium", "Permissions", f"Broad permission {p['resource']} {p['permission']}")
    u = e.get("usage")
    if e["is_latest"] and e["activity_available"]:
        if not u or not u.get("runs"):
            add("info", "Monitoring", f"No runs observed for this agent in the last {settings.lookback}")
        elif u["failedRuns"] / max(u["runs"], 1) > 0.1:
            add("medium", "Monitoring", f"{u['failedRuns']} of {u['runs']} runs failed")
    if e["agent365"] == "unmatched":
        add("info", "Registry", "No Agent 365 package matched this identity")
    return sorted(out, key=lambda f: _SEVERITY[f["severity"]])


def _identity_ids(agent: dict, version: dict) -> tuple[str, str | None]:
    identity = version.get("instance_identity") or agent.get("instance_identity") or {}
    principal = identity.get("principal_id") or identity.get("principalId") or identity.get("object_id")
    return (principal or "").lower(), identity.get("client_id") or identity.get("clientId")


def _summarize_tool(tool: dict) -> dict:
    kind = tool.get("type", "unknown")
    openapi = tool.get("openapi") or {}
    name = tool.get("name") or tool.get("server_label") or (tool.get("function") or {}).get("name") or openapi.get("name") or kind
    target = tool.get("server_url") or tool.get("project_connection_id")
    spec = openapi.get("spec")
    if not target and isinstance(spec, dict):
        target = (spec.get("servers") or [{}])[0].get("url")
    return {"type": kind, "name": name, "target": target}


def build_catalog(src, *, versions: list[tuple[dict, dict]] | None = None) -> dict:
    project = getattr(src, "project", None)
    label = project.label if project else settings.project_label
    scope = project.id if project else f"{settings.tenant_label}/{label}"
    pairs = src.agent_versions() if versions is None else versions
    principal_ids = sorted({_identity_ids(agent, v)[0] for agent, v in pairs} - {""})
    directory = _SOURCE_POOL.submit(src.agent_identities, principal_ids)
    grants = _SOURCE_POOL.submit(src.azure_roles, principal_ids)
    telemetry = _SOURCE_POOL.submit(src.activity)
    billing = _SOURCE_POOL.submit(src.agent_costs) if pairs else None
    policies = _SOURCE_POOL.submit(src.deployment_policies) if any((v.get("definition") or {}).get("model") for _, v in pairs) else None
    registry = _SOURCE_POOL.submit(src.agent365_packages)
    identities = {i["id"].lower(): i for i in directory.result() if i.get("id")}
    roles = grants.result()
    azure_roles = {k.lower(): v for k, v in (roles or {}).items()}
    rows = telemetry.result()
    activity = {row.get("agentName"): row for row in rows or []}
    packages = registry.result()
    registered = {(p.get("agentIdentityId") or "").lower() for p in packages or []} - {""}

    latest: dict[str, float] = {}
    for agent, v in pairs:
        name = agent["name"]
        latest[name] = max(latest.get(name, 0), _vnum(v["version"]))

    usage_by_agent = {name: _agent_usage(activity[name]) for name in latest if name in activity}
    billed = (billing.result() or {}) if billing else {}
    guardrail_for = cache(src.guardrail)
    deployments = policies.result() if policies else {}
    per_identity: dict[str, dict] = {}
    agents = []
    for agent, v in pairs:
        name, version = agent["name"], str(v["version"])
        definition = v.get("definition") or {}
        rai = definition.get("rai_config")
        agent_policy = guardrail_for(rai is not None, (rai or {}).get("rai_policy_name"))
        blueprint = v.get("blueprint_reference") or agent.get("blueprint_reference") or v.get("blueprint") or agent.get("blueprint") or {}
        pid, client_id = _identity_ids(agent, v)
        ident = identities.get(pid) or ({"id": pid} if pid else None)  # keep the Foundry-reported ID even if Graph is unavailable
        if ident and pid not in per_identity:
            per_identity[pid] = {
                "sponsors": src.sponsors(pid),
                "owners": src.owners(pid),
                "entra": src.entra_permissions(pid),
                "approval": src.approval(pid),
            }
        info = per_identity.get(pid) or {"sponsors": None, "owners": None, "entra": None, "approval": None}
        approval = info["approval"] or {"status": None, "approved_version": None}
        is_latest = _vnum(version) == latest[name]

        entry = {
            "key": f"{scope}/{name}/{version}",
            "tenant": settings.tenant_label,
            "project": label,
            "project_id": project.id if project else None,
            "name": name,
            "version": version,
            "is_latest": is_latest,
            "agent_guid": v.get("agent_guid") or agent.get("id"),
            "status": v.get("status"),
            "kind": definition.get("kind"),
            "model": definition.get("model"),
            "created_at": v.get("created_at"),
            "definition_hash": evidence.definition_hash(definition),
            "identity": {
                "object_id": ident["id"] if ident else None,
                "client_id": client_id,
                "display_name": ident.get("displayName") if ident else None,
                "enabled": ident.get("accountEnabled") if ident else None,
                "blueprint_id": (ident or {}).get("agentIdentityBlueprintId") or blueprint.get("blueprint_id"),
            },
            "ownership": {
                "sponsors": info["sponsors"],
                "owners": info["owners"],
                "created_by": v.get("created_by") or (v.get("metadata") or {}).get("created_by"),
            },
            "tools": [_summarize_tool(tool) for tool in definition.get("tools") or []],
            "permissions": {"entra": info["entra"], "azure": azure_roles.get(pid, []) if pid and roles is not None else None},
            "approval": {**approval, "known": info["approval"] is not None,
                         "matches_version": approval["status"] == settings.approved_value and approval["approved_version"] == version},
            "guardrail": _guardrail_assessment(agent_policy, definition, deployments),
            "agent365": "unknown" if packages is None or not pid else ("registered" if pid in registered else "unmatched"),
            "activity_available": rows is not None,
            "usage": usage_by_agent.get(name),
            "billedModelCost": billed.get(name),
        }
        entry["findings"] = findings_for(entry)
        agents.append(entry)

    agents.sort(key=lambda e: (e["name"], -_vnum(e["version"])))
    status = src.source_status() if hasattr(src, "source_status") else []
    return {"generated_at": time.time(), "agents": agents, "summary": summarize(agents, rows is not None), "sources": status}


def summarize(agents: list[dict], activity_available: bool) -> dict:
    latest = [a for a in agents if a["is_latest"]]
    findings = [f for a in latest for f in a["findings"]]
    usage = [a["usage"] for a in latest if a.get("usage")]
    totals: dict[str, float] = {}
    for agent in latest:
        for currency, amount in (agent["billedModelCost"] or {}).items():
            totals[currency] = totals.get(currency, 0) + amount
    return {
        "agents": len(latest),
        "versions": len(agents),
        "approved": sum(1 for a in latest if a["approval"]["matches_version"]),
        "approvalsKnown": sum(1 for a in latest if a["approval"]["known"]),
        "findings": {s: sum(1 for f in findings if f["severity"] == s) for s in _SEVERITY},
        "runs": sum(u["runs"] for u in usage) if activity_available else None,
        "failedRuns": sum(u["failedRuns"] for u in usage) if activity_available else None,
        "tokens": sum(u["inputTokens"] + u["outputTokens"] for u in usage) if activity_available else None,
        "billedModelCost": totals or None,
    }


def redact_spans(spans: list[dict], include_content: bool) -> list[dict]:
    """Prompts, outputs and tool arguments are sensitive: hidden unless the caller may see content."""
    if include_content:
        return spans
    hidden = "[hidden: needs the TrustHub.ContentReader role]"
    safe = []
    for s in spans:
        operation = s.get("operation")
        row = {k: s.get(k) for k in ("TimeGenerated", "DurationMs", "Success", "inputTokens", "outputTokens")}
        row["Name"] = operation if operation in ("invoke_agent", "execute_tool", "chat", "embeddings") else "Step"
        row["ParentId"] = "child" if s.get("ParentId") else ""
        row["ResultCode"] = s["ResultCode"] if str(s.get("ResultCode", "")).isdigit() else ""
        row.update({k: hidden if s.get(k) else "" for k in ("input", "output", "toolArguments", "explanation")})
        safe.append(row)
    return safe


def _evidence_scope(project: Project | None = None) -> dict:
    endpoint = project.endpoint if project else settings.foundry_project_endpoint
    return {"mode": "sample" if settings.demo_mode else "live", "tenant_id": settings.tenant_id,
            "project_endpoint": endpoint.rstrip("/") if not settings.demo_mode else settings.project_label}


def read_evidence(agents: list[dict], include_content: bool, project: Project | None = None) -> tuple[list[dict], bool]:
    records = evidence.read_all()
    intact = evidence.verify_chain(records)
    allowed = {(a["name"], a["version"], a["identity"]["object_id"], a["agent_guid"]) for a in agents}
    scope = _evidence_scope(project)
    visible = [r if include_content else {**r, "reason": "[hidden]"} for r in records
               if r.get("scope") == scope
               and (r.get("agent"), r.get("version"), r.get("identity_object_id"), r.get("agent_guid")) in allowed]
    return visible, intact


class CatalogService:
    """Caches the catalog per user (each user's Azure RBAC can differ). Swap for Cosmos DB in production."""

    def __init__(self):
        self._cache: dict[tuple[str, Project | None], tuple[float, dict, Telemetry | None]] = {}

    def get(self, user, refresh: bool = False) -> dict:
        key = (user.oid, user.project)
        hit = self._cache.get(key)
        if hit and not refresh and time.time() - hit[0] < settings.cache_ttl_seconds:
            return hit[1]
        start = time.perf_counter()
        src = get_sources(user)
        data = build_catalog(src)
        data["scan_seconds"] = round(time.perf_counter() - start, 2)
        self._cache[key] = (time.time(), data, getattr(src, "telemetry", None))
        return data

    def _activity_sources(self, user):
        # Reuse only the mapping from this viewer's catalog, never its credentials.
        src = get_sources(user)
        hit = self._cache.get((user.oid, user.project))
        if hit and hit[2] is not None and time.time() - hit[0] < settings.cache_ttl_seconds:
            src.telemetry = hit[2]
        return src

    def inventory(self, user, projects: list[Project], refresh: bool = False) -> dict:
        from azure.core.exceptions import AzureError

        def scan(project):
            if not project.endpoint:
                return [], "No Foundry API endpoint reported"
            try:
                data = self.get(replace(user, project=project), refresh=refresh)
            except AzureError as exc:
                status = getattr(exc, "status_code", None)
                return [], f"HTTP {status}" if status else type(exc).__name__
            return data["agents"], None

        start = time.perf_counter()
        agents, results = [], []
        for project, (rows, error) in zip(projects, _PROJECT_POOL.map(scan, projects)):
            agents.extend(rows)
            results.append({"id": project.id, "project": project.label, "error": error,
                            "versions": None if error else len(rows)})
        return {"agents": agents, "projects": results, "scan_seconds": round(time.perf_counter() - start, 2)}

    def find(self, user, name: str, version: str) -> dict | None:
        return next((a for a in self.get(user)["agents"] if a["name"] == name and a["version"] == version), None)

    def agent_activity(self, user, name: str, version: str) -> dict:
        entry = self.find(user, name, version)
        if not entry:
            raise LookupError("Agent version not found")
        src = self._activity_sources(user)
        oid = entry["identity"]["object_id"]
        return {
            "runs": src.runs(name),
            "signins": src.identity_signins(oid) if oid else None,
            "changes": src.identity_changes(oid) if oid else None,
        }

    def run_detail(self, user, name: str, version: str, operation_id: str, include_content: bool) -> list[dict]:
        if not self.find(user, name, version):
            raise LookupError("Agent version not found")
        src = self._activity_sources(user)
        runs = src.runs(name)
        if runs is None:
            raise ConnectionError("Run telemetry unavailable")
        if not any(r["OperationId"] == operation_id for r in runs):
            raise LookupError("Trace not found in this agent's recent runs")
        spans = src.run_detail(operation_id, name)
        if spans is None:
            raise ConnectionError("Trace telemetry unavailable")
        if not spans:
            raise LookupError("No matching single-agent trace")
        return redact_spans(spans, include_content)

    def monitoring(self, user) -> dict:
        catalog = self.get(user)
        src = self._activity_sources(user)
        names = {a["name"] for a in catalog["agents"]}
        rows = src.guardrail_events()
        events = None if rows is None else [e for e in rows if e.get("agentName") in names]
        if events and not user.has(settings.content_role):
            events = [{"TimeGenerated": e["TimeGenerated"], "agentName": e["agentName"],
                       "Name": "Guardrail signal", "explanation": "[hidden]"} for e in events]
        return {"cost": src.cost(), "guardrail_events": events, "summary": catalog["summary"]}

    def set_approval(self, user, name: str, version: str, status: str, reason: str) -> dict:
        if status not in settings.approval_values:
            raise ValueError(f"Status must be one of {settings.approval_values}")
        entry = self.find(user, name, version)
        if not entry or not entry["identity"]["object_id"]:
            raise LookupError("Agent version or its identity not found")
        get_sources(user).set_approval(entry["identity"]["object_id"], status, version)
        record = evidence.record({
            "action": "approval_changed",
            "scope": _evidence_scope(user.project),
            "agent_guid": entry["agent_guid"],
            "decided_by_oid": user.oid,
            "agent": name,
            "version": version,
            "identity_object_id": entry["identity"]["object_id"],
            "from_status": entry["approval"]["status"],
            "to_status": status,
            "reason": reason,
            "decided_by": user.name,
            "definition_hash": entry["definition_hash"],
            "guardrail": entry["guardrail"]["state"],
            "open_findings": [f["text"] for f in entry["findings"]],
        })
        self._cache.clear()
        return record
