# Genix Agent Trust Hub – demo

A minimal control plane for Foundry agents: **who the agent is, who owns it, what it can reach, which guardrail protects it, whether it is approved, what it did and what it cost.**

It is a small aggregation service (Python, FastAPI) that reads native Microsoft APIs and a single-page dashboard served by the same app. By default it **scans your Foundry project**: set `FOUNDRY_PROJECT_ENDPOINT`, sign in with `az login`, and every agent and version appears. Other sources (Graph, RBAC, guardrail check, telemetry, cost, Agent 365) are optional and are added as you configure them. `DEMO_MODE=true` switches to built-in sample data.

> Status: multi-project Foundry demo. Several sources are preview or `/beta` (see *Limits*). Not for production use as is.

---

## What each screen shows

| Screen | Trust Hub area | Where the data comes from |
|---|---|---|
| Overview | Findings across all areas, KPIs | Computed by the catalog from all sources |
| Agents → list | Inventory, versions, approval, guardrail | Foundry Agents API (`agents.list`, `agents.list_versions`) |
| Agent → Identity | Agent identity, blueprint | Foundry agent/version `instance_identity` + Graph v1.0 service principal |
| Agent → Ownership | Accountable sponsor, identity owners, creator | Graph agent identity **sponsors** and **owners**; Foundry `created_by` is not an operational owner |
| Agent → Tools and access | Configured tools vs observed grants | Foundry definition `tools`; Graph `appRoleAssignments` and `oauth2PermissionGrants`; Azure Resource Graph `authorizationresources` |
| Agent → Guardrails | Agent policy and filters, plus the model deployment's policy | Foundry `rai_config.rai_policy_name` + ARM `raiPolicies` and `deployments` (Cognitive Services management SDK) |
| Agent → Approval | Admission per version | Entra custom security attributes `AgentAttributes/AgentApprovalStatus` and `AgentApprovedVersion` |
| Agent → Activity | Runs, token requests, identity changes | Application Insights (Foundry tracing / OpenTelemetry), Entra sign-in and audit logs in Log Analytics |
| Run detail | Explainability: each step and why it was blocked | Trace spans by trace ID (`OperationId`), `detailed_explanation` on blocked steps |
| Monitoring | Usage, billed model cost per agent, month-to-date account cost, guardrail interventions | KQL over Application Insights; Cost Management Query API |
| Evidence | Approval decisions, export | Hash-chained evidence log + catalog snapshot |
| Agents → Agent 365 badge | Registry status (optional) | Graph `/copilot/admin/catalog/packages` (needs Agent 365 licence and activation) |

## Project layout

```
backend/
  app/
    main.py            API routes and dashboard hosting
    auth.py            sign-in modes, app roles, on-behalf-of credential
    catalog.py         joins all sources into the agent catalog and computes findings
    evidence.py        hash-chained approval log
    config.py          settings from environment / .env
    sources/
      foundry.py       reads SDK agent/version pairs; the catalog builds dashboard rows directly
      graph.py         Entra agent identities, sponsors, owners, permissions, approval attributes, Agent 365 catalog
      azure_rm.py      Resource Graph projects and role assignments, guardrail policy check, Cost Management
      monitor.py       KQL runner (azure-monitor-query)
      live.py          live implementation of the source interface
      mock.py          sample data with the same shapes
  queries/             KQL used by the service (edit freely)
  tests/               catalog tests on sample data
dashboard/             index.html, app.js, styles.css (no build step)
```

## Start and test with your Foundry project

These are Bash commands for a **private, single-user workstation or dev container**. Start in the repository root. No app registration, Graph consent, approval write permission, or npm build is needed for the local inventory demo.

