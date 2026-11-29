"""Full integration with an SFU observability zone: the compose overlays.

``compose.telemetry.yml`` (ADR-048) already exports telemetry. Integrating
fully adds two paths, each in its own overlay so a box can take one:

* **audit trail** (``compose.observability.yml``) — the zone's audit-shipper
  reads ``audit_log`` (with a SELECT-only role) over the zone's internal audit
  network. Postgres is the ONLY container that joins it.
* **model gateway** (``compose.gateway.yml``) — the worker, the only process
  that calls a model, sends every call to the zone gateway with this product's
  class-S key. The key is a read-only mounted file, given to nothing else. A
  box whose zone gateway cannot reach its GPU host (the pilot, 2026-11-29)
  takes the audit trail without this file.

``compose.observability.stub.yml`` is lab-only: it lets the zone gateway reach
the offline stub on the zone's internal models network.

And ``compose.telemetry.yml`` must name the zone on every container. On a host
several zones share, the log agent of the zone that owns the host takes every
unlabelled line: recruiter's class-S logs landed in aria-lab-dev, a class-I
zone, on 2026-11-28.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
APP = ("api", "worker", "frontend")
DATASTORES = ("postgres", "neo4j", "redis")
KEY_PATH = "/run/secrets/llm_api_key"


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((REPO / name).read_text())
    return data


def _networks(svc: dict[str, Any]) -> set[str]:
    nets = svc.get("networks") or {}
    return set(nets) if isinstance(nets, dict) else set(nets)


# ── compose.telemetry.yml: logs go to the zone the box is configured for ────


def test_the_telemetry_overlay_requires_a_zone_instead_of_defaulting_one() -> None:
    text = (REPO / "compose.telemetry.yml").read_text()
    assert "${SFU_ZONE:?" in text
    assert "dev-zone" not in text


@pytest.mark.parametrize("name", APP)
def test_every_app_container_names_its_zone_and_class_s(name: str) -> None:
    svc = _load("compose.telemetry.yml")["services"][name]
    assert "SFU_ZONE" in str(svc["labels"]["sfu.zone"])
    assert svc["labels"]["sfu.data_class"] == "S"
    listed = svc["logging"]["options"]["labels"].split(",")
    assert "sfu.zone" in listed
    assert "sfu.data_class" in listed


# ── compose.observability.yml: the audit path ───────────────────────────────


def test_postgres_is_the_only_container_on_the_audit_network() -> None:
    data = _load("compose.observability.yml")
    (audit,) = [
        k for k, v in data["networks"].items() if "AUDIT" in str(v.get("name", ""))
    ]
    assert data["networks"][audit]["external"] is True
    on_audit = [n for n, s in data["services"].items() if audit in _networks(s)]
    assert on_audit == ["postgres"]


def test_postgres_keeps_its_default_network_and_never_joins_telemetry() -> None:
    nets = _networks(_load("compose.observability.yml")["services"]["postgres"])
    assert "default" in nets
    assert not any("telemetry" in n for n in nets)


def test_no_other_datastore_appears_in_the_overlay() -> None:
    services = _load("compose.observability.yml")["services"]
    for name in ("neo4j", "redis"):
        assert name not in services


def test_the_audit_overlay_carries_only_the_audit_path() -> None:
    # A box can take the audit trail without the gateway (no key required).
    assert list(_load("compose.observability.yml")["services"]) == ["postgres"]


# ── compose.gateway.yml: the model path ───────────────────────────────────────


def test_the_worker_calls_the_zone_gateway_over_the_v1_api() -> None:
    env = _load("compose.gateway.yml")["services"]["worker"]["environment"]
    assert env["LLM_BASE_URL"] == "http://model-gateway:8080/v1"
    assert env["LLM_API_KEY_FILE"] == KEY_PATH
    # The gateway serves only the OpenAI-compatible /v1 routes.
    assert str(env["LLM_OLLAMA_NATIVE"]).lower() == "false"


def test_the_worker_gets_the_key_as_a_read_only_file() -> None:
    vols = _load("compose.gateway.yml")["services"]["worker"]["volumes"]
    (mount,) = [v for v in vols if KEY_PATH in str(v)]
    assert str(mount).endswith(f"{KEY_PATH}:ro")
    assert "${SFU_GATEWAY_KEY_FILE:?" in str(mount)


@pytest.mark.parametrize("name", ["api", "frontend"])
def test_no_other_container_receives_the_key(name: str) -> None:
    svc = _load("compose.gateway.yml")["services"].get(name, {})
    assert KEY_PATH not in str(svc)


# ── compose.observability.stub.yml: lab only ────────────────────────────────


def test_the_lab_stub_joins_the_zone_models_network_as_recruiter_llmstub() -> None:
    data = _load("compose.observability.stub.yml")
    assert list(data["services"]) == ["llmstub"]
    nets = data["services"]["llmstub"]["networks"]
    (models,) = [k for k in nets if k != "default"]
    assert data["networks"][models]["external"] is True
    assert "MODELS" in str(data["networks"][models]["name"])
    assert nets[models]["aliases"] == ["recruiter-llmstub"]


def test_the_telemetry_network_follows_the_zone() -> None:
    # One zone per box joins the standard `sfu-telemetry`; a host several zones
    # share (the lab) names each zone's network, e.g. sfu-telemetry-sfu-dc-sim.
    net = _load("compose.telemetry.yml")["networks"]["sfu-telemetry"]
    assert net["external"] is True
    assert net["name"] == "${SFU_TELEMETRY_NETWORK:-sfu-telemetry}"
