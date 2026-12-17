"""Azure Resource Manager reads: Foundry projects, role assignments, guardrail policies and cost."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from functools import cache
from urllib.parse import unquote, urlsplit

from ..config import settings

PRIVILEGED_ROLES = {"Owner", "Contributor", "User Access Administrator", "Role Based Access Control Administrator"}

PROJECTS_QUERY = """
Resources
| where type =~ 'microsoft.cognitiveservices/accounts/projects'
| project id, subscriptionId, resourceGroup, location,
          account=tostring(split(name, '/')[0]), name=tostring(split(name, '/')[1]),
          endpoint=tostring(properties.endpoints['AI Foundry API']),
          state=tostring(properties.provisioningState)
| order by id asc
"""

ROLE_ASSIGNMENTS_QUERY = """
authorizationresources
| where type =~ 'microsoft.authorization/roleassignments'
| extend principalId = tostring(properties.principalId),
         roleDefinitionId = tostring(properties.roleDefinitionId),
         scope = tostring(properties.scope)
| where principalId in~ (dynamic({principal_ids}))
| project id, principalId, roleDefinitionId, scope
"""


def _resource_rows(credential, query: str, subscriptions: list[str] | None = None) -> Iterator[dict]:
    from azure.mgmt.resourcegraph import ResourceGraphClient
    from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions

    with ResourceGraphClient(credential) as graph:
        options = QueryRequestOptions(result_format="objectArray")
        while True:
            result = graph.resources(QueryRequest(query=query, subscriptions=subscriptions, options=options))
            yield from result.data
            if not result.skip_token:
                if result.result_truncated == "true":
                    raise RuntimeError("Azure Resource Graph returned incomplete results without a continuation token")
                return
            options.skip_token = result.skip_token


def foundry_projects(credential) -> list[dict]:
    """Omit subscription scope so Resource Graph uses all subscriptions visible to the viewer."""
    return list(_resource_rows(credential, PROJECTS_QUERY))


def linked_workspace(credential, component: str) -> str:
    query = f"""
    Resources
    | where type =~ 'microsoft.insights/components' and id =~ {json.dumps(component)}
    | project component=id, workspace=tolower(tostring(properties.WorkspaceResourceId))
    | join kind=inner (Resources
        | where type =~ 'microsoft.operationalinsights/workspaces'
        | project workspace=tolower(id), customer=tostring(properties.customerId)) on workspace
    | project id=component, customer
    """
    rows = list(_resource_rows(credential, query))
    if len(rows) != 1 or not rows[0]["customer"]:
        raise LookupError("Linked Log Analytics workspace not found or inaccessible")
    return rows[0]["customer"]


def azure_role_assignments(credential, principal_ids: list[str]) -> dict[str, list[dict]]:
    """Azure RBAC for each principal across the configured subscriptions."""
    if not principal_ids or not settings.subscription_ids:
        return {}
    from azure.core.exceptions import HttpResponseError
    from azure.mgmt.authorization import AuthorizationManagementClient

    query = ROLE_ASSIGNMENTS_QUERY.replace("{principal_ids}", json.dumps(principal_ids))
    out: dict[str, list[dict]] = {}
    with AuthorizationManagementClient(credential, settings.subscription_ids[0]) as arm:
        @cache
        def role_name(scope: str, role_id: str) -> str | None:
            # Use the assignment scope so this read respects the viewer's access there.
            try:
                return arm.role_definitions.get(scope, role_id).role_name or None
            except HttpResponseError as exc:
                if exc.status_code not in (403, 404):
                    raise
                return None

        for row in _resource_rows(credential, query, list(settings.subscription_ids)):
            role_id = row["roleDefinitionId"].rsplit("/", 1)[-1].lower()
            scope = row["scope"]
            name = role_name(scope, role_id)
            out.setdefault(row["principalId"].lower(), []).append({
                "role": name, "role_definition_id": role_id, "scope": scope,
                "privileged": name in PRIVILEGED_ROLES if name else None,
            })
    return out


def deployment_policies(credential, account_id: str) -> dict[str, str | None]:
    """A listed deployment with no policy differs from a deployment we couldn't find."""
    from azure.mgmt.cognitiveservices import CognitiveServicesManagementClient
    from azure.mgmt.core.tools import parse_resource_id

    account = parse_resource_id(account_id)
    with CognitiveServicesManagementClient(credential, account["subscription"]) as client:
        return {
            deployment.name: deployment.properties.rai_policy_name
            for deployment in client.deployments.list(account["resource_group"], account["name"])
            if deployment.name and deployment.properties is not None
        }