1. **Prepare the environment.** In VS Code, **Dev Containers: Reopen in Container** installs Python 3.12, Azure CLI and the Python requirements (the configured package feed must be reachable). Alternatively, use Python 3.12 and Azure CLI locally:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   python -m pip install -r backend/requirements.txt
   ```

2. **Verify the offline baseline.** Create the settings file **only if missing**; do not overwrite existing project settings. Then enter `backend` for all remaining terminal commands:

   ```bash
   test -f .env || cp .env.example .env
   cd backend
   python -m pytest -q
   DEMO_MODE=true AUTH_MODE=off python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

   Open <http://127.0.0.1:8000>. Expect **Sample data**, **4 agents**, **5 versions**, and **2 approved latest versions** before you change any approvals. Open `service-copilot-orders`: v2 is approved, v3 is not. Try a recent run. Stop the sample server with **Ctrl+C**. Sample approvals are in memory; their evidence is written to the configured local file.

3. **Sign in to the correct tenant from the same terminal/container.** Your account needs Foundry project data-plane access (e.g. **Foundry User**, formerly **Azure AI User**). A subscription Reader role alone is not sufficient.

   ```bash
   az login --tenant <your-tenant-id> --use-device-code
   az account set --subscription <your-subscription-id>
   az account show --query '{tenant:tenantId,subscription:id}' -o table
   ```

