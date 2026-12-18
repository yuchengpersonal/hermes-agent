"""Catalog-cache credential identity for ``hermes_cli.models._credential_fingerprint``.

A provider's cached model catalog is account-scoped, so its fingerprint must change exactly when
the credential discovery would use changes identity — not on routine writes. The generic branch
used to digest the whole ``auth.json``/``credentials.json`` plus every provider's external
credential files into every provider's fingerprint (#171608): any pool cooldown, counter or
``updated_at`` write (``_save_auth_store`` bumps it on every save) discarded every cached catalog,
the same failure #129094 fixed for external-process providers and the Codex branch fixed with a
stable principal. Here the identity is scoped to the provider's own auth-store slices and its own
credential files, with routine status/timestamp/counter fields stripped and JWT secrets reduced
to their principal claims so a same-account token rotation stays stable. Opaque secrets stay
verbatim: for them a rotation is indistinguishable from an account switch, so the catalog must
not survive either.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

# Auth-store fields rewritten by ordinary operation rather than by a credential change: pool
# status/cooldown bookkeeping, usage counters, and the token-generation timestamps that travel
# with a refresh. Everything else in a provider's own state/pool rows is identity (ids, labels,
# sources, routes, scopes, tiers, secrets) and stays in the fingerprint.
_ROUTINE_KEYS = frozenset({
    "updated_at", "last_status", "last_status_at", "last_error_code", "last_error_reason",
    "last_error_message", "last_error_reset_at", "status_cleared_at", "failure_reason",
    "cooldown_kind", "cooldown_until", "transient_strikes", "transient_at", "model_cooldowns",
    "model_cooldown_kinds", "request_count", "usage_count", "call_count", "last_used_at",
    "expires_at", "expires_at_ms", "expires_in", "expiry_date", "obtained_at",
    "grant_obtained_at", "refresh_expires_at", "last_refresh", "agent_key_id",
    "agent_key_expires_at", "agent_key_expires_in", "agent_key_obtained_at", "agent_key_reused",
})

# Secret-bearing keys (mirrors ``agent.credential_persistence``'s disk-boundary set): the value is
# identity, reduced to JWT principal claims when it carries them.
_SECRET_KEYS = frozenset({
    "access_token", "agent_key", "api_key", "apikey", "api_token", "auth_token", "authorization",
    "bearer_token", "client_secret", "credential", "credentials", "id_token", "oauth_token",
    "private_key", "secret_key", "session_token", "password", "secret", "token", "anon_token",
})
_SECRET_SUFFIXES = (
    "_api_key", "_api_token", "_access_token", "_auth_token", "_bearer_token", "_client_secret",
    "_id_token", "_oauth_token", "_private_key", "_session_token", "_secret_key", "_password",
    "_secret", "_token", "_key",
)

# Claims that name the account a JWT belongs to (plus scope, which gates entitlement). A token
# carrying none of them is opaque for identity purposes and stays verbatim.
_PRINCIPAL_CLAIMS = (
    "sub", "email", "preferred_username", "upn", "user_id", "org_id", "organization_id",
    "account_id", "tenant_id", "scope", "scp",
)

_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _normalized_key(key: Any) -> str:
    return _CAMEL_CASE_BOUNDARY.sub("_", str(key or "").strip()).lower().replace("-", "_").replace(".", "_")


def _is_secret_key(normalized: str) -> bool:
    return normalized in _SECRET_KEYS or normalized.endswith(_SECRET_SUFFIXES)


def _secret_identity(value: Any) -> Any:
    """Stable identity of one secret value: JWT principal claims, else the value itself."""
    if not isinstance(value, str) or not value:
        return value
    from hermes_cli.auth_constants import _decode_jwt_claims

    claims = _decode_jwt_claims(value)
    principal = {name: claims[name] for name in _PRINCIPAL_CLAIMS
                 if isinstance(claims.get(name), (str, int)) and str(claims[name]).strip()}
    if not principal:
        return value
    issuer = claims.get("iss")
    return {"jwt_principal": principal, "iss": issuer if isinstance(issuer, str) else ""}


def _identity_slice(value: Any) -> Any:
    """*value* with routine fields stripped and secrets reduced to their identity, recursively.

    A refresh token is dropped when a sibling access secret is present: it rotates with that
    secret, whose identity already decides whether the account changed. A record holding only a
    refresh token keeps it — that is the credential discovery would fall back to.
    """
    if isinstance(value, dict):
        has_access_secret = any(
            _is_secret_key(_normalized_key(k)) and not _normalized_key(k).endswith("refresh_token") and v
            for k, v in value.items())
        result = {}
        for key, item in value.items():
            normalized = _normalized_key(key)
            if normalized in _ROUTINE_KEYS:
                continue
            if has_access_secret and normalized.endswith("refresh_token"):
                continue
            result[str(key)] = _secret_identity(item) if _is_secret_key(normalized) else _identity_slice(item)
        return result
    if isinstance(value, list):
        return [_identity_slice(item) for item in value]
    return value


# External credential files a provider's discovery actually reads, keyed by the owning provider
# only — the same scoping the external-process branch applies to a profile's declared files.
_OWN_CREDENTIAL_FILES: dict[str, tuple[str, ...]] = {
    "anthropic": ("~/.claude/.credentials.json",),
    "qwen-oauth": ("~/.qwen/oauth_creds.json",),
    "minimax": ("~/.minimax/credentials.json",),
    "minimax-cn": ("~/.minimax/credentials.json",),
    "minimax-oauth": ("~/.minimax/credentials.json",),
}


def _own_credential_files(provider: str) -> list[str]:
    files = [os.path.expanduser(rel) for rel in _OWN_CREDENTIAL_FILES.get(provider, ())]
    if provider == "anthropic":  # Hermes' own PKCE grant lives beside auth.json
        from hermes_constants import get_hermes_home

        files.append(str(get_hermes_home() / ".anthropic_oauth.json"))
    try:
        from providers import get_provider_profile

        profile = get_provider_profile(provider)
        files += [os.path.expanduser(rel) for rel in getattr(profile, "catalog_credential_files", ()) or ()]
    except Exception:
        pass
    return files


def provider_catalog_identity_parts(provider: str) -> list[str]:
    """Fingerprint parts for a generic provider: its own auth-store identity + its own files.

    The state/pool/suppression slices come through the auth helpers, so the profile store and
    the global-root fallback resolve exactly as credential resolution sees them.
    """
    parts: list[str] = []
    try:
        from hermes_cli.auth import get_provider_auth_state, read_credential_pool, suppressed_credential_sources

        slices = {
            "state": _identity_slice(get_provider_auth_state(provider)),
            "pool": _identity_slice(read_credential_pool(provider)),
            "suppressed": sorted(suppressed_credential_sources(provider)),
        }
        parts.append("auth=" + json.dumps(slices, sort_keys=True, default=str))
    except Exception:
        # An unreadable store is its own identity: discovery cannot use its credentials either,
        # and the picker must not crash on the fingerprint.
        parts.append("auth=unreadable")
    from utils import file_cache_version  # hashed every time: keys a disk cache later processes read

    for path in _own_credential_files(provider):
        try:
            parts.append(f"{path}@{file_cache_version(path, always_digest=True)}")
        except FileNotFoundError:
            parts.append(f"{path}@missing")
        except Exception:
            pass
    return parts


def process_catalog_identity(provider: str) -> tuple[Any | None, list[str]]:
    """``(profile, parts)`` for an external-process provider, else ``(None, [])``.

    Such a provider discovers models through the launched program, so the command / argv env
    overrides and the resolved binary identify the catalog the way an API key identifies an HTTP one.
    """
    from providers import get_provider_profile

    profile = get_provider_profile(provider)
    if profile is None or profile.auth_type != "external_process":
        return None, []
    parts = [f"{ev}={os.environ.get(ev, '')}"
             for ev in (*profile.process_command_env_vars, profile.process_args_env_var) if ev]
    from hermes_cli.auth_external_process import external_process_command_and_path
    _, binary = external_process_command_and_path(profile)
    parts.append(f"binary={os.path.realpath(binary) if binary else ''}")
    return profile, parts
