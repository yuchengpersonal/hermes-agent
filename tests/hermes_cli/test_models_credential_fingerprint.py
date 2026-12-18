"""A provider's cached /model catalog is keyed on its own credential identity only.

Regression for #129094: Claude Code rewrites ``~/.claude/.credentials.json`` on every OAuth
refresh, and that file was folded into every provider's catalog fingerprint, so the DirectSDK
picker kept dropping its live list. A process provider is keyed on its own declared files only.

Regression for #171608: the generic branch digested the whole ``auth.json`` plus every
provider's external credential files into every provider's fingerprint, so any routine auth-store
write (pool cooldowns/counters, the ``updated_at`` every save bumps) discarded every cached
catalog. A generic provider is keyed on its own auth-store identity slice and its own files.
"""

from __future__ import annotations

import base64
import json

import pytest

import providers as _providers
from providers.base import ProviderProfile


@pytest.fixture
def process_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _providers._discover_providers()
    monkeypatch.setattr(_providers, "_REGISTRY", dict(_providers._REGISTRY))
    monkeypatch.setattr(_providers, "_ALIASES", dict(_providers._ALIASES))
    monkeypatch.setattr(_providers, "_PROVIDER_LIST_CACHE", None)
    _providers.register_provider(ProviderProfile(
        name="fp-process", auth_type="external_process", base_url="process://fp-process",
        process_command="fp-process-cli-not-installed", catalog_credential_files=("~/.fp-process/account.json",),
    ))
    return tmp_path


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_vendor_token_rewrite_keeps_the_process_catalog_fingerprint(process_provider):
    from hermes_cli.models import _credential_fingerprint

    _write(process_provider / ".claude" / ".credentials.json", '{"accessToken": "a"}')
    before = _credential_fingerprint("fp-process")
    _write(process_provider / ".claude" / ".credentials.json", '{"accessToken": "b"}')

    assert _credential_fingerprint("fp-process") == before


def test_the_profiles_own_credential_file_still_invalidates(process_provider):
    from hermes_cli.models import _credential_fingerprint

    _write(process_provider / ".fp-process" / "account.json", '{"account": "one"}')
    before = _credential_fingerprint("fp-process")
    _write(process_provider / ".fp-process" / "account.json", '{"account": "two"}')

    assert _credential_fingerprint("fp-process") != before


@pytest.mark.platforms("posix")
def test_retargeting_an_override_symlink_invalidates(process_provider, monkeypatch):
    # The override text stays the same while an upgrade repoints the symlink it names.
    from hermes_cli.models import _credential_fingerprint

    monkeypatch.setattr(_providers._REGISTRY["fp-process"], "process_command_env_vars", ("FP_PROCESS_COMMAND",))
    for version in ("1", "2"):
        _write(process_provider / "versions" / version / "fp", "#!/bin/sh\n")
        (process_provider / "versions" / version / "fp").chmod(0o755)
    link = process_provider / "bin" / "fp"
    link.parent.mkdir()
    link.symlink_to(process_provider / "versions" / "1" / "fp")
    monkeypatch.setenv("FP_PROCESS_COMMAND", str(link))
    before = _credential_fingerprint("fp-process")
    link.unlink()
    link.symlink_to(process_provider / "versions" / "2" / "fp")

    assert _credential_fingerprint("fp-process") != before


def _jwt(claims):
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


@pytest.fixture
def auth_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    # Not home/.hermes: the auth store's pytest seat belt refuses that exact shape.
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return home, hermes_home


