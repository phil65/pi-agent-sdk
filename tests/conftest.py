"""Shared pytest fixtures."""

import os


# Our own suite runs the models strict, so fields they lack fail the tests.
# Set before the first import of pi_agent_sdk.models: it is read once, at import time.
os.environ["PI_AGENT_SDK_STRICT_MODELS"] = "1"
