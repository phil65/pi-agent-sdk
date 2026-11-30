"""Pi Agent SDK: unofficial async Python client for the pi coding agent's RPC mode.

Not affiliated with or endorsed by the pi project (https://github.com/earendil-works/pi).
"""

from importlib.metadata import version

__version__ = version("pi-agent-sdk")
__title__ = "Pi Agent SDK"

__author__ = "Philipp Temminghoff"
__author_email__ = "philipptemminghoff@googlemail.com"
__copyright__ = "Copyright (c) 2026 Philipp Temminghoff"
__license__ = "MIT"
__url__ = "https://github.com/phil65/pi-agent-sdk"

from pi_agent_sdk.client import RpcClient, RpcClientOptions, RpcError

__all__ = [
    "RpcClient",
    "RpcClientOptions",
    "RpcError",
    "__version__",
]
