"""Catalog tests on the sample data. Run from the backend folder:  python -m pytest  (or python -m unittest)"""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from threading import Barrier

os.environ["DEMO_MODE"] = "true"
os.environ["AUTH_MODE"] = "off"
_temp = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_temp.cleanup)
os.environ["EVIDENCE_FILE"] = os.path.join(_temp.name, "evidence.jsonl")

from app import evidence  # noqa: E402
from app.auth import User, resolve_user, user_credential  # noqa: E402
from app.catalog import CatalogService, build_catalog, redact_spans  # noqa: E402
from app.config import Project, settings  # noqa: E402
from app.main import app, current_user  # noqa: E402
from app.sources import azure_rm, foundry, monitor  # noqa: E402
from app.sources.live import LiveSources  # noqa: E402
from app.sources.mock import GUARDRAIL, MISSING_GUARDRAIL, MockSources  # noqa: E402
from app.sources.monitor import load_query  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def by(catalog, name, version):
    return next(a for a in catalog["agents"] if a["name"] == name and a["version"] == version)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = build_catalog(MockSources())

    def test_one_entry_per_version(self):
        self.assertEqual(len(self.catalog["agents"]), 5)
        self.assertEqual(self.catalog["summary"]["agents"], 4)

    def test_new_version_needs_review(self):
        texts = [f["text"] for f in by(self.catalog, "service-copilot-orders", "3")["findings"]]
        self.assertTrue(any("not reviewed" in t for t in texts))
        self.assertEqual(self.catalog["summary"]["approved"], 2)
        old = by(self.catalog, "service-copilot-orders", "2")
        current = by(self.catalog, "service-copilot-orders", "3")
        self.assertTrue(old["approval"]["matches_version"])
        self.assertFalse(current["approval"]["matches_version"])
        self.assertEqual(old["usage"], current["usage"])
        self.assertEqual(current["usage"]["scope"], "agent")
        self.assertEqual(self.catalog["summary"]["runs"], sum(a["runs"] for a in MockSources().activity()))

    def test_unapproved_agent_findings(self):
        a = by(self.catalog, "invoice-triage", "1")
        areas = {f["area"] for f in a["findings"] if f["severity"] == "high"}
        self.assertTrue({"Approval", "Ownership", "Guardrails", "Permissions"} <= areas)

    def test_missing_guardrail_detected(self):
        entry = by(self.catalog, "spare-parts-advisor", "2")
        self.assertEqual(entry["guardrail"]["state"], "missing")
        self.assertEqual(entry["guardrail"]["model_policy"], "Microsoft.DefaultV2")
        self.assertIn("high", [f["severity"] for f in entry["findings"] if f["area"] == "Guardrails"])

    def test_model_policy_is_assessed_per_version_without_changing_agent_policy(self):
        src = MockSources()
        versions = src.agent_versions()[:2]
        for (_, version), model in zip(versions, ("first", "second")):
            del version["definition"]["rai_config"]
            version["definition"]["model"] = model
        deployments = {"first": "Microsoft.DefaultV2", "second": "custom"}
        with patch.object(src, "deployment_policies", return_value=deployments) as lookup:
            catalog = build_catalog(src, versions=versions)
        lookup.assert_called_once_with()
        for entry in catalog["agents"]:
            guardrail = entry["guardrail"]
            self.assertEqual((guardrail["state"], guardrail["agent_state"]), ("model", "none"))
            self.assertEqual(guardrail["model_policy"], deployments[entry["model"]])
            self.assertEqual([f["severity"] for f in entry["findings"] if f["area"] == "Guardrails"], ["info"])

    def test_hosted_boundary_and_unknown_model_are_not_inferred_from_defaults(self):
        src = MockSources()
        versions = src.agent_versions()[2:4]
        del versions[0][1]["definition"]["rai_config"]
        for policies, state, severity in [({}, "unknown", "info"), ({"gpt-4o-mini": None}, "none", "high"),
                                          ({"gpt-4o-mini": "Microsoft.DefaultV2"}, "model", "info")]:
            with self.subTest(policies=policies), patch.object(src, "deployment_policies", return_value=policies):
                catalog = build_catalog(src, versions=versions)
                hosted = by(catalog, "field-service-diagnostics", "1")
                prompt = by(catalog, "invoice-triage", "1")
                self.assertEqual(hosted["guardrail"]["state"], "none")
                self.assertIn("boundary", hosted["guardrail"]["label"])
                self.assertEqual(prompt["guardrail"]["state"], state)
                self.assertEqual([f["severity"] for f in prompt["findings"] if f["area"] == "Guardrails"], [severity])

    def test_attributed_cost_once_per_visible_agent_without_telemetry(self):
        src = MockSources()
        name = "service-copilot-orders"
        charges = {name: {"EUR": 0.0653}, "invoice-triage": {"USD": 0}, "not-in-catalog": {"EUR": 99}}
        with patch.object(src, "agent_costs", return_value=charges) as billing, patch.object(src, "activity", return_value=None):
            catalog = build_catalog(src)
        billing.assert_called_once_with()
        for version in ("2", "3"):
            self.assertEqual(by(catalog, name, version)["billedModelCost"], {"EUR": 0.0653})
        self.assertIsNone(by(catalog, name, "3")["usage"])
        self.assertEqual(by(catalog, "invoice-triage", "1")["billedModelCost"], {"USD": 0})
        self.assertIsNone(by(catalog, "spare-parts-advisor", "2")["billedModelCost"])
        self.assertEqual(catalog["summary"]["billedModelCost"], {"EUR": 0.0653, "USD": 0})

    def test_no_billing_preserves_usage_without_inventing_zero_cost(self):
        src = MockSources()
        for costs in (None, {}):
            with self.subTest(costs=costs), patch.object(src, "agent_costs", return_value=costs):
                catalog = build_catalog(src)
                self.assertIsNone(catalog["summary"]["billedModelCost"])
                self.assertGreater(catalog["summary"]["runs"], 0)
                self.assertTrue(all(a["billedModelCost"] is None for a in catalog["agents"]))

    def test_policy_lookup_is_scoped_to_reference_and_viewer_build(self):
        src = MockSources()
        sample_guardrail = src.guardrail

        def lookup(credential, present, policy_id):
            if credential == "restricted" and policy_id == GUARDRAIL:
                raise PermissionError("No access to policy")
            return sample_guardrail(present, policy_id)

        with patch("app.sources.live.GraphReader"), patch.object(azure_rm, "check_rai_policy", side_effect=lookup) as check:
            for viewer, expected in (("restricted", "unknown"), ("authorized", "ok")):
                with self.subTest(viewer=viewer), patch("app.sources.live.user_credential", return_value=viewer):
                    live = LiveSources(User(viewer, viewer))
                    with patch.object(src, "guardrail", live.guardrail):
                        catalog = build_catalog(src)
                    for version in ("2", "3"):
                        self.assertEqual(by(catalog, "service-copilot-orders", version)["guardrail"]["state"], expected)
                    self.assertEqual(by(catalog, "spare-parts-advisor", "2")["guardrail"]["state"], "missing")
                    named = [c.args[2] for c in check.call_args_list if c.args[0] == viewer and c.args[2]]
                    self.assertCountEqual(named, [GUARDRAIL, MISSING_GUARDRAIL])

    def test_content_redacted_without_role(self):
        src = MockSources()
        name = "service-copilot-orders"
        spans = src.run_detail(src.runs(name)[2]["OperationId"], name)
        hidden = redact_spans(spans, include_content=False)
        self.assertTrue(all("hidden" in s["toolArguments"] for s in hidden if s["toolArguments"]))
        self.assertNotIn("Task adherence", str(hidden))
        self.assertTrue(any("hidden" in s["explanation"] for s in hidden))

    def test_unavailable_is_not_absent(self):
        src = MockSources()
        with patch.object(src, "sponsors", return_value=None), patch.object(src, "approval", return_value=None), patch.object(src, "activity", return_value=None):
            catalog = build_catalog(src)
        row = by(catalog, "invoice-triage", "1")
        self.assertIsNone(row["ownership"]["sponsors"])
        self.assertFalse(row["approval"]["known"])
        self.assertIsNone(catalog["summary"]["runs"])
        self.assertFalse({"Approval", "Ownership", "Monitoring"} & {f["area"] for f in row["findings"]})

    @patch("azure.ai.projects.AIProjectClient")
    def test_foundry_version_reads_overlap_and_keep_parent_order(self, factory):
        from azure.ai.projects.models import AgentDetails, AgentVersionDetails

        together = Barrier(2, timeout=5)

        def versions(agent_name, **kwargs):
            together.wait()
            for number in ("2", "1"):
                yield AgentVersionDetails({"version": number, "id": f"{agent_name}:{number}"})

        agents = factory.return_value.__enter__.return_value.agents
        agents.list.return_value = iter([AgentDetails({"name": name}) for name in ("a", "b")])
        agents.list_versions.side_effect = versions
        pairs = foundry.list_agent_versions(Mock())
        self.assertEqual([(a["name"], v["id"]) for a, v in pairs],
                         [("a", "a:2"), ("a", "a:1"), ("b", "b:2"), ("b", "b:1")])

    def test_catalog_from_sdk_agent_and_versions(self):
        from azure.ai.projects.models import AgentDetails, AgentVersionDetails

        parent = AgentDetails({"name": "agent", "id": "parent-id", "instance_identity": {"principalId": "Parent", "clientId": "client"},
                               "blueprint_reference": {"blueprint_id": "parent-blueprint"}})
        definition = {"kind": "prompt", "model": "deployment", "instructions": "not for display", "rai_config": {},
                      "tools": [{"type": "mcp", "server_label": "parts", "server_url": "https://example.invalid"}]}
        current = AgentVersionDetails({"version": "2", "definition": definition, "metadata": {"created_by": "reviewer"}})
        previous = AgentVersionDetails({"version": "1", "agent_guid": "version-guid", "instance_identity": {"principal_id": "Other"}})
        with patch("azure.ai.projects.AIProjectClient") as factory:
            agents = factory.return_value.__enter__.return_value.agents
            agents.list.return_value = [parent]
            agents.list_versions.return_value = [previous, current]
            pairs = foundry.list_agent_versions(Mock())
        self.assertEqual(pairs[1][1], current.as_dict())  # raw CLI view
        src = MockSources()
        with patch.object(src, "agent_identities", return_value=[]) as lookup:
            latest, old = build_catalog(src, versions=pairs)["agents"]
        lookup.assert_called_once_with(["other", "parent"])
        self.assertEqual((latest["name"], latest["version"], latest["agent_guid"]), ("agent", "2", "parent-id"))
        self.assertEqual((latest["identity"]["object_id"], latest["identity"]["client_id"], latest["identity"]["blueprint_id"]),
                         ("parent", "client", "parent-blueprint"))
        self.assertEqual((old["identity"]["object_id"], old["agent_guid"]), ("other", "version-guid"))
        self.assertEqual(latest["ownership"]["created_by"], "reviewer")
        self.assertEqual((latest["guardrail"]["state"], old["guardrail"]["state"]), ("default", "unknown"))
        self.assertEqual(latest["tools"], [{"type": "mcp", "name": "parts", "target": "https://example.invalid"}])
        self.assertEqual(latest["definition_hash"], evidence.definition_hash(definition))
        self.assertNotIn("not for display", str(latest))

    def test_cached_catalog_keeps_original_scan_duration_until_refresh(self):
        service = CatalogService()
        user = User("reader", "reader")
        with patch("app.catalog.settings", replace(settings, cache_ttl_seconds=300)), \
                patch("app.catalog.get_sources", return_value=MockSources()), \
                patch("app.catalog.time.perf_counter", side_effect=[10, 12.5, 20, 21.25]):
            self.assertEqual(service.get(user)["scan_seconds"], 2.5)
            self.assertEqual(service.get(user)["scan_seconds"], 2.5)
            self.assertEqual(service.get(user, refresh=True)["scan_seconds"], 1.25)

    def test_independent_catalog_reads_overlap(self):
        src = MockSources()
        together = Barrier(2, timeout=5)

        def activity():
            together.wait()
            return []

        def roles(principal_ids):
            together.wait()
            return {}

        with patch.object(src, "activity", activity), patch.object(src, "azure_roles", roles):
            catalog = build_catalog(src)
        self.assertEqual(catalog["summary"]["runs"], 0)

    def test_graph_reads_reuse_valid_credential_within_one_reader(self):
        from azure.core.credentials import AccessToken, TokenCredential
        from app.sources.graph import GraphReader

        credential = Mock(spec=TokenCredential)
        credential.get_token.return_value = AccessToken("test-token", 4_000_000_000)
        reader = GraphReader(credential)
        def respond(url, *, headers, json):
            self.assertEqual(url, "https://graph.microsoft.com/v1.0/$batch")
            self.assertEqual(headers["Authorization"], "Bearer test-token")
            response = Mock(status_code=200)
            response.json.return_value = {"responses": [
                {"id": r["id"], "status": 200, "body": {"value": []}} for r in json["requests"]]}
            return response

        with patch.object(reader._http, "post", side_effect=respond) as post:
            reader.load_directory(["first", "second", "third", "fourth"])
        self.assertEqual(sorted(len(c.kwargs["json"]["requests"]) for c in post.call_args_list), [4, 20])
        self.assertEqual(credential.get_token.call_count, 1)

    def test_graph_batch_correlates_pages_and_isolates_denied_reads(self):
        with patch("app.sources.live.settings", replace(settings, graph_enabled=True)):
            src = LiveSources(User("local", "local"))
        visited = []

        def respond(url, *, headers, json):
            replies = []
            for req in reversed(json["requests"]):
                path = req["url"]
                visited.append(path)
                reply = {"id": req["id"], "status": 200, "body": {"value": []}}
                if path.endswith("/sponsors"):
                    reply["status"] = 403
                elif path.endswith("/owners"):
                    reply["body"] = {"value": [{"id": "one"}], "@odata.nextLink": f"https://graph.microsoft.com/v1.0{path}?page=2"}
                elif path.endswith("/owners?page=2"):
                    reply["body"] = {"value": [{"id": "two"}]}
                elif path.endswith("/appRoleAssignments"):
                    reply["body"] = {"value": [{"appRoleId": "role", "resourceId": "resource"}]}
                elif path.endswith("/oauth2PermissionGrants"):
                    reply["body"] = {"value": [{"scope": "Files.Read", "resourceId": "resource"}]}
                elif path.startswith("/servicePrincipals/resource?"):
                    reply["body"] = {"appRoles": [{"id": "role", "value": "Sites.Read.All"}]}
                elif "customSecurityAttributes" in path:
                    reply["body"] = {"id": "test-id", "customSecurityAttributes": {}}
                else:
                    reply["body"] = {"id": "test-id"}
                replies.append(reply)
            response = Mock(status_code=200)
            response.json.return_value = {"responses": replies}
            return response

        with patch.object(src._graph, "_headers", return_value={}), patch.object(src._graph._http, "post", side_effect=respond):
            self.assertEqual(src.agent_identities([]), [])
            self.assertEqual(src.agent_identities(["test-id"]), [{"id": "test-id"}])
            self.assertIsNone(src.sponsors("test-id"))
            self.assertEqual([p["id"] for p in src.owners("test-id")], ["one", "two"])
            self.assertEqual([p["permission"] for p in src.entra_permissions("test-id")], ["Sites.Read.All", "Files.Read"])
            self.assertIsNotNone(src.approval("test-id"))
        self.assertEqual((src.status["graph"]["state"], src.status["approval"]["state"]), ("error", "ok"))
        self.assertEqual(len(visited), 8)
        self.assertIn("/servicePrincipals/test-id/microsoft.graph.agentIdentity?$select=id,displayName,agentIdentityBlueprintId,accountEnabled", visited)

    def test_graph_retries_only_throttled_reads_and_rejects_missing_replies(self):
        from app.sources.graph import GraphReader

        reader = GraphReader(Mock())
        first, second = Mock(status_code=200), Mock(status_code=200)
        first.json.return_value = {"responses": [
            {"id": "0", "status": 429, "headers": {"Retry-After": "2"}},
            {"id": "1", "status": 200, "body": {"value": []}},
        ]}
        second.json.return_value = {"responses": [{"id": "0", "status": 200, "body": {"id": "test-id"}}]}
        with patch.object(reader, "_headers", return_value={}), patch.object(reader._http, "post", side_effect=[first, second]) as post, \
                patch("app.sources.graph.sleep") as wait:
            reader.load_directory(["test-id"])
        wait.assert_called_once_with(2)
        self.assertEqual([r["id"] for r in post.call_args.kwargs["json"]["requests"]], ["0"])
        self.assertEqual(reader.identity("test-id"), {"id": "test-id"})
        self.assertEqual(reader.sponsors("test-id"), [])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            reader.owners("test-id")

    def test_failed_batch_does_not_erase_other_batches_or_report_empty_owners(self):
        import httpx
        from app.sources.graph import GraphReader

        def respond(url, *, headers, json):
            if len(json["requests"]) == 20:
                raise httpx.ReadTimeout("Timed out")
            response = Mock(status_code=200)
            response.json.return_value = {"responses": [
                {"id": r["id"], "status": 200, "body": {"value": [{"id": "owner"}]}}
                for r in json["requests"]]}
            return response

        reader = GraphReader(Mock())
        with patch.object(reader, "_headers", return_value={}), patch.object(reader._http, "post", side_effect=respond):
            reader.load_directory(["first", "second", "third", "fourth"])
        with self.assertRaises(httpx.ReadTimeout):
            reader.owners("first")
        self.assertEqual(reader.owners("fourth")[0]["id"], "owner")

    def test_trace_queries_require_component_and_project_scope(self):
        root = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/demo/providers/"
        rid = root + "Microsoft.Insights/components/demo"
        pid = root + "Microsoft.CognitiveServices/accounts/example/projects/test"
        for name in ("agent_activity", "agent_runs", "run_detail", "guardrail_events"):
            query = load_query(name, agent_name="sample", operation_id="trace", insights_id=rid, project_id=pid)
            self.assertIn(f"_ResourceId =~ '{rid}'", query)
            self.assertIn("microsoft.foundry.project.id", query)
            self.assertIn(f"=~ '{pid}'", query)
            if name == "run_detail":
                self.assertIn("tostring(agents[0]) == 'sample'", query)
                self.assertIn("array_length(projects) == 1", query)
            with self.assertRaises(ValueError):
                load_query(name, insights_id=rid)
        with self.assertRaises(ValueError):
            load_query("agent_runs", insights_id=rid, project_id=pid + "' or true")

    def test_scoped_trace_and_reader_projection(self):
        user = User(name="Reader", oid="reader", roles={settings.reader_role})
        base = "/api/agents/service-copilot-orders/versions/3"
        with patch.dict(app.dependency_overrides, {current_user: lambda: user}), TestClient(app) as client:
            trace = client.get(base + "/activity").json()["runs"][2]["OperationId"]
            detail = client.get(f"{base}/runs/{trace}")
            self.assertEqual(detail.status_code, 200)
            self.assertIn("[hidden", detail.text)
            self.assertNotIn("cancelOrder", detail.text)
            self.assertNotIn("Task adherence", detail.text)
            self.assertNotIn("Task adherence", client.get("/api/monitoring").text)
            self.assertEqual(client.get(base + "/runs/unknown").status_code, 404)
            self.assertEqual(client.get(f"/api/agents/other/versions/3/runs/{trace}").status_code, 404)
            self.assertEqual(client.get("/api/agents/other/versions/3/activity").status_code, 404)
            self.assertEqual(client.get(f"/api/runs/{trace}").status_code, 404)

    def test_no_assertion_no_app_identity_fallback(self):
        with patch("app.auth.settings", replace(settings, auth_mode="easyauth")), patch("app.auth.app_credential") as app_cred:
            self.assertIsNone(resolve_user({"x-ms-client-principal": "e30="}))
            with self.assertRaises(PermissionError):
                user_credential(User("reader", "reader"))
            app_cred.assert_not_called()

    def test_private_cli_reader_cannot_approve(self):
        local = replace(settings, demo_mode=False, auth_mode="off")
        with patch("app.auth.settings", local), patch("app.main.settings", local), TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
            self.assertEqual(client.get("/api/me").json()["roles"], [settings.reader_role])
            response = client.post("/api/agents/a/versions/1/approval", json={"status": "Revoked", "reason": "test"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(client.get("/api/me", headers={"host": "public.example"}).status_code, 403)

    def test_evidence_and_export_filter_other_scopes_and_legacy_records(self):
        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / "decisions.jsonl"
        self.enterContext(patch.object(evidence, "_FILE", ledger))
        src = MockSources()
        reader = User("Reader", "reader", {settings.reader_role})
        with patch("app.catalog.get_sources", return_value=src):
            service = CatalogService()
            first = service.set_approval(reader, "invoice-triage", "1", "In_Review", "first note")
            identity = {k: first[k] for k in ("scope", "agent", "version", "identity_object_id", "agent_guid")}
            evidence.record({**identity, "scope": {"mode": "other"}})
            evidence.record({**identity, "version": "unseen"})
            evidence.record({"agent": "legacy"})
            last = service.set_approval(reader, "invoice-triage", "1", "Revoked", "last note")
        records = evidence.read_all()
        endpoints = [
            ("/api/evidence", "records", [last["hash"], first["hash"]]),
            ("/api/evidence/export", "approvals", [first["hash"], last["hash"]]),
        ]
        with patch.dict(app.dependency_overrides, {current_user: lambda: reader}), TestClient(app) as client:
            for intact in (True, False):
                if not intact:
                    records[1]["reason"] = "edited out-of-scope decision"
                for path, key, hashes in endpoints:
                    with self.subTest(path=path, intact=intact), patch.object(evidence, "read_all", return_value=records) as read:
                        result = client.get(path).json()
                        read.assert_called_once_with()
                        self.assertEqual(result["chain_intact"], intact)
                        self.assertEqual([r["hash"] for r in result[key]], hashes)
                        self.assertEqual([r["reason"] for r in result[key]], ["[hidden]", "[hidden]"])

    def test_kql_rejects_unsafe_values(self):
        with self.assertRaises(ValueError):
            load_query("agent_runs", agent_name="x' or 1==1 //", insights_id="", project_id="")

    def test_approval_writes_evidence(self):
        svc = CatalogService()
        user = resolve_user({})
        rec = svc.set_approval(user, "service-copilot-orders", "3", settings.approved_value, "Reviewed new SAP tool")
        self.assertEqual(rec["to_status"], settings.approved_value)
        self.assertTrue(evidence.verify_chain(evidence.read_all()))
        after = svc.find(user, "service-copilot-orders", "3")
        self.assertFalse(any(f["area"] == "Approval" for f in after["findings"]))

    def test_dashboard_revalidates_unversioned_assets(self):
        with TestClient(app) as client:
            for path in ("/", "/app.js", "/styles.css"):
                with self.subTest(path=path):
                    page = client.get(path)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.headers["Cache-Control"], "no-cache")
                    unchanged = client.get(path, headers={"If-None-Match": page.headers["ETag"]})
                    self.assertEqual(unchanged.status_code, 304)
                    self.assertEqual(unchanged.headers["Cache-Control"], "no-cache")

    def test_dashboard_can_submit_configured_approval_value(self):
        custom = replace(settings, approved_value="Accepted")
        for module in ("app.main", "app.catalog", "app.sources.mock"):
            self.enterContext(patch(f"{module}.settings", custom))
        self.enterContext(patch("app.catalog.get_sources", return_value=MockSources()))
        self.enterContext(patch("app.main.catalog", CatalogService()))
        with TestClient(app) as client:
            config = client.get("/api/config").json()
            self.assertEqual(config["approvedValue"], "Accepted")
            self.assertEqual(config["approvalValues"], ["New", "In_Review", "Accepted", "Revoked"])
            self.assertEqual(client.get("/api/agents").json()["summary"]["approved"], 2)
            path = "/api/agents/service-copilot-orders/versions/3"
            for status, expected in [("TrustHub_Approved", 400), (config["approvedValue"], 200), ("Revoked", 200)]:
                response = client.post(path + "/approval", json={"status": status, "reason": "review"})
                self.assertEqual(response.status_code, expected, response.text)
                if expected == 200:
                    self.assertEqual(response.json()["to_status"], status)
                    self.assertEqual(client.get(path).json()["approval"]["matches_version"], status == "Accepted")

    def test_approved_value_cannot_be_empty_or_a_nonapproved_status(self):
        for value in ("", "New", "in_review", "Revoked"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "APPROVED_VALUE"):
                replace(settings, approved_value=value)


class ProjectDiscoveryTests(unittest.TestCase):
    def test_configured_override_never_supplies_another_projects_workspace(self):
        from azure.monitor.query import LogsQueryStatus

        root = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/demo/providers/"
        component = root + "Microsoft.Insights/components/other"
        pid = root + "Microsoft.CognitiveServices/accounts/example/projects/other"
        configured = replace(settings, foundry_project_endpoint="https://example/api/projects/default",
                             app_insights_resource_id="manual", log_analytics_workspace_id="manual-workspace")
        self.enterContext(patch("app.config.settings", configured))
        self.enterContext(patch.object(monitor, "settings", configured))
        connection = self.enterContext(patch.object(foundry, "insights_component", return_value=component))
        self.enterContext(patch.object(azure_rm, "linked_workspace", return_value="other-workspace"))
        credential = Mock()
        default = Project("default", "default", configured.foundry_project_endpoint)
        self.assertEqual(monitor.discover(credential, default).workspace_id, "manual-workspace")
        connection.assert_not_called()
        other = Project(pid, "other", "https://example/api/projects/other")
        target = monitor.discover(credential, other)
        with patch("azure.monitor.query.LogsQueryClient") as factory:
            query = factory.return_value.__enter__.return_value.query_workspace
            query.return_value = Mock(status=LogsQueryStatus.SUCCESS, tables=[])
            self.assertEqual(monitor.run_kql(credential, "agent_activity", target), [])
            self.assertEqual(query.call_args.args[0], "other-workspace")
            self.assertIn(component, query.call_args.args[1])
            self.assertIn(pid, query.call_args.args[1])

    def test_telemetry_discovery_deduplicates_connections_and_rejects_ambiguity(self):
        project = Project("second", "second", "https://second/api/projects/test")
        factory = self.enterContext(patch("azure.ai.projects.AIProjectClient"))
        connections = factory.return_value.__enter__.return_value.connections.list
        connections.return_value = [Mock(metadata={"ResourceId": name}) for name in ("Shared", "shared")]
        with patch.object(azure_rm, "linked_workspace", return_value="workspace") as resolve:
            credential = Mock()
            self.assertEqual(monitor.discover(credential, project), monitor.Telemetry("second", "shared", "workspace"))
            resolve.assert_called_once_with(credential, "shared")
            connections.return_value.append(Mock(metadata={"ResourceId": "other"}))
            with self.assertRaises(ValueError):
                monitor.discover(credential, project)

    def test_telemetry_mapping_reused_only_within_viewer_and_project_until_refresh(self):
        svc = CatalogService()
        self.enterContext(patch("app.sources.live.user_credential", side_effect=lambda u: u.oid))
        self.enterContext(patch("app.sources.live.app_credential"))
        self.enterContext(patch("app.sources.live.GraphReader"))
        self.enterContext(patch("app.catalog.get_sources", side_effect=LiveSources))
        self.enterContext(patch("app.catalog.build_catalog", side_effect=lambda src: {"agents": src.activity(), "summary": {}}))
        self.enterContext(patch.object(LiveSources, "cost", return_value=None))
        query = self.enterContext(patch.object(monitor, "run_kql", return_value=[]))
        discover = self.enterContext(patch.object(monitor, "discover", side_effect=lambda cred, p: monitor.Telemetry(p.id, "shared", cred)))
        for oid, pid in (("alice", "one"), ("alice", "two"), ("bob", "one"), ("alice", "one")):
            user = User(oid, oid, project=Project(pid, pid, pid))
            svc.monitoring(user)
            self.assertEqual(query.call_args.args, (oid, "guardrail_events", monitor.Telemetry(pid, "shared", oid)))
        self.assertEqual(discover.call_count, 3)
        svc.get(user, refresh=True)
        self.assertEqual(discover.call_count, 4)

    def test_inventory_separates_identical_agents_and_reports_unreadable_projects(self):
        from azure.core.exceptions import HttpResponseError

        projects = [Project(f"/accounts/{a}/projects/test", f"{a}/test", f"https://{a}/api/projects/test")
                    for a in ("one", "two", "denied")]
        viewer = User("Reader", "reader", {settings.reader_role})
        self.enterContext(patch.dict(app.dependency_overrides, {current_user: lambda: viewer}))
        self.enterContext(patch("app.main.visible_projects", return_value=projects))
        self.enterContext(patch("app.main.catalog", CatalogService()))

        def sources(user):
            if user.project == projects[2]:
                error = HttpResponseError(message="Access denied")
                error.status_code = 403
                raise error
            src = MockSources()
            src.project = user.project
            return src

        with patch("app.catalog.get_sources", side_effect=sources) as factory, TestClient(app) as client:
            result = client.get("/api/inventory").json()
            self.assertEqual(result["projects"][2]["error"], "HTTP 403")
            self.assertIsNone(result["projects"][2]["versions"])
            rows = result["agents"]
            self.assertEqual(len({a["key"] for a in rows}), len(rows))
            for p in projects[:2]:
                scoped = client.get("/api/agents", params={"project": p.id}).json()
                self.assertTrue(scoped["agents"])
                self.assertEqual(scoped["agents"], [a for a in rows if a["project_id"] == p.id])
            self.assertEqual(client.get("/api/agents", params={"project": "unknown"}).status_code, 404)
            self.assertEqual(factory.call_count, 3)

    def test_selected_project_isolates_evidence_and_telemetry(self):
        one, two = [Project(f"/accounts/{a}/projects/test", f"{a}/test", f"https://{a}/api/projects/test")
                    for a in ("one", "two")]
        reader = User("Reader", "reader", {settings.reader_role, settings.approver_role})
        self.enterContext(patch.dict(app.dependency_overrides, {current_user: lambda: reader}))
        self.enterContext(patch("app.main.visible_projects", return_value=[one, two]))
        self.enterContext(patch("app.main.catalog", CatalogService()))
        self.enterContext(patch("app.catalog.settings", replace(settings, demo_mode=False)))
        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / "decisions.jsonl"
        self.enterContext(patch.object(evidence, "_FILE", ledger))
        with patch("app.catalog.get_sources", return_value=MockSources()), TestClient(app) as client:
            response = client.post("/api/agents/invoice-triage/versions/1/approval", params={"project": one.id},
                                   json={"status": "In_Review", "reason": "testing"})
            self.assertEqual(response.json()["scope"]["project_endpoint"], one.endpoint)
            self.assertEqual(client.get("/api/evidence/export", params={"project": two.id}).json()["approvals"], [])
            self.assertEqual(len(client.get("/api/evidence", params={"project": one.id}).json()["records"]), 1)
        with patch("app.sources.live.user_credential"), patch("app.sources.live.GraphReader"), \
                patch("app.sources.live.app_credential"), patch.object(foundry, "insights_component", return_value=None), \
                patch("app.sources.live.monitor.run_kql") as query:
            src = LiveSources(replace(reader, project=two))
            self.assertIsNone(src.activity())
            self.assertEqual(src.status["telemetry"]["state"], "off")
            query.assert_not_called()
            self.assertEqual(src.account_id, "/accounts/two")

    def test_projects_use_viewer_scope_and_follow_pages_without_configured_endpoint(self):
        viewer = User("Reader", "reader", {settings.reader_role})
        local = replace(settings, demo_mode=False, foundry_project_endpoint="")
        self.enterContext(patch("app.main.settings", local))
        self.enterContext(patch.dict(app.dependency_overrides, {current_user: lambda: viewer}))
        credential = self.enterContext(patch("app.main.user_credential"))
        factory = self.enterContext(patch("azure.mgmt.resourcegraph.ResourceGraphClient"))
        graph = factory.return_value.__enter__.return_value
        projects = [{"id": "/subscriptions/a/projects/test"}, {"id": "/subscriptions/b/projects/test"}]
        graph.resources.side_effect = [
            Mock(data=projects[:1], skip_token="more"), Mock(data=projects[1:], skip_token=None),
        ]
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/projects").json(), projects)
        credential.assert_called_once_with(viewer)
        factory.assert_called_once_with(credential.return_value)
        request = graph.resources.call_args.args[0]
        self.assertIsNone(request.subscriptions)
        self.assertEqual(request.options.skip_token, "more")

    def test_incomplete_discovery_is_not_a_successful_inventory(self):
        with patch("azure.mgmt.resourcegraph.ResourceGraphClient") as factory:
            graph = factory.return_value.__enter__.return_value
            graph.resources.return_value = Mock(data=[], skip_token=None, result_truncated="true")
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                azure_rm.foundry_projects(Mock())


class AgentRoleAssignmentTests(unittest.TestCase):
    def test_scoped_role_resolution_preserves_unreadable_assignments(self):
        from azure.core.exceptions import HttpResponseError

        src = MockSources()
        agent = src.agent_versions()[2][0]
        pid = agent["instance_identity"]["principal_id"]
        scope = "/subscriptions/sub/resourceGroups/rg"
        role_id = "00000000-0000-0000-0000-000000000001"
        ref = f"/providers/Microsoft.Authorization/roleDefinitions/{role_id}"
        assignment = {"principalId": pid, "roleDefinitionId": ref, "scope": scope}
        other_scope = scope + "/providers/Microsoft.CognitiveServices/accounts/other"
        self.enterContext(patch.object(azure_rm, "settings", replace(settings, subscription_ids=("sub",))))
        graph = self.enterContext(patch("azure.mgmt.resourcegraph.ResourceGraphClient")).return_value.__enter__.return_value
        arm = self.enterContext(patch("azure.mgmt.authorization.AuthorizationManagementClient")).return_value.__enter__.return_value
        for code in (403, 404):
            with self.subTest(status=code):
                graph.resources.side_effect = [
                    Mock(data=[assignment], skip_token="next"),
                    Mock(data=[{**assignment, "principalId": "other"},
                               {**assignment, "scope": other_scope}], skip_token=None),
                ]
                error = HttpResponseError(message="Role unavailable")
                error.status_code = code
                arm.role_definitions.get.reset_mock()
                arm.role_definitions.get.side_effect = [Mock(role_name="Contributor"), error]
                grants = azure_rm.azure_role_assignments(Mock(), [pid, "other"])
                self.assertEqual(graph.resources.call_args.args[0].subscriptions, ["sub"])
                self.assertEqual([call.args for call in arm.role_definitions.get.call_args_list],
                                 [(scope, role_id), (other_scope, role_id)])
                self.assertEqual(grants[pid][0]["role"], "Contributor")
                self.assertEqual(grants["other"], [grants[pid][0]])
                self.assertEqual(grants[pid][1], {"role": None, "scope": other_scope,
                                                  "role_definition_id": role_id, "privileged": None})
                with patch.object(src, "azure_roles", return_value=grants):
                    entry = by(build_catalog(src), agent["name"], "1")
                permissions = [(f["severity"], f["text"]) for f in entry["findings"] if f["area"] == "Permissions"]
                self.assertIn(("high", f"Privileged Azure role 'Contributor' on {scope}"), permissions)
                self.assertIn(("info", f"Azure role name unavailable on {other_scope}; privilege not assessed"), permissions)


class GuardrailPolicyTests(unittest.TestCase):
    subscription = "00000000-0000-0000-0000-000000000001"
    policy_id = (f"/Subscriptions/{subscription}/ResourceGroups/DemoRG/providers/"
                 "microsoft.CognitiveServices/Accounts/DemoAccount/RaiPolicies/DemoPolicy")

    @patch("azure.mgmt.cognitiveservices.CognitiveServicesManagementClient")
    def test_guardrail_lookup_preserves_resource_names(self, client):
        credential = Mock()
        get = client.return_value.rai_policies.get
        get.return_value.properties.content_filters = []
        result = azure_rm.check_rai_policy(credential, True, self.policy_id)
        client.assert_called_once_with(credential, self.subscription)
        get.assert_called_once_with("DemoRG", "DemoAccount", "DemoPolicy")
        self.assertEqual((result["state"], result["label"]), ("ok", "DemoPolicy"))

    @patch("azure.mgmt.cognitiveservices.CognitiveServicesManagementClient")
    def test_invalid_guardrail_does_not_query_arm(self, client):
        for ref in ("DemoPolicy", self.policy_id.replace("microsoft.CognitiveServices", "Microsoft.Other"),
                    self.policy_id + "/rules/child", self.policy_id + "/extra"):
            with self.subTest(ref=ref):
                result = azure_rm.check_rai_policy(Mock(), True, ref)
                self.assertEqual((result["state"], result["policy"]), ("invalid", ref))
        client.assert_not_called()

    @patch("azure.mgmt.cognitiveservices.CognitiveServicesManagementClient")
    def test_guardrail_not_found_is_distinct_from_access_denied(self, client):
        from azure.core.exceptions import HttpResponseError, ResourceNotFoundError

        get = client.return_value.rai_policies.get
        get.side_effect = ResourceNotFoundError("Not found")
        self.assertEqual(azure_rm.check_rai_policy(Mock(), True, self.policy_id)["state"], "missing")
        get.side_effect = HttpResponseError("Forbidden")
        with self.assertRaises(HttpResponseError):
            azure_rm.check_rai_policy(Mock(), True, self.policy_id)


class BilledCostTests(unittest.TestCase):
    scope = "/subscriptions/00000000-0000-0000-0000-000000000001"
    account = scope + "/resourceGroups/demo/providers/Microsoft.CognitiveServices/accounts/foundry"
    next_link = f"https://management.azure.com{scope}/providers/Microsoft.CostManagement/Query?api-version=2021-10-01&$skiptoken=A%2BB%2F%3D"

    def setUp(self):
        from azure.core.credentials import AccessToken, TokenCredential

        self.credential = Mock(spec=TokenCredential)
        self.credential.get_token.return_value = AccessToken("test-token", 4_000_000_000)
        self.enterContext(patch.object(azure_rm, "settings", replace(
            settings, cost_scope=self.scope, foundry_account_resource_id=self.account, lookback="7d",
            foundry_project_endpoint="https://foundry.example/api/projects/billing-project/", project_label="display-only")))
        self.send = self.enterContext(patch("requests.sessions.Session.send", autospec=True))

    @staticmethod
    def page(rows=None, next_link=None, *, tags=False):
        from requests import Response

        response = Response()
        response.status_code = 204 if rows is None else 200
        columns = [{"name": "Cost", "type": "Number"}, {"name": "Currency", "type": "String"}]
        columns.extend({"name": name, "type": "String"} for name in (
            ("TagKey", "TagValue") if tags else ("MeterSubCategory", "ResourceId")))
        response.headers["Content-Type"] = "application/json"
        response.raw = BytesIO(b"" if rows is None else json.dumps(
            {"properties": {"columns": columns, "rows": rows, "nextLink": next_link}}).encode())
        return response

    def test_scoped_cost_across_pages(self):
        self.send.side_effect = [
            self.page([[2.5, "USD", "Input", self.account.upper()]], self.next_link),
            self.page([[99, "USD", "Other", self.account + "-other"], [3, "USD", "Output", self.account]]),
        ]
        self.assertEqual(azure_rm.actual_cost(self.credential), [
            {"resource": self.account.upper(), "meter": "Input", "cost": 2.5, "currency": "USD"},
            {"resource": self.account, "meter": "Output", "cost": 3, "currency": "USD"},
        ])
        first, second = [call.args[1] for call in self.send.call_args_list]
        self.assertEqual((first.method, second.method, second.url), ("POST", "POST", self.next_link))
        self.assertEqual(first.body, second.body)
        query = json.loads(first.body)
        self.assertEqual((query["type"], query["timeframe"]), ("ActualCost", "MonthToDate"))
        self.assertEqual(query["dataset"]["filter"]["dimensions"], {"name": "ResourceId", "operator": "In", "values": [self.account]})

    def test_empty_cost(self):
        for rows in ([], None):
            with self.subTest(rows=rows):
                self.send.return_value = self.page(rows)
                self.assertEqual(azure_rm.actual_cost(self.credential), [])

    def test_agent_query_uses_project_tag_and_utc_billing_dates(self):
        self.send.side_effect = [
            self.page([[0.0653, "EUR", "agent.name", "a"], [123, "EUR", None, None]], self.next_link, tags=True),
            self.page([[0, "USD", "agent.name", "b"]], tags=True),
        ]
        with patch.object(azure_rm, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 2, 1, tzinfo=timezone.utc)
            self.assertEqual(azure_rm.agent_costs(self.credential), {"a": {"EUR": 0.0653}, "b": {"USD": 0}})
        first, second = [call.args[1] for call in self.send.call_args_list]
        self.assertEqual(first.body, second.body)
        query = json.loads(first.body)
        self.assertEqual((query["type"], query["timeframe"]), ("ActualCost", "Custom"))
        self.assertEqual(query["timePeriod"], {"from": "2026-11-26T00:00:00Z", "to": "2026-12-02T23:59:59Z"})
        self.assertEqual(query["dataset"]["grouping"], [{"type": "TagKey", "name": "agent.name"}])
        self.assertEqual(query["dataset"]["filter"]["and"], [
            {"dimensions": {"name": "ResourceId", "operator": "In", "values": [self.account]}},
            {"tags": {"name": "project", "operator": "In", "values": ["billing-project"]}},
        ])

    def test_repeated_continuation_does_not_return_partial_cost(self):
        self.send.side_effect = [self.page([[2, "USD", "Input", self.account]], self.next_link), self.page([], self.next_link)]
        with self.assertRaisesRegex(ValueError, "Repeated Cost Management continuation"):
            azure_rm.actual_cost(self.credential)

    def test_cost_continuation_cannot_change_scope(self):
        self.send.return_value = self.page([], self.next_link.replace(self.scope, self.scope + "/resourceGroups/other"))
        with self.assertRaisesRegex(ValueError, "Unexpected Cost Management continuation"):
            azure_rm.actual_cost(self.credential)
        self.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
