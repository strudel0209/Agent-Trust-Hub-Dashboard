"""Sign-in and authorization, enforced on the server.

AUTH_MODE
  off       private local development: sample data has all roles; live data is read-only using az login.
  easyauth  App Service / Container Apps built-in authentication. Roles come from the
            X-MS-CLIENT-PRINCIPAL header; the user's access token (token store) is used for
            the on-behalf-of flow so Azure RBAC trims what each user can see.
  bearer    callers send an access token for this API; it is validated here.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

from .config import Project, settings


@dataclass
class User:
    name: str
    oid: str
    roles: set = field(default_factory=set)
    token: str | None = None
    project: Project | None = None

    def has(self, role: str) -> bool:
        return role in self.roles


_app_credential = None


def app_credential():
    """Local CLI identity in off mode; application credential chain in authenticated hosting."""
    global _app_credential
    if _app_credential is None:
        from azure.identity import AzureCliCredential, DefaultAzureCredential

        _app_credential = (AzureCliCredential(tenant_id=settings.tenant_id or "")
                           if settings.auth_mode == "off" else DefaultAzureCredential(exclude_interactive_browser_credential=True))
    return _app_credential


def user_credential(user: User):
    """Acts as the signed-in user (on-behalf-of) so Foundry, ARM and Log Analytics apply the user's RBAC."""
    if settings.auth_mode == "off":
        return app_credential()
    if not user.token or not user.oid:
        raise PermissionError("A signed-in user and API access token are required for delegated reads")
    from azure.identity import OnBehalfOfCredential

    return OnBehalfOfCredential(
        tenant_id=settings.tenant_id,
        client_id=settings.api_client_id,
        client_secret=settings.api_client_secret,
        user_assertion=user.token,
    )


_jwks_client = None


def _validate_bearer(token: str) -> dict:
    import jwt

    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{settings.tenant_id}/discovery/v2.0/keys"
        )
    key = _jwks_client.get_signing_key_from_jwt(token).key
    # Requires accessTokenAcceptedVersion = 2 in the app registration manifest
    return jwt.decode(
        token,
        key,
        algorithms=["RS256"],
        audience=[settings.api_client_id, f"api://{settings.api_client_id}"],
        issuer=f"https://login.microsoftonline.com/{settings.tenant_id}/v2.0",
    )


def resolve_user(headers: dict) -> User | None:
    """Returns the caller, or None when the request is not signed in."""
    h = {k.lower(): v for k, v in headers.items()}
    mode = settings.auth_mode

    if mode == "off":
        return User(
            name="Demo user" if settings.demo_mode else "Local CLI reader",
            oid="demo",
            roles={settings.reader_role, settings.approver_role, settings.content_role} if settings.demo_mode else {settings.reader_role},
        )

    if mode == "easyauth":
        raw = h.get("x-ms-client-principal")
        token = h.get("x-ms-token-aad-access-token")
        if not raw or not token:
            return None
        try:
            principal = json.loads(base64.b64decode(raw, validate=True))
        except (ValueError, UnicodeError):
            return None
        claims = principal.get("claims", [])
        role_types = {"roles", principal.get("role_typ", "roles"), "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"}
        roles = {c["val"] for c in claims if c.get("typ") in role_types}
        oid = next(
            (c["val"] for c in claims if c.get("typ") in ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid")),
            "",
        )
        name = next((c["val"] for c in claims if c.get("typ") == "name"), oid)
        return User(name=name, oid=oid, roles=roles, token=token) if oid else None

    if mode == "bearer":
        auth = h.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        import jwt

        token = auth.split(" ", 1)[1].strip()
        try:
            claims = _validate_bearer(token)
        except (jwt.InvalidTokenError, jwt.PyJWKClientError):
            return None
        if not claims.get("oid"):
            return None
        return User(
            name=claims.get("name", claims.get("oid", "")),
            oid=claims.get("oid", ""),
            roles=set(claims.get("roles", [])),
            token=token,
        )

    raise ValueError(f"Unknown AUTH_MODE '{mode}'")
