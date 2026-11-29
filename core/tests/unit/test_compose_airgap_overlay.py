"""``compose.airgap.yml``: the posture of an airgapped deployment.

The product owner's direction (2026-11-28): no tailnet, and the target is
airgapped. Taleo (ADR-046) is the one internet egress the product makes, and
it is switched on in the live ``.env``. On an airgapped box it can only fail,
so the overlay forces it off. An ``environment:`` entry overrides
``env_file``, so a stale ``TALEO_ENABLED=true`` in ``.env`` cannot win. Manual
Taleo PDF and roster upload keep working: they never leave the box.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _overlay() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(
        (_REPO_ROOT / "compose.airgap.yml").read_text()
    )
    return data


@pytest.mark.parametrize("name", ["api", "worker"])
def test_taleo_is_forced_off_where_it_could_run(name: str) -> None:
    env = _overlay()["services"][name]["environment"]
    assert str(env["TALEO_ENABLED"]).lower() == "false"


def test_the_overlay_only_turns_things_off() -> None:
    # It must not quietly point the product somewhere: no URL, host or endpoint.
    text = (_REPO_ROOT / "compose.airgap.yml").read_text()
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        assert "http" not in line, line
