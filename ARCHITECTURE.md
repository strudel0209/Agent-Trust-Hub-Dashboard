# Genix Agent Trust Hub – architecture and workflow logic

Companion to the [README](./README.md) and [backend API reference](./API.md).

## In one sentence

The Trust Hub reads Microsoft service data, shows observed findings, and can record a version review on an agent identity. The review does not itself enforce version admission; a separately configured Conditional Access policy can act on the identity tag at token issuance.

It does not run agents and does not sit in their request path.

## Architecture

```mermaid
flowchart LR
    U["People<br/>reviewers and approvers"] --> TH["Trust Hub<br/>dashboard + API"]

    TH -->|"agents, versions,<br/>tools, guardrails"| F["Microsoft Foundry"]
    TH -->|"identity, owners,<br/>permissions, approval tag"| E["Microsoft Entra ID"]
    TH -->|"runs, logs, role<br/>assignments, cost"| AZ["Azure Monitor,<br/>Resource Graph,<br/>Cost Management"]
    TH -.->|"optional"| A["Agent 365"]
```

| Source | What the Trust Hub gets from it |
|---|---|
| Microsoft Foundry | Every agent and version: model, tools, guardrail setting, and the agent's Entra identity |
| Microsoft Entra ID | Who the agent is, who is accountable for it, what it is allowed to access, and its approval status |
| Azure Monitor (Log Analytics, Application Insights) | What the agent did: runs, steps, tool calls, tokens, blocked steps, sign-ins |
| Azure Resource Graph | Which Foundry projects the viewer can see and which Azure roles the agent's identity holds |
| Cost Management | Billed model cost attributed to each agent, and month-to-date Foundry account cost by meter |
| Agent 365 (optional) | Whether the agent is listed in the Microsoft 365 agent registry |

Foundry is the only required **data source** for live inventory. Hosting the dashboard for other people also requires authentication. Optional reads distinguish unavailable facts from confirmed empty results.

### How KQL results reach the dashboard

The browser requests JSON, not KQL. In live mode the Python backend selects a query, runs it as the viewer and combines the results with catalog data. The dashboard pulls data on demand; it does not subscribe to a live stream.

```mermaid
flowchart TD
    F["Foundry agents"] -->|OpenTelemetry traces| I["Application Insights"]
    I --> W["Log Analytics workspace"]
    E["Entra ID"] -->|Optional diagnostic export| W
    D["Dashboard: app.js"] -->|HTTP request| A["FastAPI: main.py"]
    A --> C["Catalog: catalog.py"]
    C -->|Request telemetry| L["Live sources: live.py"]
    L -->|Query name and parameters| M["Azure Monitor client: monitor.py"]
    Q["backend/queries/*.kql"] -->|Template| M
    M -->|KQL via query_workspace| W
    W -->|Tables| M
    M -->|Rows| L
    L -->|Telemetry| C
    C -->|Combined results| A
    A -->|JSON| D
```

For example, here is how the dashboard gets **runs and tokens**:

1. [app.js](./dashboard/app.js) requests `GET /api/agents` for one project or `GET /api/inventory` for all visible projects. [main.py](./backend/app/main.py) checks access and calls the catalog service.
2. On a cache miss, [catalog.py](./backend/app/catalog.py) requests activity alongside other project data. [live.py](./backend/app/sources/live.py) selects [agent_activity.kql](./backend/queries/agent_activity.kql).
3. [monitor.py](./backend/app/sources/monitor.py) reads the template, validates and substitutes `{insights_id}`, `{project_id}` and `{lookback}` (`TELEMETRY_LOOKBACK`, default `7d`), then calls `LogsQueryClient.query_workspace()` against the [discovered workspace](#4-explaining-a-run).
4. KQL groups `AppDependencies` spans by `OperationId`, keeps operations attributed to one agent, then aggregates by agent name. The backend converts each table row to a dictionary using the column names as keys.
5. The catalog attaches `usage` by agent name and counts only the latest entry per agent in `summary` to avoid double-counting versions. The browser renders `usage.runs` and adds `usage.inputTokens` and `usage.outputTokens` for the token total.

| Dashboard action | API request | Workspace queries |
|---|---|---|
| Load or refresh the catalog | `/api/agents` or `/api/inventory` | [agent_activity.kql](./backend/queries/agent_activity.kql) per catalog rebuild |
| Open agent activity | Version route ending in `/activity` | [agent_runs.kql](./backend/queries/agent_runs.kql), plus [entra_agent_signins.kql](./backend/queries/entra_agent_signins.kql) and [entra_agent_changes.kql](./backend/queries/entra_agent_changes.kql) when an identity object ID is available |
| Inspect a run | Version route ending in `/runs/{operation_id}` | [agent_runs.kql](./backend/queries/agent_runs.kql) verifies the run before [run_detail.kql](./backend/queries/run_detail.kql) retrieves spans |
| Open Monitoring | `/api/monitoring` | [guardrail_events.kql](./backend/queries/guardrail_events.kql); usage comes from the catalog and cost from Cost Management |

The catalog cache defaults to five minutes per viewer and project (`CACHE_TTL_SECONDS=300`). **Refresh** sends `refresh=true` to bypass it. Activity, run detail and guardrail events are queried on demand even when the catalog is cached. With `DEMO_MODE=true`, [mock.py](./backend/app/sources/mock.py) supplies sample data without running KQL.

## Deployment prerequisites

Choose the deployment you need. **Agent 365, Conditional Access, Graph write permissions, and a monitoring workspace are not prerequisites for a read-only Foundry inventory.**

| Deployment | Minimum prerequisites |
|---|---|
| Offline demo | Python 3.12 and the [Python dependencies](./backend/requirements.txt). Run on private localhost with `DEMO_MODE=true`, `AUTH_MODE=off`. No Azure subscription, tenant, or sign-in required. |
| Private live inventory | The same runtime, Azure CLI signed in to the project tenant, a reachable Foundry project endpoint, and project data-plane read access for the CLI user. Use `DEMO_MODE=false`, `AUTH_MODE=off`, on loopback only. Follow the [local startup and verification steps](./README.md#start-and-test-with-your-foundry-project). |
| Shared live dashboard | Complete the hosted checklist below. Do **not** publish either auth-off mode. Add the feature prerequisites only for the capabilities you intend to use. |

### Hosted inventory checklist

- [ ] **Azure resources and network.** Have an Entra tenant, an Azure subscription and resource group for the host, and one Foundry project with the versioned Agents API. Set `FOUNDRY_PROJECT_ENDPOINT` to the **project** endpoint, not a model endpoint; set `TENANT_LABEL` and `PROJECT_LABEL` to identify the catalog. The host needs HTTPS access to Entra, the project, and each enabled service. For private endpoints, verify routing and private DNS **from the host**.
- [ ] **Runtime and hosting.** Provision an HTTPS host such as Azure App Service. Deploy Python 3.12, the Python dependencies, the backend (including its queries), and the sibling dashboard directory. Start `uvicorn app.main:app` from `backend` on the host's listening interface and port. The dashboard needs no Node build or database. Set `DEMO_MODE=false`; for inventory only, explicitly set `GRAPH_ENABLED=false` and `AGENT365_ENABLED=false`.
- [ ] **Entra sign-in.** Register the Trust Hub API, expose `api://<API_CLIENT_ID>/user_impersonation`, and register the host's sign-in callback. For the browser dashboard, configure `AUTH_MODE=easyauth`, require sign-in, restrict the tenant and token audience, enable the token store, and request the API scope. Only the trusted authentication layer may reach the backend. For API-only callers, `AUTH_MODE=bearer` instead requires a v2 user access token for this API. See [hosting settings](./README.md#hosting).
- [ ] **Delegated access to Foundry.** Configure `AZURE_TENANT_ID`, `API_CLIENT_ID`, and a protected `API_CLIENT_SECRET` for the implemented on-behalf-of flow. Obtain consent for the API's delegated access to Foundry (`https://ai.azure.com`); add Azure Service Management or Log Analytics delegated access for features that use them. Each viewer also needs Foundry project data-plane access, for example **Foundry User** (formerly Azure AI User). Subscription Reader alone is insufficient.
- [ ] **Trust Hub access.** Define the [three app roles](./README.md#identity-and-permissions) on the API registration. In the enterprise application assign `TrustHub.Reader` to viewers; add `TrustHub.Approver` or `TrustHub.ContentReader` only for people who need those capabilities. Direct user assignments work; [group-based assignment requires Entra ID P1 or P2](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/assign-user-or-group-access-portal). App roles do not grant Azure permissions.
- [ ] **Setup authority.** Arrange for someone authorized to provision the host, someone able to assign Azure RBAC at the relevant scopes, and an Entra app owner or administrator able to configure sign-in and assignments. Arrange tenant admin consent where required. These are **setup** responsibilities, not roles to give dashboard users.

### Additional prerequisites by feature

| To enable | What must exist or be granted |
|---|---|
| Identity, ownership and permission details | Foundry must report the agent's Entra identity ID. Set `GRAPH_ENABLED=true`, enable the host's system-assigned managed identity, and have an authorized Entra admin grant **that identity**, not each viewer, the [Graph application permissions for the reads you need](./README.md#identity-and-permissions). Review the broad `AgentIdentity.ReadWrite.All` permission separately: Microsoft lists it for the [app-only sponsor lookup](https://learn.microsoft.com/en-us/graph/api/agentidentity-list-sponsors?view=graph-rest-1.0); inventory does not need it. |
| Approval recording and evidence | In addition to Graph access, an **Attribute Definition Administrator** defines `AgentAttributes/AgentApprovalStatus` (multi-valued string; allow `New`, `In_Review`, `TrustHub_Approved`, `Revoked`) and `AgentApprovedVersion` (single string in the same set). Grant the backend `CustomSecAttributeAssignment.Read.All` for approval reads or `CustomSecAttributeAssignment.ReadWrite.All` for writes. The human reviewer needs the Hub approver role, not an Entra admin role. Set `EVIDENCE_FILE` to a writable path on persistent storage that survives a host restart. The demo's local hash chain is not an immutable or multi-writer audit store. |
| Azure role assignments and guardrail validation | For role scans, set `AZURE_SUBSCRIPTION_IDS` and give the **viewer** Reader or equivalent role-assignment read access at the scanned scopes. For guardrails, the viewer needs read access to named policies and to model deployments on the project's parent `FOUNDRY_ACCOUNT_RESOURCE_ID`. These reads use Azure Resource Manager on the viewer's behalf. |
| Runs, traces and guardrail events | Enable Foundry tracing and connect Application Insights. Grant viewers connection metadata access, read access to the component and linked workspace, and log query access (for example Log Analytics Reader). Both the workspace and component may be shared. See [automatic discovery and optional overrides](./README.md#live-telemetry-settings). Content recording is not required for metadata and should remain off unless explicitly authorized. |
| Agent sign-ins and directory changes | In addition to the telemetry setup, have a tenant admin with the [diagnostic settings permissions](https://learn.microsoft.com/en-us/entra/identity/monitoring-health/howto-configure-diagnostic-settings) export service-principal sign-ins and directory audit logs into that workspace. The queries expect `AADServicePrincipalSignInLogs` and `AuditLogs`. |
| Cost | Set `COST_SCOPE=/subscriptions/<subscription-id>` and `FOUNDRY_ACCOUNT_RESOURCE_ID` for the configured fallback; the viewer needs Cost Management Reader or equivalent at the query scope. Agent charges use the project name from the selected endpoint, not the display label. No model prices or telemetry access are required. |
| Agent 365 registry badge | A licensed, activated Agent 365 tenant with access to the [package catalog API](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/api/admin-settings/package/copilotpackages-list). Set `AGENT365_ENABLED=true`, use `GRAPH_AGENT365_API_VERSION=v1.0`, and grant `CopilotPackages.Read.All` to the backend identity. |

### Conditional Access: only if approval must block access

- **License:** For this tag-based policy, Microsoft lists **Microsoft 365 E7**, or **Microsoft Agent 365 plus Entra ID P1 or Microsoft 365 E3**. Risk-based agent policies require P2/E5-level coverage instead of P1/E3 with Agent 365. Agent 365 is licensed **per person, not per agent**: for autonomous agents this includes the responsible owner, sponsor, or manager; for delegated access it includes users who delegate to the agent. See [policy prerequisites](https://learn.microsoft.com/en-us/entra/identity/conditional-access/policy-autonomous-agents#prerequisites) and [Microsoft's licensing FAQ](https://www.microsoft.com/licensing/faqs/122).
- **People:** A **Conditional Access Administrator** configures the policy and needs access to read the attribute definition (for example **Attribute Definition Reader**). **Attribute Assignment Administrator** is for someone manually assigning tags in Entra; it is not required for a reviewer using the Hub. See [attribute roles](https://learn.microsoft.com/en-us/entra/identity/conditional-access/concept-filter-for-applications#assign-roles).
- **Agent and policy:** The agent must request a token for the protected resource using its **own registered Entra agent identity**. Target the intended agents and resources with a **Block** policy; exclude identities whose `AgentApprovalStatus` contains `TrustHub_Approved`. Test approved, untagged and revoked identities in **Report-only**, review sign-in results, then switch the policy **On**. Approval exempts the agent from this block; it does not grant resource access. API keys and calls made on behalf of a human are not covered by this agent-identity policy.

**Before sharing the URL:** verify that unauthenticated callers cannot read the catalog, a Reader can see the expected project but cannot approve, and each enabled source returns real data or an explicit source status. If enabling approvals, verify a test decision in Entra and confirm its evidence survives a host restart. This is a demo deployment, not a production audit or admission system.

## How Entra ID is used

Entra ID plays three separate roles. Keeping them apart makes the rest easy to follow.

| Role | What it means | Where it appears |
|---|---|---|
| **1. Lets people into the Trust Hub** | Users sign in; their app role decides what they may do (view, approve, see prompt content) | Sign-in, section 1 |
| **2. Describes each agent** | Every Foundry agent has its own Entra identity, with sponsors (accountable people), owners and permissions | Catalog, section 2 |
| **3. Lets agents run, or blocks them** | An approval tag on the agent's identity, checked by a Conditional Access policy whenever the agent asks for a token | Approval, section 3 |

## Workflow logic

### 1. People signing in to the Trust Hub

```mermaid
flowchart LR
    U["User"] -->|"1. signs in"| E["Entra ID"]
    E -->|"2. token with the<br/>user's app roles"| TH["Trust Hub"]
    TH -->|"3. reads Azure data<br/>as that user"| AZ["Foundry and Azure"]
```

1. The user signs in with Entra ID and gets a token, issued for the Trust Hub only.
2. The Trust Hub checks the token is genuine and meant for it, then reads the user's **app role**:

   | App role | Allows |
   |---|---|
   | `TrustHub.Reader` | View agents, monitoring and evidence |
   | `TrustHub.Approver` | Approve or revoke agents |
   | `TrustHub.ContentReader` | See prompts, outputs and tool arguments of runs |

3. The Trust Hub reads Foundry and Azure **as that user**, so each person sees only what their own Azure access allows.

Hosted reads require a user assertion; a missing assertion cannot switch the reader to the application identity. Private local live mode (`AUTH_MODE=off`) uses Azure CLI on loopback and grants Reader only. Offline fixtures grant all three demo roles. Never expose auth-off mode to other users.

### 2. Building the agent catalog

```mermaid
flowchart LR
    F["Foundry:<br/>agents and versions"] --> J["One entry<br/>per agent version"]
    E["Entra ID:<br/>identity, owners,<br/>permissions, approval"] --> J
    AZ["Azure:<br/>roles, runs, cost"] --> J
    J --> R["Rules"] --> D["Dashboard<br/>with findings"]
```

The catalog has one entry per Foundry agent version. After joining the source data for an entry, the Trust Hub backend runs the checks defined in [`findings_for`](./backend/app/catalog.py). The table lists all the checks. They produce dashboard findings; they do not change permissions, revoke approval, or block an agent. Blocking is handled separately by the Conditional Access policy in section 3.

Project discovery (`GET /api/projects` or `python -m app.scan --projects`) queries Azure Resource Graph for `Microsoft.CognitiveServices/accounts/projects` across the viewer's accessible subscriptions. A `project` query parameter on catalog, activity, monitoring, approval and evidence routes selects a project by ARM ID. The server resolves it against the viewer's current discovery results before using the cache. Without a selection the API uses the configured endpoint. The caller cannot supply a destination URL.

**All projects** (`GET /api/inventory`) reads at most two project catalogs concurrently per process. It reuses the per-viewer, per-project cache and reports unreadable projects separately. Discovered catalog keys include the project ARM ID, so identical agent names and versions remain distinct. Evidence is scoped by tenant and project endpoint. Deployment policies and billing filters use the selected account.

For each project, the scanner lists Foundry agents, then reads versions in up to four parallel groups per process. Each group uses its own SDK client with the viewer's credential. The SDK follows all pages; the scanner keeps the original agent and version order.

After Foundry lists the versions, the scanner overlaps independent source reads (four workers per process). It batches directory reads for distinct identity IDs using Microsoft Graph `$batch` (20 reads per batch, three concurrent batches per process). Replies are matched by request ID, not response order. The scanner follows collection pages and resolves shared permission resources once per scan. A failed sponsor lookup stays unknown rather than triggering a false "no sponsor" finding.

**Tools and permissions answer different questions.** Foundry lists the tools configured for a version. Azure Resource Graph lists role assignments for the **agent's Entra object ID**; the Hub reads each role name from Azure Resource Manager at the assignment scope. These grants do not establish which credentials a toolbox or an individual tool call uses.

| Area | Condition that triggers a finding | Severity |
|---|---|---|
| Approval | The approval status was read and is unset or is not the configured approved value. | High |
| Approval | The identity is approved, but the recorded approved version is missing or differs from this entry's version (older or newer). | Medium |
| Identity | No Entra agent identity object ID was reported for this version. | Medium |
| Ownership | The sponsor list was read and is empty. An unavailable list does not trigger this finding. | High |
| Guardrails | The agent policy reference is invalid or missing in Azure, a hosted agent lacks a boundary policy, or neither the agent nor its matched deployment has a configured policy. | High |
| Guardrails | The agent uses the default policy, only a model deployment policy is reported, or coverage cannot be determined (including an unreadable or unmatched deployment when no agent policy is set). | Info |
| Permissions | The agent identity holds one of the [roles the Hub flags as privileged](./backend/app/sources/azure_rm.py): Owner, Contributor, User Access Administrator, or Role Based Access Control Administrator. | High |
| Permissions | An Azure assignment is visible but its role definition is missing or unreadable. The role ID and scope are shown; privilege is not assessed. | Info |
| Permissions | An Entra permission held by the agent identity contains `Write` and ends in `.All`. | Medium |
| Monitoring | More than 10% of observed runs failed during the lookback window. | Medium |
| Monitoring | No runs were observed during the lookback window. | Info |
| Registry | The Agent 365 package list was available and the agent has an identity ID, but no package matched that ID. | Info |

**Guardrail scope:** the version's `rai_config` describes the agent boundary. The Hub matches its model name to the current deployment in the configured account and reads `rai_policy_name` separately. A deployment policy such as `Microsoft.DefaultV2` applies to model requests and responses, not every tool call. This is a configuration check, not proof of enforcement on a previous run.

Both monitoring checks use **agent-wide** activity across versions. The Hub reports them only on the latest version's entry and only when activity data is available. If activity could not be read, the Hub does not report "no runs."

### 3. Approving or blocking an agent

```mermaid
flowchart LR
    AP["Approver"] -->|"1. Approve or Revoke"| TH["Trust Hub"]
    TH -->|"2. sets approval tag<br/>on the agent identity"| E["Entra ID"]
    AG["Agent"] -->|"3. asks for a token"| E
    E -->|"4. approved: token<br/>otherwise: blocked"| AG
```

1. A reviewer checks the agent version in the dashboard and clicks **Approve** (or **Revoke**), with a reason.
2. The Trust Hub writes the decision to the `AgentApprovalStatus` custom security attribute on the agent's Entra identity and records the reviewed version in `AgentApprovedVersion`. This approval “tag” is not the service principal's `tags` property.
3. When the agent asks Entra ID for a token (to call a model, APIM or Graph), a Conditional Access policy checks the tag.
4. Approved: the token is issued. Anything else: blocked.

| Status | Meaning |
|---|---|
| `New` | Not reviewed yet |
| `In_Review` | Review in progress |
| `TrustHub_Approved` | May run |
| `Revoked` | Stopped |

**Limits to state clearly**
- Without the Conditional Access policy, the tag changes nothing; it is only a recorded decision.
- The check happens when a token is issued. An agent that already holds a token keeps working until it expires. Access with API keys is not covered.
- The identity belongs to the agent, not to each version. The dashboard flags a new version as "not reviewed", but blocking it automatically until re-approval must be added to the release pipeline.

### 4. Explaining a run

**Dynamic telemetry discovery** runs as the viewer during the catalog build:

1. Resolve the selected project's ARM ID. For endpoint-only scans, match the endpoint to one project in Azure Resource Graph.
2. List Application Insights connections with the Foundry SDK and read only the component `ResourceId` from metadata. Duplicate references to one component are valid. No connection disables telemetry; conflicting components or inaccessible metadata leave telemetry unavailable, not the inventory.
3. Azure Resource Graph joins the component's `WorkspaceResourceId` to the Log Analytics workspace's `customerId` (GUID). A complete manual component/workspace pair bypasses steps 2–3 only for the configured endpoint.
4. Cache the resolved IDs alongside the catalog for that viewer and project until `CACHE_TTL_SECONDS` expires or a refresh rebuilds it. Monitoring and drill-down reuse the IDs with the current viewer's credentials, not cached tokens.
5. Azure Monitor runs the existing [workspace queries](./backend/queries). Usage, recent runs and guardrail signals require both `_ResourceId` and `microsoft.foundry.project.id` to match. Entra audit and sign-in logs use the resolved workspace and identity object ID, not the Foundry span attribute.

The drill-down checks the visible catalog entry and recent agent runs. It keeps untagged child spans only when the component and operation identify a single matching project and agent; mixed-project traces are rejected. Usage and recent runs cover all versions; the selected catalog row is not evidence that a specific version ran. Readers see a metadata-only view. Free-text explanations, exception messages and recorded content require ContentReader, including in monitoring.

### 5. Cost

| Figure | Source | Coverage |
|---|---|---|
| Billed model cost per agent | Cost Management actual cost, filtered to the account and `project` tag, grouped by `agent.name` | Configured number of UTC billing days including today; all versions. Usually 8–24 hours behind. Untagged charges are not allocated. |
| Per resource | Cost Management actual cost by meter | Entire Foundry account, month to date; includes charges not attributed to an agent. |

### 6. Evidence of decisions

After a successful approval write, the Hub appends the decision, caller, project scope, version and open findings locally. The two writes are not transactional. Evidence and export filter by scope and visible agent/version/identity; legacy unscoped records are excluded rather than guessed. Free-text review reasons are hidden from callers without ContentReader.

Two extra details make the record trustworthy:
- **Fingerprint of the approved agent.** Each record stores a fingerprint (hash) of the agent's exact definition: instructions, model, tools, guardrail. If someone later asks "was this the version that was approved?", the fingerprints are compared.
- **Edits are detectable.** Each record also stores the fingerprint of the record before it, like pages of a numbered logbook. Changing or deleting an old record breaks the sequence, and the dashboard shows "Log altered".

In the demo the records are kept in a local file. In production, store them in storage that cannot be changed (for example Azure Blob Storage with an immutability policy); the sequence check then becomes an extra safeguard rather than the main one.