def check_rai_policy(credential, present: bool, policy_id: str | None) -> dict:
    """Checks that the guardrail an agent version points to exists.

    No rai_config -> no explicit agent policy. Model deployment policies are separate.
    A full resource ID that does not exist fails open: the agent still runs without that policy.
    """
    if not present:
        return {"state": "none", "label": "No explicit agent policy"}
    if not policy_id:
        return {"state": "default", "label": "Default policy (Microsoft.DefaultV2)"}
    from azure.core.exceptions import ResourceNotFoundError
    from azure.mgmt.cognitiveservices import CognitiveServicesManagementClient
    from azure.mgmt.core.tools import parse_resource_id, resource_id

    ref = policy_id.rstrip("/")
    parts = parse_resource_id(ref)
    subscription, group, account, name = (str(parts.get(k, "")) for k in ("subscription", "resource_group", "name", "child_name_1"))
    if not all((subscription, group, account, name)) or resource_id(
        subscription=subscription, resource_group=group, namespace="Microsoft.CognitiveServices",
        type="accounts", name=account, child_type_1="raiPolicies", child_name_1=name,
    ).lower() != ref.lower():
        return {"state": "invalid", "label": "Expected a full Microsoft.CognitiveServices/accounts/raiPolicies resource ID", "policy": policy_id}

    client = CognitiveServicesManagementClient(credential, subscription)
    try:
        policy = client.rai_policies.get(group, account, name)
    except ResourceNotFoundError:
        return {"state": "missing", "label": "Policy not found - agent runs without it", "policy": policy_id}
    props = policy.properties
    return {
        "state": "ok",
        "label": name,
        "policy": policy_id,
        "mode": getattr(props, "mode", None),
        "base_policy": getattr(props, "base_policy_name", None),
        "filters": [
            {
                "name": f.name,
                "source": getattr(f, "source", None),
                "blocking": getattr(f, "blocking", None),
                "enabled": getattr(f, "enabled", None),
                "severity": getattr(f, "severity_threshold", None),
            }
            for f in (getattr(props, "content_filters", None) or [])
        ],
    }


def _cost_rows(credential, filters: dict, grouping: list[dict], period: dict | None = None) -> Iterator[dict]:
    from azure.core.pipeline import PipelineRequest
    from azure.mgmt.costmanagement import CostManagementClient
    from azure.mgmt.costmanagement.models import QueryDefinition

    if not settings.cost_scope:
        raise ValueError("Set COST_SCOPE for billed cost")
    query = QueryDefinition({
        "type": "ActualCost",
        "timeframe": "Custom" if period else "MonthToDate",
        **({"timePeriod": period} if period else {}),
        "dataset": {
            "granularity": "None",
            "filter": filters,
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
            "grouping": grouping,
        },
    })
    next_link: str | None = None

    def follow_continuation(request: PipelineRequest) -> None:
        # usage() isn't a pager. Replay the SDK POST with Azure's exact continuation
        # query (including its API version), only for the original ARM operation.
        if next_link:
            target, _, params = next_link.partition("?")
            original = request.http_request.url.partition("?")[0]
            if not params or target.lower() != original.lower():
                raise ValueError("Unexpected Cost Management continuation URL")
            request.http_request.url = next_link

    seen: set[str] = set()
    with CostManagementClient(credential) as client:
        while True:
            page = client.query.usage(settings.cost_scope.strip("/"), query, headers={"ClientType": "TrustHub"},
                                      raw_request_hook=follow_continuation)
            if page is None:  # HTTP 204
                return
            props = page.properties
            if props is None or props.rows is None or (props.rows and not props.columns):
                raise ValueError("Incomplete Cost Management query result")
            columns = [c.name for c in props.columns or []]
            for values in props.rows:
                yield dict(zip(columns, values, strict=True))
            next_link = props.next_link
            if not next_link:
                return
            if next_link in seen:
                raise ValueError("Repeated Cost Management continuation URL")
            seen.add(next_link)


def _account_filter(account_id: str) -> dict:
    if not account_id:
        raise ValueError("A Foundry account is required for billed cost")
    return {"dimensions": {"name": "ResourceId", "operator": "In", "values": [account_id]}}


def actual_cost(credential, account_id: str | None = None) -> list[dict]:
    """Month-to-date actual cost of the Foundry account by meter."""
    if account_id is None:
        account_id = settings.foundry_account_resource_id
    grouping = [{"type": "Dimension", "name": name} for name in ("ResourceId", "MeterSubCategory")]
    return [
        {"resource": row["ResourceId"], "meter": row["MeterSubCategory"], "cost": row["Cost"], "currency": row["Currency"]}
        for row in _cost_rows(credential, _account_filter(account_id), grouping)
        if row["ResourceId"].lower() == account_id.lower()
    ]


def agent_costs(credential, account_id: str | None = None, endpoint: str | None = None) -> dict[str, dict[str, float]]:
    """Project-tagged model charges by Foundry agent name and billing currency, across versions."""
    if account_id is None:
        account_id = settings.foundry_account_resource_id
    project = re.fullmatch(r"/api/projects/([^/]+)/?", urlsplit(endpoint or settings.foundry_project_endpoint).path)
    if not project:
        raise ValueError("Expected FOUNDRY_PROJECT_ENDPOINT ending in /api/projects/<project>")
    window = re.fullmatch(r"([1-9][0-9]*)d", settings.lookback)
    if not window:
        raise ValueError("Billed agent cost requires a whole-day TELEMETRY_LOOKBACK, e.g. 7d")
    today = datetime.now(timezone.utc).date()
    first = today - timedelta(days=int(window[1]) - 1)
    period = {"from": f"{first}T00:00:00Z", "to": f"{today}T23:59:59Z"}
    filters = {"and": [_account_filter(account_id), {"tags": {"name": "project", "operator": "In", "values": [unquote(project[1])]}}]}
    costs: dict[str, dict[str, float]] = {}
    for row in _cost_rows(credential, filters, [{"type": "TagKey", "name": "agent.name"}], period):
        if row["TagKey"] == "agent.name" and row["TagValue"]:
            by_currency = costs.setdefault(row["TagValue"], {})
            currency = row["Currency"]
            by_currency[currency] = by_currency.get(currency, 0) + row["Cost"]
    return costs
