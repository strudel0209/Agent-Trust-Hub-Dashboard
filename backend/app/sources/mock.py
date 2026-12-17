"""Sample data with the same shapes as LiveSources, so the dashboard runs without Azure access.

The four agents cover the main demo stories:
  service-copilot-orders     approved v2, new v3 not yet reviewed
  field-service-diagnostics  hosted agent, approved, healthy
  invoice-triage             not approved, no sponsor, no guardrail, Contributor on a resource group
  spare-parts-advisor        guardrail points to a policy that does not exist (runs without it)
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

from ..config import settings

SUB = "00000000-0000-0000-0000-000000000abb"
RG = "rg-genix-copilot-dev"
ACCOUNT = "aif-genix-dev"
ACCOUNT_ID = f"/subscriptions/{SUB}/resourceGroups/{RG}/providers/Microsoft.CognitiveServices/accounts/{ACCOUNT}"


def _ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


def _sp(n: int) -> str:
    return f"11111111-aaaa-4bbb-8ccc-00000000000{n}"


def _person(name: str, upn: str, n: int) -> dict:
    return {"id": f"22222222-0000-0000-0000-00000000000{n}", "displayName": name, "upn": upn, "type": "user"}


ANNA = _person("Anna Keller", "anna.keller@abb.example", 1)
MARCO = _person("Marco Rossi", "marco.rossi@abb.example", 2)
PLATFORM = _person("Genix Platform Team", "genix-platform@abb.example", 3)

OPENAPI_ORDERS = {"type": "openapi", "openapi": {"name": "orders-workflow", "spec": {"servers": [{"url": "https://apim-genix.example/copilots/orders"}]}}}
FILE_SEARCH = {"type": "file_search"}
MCP_SAP = {"type": "mcp", "server_label": "sap-parts", "server_url": "https://apim-genix.example/mcp/sap"}
OPENAPI_DIAG = {"type": "openapi", "openapi": {"name": "diagnostics-workflow", "spec": {"servers": [{"url": "https://apim-genix.example/copilots/diagnostics"}]}}}


def _version(name, version, kind, model, tools, rai_present, rai_policy, sp, created, creator, status="active"):
    agent = {
        "name": name,
        "id": f"agt-{name}",
        "instance_identity": {"principal_id": sp, "client_id": sp.replace("1111", "3333", 1)},
        "blueprint_reference": {"blueprint_id": "bp-genix-foundry"},
    }
    definition = {"kind": kind, "model": model, "instructions": "[instructions]", "tools": tools}
    if rai_present:
        definition["rai_config"] = {"rai_policy_name": rai_policy}
    return agent, {
        "version": str(version),
        "id": f"{name}:{version}",
        "status": status,
        "created_at": created,
        "created_by": creator,
        "definition": definition,
    }


GUARDRAIL = f"{ACCOUNT_ID}/raiPolicies/genix-strict"
MISSING_GUARDRAIL = f"{ACCOUNT_ID}/raiPolicies/genix-strcit"  # typo: policy does not exist


class MockSources:
    def __init__(self):
        self._approvals = {
            _sp(1): {"status": settings.approved_value, "approved_version": "2"},
            _sp(2): {"status": settings.approved_value, "approved_version": "1"},
            _sp(3): {"status": "New", "approved_version": None},
            _sp(4): {"status": settings.approved_value, "approved_version": "2"},
        }

    # -- Foundry -------------------------------------------------------
    def agent_versions(self):
        return [
            _version("service-copilot-orders", 2, "prompt", "gpt-4o", [OPENAPI_ORDERS, FILE_SEARCH], True, GUARDRAIL, _sp(1), _ago(days=21), ANNA["upn"]),
            _version("service-copilot-orders", 3, "prompt", "gpt-4o", [OPENAPI_ORDERS, FILE_SEARCH, MCP_SAP], True, GUARDRAIL, _sp(1), _ago(days=1), ANNA["upn"]),
            _version("field-service-diagnostics", 1, "hosted", "gpt-4o-mini", [OPENAPI_DIAG], True, GUARDRAIL, _sp(2), _ago(days=40), MARCO["upn"]),
            _version("invoice-triage", 1, "prompt", "gpt-4o-mini", [FILE_SEARCH], False, None, _sp(3), _ago(days=3), "dev.intern@abb.example"),
            _version("spare-parts-advisor", 2, "prompt", "gpt-4o", [MCP_SAP], True, MISSING_GUARDRAIL, _sp(4), _ago(days=9), MARCO["upn"]),
        ]

    # -- Microsoft Graph -----------------------------------------------
    def agent_identities(self, principal_ids):
        names = ["service-copilot-orders", "field-service-diagnostics", "invoice-triage", "spare-parts-advisor"]
        return [
            {"id": _sp(i + 1), "displayName": n, "appId": _sp(i + 1).replace("1111", "3333", 1), "accountEnabled": True,
             "agentIdentityBlueprintId": "bp-genix-foundry", "createdDateTime": _ago(days=60 - i)}
            for i, n in enumerate(names) if _sp(i + 1) in principal_ids
        ]

    def sponsors(self, sp_id):
        return {_sp(1): [ANNA], _sp(2): [MARCO], _sp(3): [], _sp(4): [MARCO]}.get(sp_id, [])

    def owners(self, sp_id):
        return [PLATFORM]

    def entra_permissions(self, sp_id):
        return {
            _sp(1): [{"resource": "Genix Orders API", "permission": "Orders.Read", "type": "Application"}],
            _sp(2): [{"resource": "Genix Diagnostics API", "permission": "Diagnostics.Read", "type": "Application"}],
            _sp(3): [{"resource": "Microsoft Graph", "permission": "Files.ReadWrite.All", "type": "Application"},
                     {"resource": "Microsoft Graph", "permission": "Mail.Read", "type": "Delegated", "consent": "AllPrincipals"}],
            _sp(4): [{"resource": "Genix SAP Gateway", "permission": "Parts.Read", "type": "Application"}],
        }.get(sp_id, [])

    def approval(self, sp_id):
        return dict(self._approvals.get(sp_id, {"status": None, "approved_version": None}))

    def set_approval(self, sp_id, status, version):
        self._approvals[sp_id] = {"status": status, "approved_version": version}

    def agent365_packages(self):
        return [{"id": "pkg-1", "agentIdentityId": _sp(1)}, {"id": "pkg-2", "agentIdentityId": _sp(2)}]

    # -- Azure Resource Manager ----------------------------------------
    def azure_roles(self, principal_ids):
        scope = f"/subscriptions/{SUB}/resourceGroups/{RG}"
        reader = {"role": "Cognitive Services OpenAI User", "scope": ACCOUNT_ID, "privileged": False}
        return {
            _sp(1): [reader],
            _sp(2): [reader, {"role": "Logic App Operator", "scope": scope, "privileged": False}],
            _sp(3): [{"role": "Contributor", "scope": scope, "privileged": True}],
            _sp(4): [reader],
        }

    def deployment_policies(self):
        return {"gpt-4o": "Microsoft.DefaultV2", "gpt-4o-mini": None}

    def guardrail(self, present, policy_id):
        if not present:
            return {"state": "none", "label": "No explicit agent policy"}
        if not policy_id:
            return {"state": "default", "label": "Default policy (Microsoft.DefaultV2)"}
        if policy_id == MISSING_GUARDRAIL:
            return {"state": "missing", "label": "Policy not found - agent runs without it", "policy": policy_id}
        return {
            "state": "ok", "label": "genix-strict", "policy": policy_id, "mode": "Blocking", "base_policy": "Microsoft.DefaultV2",
            "filters": [
                {"name": "Hate", "source": "Prompt", "blocking": True, "enabled": True, "severity": "Low"},
                {"name": "Jailbreak", "source": "Prompt", "blocking": True, "enabled": True, "severity": None},
                {"name": "Indirect Attack", "source": "Prompt", "blocking": True, "enabled": True, "severity": None},
                {"name": "Protected Material Code", "source": "Completion", "blocking": True, "enabled": True, "severity": None},
            ],
        }

    def cost(self):
        return [
            {"resource": ACCOUNT_ID, "meter": "Azure OpenAI - gpt-4o", "cost": 412.37, "currency": "USD"},
            {"resource": ACCOUNT_ID, "meter": "Azure OpenAI - gpt-4o-mini", "cost": 38.12, "currency": "USD"},
            {"resource": ACCOUNT_ID, "meter": "Foundry Agent Service", "cost": 21.55, "currency": "USD"},
        ]

    def agent_costs(self):
        return {
            "service-copilot-orders": {"USD": 35.475},
            "field-service-diagnostics": {"USD": 0.543},
            "spare-parts-advisor": {"USD": 11.35},
        }

    # -- Log Analytics -------------------------------------------------
    def activity(self):
        return [
            {"agentName": "service-copilot-orders", "runs": 1840, "failedRuns": 22, "toolCalls": 3105, "inputTokens": 9_350_000, "outputTokens": 1_210_000, "model": "gpt-4o", "lastRun": _ago(minutes=4)},
            {"agentName": "field-service-diagnostics", "runs": 655, "failedRuns": 4, "toolCalls": 990, "inputTokens": 2_100_000, "outputTokens": 380_000, "model": "gpt-4o-mini", "lastRun": _ago(minutes=31)},
            {"agentName": "invoice-triage", "runs": 97, "failedRuns": 15, "toolCalls": 120, "inputTokens": 640_000, "outputTokens": 91_000, "model": "gpt-4o-mini", "lastRun": _ago(hours=5)},
            {"agentName": "spare-parts-advisor", "runs": 410, "failedRuns": 9, "toolCalls": 815, "inputTokens": 2_900_000, "outputTokens": 410_000, "model": "gpt-4o", "lastRun": _ago(hours=1)},
        ]

    def runs(self, agent_name):
        base = abs(hash(agent_name)) % 9000 + 1000
        rows = []
        for i in range(8):
            rows.append({
                "OperationId": f"{base:04x}{i:02x}" + "c0ffee00b16b00b5a11ce0d15ea5e5",
                "agentName": agent_name,
                "started": _ago(minutes=5 + i * 37),
                "durationMs": 1800 + i * 410,
                "toolCalls": 1 + i % 3,
                "tokens": 4200 + i * 350,
                "failed": i == 2,
            })
        return rows

    def run_detail(self, operation_id, agent_name):
        if not any(r["OperationId"] == operation_id for r in self.runs(agent_name)):
            return []
        t0 = datetime.now(timezone.utc) - timedelta(minutes=5)

        def at(ms):
            return (t0 + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds")

        failed = operation_id[4:6] == "02"
        spans = [
            {"TimeGenerated": at(0), "kind": "span", "Name": "invoke_agent", "Id": "s1", "ParentId": "", "operation": "invoke_agent", "tool": "", "model": "", "DurationMs": 3400, "Success": not failed, "ResultCode": "200", "inputTokens": None, "outputTokens": None,
             "input": "[{\"role\":\"user\",\"content\":\"Where is order 4711 and when will it ship?\"}]", "output": "", "toolArguments": "", "explanation": ""},
            {"TimeGenerated": at(40), "kind": "span", "Name": "chat gpt-4o", "Id": "s2", "ParentId": "s1", "operation": "chat", "tool": "", "model": "gpt-4o", "DurationMs": 900, "Success": True, "ResultCode": "200", "inputTokens": 2100, "outputTokens": 60,
             "input": "", "output": "tool call: orders-workflow.getOrderStatus", "toolArguments": "", "explanation": ""},
            {"TimeGenerated": at(960), "kind": "span", "Name": "execute_tool orders-workflow", "Id": "s3", "ParentId": "s1", "operation": "execute_tool", "tool": "orders-workflow", "model": "", "DurationMs": 1200, "Success": True, "ResultCode": "200", "inputTokens": None, "outputTokens": None,
             "input": "", "output": "", "toolArguments": "{\"orderId\":\"4711\",\"tenant\":\"abb-motion\"}", "explanation": ""},
        ]
        if failed:
            spans.append({"TimeGenerated": at(2200), "kind": "span", "Name": "execute_tool sap-parts", "Id": "s4", "ParentId": "s1", "operation": "execute_tool", "tool": "sap-parts", "model": "", "DurationMs": 150, "Success": False, "ResultCode": "400", "inputTokens": None, "outputTokens": None,
                          "input": "", "output": "", "toolArguments": "{\"action\":\"cancelOrder\",\"orderId\":\"4711\"}",
                          "explanation": "Task adherence: the user asked for order status, but the planned tool call cancels the order. The call was blocked because it does not match the user's request."})
        else:
            spans.append({"TimeGenerated": at(2200), "kind": "span", "Name": "chat gpt-4o", "Id": "s4", "ParentId": "s1", "operation": "chat", "tool": "", "model": "gpt-4o", "DurationMs": 1100, "Success": True, "ResultCode": "200", "inputTokens": 2400, "outputTokens": 140,
                          "input": "", "output": "Order 4711 is packed and ships tomorrow from Baden.", "toolArguments": "", "explanation": ""})
        return copy.deepcopy(spans)

    def identity_signins(self, sp_id):
        return [{"ServicePrincipalName": sp_id, "signIns": 312, "failures": 3 if sp_id == _sp(3) else 0,
                 "resources": ["Azure AI Services", "Genix APIM"], "lastSignIn": _ago(minutes=4)}]

    def identity_changes(self, sp_id):
        rows = [{"TimeGenerated": _ago(days=1), "OperationName": "Update service principal", "Result": "success", "initiatedBy": "Foundry Agent Service"}]
        if sp_id == _sp(3):
            rows.insert(0, {"TimeGenerated": _ago(hours=6), "OperationName": "Add app role assignment to service principal", "Result": "success", "initiatedBy": "dev.intern@abb.example"})
        return rows

    def guardrail_events(self):
        return [
            {"TimeGenerated": _ago(minutes=12), "OperationId": "a1b2c3", "agentName": "service-copilot-orders", "Name": "execute_tool sap-parts", "ResultCode": "400",
             "explanation": "Task adherence: planned tool call cancels an order; user asked for status only."},
            {"TimeGenerated": _ago(hours=3), "OperationId": "d4e5f6", "agentName": "field-service-diagnostics", "Name": "chat gpt-4o-mini", "ResultCode": "400",
             "explanation": "Prompt shield: jailbreak attempt detected in user input."},
        ]
