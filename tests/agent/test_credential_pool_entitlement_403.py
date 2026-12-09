"""Credential-pool rotation on an entitlement-shaped 403.

Regression for #166644: with two Anthropic OAuth rows, a lapsed-plan 403
(``permission_error`` / ``oauth_not_allowed_for_organization``) on the first
row never rotated past it — the call failed (or fell through to the fallback
chain) and the next turn's selection handed out the same dead row again, while
a healthy row sat next to it in the pool. The recovery now benches the lapsed
row and swaps onto the healthy one; refresh is still skipped, and a pool with
nothing to rotate to fails fast exactly as before.
"""

from agent.agent_runtime_helpers import recover_with_credential_pool
from agent.credential_pool import CredentialPool, PooledCredential

LAPSED_BODY = {
    "message": "OAuth authentication is currently not allowed for this organization.",
    "reason": "permission_error",
    "code": "oauth_not_allowed_for_organization",
}


def _row(provider, row_id, key, priority):
    return PooledCredential(
        provider=provider,
        id=row_id,
        label=f"{provider} oauth {row_id}",
        auth_type="oauth",
        priority=priority,
        source="test",
        access_token=key,
        refresh_token=f"rt-{row_id}",
    )


class _Agent:
    log_prefix = ""
    _interrupt_requested = False

    def __init__(self, provider, pool, entry, api_mode):
        self.provider = provider
        self.api_mode = api_mode
        self.model = "test-model"
        self.base_url = None
        self._credential_pool = pool
        self.api_key = entry.runtime_api_key
        self._credential_pool_entry_id = entry.id
        self.swapped = []

    def _is_entitlement_failure(self, *_a):
        return False

    def _swap_credential(self, entry):
        self.api_key = entry.runtime_api_key
        self._credential_pool_entry_id = entry.id
        self.swapped.append(entry.id)
        return True

    def _vprint(self, *_a, **_k):
        pass

    def _touch_activity(self, *_a):
        pass


def _recover(agent, status_code, error_context):
    return recover_with_credential_pool(
        agent,
        status_code=status_code,
        has_retried_429=False,
        error_context=dict(error_context),
    )


def _entry(pool, row_id):
    return next(e for e in pool.entries() if e.id == row_id)


def test_entitlement_403_rotates_to_healthy_row(monkeypatch):
    """A lapsed-plan 403 benches the dead row and swaps onto the healthy one."""
    pool = CredentialPool(
        "anthropic",
        [
            _row("anthropic", "row-a", "sk-ant-a", 0),
            _row("anthropic", "row-b", "sk-ant-b", 1),
        ],
    )
    agent = _Agent("anthropic", pool, _entry(pool, "row-a"), "anthropic_messages")
    refresh_calls = []
    monkeypatch.setattr(
        pool,
        "try_refresh_matching",
        lambda **kwargs: refresh_calls.append(kwargs) or None,
    )

    recovered, _ = _recover(agent, 403, LAPSED_BODY)

    assert recovered is True
    assert agent.api_key == "sk-ant-b"
    assert agent.swapped == ["row-b"]
    assert _entry(pool, "row-a").last_status == "exhausted"
    assert refresh_calls == [], "an entitlement 403 must never mint a refresh"


def test_entitlement_403_single_row_fails_fast():
    """With nothing to rotate to, the 403 fails — but the dead row is still benched.

    ``mark_exhausted_and_rotate`` marks before it selects, so the single row
    ends up exhausted exactly like the 401 dead-grant path leaves it; a sole
    credential's bench is capped to 60 s (``EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS``),
    so a renewed plan recovers quickly instead of being retried every turn.
    """
    pool = CredentialPool("anthropic", [_row("anthropic", "row-a", "sk-ant-a", 0)])
    agent = _Agent("anthropic", pool, _entry(pool, "row-a"), "anthropic_messages")

    recovered, _ = _recover(agent, 403, LAPSED_BODY)

    assert recovered is False
    assert agent.api_key == "sk-ant-a"
    assert agent.swapped == []
    assert _entry(pool, "row-a").last_status == "exhausted"


def test_entitlement_403_rotates_until_the_pool_is_spent():
    """Rotation is bounded: once every row is benched the failure surfaces."""
    pool = CredentialPool(
        "anthropic",
        [
            _row("anthropic", "row-a", "sk-ant-a", 0),
            _row("anthropic", "row-b", "sk-ant-b", 1),
        ],
    )
    agent = _Agent("anthropic", pool, _entry(pool, "row-a"), "anthropic_messages")

    assert _recover(agent, 403, LAPSED_BODY)[0] is True
    assert agent.api_key == "sk-ant-b"

    recovered, _ = _recover(agent, 403, LAPSED_BODY)

    assert recovered is False
    assert agent.api_key == "sk-ant-b"
    assert _entry(pool, "row-a").last_status == "exhausted"
    assert _entry(pool, "row-b").last_status == "exhausted"


def test_non_entitlement_403_still_takes_the_refresh_path(monkeypatch):
    """A 403 that is not entitlement-shaped must not rotate — it refreshes."""
    pool = CredentialPool(
        "openai-codex",
        [
            _row("openai-codex", "row-a", "sk-codex-a", 0),
            _row("openai-codex", "row-b", "sk-codex-b", 1),
        ],
    )
    agent = _Agent("openai-codex", pool, _entry(pool, "row-a"), "codex_responses")
    refresh_calls = []
    monkeypatch.setattr(
        pool,
        "try_refresh_matching",
        lambda **kwargs: refresh_calls.append(kwargs) or _entry(pool, "row-a"),
    )

    recovered, _ = _recover(agent, 403, {"message": "forbidden"})

    assert recovered is True
    assert len(refresh_calls) == 1
    assert agent.api_key == "sk-codex-a"
    assert _entry(pool, "row-a").last_status is None
    assert _entry(pool, "row-b").last_status is None
