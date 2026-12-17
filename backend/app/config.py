"""Settings, read once from environment variables (and .env when python-dotenv is installed)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:  # optional in tests
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
except ImportError:  # pragma: no cover
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: str) -> bool:
    return _env(name, default).lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    demo_mode: bool = _bool("DEMO_MODE", "false")
    auth_mode: str = _env("AUTH_MODE", "off")  # off | easyauth | bearer

    tenant_id: str = _env("AZURE_TENANT_ID")
    api_client_id: str = _env("API_CLIENT_ID")
    api_client_secret: str = _env("API_CLIENT_SECRET")

    tenant_label: str = _env("TENANT_LABEL", "abb-genix")
    project_label: str = _env("PROJECT_LABEL", "service-copilot-dev")

    foundry_project_endpoint: str = _env("FOUNDRY_PROJECT_ENDPOINT")
    foundry_account_resource_id: str = _env("FOUNDRY_ACCOUNT_RESOURCE_ID")
    subscription_ids: tuple = tuple(s.strip() for s in _env("AZURE_SUBSCRIPTION_IDS").split(",") if s.strip())

    log_analytics_workspace_id: str = _env("LOG_ANALYTICS_WORKSPACE_ID")
    app_insights_resource_id: str = _env("APPLICATION_INSIGHTS_RESOURCE_ID")
    lookback: str = _env("TELEMETRY_LOOKBACK", "7d")

    cost_scope: str = _env("COST_SCOPE")

    attribute_set: str = _env("CSA_ATTRIBUTE_SET", "AgentAttributes")
    attribute_name: str = _env("CSA_ATTRIBUTE_NAME", "AgentApprovalStatus")
    version_attribute_name: str = _env("CSA_VERSION_ATTRIBUTE_NAME", "AgentApprovedVersion")
    approved_value: str = _env("APPROVED_VALUE", "TrustHub_Approved")

    agent365_enabled: bool = _bool("AGENT365_ENABLED", "false")
    graph_agent365_api_version: str = _env("GRAPH_AGENT365_API_VERSION", "v1.0")
    graph_enabled: bool = _bool("GRAPH_ENABLED", "true")

    cache_ttl_seconds: int = int(_env("CACHE_TTL_SECONDS", "300") or 300)
    evidence_file: str = _env("EVIDENCE_FILE", "evidence.jsonl")

    # App roles defined on the Trust Hub app registration (enforced server-side)
    reader_role: str = "TrustHub.Reader"
    approver_role: str = "TrustHub.Approver"
    content_role: str = "TrustHub.ContentReader"  # may see prompts, outputs and tool arguments

    @property
    def approval_values(self) -> list[str]:
        return ["New", "In_Review", self.approved_value, "Revoked"]

    def __post_init__(self) -> None:
        values = self.approval_values
        if not self.approved_value or len({v.casefold() for v in values}) != len(values):
            raise ValueError("APPROVED_VALUE must be nonempty and distinct from the other approval statuses")


settings = Settings()


@dataclass(frozen=True)
class Project:
    id: str
    label: str
    endpoint: str

    @property
    def account_id(self) -> str:
        return self.id.rsplit("/", 2)[0]

    @property
    def configured(self) -> bool:
        return self.endpoint.rstrip("/") == settings.foundry_project_endpoint.rstrip("/")
