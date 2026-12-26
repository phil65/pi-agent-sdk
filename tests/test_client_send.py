"""Request cleanup during writes, independent of a pi subprocess."""

import asyncio
from unittest.mock import Mock

import pytest
from stdiorpc import StdioChannel

from pi_agent_sdk.client import RpcClient


@pytest.mark.parametrize("error", [asyncio.CancelledError, TypeError])
async def test_an_interrupted_write_leaves_no_pending_request(error):
    client = RpcClient()
    channel = Mock(spec=StdioChannel)
    channel.send.side_effect = error
    client._channel = channel

    with pytest.raises(error):
        await client.abort()

    channel.send.assert_awaited_once()
    assert not client._pending