def _store():
    return {
        "version": 1,
        "updated_at": "2026-12-18T10:00:00+00:00",
        "active_provider": "openrouter",
        "providers": {
            "nous": {
                "access_token": _jwt({"iss": "nous", "sub": "user-1", "exp": 111}),
                "refresh_token": "nous-refresh-1",
                "obtained_at": "2026-12-18T09:00:00+00:00",
                "expires_at": "2026-12-18T11:00:00+00:00",
                "user_id": "user-1",
                "account_tier": "pro",
            },
            "xai-oauth": {"tokens": {"access_token": "xai-token-1", "refresh_token": "xai-r1"}},
        },
        "credential_pool": {
            "openrouter": [{
                "id": "or1", "label": "main", "auth_type": "api_key", "priority": 0,
                "source": "manual", "access_token": "sk-or-pool-key-1",
                "request_count": 3, "last_status": "ok",
            }],
            "anthropic": [{
                "id": "an1", "label": "claude", "auth_type": "oauth", "priority": 0,
                "source": "claude_code", "secret_fingerprint": "sha256:aaaa",
                "request_count": 10, "last_status": "exhausted",
                "last_status_at": 1766000000, "model_cooldowns": {"m": 1766003600},
            }],
        },
        "suppressed_sources": {},
    }


def _write_store(hermes_home, store):
    (hermes_home / "auth.json").write_text(json.dumps(store), encoding="utf-8")


def test_routine_auth_store_writes_keep_the_generic_fingerprint(auth_home):
    from hermes_cli.models import _credential_fingerprint

    _home, hermes_home = auth_home
    _write_store(hermes_home, _store())
    before = _credential_fingerprint("openrouter")

    store = _store()
    store["updated_at"] = "2026-12-18T10:05:00+00:00"  # bumped by every _save_auth_store
    store["credential_pool"]["anthropic"][0].update(
        request_count=99, last_status="ok", last_status_at=1766009999, model_cooldowns={})
    store["providers"]["xai-oauth"]["tokens"]["access_token"] = "xai-token-2"
    store["credential_pool"]["openrouter"][0].update(
        request_count=42, last_status="exhausted", last_status_at=1766010000,
        last_error_code=429, model_cooldowns={"x": 1766013600})
    _write_store(hermes_home, store)

    assert _credential_fingerprint("openrouter") == before


def test_another_providers_credential_file_keeps_the_generic_fingerprint(auth_home):
    from hermes_cli.models import _credential_fingerprint

    home, hermes_home = auth_home
    _write_store(hermes_home, _store())
    before = _credential_fingerprint("openrouter")

    _write(home / ".claude" / ".credentials.json", '{"claudeAiOauth": {"accessToken": "a"}}')
    _write(home / ".codex" / "auth.json", '{"tokens": {"access_token": "a"}}')

    assert _credential_fingerprint("openrouter") == before
    # The owning provider still rekeys on its own file.
    anthropic_before = _credential_fingerprint("anthropic")
    _write(home / ".claude" / ".credentials.json", '{"claudeAiOauth": {"accessToken": "b"}}')
    assert _credential_fingerprint("anthropic") != anthropic_before


def test_own_credential_change_rekeys_the_generic_fingerprint(auth_home):
    from hermes_cli.models import _credential_fingerprint

    _home, hermes_home = auth_home
    _write_store(hermes_home, _store())
    before = _credential_fingerprint("openrouter")

    store = _store()
    store["credential_pool"]["openrouter"][0]["access_token"] = "sk-or-pool-key-2"
    _write_store(hermes_home, store)

    assert _credential_fingerprint("openrouter") != before


def test_jwt_rotation_keeps_the_fingerprint_but_an_account_switch_rekeys(auth_home):
    from hermes_cli.models import _credential_fingerprint

    _home, hermes_home = auth_home
    _write_store(hermes_home, _store())
    before = _credential_fingerprint("nous")

    store = _store()
    store["providers"]["nous"].update(
        access_token=_jwt({"iss": "nous", "sub": "user-1", "exp": 222}),
        refresh_token="nous-refresh-2",
        obtained_at="2026-12-18T10:30:00+00:00",
        expires_at="2026-12-18T12:30:00+00:00")
    _write_store(hermes_home, store)
    assert _credential_fingerprint("nous") == before

    store["providers"]["nous"].update(
        access_token=_jwt({"iss": "nous", "sub": "user-2", "exp": 333}), user_id="user-2")
    _write_store(hermes_home, store)
    assert _credential_fingerprint("nous") != before
