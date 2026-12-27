"""server/discover protocol-version negotiation: a -32022 answer is terminal,
a legacy peer that does not understand discovery still falls back."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp import MCPError

from tools.mcp.connection import MCPServerTask


@pytest.mark.parametrize("mode", ["auto", "modern"])
def test_discover_version_mismatch_is_not_masked_by_initialize(mode: str) -> None:
    task = MCPServerTask("local-test")
    task._config = {"protocol": mode}
    mismatch = MCPError(
        -32022, "Unsupported protocol version",
        {"supported": ["2099-01-01"], "requested": "2026-07-28"},
    )
    session = AsyncMock()
    session.discover.side_effect = mismatch
    session.initialize.side_effect = MCPError(-32601, "Unexpected initialize")

    with pytest.raises(MCPError) as caught:
        asyncio.run(task._negotiate_session(session, 2))

    assert caught.value is mismatch
    session.initialize.assert_not_awaited()


def test_legacy_peer_still_falls_back_to_initialize() -> None:
    task = MCPServerTask("local-test")
    task._config = {"protocol": "auto"}
    session = AsyncMock()
    session.discover.side_effect = MCPError(-32601, "Method not found")

    result = asyncio.run(task._negotiate_session(session, 2))

    assert result is session.initialize.return_value
    session.initialize.assert_awaited_once_with()
