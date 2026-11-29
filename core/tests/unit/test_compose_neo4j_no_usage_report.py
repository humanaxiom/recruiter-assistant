"""Neo4j never phones home.

Neo4j 5 Community sends anonymous usage data to Neo4j by default. The live
box's debug.log said so on 2026-11-25: "Anonymous Usage Data is being sent to
Neo4j". That is an outbound internet call from the container holding the
candidate graph, which CLAUDE.md forbids ("never a quiet import") and which
cannot exist on the airgapped deployment the product owner is aiming for.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _neo4j_env() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(
        (_REPO_ROOT / "docker-compose.yml").read_text()
    )
    env: dict[str, Any] = data["services"]["neo4j"]["environment"]
    return env


def test_neo4j_usage_reporting_is_switched_off() -> None:
    assert str(_neo4j_env()["NEO4J_dbms_usage__report_enabled"]).lower() == "false"
