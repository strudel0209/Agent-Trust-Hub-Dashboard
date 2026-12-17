# Genix Agent Trust Hub backend API

The dashboard and API share an origin. For local development, run `uvicorn app.main:app --reload` from [backend/](./backend/) and open [Swagger UI](http://127.0.0.1:8000/docs), [ReDoc](http://127.0.0.1:8000/redoc) or the [OpenAPI schema](http://127.0.0.1:8000/openapi.json). Routes are defined in [main.py](./backend/app/main.py); [catalog.py](./backend/app/catalog.py) assembles the responses.

## Access and request conventions

- `AUTH_MODE=easyauth` uses the hosting platform's signed-in session. With `AUTH_MODE=bearer`, send `Authorization: Bearer <API access token>`. With `AUTH_MODE=off`, demo users have all roles; live access is read-only and restricted to private localhost sessions. See the [setup guide](./README.md).
- `GET /api/me` requires a resolved user. All other GET routes require `TrustHub.Reader`. The approval POST requires `TrustHub.Approver`. `TrustHub.ContentReader` additionally permits sensitive trace content, guardrail explanations and evidence reasons; it does not grant read access by itself.
- **Project scope:** `/api/agents` and its subroutes, `/api/monitoring` and both evidence routes accept `?project=<ARM resource ID>`. Use the exact `id` from `/api/projects`, URL-encoded, not an endpoint URL. The backend resolves it against projects visible to the caller. Omit it to use `FOUNDRY_PROJECT_ENDPOINT` or sample data in demo mode.
- **Refresh:** `/api/agents` and `/api/inventory` accept `refresh` (boolean, default `false`). `true` rebuilds the relevant catalogs instead of using cached results. See [how KQL results reach the dashboard](./ARCHITECTURE.md#how-kql-results-reach-the-dashboard).
- Successful responses are HTTP `200` JSON. An unavailable optional data source can yield `null` rather than failing the request. For lists, `[]` means the source returned no matching rows.

## Session and discovery

| Method and path | Response |
|---|---|
| `GET /api/me` | `{name, roles}` with sorted app roles. |
| `GET /api/config` | `{demoMode, authMode, tenant, project, approvalValues, approvalWrites, approvedValue, lookback, foundryProject}`. `approvalWrites` describes backend configuration, not the caller's role. |
| `GET /api/projects` | Live only. Array of visible Foundry projects with `id`, `subscriptionId`, `resourceGroup`, `location`, `account`, `name`, `endpoint` and `state`. |
| `GET /api/inventory` | Live only. `{agents, projects, scan_seconds}` across visible projects. Each project result has `id`, `project`, `versions` and `error`. Check `error` even on HTTP `200`: a failed project scan can have `versions: null` while other projects return agents. |

Example: discover projects, then refresh one catalog in a local live read-only session.

```sh
base=http://127.0.0.1:8000
curl "$base/api/projects"
# Replace the placeholder with an id from the response.
curl -G "$base/api/agents" --data-urlencode 'project=<ARM resource ID>' --data 'refresh=true'
```

## Catalog and monitoring

| Method and path | Response |
|---|---|
| `GET /api/agents` | `{generated_at, scan_seconds, agents, summary, sources}`. `generated_at` is Unix time in seconds; `scan_seconds` measures the original build, including on cache hits. |
| `GET /api/agents/{name}/versions/{version}` | One catalog entry, or `404` if the version is absent. |
| `GET /api/agents/{name}/versions/{version}/activity` | `{runs, signins, changes}`. Live queries return up to 50 recent runs and 50 directory changes. Without an identity object ID, `signins` and `changes` are `null`. |
| `GET /api/agents/{name}/versions/{version}/runs/{operation_id}` | Array of trace spans. Use an `OperationId` from `activity.runs`. Returns `404` if the run is not recent for this agent or no matching single-agent trace exists, `503` if telemetry is unavailable. |
| `GET /api/monitoring` | `{cost, guardrail_events, summary}`. Events are filtered to catalog agents; the summary comes from the project catalog. |

Use `name` and `version` from a catalog entry and URL-encode each path segment. Each entry describes one version, including its model, tools, identity, ownership, permissions, approval, guardrail, findings, `usage` and `billedModelCost`.

Usage and recent runs cover **all versions of the agent**, not just the version in the URL. `activity_available: false` means telemetry was unavailable, not that the agent ran zero times. The summary counts all versions in `versions` but uses latest entries for agent counts, approvals, findings and usage totals.

## Change an approval

`POST /api/agents/{name}/versions/{version}/approval` accepts `Content-Type: application/json`:

```json
{
  "status": "In_Review",
  "reason": "Awaiting review of the agent's updated tools."
}
```

Both strings are required. `reason` must be nonblank after trimming. Use a `status` from `/api/config`'s `approvalValues`: `New`, `In_Review`, the configured approved value (default `TrustHub_Approved`) or `Revoked`.

Success returns the recorded decision, including `agent`, `version`, `from_status`, `to_status`, `reason`, `decided_by` and `definition_hash`, and clears the catalog cache. A missing version or identity returns `404`. Recording approval does not itself block or allow execution; see [approval enforcement](./ARCHITECTURE.md#3-approving-or-blocking-an-agent).

## Evidence

| Method and path | Response |
|---|---|
| `GET /api/evidence` | `{records, chain_intact}` with newest decisions first. |
| `GET /api/evidence/export` | `{exported_by, catalog, approvals, chain_intact}`. Forces a fresh catalog snapshot and returns approvals in log order. |

Both routes restrict decisions to the current scope and matching visible catalog identities and versions. `chain_intact` checks the entire stored log before filtering. Without `TrustHub.ContentReader`, the returned decision reasons are `[hidden]`.

## Errors

Explicit HTTP errors use a JSON `detail` field, for example `{"detail":"Agent version not found"}`. FastAPI validation errors contain a list of issues in `detail`.

| Status | Common causes |
|---|---|
| `400` | Discovery or inventory requested in demo mode, missing live project selection, invalid approval status or blank reason. |
| `401` | Sign-in required. |
| `403` | Missing role, denied permission or non-local access in live auth-off mode. |
| `404` | Unknown or inaccessible project, missing agent version, identity or trace. |
| `422` | Invalid request shape, missing required body fields or invalid boolean query parameter. |
| `502` | Project discovery or project catalog read failed upstream. |
| `503` | Selected project has no reported API endpoint or run-detail telemetry is unavailable. |
