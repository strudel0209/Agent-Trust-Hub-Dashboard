// Genix Agent Trust Hub - minimal dashboard. All data comes from the aggregation API (same origin).
"use strict";

const state = { config: null, catalog: null };
const $ = (sel) => document.querySelector(sel);
const params = new URLSearchParams(location.search);
let project = params.get("project");
let inventory = project === "all";

function scoped(path) {
  if (!project || inventory) return path;
  const url = new URL(path, location.origin);
  url.searchParams.set("project", project);
  return url.pathname + url.search;
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function num(v) { return v == null ? "-" : Number(v).toLocaleString("en-GB"); }
function money(v) { return v == null ? "-" : Number(v).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function billedCost(cost) {
  if (cost == null) {
    const source = state.catalog.sources?.find((s) => s.source === "cost");
    const reason = source && source.state !== "ok" ? `Billing unavailable: ${source.detail}` : "No attributed charge in this period";
    return `<span title="${esc(reason)}">–</span>`;
  }
  return Object.entries(cost).map(([currency, amount]) => `${money(amount)} ${esc(currency)}`).join(" + ");
}
function when(v) {
  if (v == null || v === "") return "-";
  const d = typeof v === "number" ? new Date(v * 1000) : new Date(v);
  return isNaN(d) ? esc(v) : d.toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
}
function badge(text, kind) { return `<span class="badge ${esc(kind || "")}">${esc(text)}</span>`; }

async function api(path, options = {}) {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...options });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

// ---------- status helpers ----------
function approvalBadge(a) {
  if (!a.approval.known) return badge("Unknown", "info");
  const s = a.approval.status;
  if (s === state.config.approvedValue) {
    return a.approval.matches_version ? badge("Approved", "ok")
      : badge(a.approval.approved_version ? `Approved v${a.approval.approved_version} only` : "Approved version not recorded", "medium");
  }
  if (s === "Revoked") return badge("Revoked", "high");
  return badge(s || "Not set", "high");
}
function guardrailBadge(g) {
  const kind = { ok: "ok", none: "high", missing: "high", invalid: "high" }[g.state] || "info";
  return badge(g.label, kind);
}
function worst(findings) {
  if (!findings.length) return badge("No observed findings", "info");
  const f = findings[0];
  return badge(`${findings.length} finding${findings.length > 1 ? "s" : ""}`, f.severity);
}
function people(list) {
  if (list == null) return '<span class="muted">Unknown</span>';
  return list.length ? list.map((p) => `${esc(p.displayName)} <span class="muted">${esc(p.upn || "")}</span>`).join("<br>") : '<span class="error">None</span>';
}

// ---------- overview ----------
function renderOverview() {
  const s = state.catalog.summary;
  const latest = state.catalog.agents.filter((a) => a.is_latest);
  const findings = latest.flatMap((a) => a.findings.map((f) => ({ ...f, agent: a })));
  $("#overview").innerHTML = `
    <div class="kpis">
      <div class="kpi"><div class="v">${num(s.agents)}</div><div class="l">Agents (${num(s.versions)} versions)</div></div>
      <div class="kpi"><div class="v">${s.approvalsKnown ? `${num(s.approved)} / ${num(s.approvalsKnown)}` : "-"}</div><div class="l">Approved / assessed latest versions · ${num(s.agents - s.approvalsKnown)} unknown</div></div>
      <div class="kpi"><div class="v">${num(s.findings.high)}</div><div class="l">High-severity findings</div></div>
      <div class="kpi"><div class="v">${num(s.runs)}</div><div class="l">Runs (${esc(state.config.lookback)})</div></div>
      <div class="kpi"><div class="v">${num(s.tokens)}</div><div class="l">Tokens (${esc(state.config.lookback)})</div></div>
      <div class="kpi"><div class="v">${billedCost(s.billedModelCost)}</div><div class="l">Billed model cost (${esc(state.config.lookback)}) · attributed to visible agents</div></div>
    </div>
    ${renderSources()}
    <div class="card">
      <h2>Findings</h2>
      <table><thead><tr><th>Severity</th><th>Agent</th><th>Area</th><th>Finding</th></tr></thead><tbody>
      ${findings.map((f) => `<tr class="click" data-agent="${esc(f.agent.name)}" data-version="${esc(f.agent.version)}">
        <td>${badge(f.severity, f.severity)}</td><td>${esc(f.agent.name)} <span class="muted">v${esc(f.agent.version)}</span></td>
        <td>${esc(f.area)}</td><td>${esc(f.text)}</td></tr>`).join("") || '<tr><td colspan="4">No findings</td></tr>'}
      </tbody></table>
    </div>`;
}

function renderSources() {
  const src = state.catalog.sources || [];
  if (!src.length) return "";
  const kind = { ok: "ok", error: "high", off: "info" };
  return `<div class="card"><h2>Data sources</h2>
    ${state.catalog.scan_seconds != null ? `<p class="note">Last scan: ${when(state.catalog.generated_at)} · Duration: ${num(state.catalog.scan_seconds)} s</p>` : ""}
    <table><tbody>${src.map((s) => `<tr><td>${badge(s.state, kind[s.state] || "info")}</td><td>${esc(s.label)}</td><td class="muted">${esc(s.detail)}</td></tr>`).join("")}</tbody></table>
    <p class="note">Only Foundry is required. Sources marked "off" are not configured in .env; "error" usually means missing access.</p></div>`;
}

// ---------- inventory ----------
function renderAgents() {
  const rows = state.catalog.agents.map((a) => `
    <tr class="click" data-agent="${esc(a.name)}" data-version="${esc(a.version)}" data-project="${esc(a.project_id)}">
      ${inventory ? `<td>${esc(a.project)}</td>` : ""}
      <td><strong>${esc(a.name)}</strong><br><span class="muted">${esc(a.kind)} · ${esc(a.model)}</span></td>
      <td>v${esc(a.version)} ${a.is_latest ? badge("latest", "info") : ""}</td>
      <td>${people(a.ownership.sponsors)}</td>
      <td>${approvalBadge(a)}</td>
      <td>${guardrailBadge(a.guardrail)}</td>
      <td>${a.tools.length} tools · Entra grants: ${num(a.permissions.entra?.length)} · Azure grants: ${num(a.permissions.azure?.length)}</td>
      <td>${a.usage ? num(a.usage.runs) + " across versions" : "-"}</td>
      <td>${worst(a.findings)}</td>
    </tr>`).join("");
  $("#agents").innerHTML = `
    ${inventory ? renderProjects() : ""}
    <div class="card"><table>
      <thead><tr>${inventory ? "<th>Project</th>" : ""}<th>Agent</th><th>Version</th><th>Sponsor</th><th>Approval</th><th>Guardrail</th><th>Access</th><th>Usage</th><th>Findings</th></tr></thead>
      <tbody>${rows}</tbody></table>
      ${rows ? "" : "<p>No agent versions returned.</p>"}
      <p class="note">One row per agent version. Each Foundry update creates a new version; approval is recorded on the agent identity, with the approved version.</p>
    </div>`;
}

function renderProjects() {
  const { projects, agents, scan_seconds } = state.catalog;
  const readable = projects.filter((p) => !p.error).length;
  const latest = agents.filter((a) => a.is_latest).length;
  return `<div class="card">
    <h2>${readable} of ${projects.length} projects read · ${latest} agents · ${agents.length} versions · ${num(scan_seconds)} s</h2>
    <p class="note">Totals include readable projects only. Select an agent to open its project. Usage comes from each project's linked Application Insights component.</p>
    <div class="projects">${projects.map((p) => `<a class="btn" href="?${new URLSearchParams({ project: p.id })}">
      ${esc(p.project)} ${p.error ? badge(p.error, "high") : badge(`${p.versions} versions`, "info")}</a>`).join("")}</div></div>`;
}

// ---------- agent detail ----------
async function openAgent(name, version) {
  const a = state.catalog.agents.find((x) => x.name === name && x.version === version);
  if (!a) return;
  $("#drawer-title").textContent = `${a.name} · v${a.version}`;
  const versions = state.catalog.agents.filter((x) => x.name === a.name);
  const canApprove = state.config.approvalWrites && state.me.roles.includes("TrustHub.Approver");
  $("#drawer-body").innerHTML = `
    <div>${approvalBadge(a)} ${guardrailBadge(a.guardrail)} ${badge("Agent 365: " + a.agent365.replace("_", " "), a.agent365 === "registered" ? "ok" : "info")}</div>

    <h3>Findings</h3>
    ${a.findings.map((f) => `<div>${badge(f.severity, f.severity)} <strong>${esc(f.area)}</strong> ${esc(f.text)}</div>`).join("") || "None"}

    <h3>Identity</h3>
    <div class="grid2">
      <span class="k">Entra object ID</span><code>${esc(a.identity.object_id || "-")}</code>
      <span class="k">Client ID</span><code>${esc(a.identity.client_id || "-")}</code>
      <span class="k">Blueprint</span><code>${esc(a.identity.blueprint_id || "-")}</code>
      <span class="k">Enabled</span><span>${a.identity.enabled == null ? "-" : a.identity.enabled ? "Yes" : "No"}</span>
      <span class="k">Catalog key</span><code>${esc(a.key)}</code>
      <span class="k">Definition hash</span><code>${esc(a.definition_hash.slice(0, 16))}…</code>
    </div>

    <h3>Ownership</h3>
    <div class="grid2">
      <span class="k">Sponsors (accountable)</span><span>${people(a.ownership.sponsors)}</span>
      <span class="k">Owners (can manage identity)</span><span>${people(a.ownership.owners)}</span>
      <span class="k">Created by</span><span>${esc(a.ownership.created_by || "-")}</span>
    </div>

    <h3>Tools configured for this version</h3>
    <table><thead><tr><th>Configured tool</th><th>Type</th><th>Endpoint or connection</th></tr></thead><tbody>
      ${a.tools.map((t) => `<tr><td>${esc(t.name)}</td><td>${esc(t.type)}</td><td><code>${esc(t.target || "-")}</code></td></tr>`).join("") || '<tr><td colspan="3">None</td></tr>'}
    </tbody></table>
    <h3>Permissions of the agent identity</h3>
    <p class="note">These grants belong to the agent's Entra object ID. They do not show which credentials a tool uses.</p>
    <table><thead><tr><th>Permission</th><th>Resource or scope</th><th>Granted as</th></tr></thead><tbody>
      ${(a.permissions.entra || []).map((p) => `<tr><td>${esc(p.permission)}</td><td>${esc(p.resource)}</td><td>Entra ${esc(p.type)}</td></tr>`).join("")}
      ${(a.permissions.azure || []).map((r) => `<tr><td>${r.role ? esc(r.role) : `Role name unavailable <code>${esc(r.role_definition_id)}</code>`} ${r.privileged ? badge("privileged", "high") : ""}</td><td><code>${esc(r.scope)}</code></td><td>Azure RBAC</td></tr>`).join("")}
      ${a.permissions.entra == null ? '<tr><td colspan="3">Entra grants unavailable</td></tr>' : ""}
      ${a.permissions.azure == null ? '<tr><td colspan="3">Azure grants unavailable</td></tr>' : ""}
    </tbody></table>

    <h3>Guardrails</h3>
    <div class="grid2">
      <span class="k">Agent policy</span><span>${esc(a.guardrail.agent_label)}</span>
      <span class="k">Model deployment</span><span>${esc(a.model || "Not specified")}</span>
      <span class="k">Model policy</span><span>${esc(a.guardrail.model_known ? a.guardrail.model_policy || "None configured" : "Unknown")}</span>
    </div>
    <p class="note">Model policies cover requests and responses at that deployment, not the entire agent or its tools.</p>
    ${a.guardrail.mode ? `<div class="muted">Agent policy mode: ${esc(a.guardrail.mode)} · Base: ${esc(a.guardrail.base_policy)}</div>` : ""}
    ${a.guardrail.policy ? `<pre>${esc(a.guardrail.policy)}</pre>` : ""}
    ${(a.guardrail.filters || []).length ? `<table><thead><tr><th>Filter</th><th>Applies to</th><th>Blocking</th><th>Threshold</th></tr></thead><tbody>
      ${a.guardrail.filters.map((f) => `<tr><td>${esc(f.name)}</td><td>${esc(f.source)}</td><td>${f.blocking ? "Yes" : "No"}</td><td>${esc(f.severity || "-")}</td></tr>`).join("")}</tbody></table>` : ""}

    <h3>Versions</h3>
    <table><thead><tr><th>Version</th><th>Created</th><th>Model</th><th>Tools</th><th>Guardrail</th></tr></thead><tbody>
      ${versions.map((v) => `<tr class="click" data-agent="${esc(v.name)}" data-version="${esc(v.version)}"><td>v${esc(v.version)} ${v.is_latest ? badge("latest", "info") : ""}</td>
        <td>${when(v.created_at)}</td><td>${esc(v.model)}</td><td>${v.tools.map((t) => esc(t.name)).join(", ")}</td><td>${guardrailBadge(v.guardrail)}</td></tr>`).join("")}
    </tbody></table>

    <h3>Approval</h3>
    ${canApprove ? `<div class="approval">
        <input id="reason" placeholder="Reason (stored in the evidence log)">
        <button class="btn primary" data-approve="${esc(state.config.approvedValue)}">Approve v${esc(a.version)}</button>
        <button class="btn" data-approve="In_Review">Set in review</button>
        <button class="btn danger" data-approve="Revoked">Revoke</button>
      </div>
      <p class="note">Writes the AgentApprovalStatus attribute on the agent identity. A Conditional Access policy can then block every agent that is not approved when it requests a token.</p>`
      : '<p class="note">Read only. Live decisions require enabled Graph access, sign-in and the TrustHub.Approver role.</p>'}

    <h3>Activity (agent, all versions)</h3>
    <div class="grid2"><span class="k">Billed model cost (${esc(state.config.lookback)})</span><span>${billedCost(a.billedModelCost)}</span></div>
    <div id="activity">Loading…</div>`;
  $("#drawer").hidden = false;
  $("#drawer-body").querySelectorAll("[data-approve]").forEach((b) => b.addEventListener("click", () => approve(a, b.dataset.approve)));
  loadActivity(a);
}

async function loadActivity(a) {
  try {
    const act = await api(scoped(`/api/agents/${encodeURIComponent(a.name)}/versions/${encodeURIComponent(a.version)}/activity`));
    const s = act.signins?.[0];
    $("#activity").innerHTML = `
      ${a.usage ? `<div class="grid2">
        <span class="k">Runs / failed</span><span>${num(a.usage.runs)} / ${num(a.usage.failedRuns)}</span>
        <span class="k">Tool calls</span><span>${num(a.usage.toolCalls)}</span>
        <span class="k">Tokens in / out</span><span>${num(a.usage.inputTokens)} / ${num(a.usage.outputTokens)}</span>
        <span class="k">Last run</span><span>${when(a.usage.lastRun)}</span>
        <span class="k">Token requests (Entra)</span><span>${s ? `${num(s.signIns)} (${num(s.failures)} failed) to ${esc((s.resources || []).join(", "))}` : "-"}</span>
      </div>` : `<p class="note">${a.activity_available ? "No usage observed for this agent." : "Usage unavailable."}</p>`}
      <h3>Recent runs</h3>
      <table><thead><tr><th>Started</th><th>Trace ID</th><th>Duration</th><th>Tool calls</th><th>Tokens</th><th>Result</th></tr></thead><tbody>
        ${(act.runs || []).map((r) => `<tr class="click" data-run="${esc(r.OperationId)}" data-agent="${esc(a.name)}" data-version="${esc(a.version)}"><td>${when(r.started)}</td><td><code>${esc(String(r.OperationId).slice(0, 12))}…</code></td>
          <td>${num(r.durationMs)} ms</td><td>${num(r.toolCalls)}</td><td>${num(r.tokens)}</td><td>${r.failed ? badge("Failed", "high") : badge("OK", "ok")}</td></tr>`).join("") || `<tr><td colspan="6">${act.runs == null ? "Unavailable" : "No runs observed"}</td></tr>`}
      </tbody></table>
      <h3>Identity changes (Entra audit log)</h3>
      <table><tbody>${(act.changes || []).map((c) => `<tr><td>${when(c.TimeGenerated)}</td><td>${esc(c.OperationName)}</td><td>${esc(c.initiatedBy)}</td><td>${esc(c.Result)}</td></tr>`).join("") || `<tr><td>${act.changes == null ? "Unavailable" : "None observed"}</td></tr>`}</tbody></table>`;
  } catch (e) {
    $("#activity").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}

async function openRun(name, version, operationId) {
  $("#modal-title").textContent = `Run ${operationId.slice(0, 12)}…`;
  $("#modal-body").innerHTML = "Loading…";
  $("#modal").hidden = false;
  try {
    const spans = await api(scoped(`/api/agents/${encodeURIComponent(name)}/versions/${encodeURIComponent(version)}/runs/${encodeURIComponent(operationId)}`));
    $("#modal-body").innerHTML = `<p class="note">Each step the agent took, in order. Blocked or failed steps show the reason recorded by the service.</p>` +
      spans.map((s) => `
      <div class="span-row ${s.Success === false ? "fail" : ""} ${s.ParentId ? "child" : ""}">
        <strong>${esc(s.Name)}</strong> <span class="muted">${num(s.DurationMs)} ms · ${esc(s.ResultCode || "")}
        ${s.inputTokens ? ` · ${num(s.inputTokens)} in / ${num(s.outputTokens)} out tokens` : ""}</span>
        ${s.input ? `<div class="muted">Input</div><pre>${esc(s.input)}</pre>` : ""}
        ${s.toolArguments ? `<div class="muted">Tool arguments</div><pre>${esc(s.toolArguments)}</pre>` : ""}
        ${s.output ? `<div class="muted">Output</div><pre>${esc(s.output)}</pre>` : ""}
        ${s.explanation ? `<div class="explain"><strong>Why:</strong> ${esc(s.explanation)}</div>` : ""}
      </div>`).join("");
  } catch (e) {
    $("#modal-body").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}

async function approve(a, status) {
  const reason = $("#reason").value.trim();
  if (!reason) { alert("Add a reason first."); return; }
  try {
    await api(scoped(`/api/agents/${encodeURIComponent(a.name)}/versions/${encodeURIComponent(a.version)}/approval`), {
      method: "POST", body: JSON.stringify({ status, reason }),
    });
    await load(true);
    openAgent(a.name, a.version);
  } catch (e) { alert(e.message); }
}

// ---------- monitoring ----------
async function renderMonitoring() {
  $("#monitoring").innerHTML = "Loading…";
  try {
    const m = await api(scoped("/api/monitoring"));
    const latest = state.catalog.agents.filter((a) => a.is_latest);
    const total = m.cost?.reduce((s, c) => s + (c.cost || 0), 0);
    $("#monitoring").innerHTML = `
      <div class="card"><h2>Usage by agent (${esc(state.config.lookback)})</h2>
        <table><thead><tr><th>Agent</th><th>Runs</th><th>Failed</th><th>Tool calls</th><th>Tokens</th><th>Billed model cost (${esc(state.config.lookback)})</th><th>Last run</th></tr></thead><tbody>
        ${latest.map((a) => `<tr class="click" data-agent="${esc(a.name)}" data-version="${esc(a.version)}"><td>${esc(a.name)}</td><td>${num(a.usage?.runs)}</td><td>${num(a.usage?.failedRuns)}</td>
          <td>${num(a.usage?.toolCalls)}</td><td>${num(a.usage ? a.usage.inputTokens + a.usage.outputTokens : null)}</td><td>${billedCost(a.billedModelCost)}</td><td>${when(a.usage?.lastRun)}</td></tr>`).join("")}
        </tbody></table>
        <p class="note">Azure attributes model charges by agent across all versions, in UTC billing days including today. Charges can lag runs by 8–24 hours. A dash means no attributed charge or billing unavailable, not zero. The meter report below covers the whole Foundry account and a different period.</p>
      </div>
      <div class="card"><h2>Actual cost, month to date (Cost Management)</h2>
        <table><thead><tr><th>Meter</th><th>Resource</th><th>Cost</th></tr></thead><tbody>
        ${(m.cost || []).map((c) => `<tr><td>${esc(c.meter)}</td><td><code>${esc(String(c.resource).split("/").pop())}</code></td><td>${money(c.cost)} ${esc(c.currency || "")}</td></tr>`).join("")}
        <tr><td><strong>Total</strong></td><td></td><td><strong>${money(total)}</strong></td></tr></tbody></table>
      </div>
      <div class="card"><h2>Guardrail interventions</h2>
        <table><thead><tr><th>Time</th><th>Agent</th><th>Step</th><th>Reason</th></tr></thead><tbody>
        ${(m.guardrail_events || []).map((g) => `<tr><td>${when(g.TimeGenerated)}</td><td>${esc(g.agentName)}</td><td>${esc(g.Name)}</td><td>${esc(g.explanation)}</td></tr>`).join("") || `<tr><td colspan="4">${m.guardrail_events == null ? "Unavailable" : "None observed"}</td></tr>`}
        </tbody></table>
      </div>`;
  } catch (e) {
    $("#monitoring").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}

// ---------- evidence ----------
async function renderEvidence() {
  $("#evidence").innerHTML = "Loading…";
  try {
    const ev = await api(scoped("/api/evidence"));
    $("#evidence").innerHTML = `
      <div class="card">
        <div class="drawer-head"><h2>Approval decisions</h2>
          <span>${ev.chain_intact ? badge("Log intact", "ok") : badge("Log altered", "high")} <a class="btn" href="${esc(scoped("/api/evidence/export"))}" download="trust-hub-evidence.json">Export evidence pack</a></span></div>
        <table><thead><tr><th>Time</th><th>Agent</th><th>Change</th><th>Decided by</th><th>Reason</th><th>Definition hash</th></tr></thead><tbody>
        ${ev.records.map((r) => `<tr><td>${when(r.timestamp)}</td><td>${esc(r.agent)} v${esc(r.version)}</td><td>${esc(r.from_status || "not set")} → ${esc(r.to_status)}</td>
          <td>${esc(r.decided_by)}</td><td>${esc(r.reason)}</td><td><code>${esc(String(r.definition_hash).slice(0, 12))}…</code></td></tr>`).join("") || '<tr><td colspan="6">No decisions recorded yet</td></tr>'}
        </tbody></table>
        <p class="note">Each record holds the hash of the agent definition it applies to and of the previous record, so later edits are detectable.</p>
      </div>`;
  } catch (e) {
    $("#evidence").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}

// ---------- wiring ----------
const renderers = { overview: renderOverview, agents: renderAgents, monitoring: renderMonitoring, evidence: renderEvidence };
let currentTab = inventory || params.has("agent") ? "agents" : "overview";

function showTab(tab) {
  currentTab = tab;
  document.querySelectorAll(".tab").forEach((t) => {
    t.hidden = inventory && t.dataset.tab !== "agents";
    t.classList.toggle("active", t.dataset.tab === tab);
  });
  document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === tab));
  if (state.catalog) renderers[tab]();
}

async function load(refresh = false) {
  const panel = $(`#${currentTab}`);
  panel.textContent = inventory ? "Reading visible Foundry projects…" : "Reading Foundry agents…";
  document.querySelectorAll(".tab, #refresh").forEach((b) => b.disabled = true);
  try {
    const path = inventory ? "/api/inventory" : "/api/agents";
    state.catalog = await api(scoped(path + (refresh ? "?refresh=true" : "")));
    showTab(currentTab);
  } catch (e) {
    panel.innerHTML = `<p class="error">${esc(e.message)}</p>`;
    throw e;
  } finally {
    $("#refresh").disabled = false;
    document.querySelectorAll(".tab").forEach((b) => b.disabled = !state.catalog);
  }
}

document.addEventListener("click", (e) => {
  const run = e.target.closest("[data-run]");
  if (run) return openRun(run.dataset.agent, run.dataset.version, run.dataset.run);
  const row = e.target.closest("[data-agent]");
  if (row && inventory) {
    const { project, agent, version } = row.dataset;
    location.search = new URLSearchParams({ project, agent, version }).toString();
    return;
  }
  if (row) return openAgent(row.dataset.agent, row.dataset.version);
});
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));
$("#drawer-close").addEventListener("click", () => { $("#drawer").hidden = true; });
$("#modal-close").addEventListener("click", () => { $("#modal").hidden = true; });
$("#refresh").addEventListener("click", () => load(true).catch((e) => alert(e.message)));

async function setupProjects() {
  const select = $("#project");
  const endpoint = state.config.foundryProject.replace(/\/$/, "");
  select.add(new Option("All projects", "all"));
  let configured;
  try {
    const projects = await api("/api/projects");
    for (const p of projects) {
      const match = endpoint && p.endpoint.replace(/\/$/, "") === endpoint;
      if (match) configured = p.id;
      select.add(new Option(`${p.account}/${p.name}${match ? " (configured)" : ""}`, p.id));
    }
  } catch (e) {
    $("#notice").hidden = false;
    $("#notice").textContent = `Project discovery unavailable: ${e.message}`;
  }
  if (endpoint && !configured) select.add(new Option(`Configured · ${endpoint.split("/").pop()}`, ""));
  if (!project) project = configured || (endpoint ? "" : "all");
  inventory = project === "all";
  select.value = project;
  select.hidden = false;
  select.onchange = () => {
    location.search = select.value ? new URLSearchParams({ project: select.value }).toString() : "";
  };
  $("#scope").textContent = `Tenant ${state.config.tenant} · ${select.selectedOptions[0]?.text || "Project unavailable"}`;
}

(async function init() {
  document.querySelectorAll(".tab, #refresh").forEach((b) => b.disabled = true);
  try {
    [state.config, state.me] = await Promise.all([api("/api/config"), api("/api/me")]);
    const proj = state.config.foundryProject ? state.config.foundryProject.split("/").pop() : state.config.project;
    $("#scope").textContent = `Tenant ${state.config.tenant} · Project ${proj}`;
    $("#user").textContent = state.me.name;
    $("#demo-badge").hidden = !state.config.demoMode;
    if (!state.config.demoMode) await setupProjects();
    showTab(inventory ? "agents" : currentTab);
    await load();
    if (!inventory && params.has("agent")) openAgent(params.get("agent"), params.get("version"));
  } catch (e) {
    $(`#${currentTab}`).innerHTML = `<p class="error">Could not load the Trust Hub: ${esc(e.message)}</p>`;
  }
})();
