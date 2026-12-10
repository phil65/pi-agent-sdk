"""Strict models (`extra="forbid"`) only when PI_AGENT_SDK_STRICT_MODELS=1 is set."""

import os
import subprocess
import sys

import pytest

from pi_agent_sdk import models


# Importing pytest first must not switch strict mode on (it did up to 0.3.0).
PROBE = (
    "import pytest, pi_agent_sdk.models as m; "
    "print(m.STRICT_MODELS, m.PiBaseModel.model_config['extra'])"
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "False ignore"), ("0", "False ignore"), ("1", "True forbid")],
)
def test_strict_mode_follows_the_environment_variable(value: str | None, expected: str):
    env = {k: v for k, v in os.environ.items() if k != "PI_AGENT_SDK_STRICT_MODELS"}
    if value is not None:
        env["PI_AGENT_SDK_STRICT_MODELS"] = value
    result = subprocess.run(
        [sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == expected


def test_our_suite_runs_strict():
    """tests/conftest.py sets the variable before the models are imported."""
    assert models.STRICT_MODELS
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        models.TurnStartEvent.model_validate({"type": "turn_start", "newField": 1})