4. **Discover projects and configure live inventory.** From `backend/`, run `AUTH_MODE=off python -m app.scan --projects` to list Foundry projects visible to your Azure CLI identity. This reads Azure Resource Graph, not agents. Copy the desired `endpoint` from the JSON output or the project's home page in Foundry. Edit the repository-root `.env`:

   ```dotenv
   DEMO_MODE=false
   AUTH_MODE=off
   AZURE_TENANT_ID=<your-tenant-id>
   FOUNDRY_PROJECT_ENDPOINT=https://<account>.services.ai.azure.com/api/projects/<project>
   TENANT_LABEL=<display-label-for-your-tenant>
   PROJECT_LABEL=<your-project-name>
   GRAPH_ENABLED=false
   AGENT365_ENABLED=false
   ```

   If you already have a `.env`, setup does not update it from `.env.example`. Add `GRAPH_ENABLED=false` if the line is missing; the backend otherwise defaults to enabling Graph. Leave telemetry, subscription scans and costs unset for this first pass. Do not put an access token in the file. The local live reader uses **AzureCliCredential**; it has no Approver or ContentReader app role. Environment variables exported in your shell take precedence over `.env`.

   In live mode, readers can also open `GET /api/projects`. Discovery uses the viewer's Azure access across subscriptions, independently of `AZURE_SUBSCRIPTION_IDS` (role assignments) and `GRAPH_ENABLED` (Microsoft Graph). Seeing a project does not guarantee access to its agents.

   **Project selector:** the dashboard opens the configured project by default. Choose **All projects** (`GET /api/inventory`) to scan discovered projects, or choose an account/project to scan just that project. With no configured endpoint the dashboard starts on **All projects**. Unreadable projects show an error rather than zero versions. Select a row to open the agent in its own project. Monitoring, approvals and evidence are project-specific. **Refresh data** rescans the current selection. The CLI agent scan still uses the configured endpoint.

   Each project uses its own [telemetry mapping](#live-telemetry-settings). Discovered projects use their own parent account for deployment policies and billing filters. `COST_SCOPE` and `AZURE_SUBSCRIPTION_IDS` remain explicit limits on billing and role-assignment queries.

5. **Scan, then start the live dashboard:**

   ```bash
   python -m app.scan
   python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

   The scan should print the expected project and `foundry: ok` (shown as `ok  Foundry agents and versions`) plus the version count. Zero is valid for an empty project. Use `python -m app.scan --raw` **only in a private terminal** if diagnosing response fields: it can print instructions and tool configuration. Restart the server after changing `.env`.

   **Measure a fresh scan:** click **Refresh data** and check **Overview → Data sources**. The last scan duration measures the server-side catalog build, not browser rendering. Cached views keep that measurement. The Graph row reports reads, batches and elapsed time on success. For per-source timings run `python -m app.scan` from `backend/` without `--raw`. The `foundry` time includes listing agents and reading their versions in up to four parallel groups. Source times overlap, so don't add them. Graph includes approval reads; the separate approval time covers local processing. Compare scans with the same source statuses and version counts.

6. **Verify against Foundry.** Open <http://127.0.0.1:8000> directly or through private localhost port forwarding. The sample badge must be gone and the user should be **Local CLI reader**. In **Agents**, compare one known agent's name, versions, model and tools with Foundry. In a second terminal:

   ```bash
   curl -fsS http://127.0.0.1:8000/api/me
   curl -fsS http://127.0.0.1:8000/api/agents | python -c 'import json,sys; c=json.load(sys.stdin); print(c["summary"]); print(*c["sources"], sep="\n")'
   ```

   Expect only `TrustHub.Reader`, no approval buttons, and unknown/unavailable values for unread sources. `AUTH_MODE=off` is **not authentication**: do not use it on a shared host, publish the port, or put it behind a reverse proxy. For other users use authenticated hosting below.

### Enable and test optional sources one at a time

| Area | Configuration | Acceptance check |
|---|---|---|
| Ownership, grants, approval reads | `GRAPH_ENABLED=true` plus authorized Graph access (permissions below). Azure CLI sign-in does not automatically grant directory permissions. | Refresh and compare one sponsor and grant with Entra. A denied read should show `error`/unknown, not “no sponsor.” |
| Traces and runs | Connect Application Insights in Foundry and grant the viewer [telemetry read access](#live-telemetry-settings). | Generate a harmless test run in Foundry, verify it in the native Traces view, then Refresh and open **Activity → Recent runs**. Compare the trace ID. Usage and recent runs cover **all versions of the agent**. Keep content recording off. Entra sign-in/audit tabs also require those diagnostic logs in the workspace. |
| Agent identity's Azure grants | `AZURE_SUBSCRIPTION_IDS` for assignment discovery; the viewer needs role-assignment and role-definition read access at the relevant scopes. | Under **Permissions of the agent identity**, compare the agent's Entra object ID, role name and scope with **Access control (IAM) → Role assignments**. Do not look up the tool or toolbox name. |
| Costs | `COST_SCOPE=/subscriptions/<subscription-id>` and `FOUNDRY_ACCOUNT_RESOURCE_ID` for billing. Use a whole-day `TELEMETRY_LOOKBACK` (e.g. `7d`) for agent costs. No price list or telemetry connection is needed for billing. | In Azure Cost Analysis, select the same UTC dates, filter to the Foundry account and `project` tag, and group by `agent.name`. Fresh charges can take 8–24 hours to appear. |
| Agent 365 | Licensed/activated tenant, `AGENT365_ENABLED=true`, `GRAPH_AGENT365_API_VERSION=v1.0`, and consent for `CopilotPackages.Read.All`. | Compare the package's agent identity ID. “Unmatched” means no ID match, not proof the agent is unregistered. |

After updating the app, reload the browser tab. **Refresh data** reruns the scan but does not reload the dashboard code. If Monitoring still says **Estimated cost (USD)** instead of **Billed model cost**, do a hard reload (`Ctrl+Shift+R` on Windows/Linux, `Cmd+Shift+R` on macOS).

#### Live telemetry settings

**No telemetry settings are required for automatic discovery.** Enable tracing and link Application Insights in each Foundry project. The viewer needs permission to list project connections, read the Application Insights component and linked workspace in Azure Resource Graph, and query the workspace (for example, Log Analytics Reader). No connection string or instrumentation key is needed.

Select a project and check **Overview → Data sources → Traces and logs**. A successful query shows the component name. **Refresh data** rebuilds the mapping and usage summary for the current selection. **All projects** uses each project's own mapping. A workspace or component can be shared: the queries require the selected project's ARM ID in `microsoft.foundry.project.id`, not just a matching agent name.

**Optional override:** only for the project matching `FOUNDRY_PROJECT_ENDPOINT`, set both values in `.env` and restart the backend:

```dotenv
LOG_ANALYTICS_WORKSPACE_ID=<linked-workspace-guid>
APPLICATION_INSIGHTS_RESOURCE_ID=/subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/Microsoft.Insights/components/<component-name>
```

Use the component's **Properties → Resource ID** (not the Application ID) and the linked workspace GUID. Leave both blank to discover the mapping automatically. An incomplete pair triggers discovery, never a mix of manual and discovered IDs. Even with an override, the project ARM ID must be known; the CLI resolves it by matching the configured endpoint in Resource Graph.

No connection shows `off`. An inaccessible or ambiguous mapping or failed query shows `error`; neither prevents agent inventory. A successful query with no matching traces is different from unavailable telemetry. Untagged runs do not count toward project usage.

**Troubleshooting:** For a Foundry 401/403, verify the CLI tenant, endpoint, project-level role and network access (private endpoints require the project network). For empty activity, check the component, lookback, ingestion and project ID attribute against a known trace. Switch to another project sharing the component and confirm that the same trace ID does not appear. For optional-source `error`, inspect the server log and permissions; do not grant tenant-wide write access just to make a tile green.

With `GRAPH_ENABLED=true`, each scan groups directory reads for distinct identities into [Microsoft Graph JSON batches](https://learn.microsoft.com/graph/json-batching) of up to 20. Up to three batches run concurrently per process, while up to four independent catalog source tasks overlap. Each subrequest still counts toward Graph throttling. The scanner retries throttled reads once for waits up to 10 seconds; failed reads remain unavailable, not empty. Approval writes are never batched. Let the first scan finish before refreshing. `KeyboardInterrupt` and `CancelledError` during server shutdown indicate interrupted work, not a Graph permission denial. For an HTTP 500, check the first server exception **before** shutdown.

If **Recent runs** lists a trace but opening it says **Trace telemetry unavailable**, the run list succeeded; check the backend's `telemetry failed` warning for the separate [run-detail query](./backend/queries/run_detail.kql). Missing prompt content alone does not prevent steps from appearing. If the run list has data but the usage summary is empty, click **Refresh**: the summary comes from the cached catalog, while recent runs are queried when the drawer opens.

### Identity and permissions

Create one app registration for the Trust Hub API.

**App roles** (enforced in the API, assign to users or groups):

| Role | Allows |
|---|---|
| `TrustHub.Reader` | View the catalog, monitoring and evidence |
| `TrustHub.Approver` | Change approval status (writes the custom security attribute) |
| `TrustHub.ContentReader` | See prompts, outputs and tool arguments in run detail (hidden otherwise) |

**Microsoft Graph application permissions** (the app's own identity – managed identity in Azure):

| Permission | Used for |
|---|---|
| `AgentIdentity.Read.All` | List agent identities |
| `AgentIdentity.ReadWrite.All` | Read sponsors (listed as least privileged for that call) |
| `Application.Read.All` | Service principal details, owners, app role assignments |
| `Directory.Read.All` | Read delegated grants on a service principal |
| `CustomSecAttributeAssignment.Read.All` | Read approval status |
| `CustomSecAttributeAssignment.ReadWrite.All` | Record approvals (Approve / Revoke buttons) |
| `CopilotPackages.Read.All` | Optional Agent 365 package list and details |

**Azure RBAC for each dashboard user** (reads run on behalf of the signed-in user, so each user sees only what they may see):

| Role | Scope | Used for |
|---|---|---|
| Azure AI User | Foundry project | Agents and versions |
| Reader | Subscriptions in scope | Role assignments (Resource Graph), guardrail policies |
| Log Analytics Reader | Workspace / Application Insights | Traces, sign-ins, audit logs |
| Cost Management Reader | `COST_SCOPE` | Actual cost |

For the implemented on-behalf-of flow, grant the API app delegated permissions to Azure Service Management, Log Analytics API and Foundry (`https://ai.azure.com`), and configure `API_CLIENT_ID`, `API_CLIENT_SECRET` (as a protected host setting), and `AZURE_TENANT_ID`. A missing user token never falls back to the app identity.

### Hosting

Start with the [deployment prerequisites](./ARCHITECTURE.md#deployment-prerequisites) for hosted inventory, then add only the permissions and licenses for features you enable.

Simplest path: **Azure App Service (or Container Apps) with built-in authentication** and `AUTH_MODE=easyauth`.
- Require authentication, token store on, and request the API scope at sign-in (`loginParameters: ["scope=openid profile offline_access api://<API_CLIENT_ID>/user_impersonation"]`) so the user's token reaches the app for on-behalf-of calls.
- Restrict issuer/tenant and audience to your registration. Expose the backend **only** via the trusted Easy Auth ingress; never trust client-supplied identity headers on a directly reachable backend.
- Assign the system managed identity the Graph application permissions above.
- `AUTH_MODE=bearer` is available for API-only callers (token audience = this API, `accessTokenAcceptedVersion` = 2).

## How the catalog is built

- **Key**: `project ARM ID / agent name / version` for discovered projects, or `tenant / project / agent name / version` for the configured fallback and samples. Each entry also carries `agent_guid` and the identity object ID.
- **Identity** is per agent, not per version. Approval is therefore stored as status **plus the approved version**; a newer version shows "not reviewed" until someone approves it. `APPROVED_VALUE` (default `TrustHub_Approved`) is the status used by the dashboard, API, and sample data. If you customize it, configure the same value in Entra and in any Conditional Access policy that checks it. Changing the setting does not rewrite existing decisions.
- **Ownership**: sponsors are accountable; directory owners can manage the identity. `created_by` identifies the creator, not necessarily the operational owner.
- **Guardrails**: the Hub reads the version's agent policy separately from the current model deployment policy. `default` means `rai_config` without a name (Microsoft.DefaultV2); `ok` means a named agent policy was found. Invalid references (`invalid`) and a policy returning 404 (`missing`) remain high severity even with model protection. A failed lookup is `unknown`.
- **Model coverage**: set `FOUNDRY_ACCOUNT_RESOURCE_ID` to the project's parent account and grant the viewer deployment read access. The Hub lists deployments once per catalog build and matches the version's model by deployment name. Without an explicit agent policy, `model` indicates a named deployment policy, `unknown` an unmatched or unreadable deployment, and `none` a matched deployment with no configured policy. Hosted agents without an agent-level policy always report `none` at the agent boundary. Model protection does not cover the entire agent.
- **Shared policies:** Within one viewer's catalog build, versions that reference the same policy ID reuse one check. A denied lookup does not prevent checks of other policies, and results are not shared between viewers.
- **Correlation**: the server checks that the agent/version is visible and that the trace is in that agent's recent run list for the selected project and component. It does not infer a runtime version from the selected catalog row.
- **Cost**: the Cost Management SDK queries on the viewer's behalf. One grouped query per catalog build filters by account and the project name from the selected endpoint, then joins `agent.name` billing tags to visible agents. A `7d` billing window means today (UTC) plus the preceding six dates; telemetry still uses a rolling lookback. The overview sums attributed charges once per agent, separately by currency. A dash is not zero: either there is no attributed row or the billing source is unavailable (see **Data sources**). The separate month-to-date meter report covers the whole account, including untagged charges.
- **Sensitive data**: prompts, outputs and tool arguments are hidden unless the caller has `TrustHub.ContentReader`. Keep content recording off outside demos.

## Limits to keep in mind

- Evidence reads/exports include only scoped decisions for currently visible versions and identities. Older unscoped records remain on disk but are not returned. Free-text reasons and raw trace explanations require ContentReader. Each request reads the log once: the chain indicator checks that full snapshot before filtering or redacting it.
- The Foundry portal fleet and governance views have no public API; this service rebuilds the view from the underlying APIs.
- The approval attribute only takes effect when a Conditional Access policy for agents uses it. Conditional Access is evaluated when a token is issued, does not cover API-key access, and does not stop a run that already holds a token.
- The KQL in `queries/` follows the OpenTelemetry GenAI conventions; check attribute names and the guardrail result codes against real traces after the first test run.
- Logic Apps agent loops do not emit these traces; pass the trace ID through APIM to correlate them.
- Catalog cache is in memory per user and project; use persistent storage and a scheduled refresh beyond the demo. Evidence log is a local file; use immutable storage beyond the demo.
