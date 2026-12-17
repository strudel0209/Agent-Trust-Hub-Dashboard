"""Microsoft Graph reads for Entra agent identities, sponsors, owners, permissions and approval attributes.

Directory reads use Azure CLI locally and the app's own identity in authenticated hosting:
  AgentIdentity.Read.All, Application.Read.All, CustomSecAttributeAssignment.Read.All
  AgentIdentity.ReadWrite.All is listed as the least-privileged permission for reading sponsors.
  CustomSecAttributeAssignment.ReadWrite.All to record approvals.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from threading import Lock
from time import sleep

import httpx
from azure.identity import get_bearer_token_provider

from ..config import settings

GRAPH = "https://graph.microsoft.com"
_V1 = f"{GRAPH}/v1.0"
ReadKey = tuple[str, str]
_BATCH_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="graph-batch")
_READS = {
    "identity": "/microsoft.graph.agentIdentity?$select=id,displayName,agentIdentityBlueprintId,accountEnabled",
    "sponsors": "/microsoft.graph.agentIdentity/sponsors",
    "owners": "/owners",
    "assignments": "/appRoleAssignments",
    "grants": "/oauth2PermissionGrants",
    "approval": "?$select=id,customSecurityAttributes",
}


class GraphReadError(RuntimeError):
    def __init__(self, status: int):
        self.status_code = status
        super().__init__(f"Graph batch read failed (HTTP {status})")


class GraphReader:
    def __init__(self, credential):
        self._graph_token = get_bearer_token_provider(credential, f"{GRAPH}/.default")
        self._http = httpx.Client(timeout=30)
        self._token_lock = Lock()
        self._results: dict[ReadKey, dict | Exception] = {}
        self.batch_count = 0
        self.read_count = 0

    # -- plumbing ---------------------------------------------------------
    def _headers(self) -> dict:
        with self._token_lock:
            return {"Authorization": f"Bearer {self._graph_token()}"}

    def _get(self, url: str) -> dict:
        if not url.startswith(f"{GRAPH}/"):
            raise ValueError("Unexpected Graph continuation URL")
        r = self._http.get(url, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def _batch(self, chunk: tuple[tuple[ReadKey, str], ...]) -> dict[ReadKey, dict | Exception]:
        requests = [{"id": str(i), "method": "GET", "url": path} for i, (_, path) in enumerate(chunk)]
        try:
            response = self._http.post(f"{_V1}/$batch", headers=self._headers(), json={"requests": requests})
            if response.status_code == 429:
                return {key: {"status": 429, "headers": response.headers} for key, _ in chunk}
            response.raise_for_status()
            replies = {r["id"]: r for r in response.json()["responses"]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            return {key: exc for key, _ in chunk}
        # Graph replies can arrive out of order. IDs are local to this HTTP request.
        return {key: replies.get(str(i), {}) for i, (key, _) in enumerate(chunk)}

    def _store_page(self, key: ReadKey, reply: dict) -> str | None:
        status, body = reply.get("status"), reply.get("body")
        if status and status != 200:
            raise GraphReadError(status)
        if not status or not isinstance(body, dict):
            raise ValueError("Incomplete Graph batch response")
        if key[1] in ("identity", "approval", "resource"):
            self._results[key] = body
            return None
        if not isinstance(body.get("value"), list):
            raise ValueError("Incomplete Graph collection")
        previous = self._results.get(key)
        if isinstance(previous, dict):
            previous["value"].extend(body["value"])
        else:
            self._results[key] = {"value": body["value"]}
        link = body.get("@odata.nextLink")
        if not link:
            return None
        if not isinstance(link, str) or not link.startswith(f"{_V1}/"):
            raise ValueError("Invalid Graph continuation")
        return link.removeprefix(_V1)

    def _responses(self, pending: dict[ReadKey, str]):
        for replies in _BATCH_POOL.map(self._batch, batched(pending.items(), 20)):
            self.batch_count += 1
            self.read_count += len(replies)
            for key, reply in replies.items():
                if isinstance(reply, Exception):
                    self._results[key] = reply
                else:
                    yield key, reply

    def _load(self, pending: dict[ReadKey, str]) -> None:
        seen: set[tuple[ReadKey, str]] = set()
        retried: set[ReadKey] = set()
        while pending:
            following = {}
            delay = 0
            for key, reply in self._responses(pending):
                if reply.get("status") == 429 and key not in retried:
                    wait = httpx.Headers(reply.get("headers", {})).get("Retry-After", "1")
                    if wait.isdecimal() and int(wait) <= 10:
                        delay = max(delay, int(wait))
                        retried.add(key)
                        following[key] = pending[key]
                        continue
                try:
                    path = self._store_page(key, reply)
                    if path and (key, path) in seen:
                        raise ValueError("Repeated Graph continuation")
                    if path:
                        seen.add((key, path))
                        following[key] = path
                except (GraphReadError, ValueError) as exc:
                    self._results[key] = exc
            pending = following
            if delay:
                sleep(delay)

    def load_directory(self, principal_ids: list[str]) -> None:
        self._results.clear()
        self.batch_count = self.read_count = 0
        self._load({(pid, kind): f"/servicePrincipals/{pid}{suffix}"
                    for pid in principal_ids for kind, suffix in _READS.items()})
        resources = {item["resourceId"] for (_, kind), data in self._results.items()
                     if kind in ("assignments", "grants") and isinstance(data, dict)
                     for item in data["value"] if item.get("resourceId")}
        self._load({(rid, "resource"): f"/servicePrincipals/{rid}?$select=id,displayName,appRoles"
                    for rid in resources})

    def _read(self, pid: str, kind: str) -> dict:
        result = self._results[pid, kind]
        if isinstance(result, Exception):
            raise result.with_traceback(None)
        return result

    def identity(self, sp_id: str) -> dict:
        return self._read(sp_id, "identity")

    def sponsors(self, sp_id: str) -> list[dict]:
        return [_person(o) for o in self._read(sp_id, "sponsors")["value"]]

    def owners(self, sp_id: str) -> list[dict]:
        return [_person(o) for o in self._read(sp_id, "owners")["value"]]

    # -- permissions ------------------------------------------------------
    def permissions(self, sp_id: str) -> list[dict]:
        out = []
        for a in self._read(sp_id, "assignments")["value"]:
            resource = self._read(a["resourceId"], "resource")
            role = next((r for r in resource.get("appRoles", []) if r["id"] == a["appRoleId"]), {})
            out.append({"resource": a.get("resourceDisplayName"), "permission": role.get("value") or a["appRoleId"], "type": "Application"})
        for g in self._read(sp_id, "grants")["value"]:
            resource = self._read(g["resourceId"], "resource")
            for scope in (g.get("scope") or "").split():
                out.append({"resource": resource.get("displayName"), "permission": scope, "type": "Delegated", "consent": g.get("consentType")})
        return out

    # -- approval (custom security attributes) ----------------------------
    def approval(self, sp_id: str) -> dict:
        body = self._read(sp_id, "approval")
        attrs = (body.get("customSecurityAttributes") or {}).get(settings.attribute_set) or {}
        status = attrs.get(settings.attribute_name)
        if isinstance(status, list):
            status = status[0] if status else None
        return {"status": status, "approved_version": attrs.get(settings.version_attribute_name)}

    def set_approval(self, sp_id: str, status: str, version: str) -> None:
        body = {
            "customSecurityAttributes": {
                settings.attribute_set: {
                    "@odata.type": "#Microsoft.DirectoryServices.CustomSecurityAttributeValue",
                    f"{settings.attribute_name}@odata.type": "#Collection(String)",
                    settings.attribute_name: [status],
                    settings.version_attribute_name: version,
                }
            }
        }
        r = self._http.patch(f"{GRAPH}/v1.0/servicePrincipals/{sp_id}", headers=self._headers(), json=body)
        r.raise_for_status()

    # -- Agent 365 registry (optional) ------------------------------------
    def agent365_packages(self) -> list[dict]:
        base = f"{GRAPH}/{settings.graph_agent365_api_version}/copilot/admin/catalog/packages"
        packages = []
        url = base
        while url:
            page = self._get(url)
            packages.extend(p if p.get("agentIdentityId") else self._get(f"{base}/{p['id']}") for p in page["value"])
            url = page.get("@odata.nextLink")
        return packages


def _person(o: dict) -> dict:
    return {
        "id": o.get("id"),
        "displayName": o.get("displayName"),
        "upn": o.get("userPrincipalName") or o.get("mail"),
        "type": (o.get("@odata.type") or "").replace("#microsoft.graph.", ""),
    }
