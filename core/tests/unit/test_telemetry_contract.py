"""ADR-048 — this product's telemetry under the SFU Telemetry Contract (STC 1.0).

What these pin (contract section in brackets):

* Settings are the contract's names [§3]: ``SFU_TELEMETRY_EXPORT``,
  ``OTEL_EXPORTER_OTLP_ENDPOINT``, ``SFU_OTLP_TOKEN_FILE``, ``SFU_ZONE``,
  ``SFU_ENVIRONMENT``, ``SFU_SERVICE_VERSION``. The old ``TELEMETRY_*`` names
  are a deprecated fallback; the contract's win when both are set.
* Export stays off unless an endpoint and a zone are set [§1.2].
* The intake token is read from a file [§3].
* What the product would send conforms: resource attributes [§5] and a log
  record [§6.1]; JSON log lines on stdout [§6.1].

The checker is the contract's own (tests/contract/, a pinned copy).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from src.settings import Settings

CONTRACT = Path(__file__).parents[1] / "contract"


def _stc() -> Any:
    spec = importlib.util.spec_from_file_location(
        "stc_check", CONTRACT / "conformance" / "stc_check.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["stc_check"] = mod
    spec.loader.exec_module(mod)
    return mod


stc = _stc()

CONTRACT_ENV = {
    "SFU_TELEMETRY_EXPORT": "otlp",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://intake.example:4318",
    "SFU_ZONE": "hr-enclave",
    "SFU_ENVIRONMENT": "pilot",
    "SFU_SERVICE_VERSION": "abc1234",
}
OLD_ENV = (
    "TELEMETRY_EXPORT",
    "TELEMETRY_OTLP_ENDPOINT",
    "TELEMETRY_ZONE",
    "TELEMETRY_ENVIRONMENT",
    "TELEMETRY_SERVICE_VERSION",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for k in (*CONTRACT_ENV, "SFU_OTLP_TOKEN_FILE", *OLD_ENV):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_the_pinned_contract_copy_is_intact() -> None:
    for line in (CONTRACT / "SHA256SUMS").read_text().splitlines():
        digest, _, name = line.partition("  ")
        assert (
            hashlib.sha256((CONTRACT / name).read_bytes()).hexdigest() == digest
        ), name


def test_settings_read_the_contract_names(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = tmp_path / "otlp-token"
    token.write_text("t0k3n\n")
    for k, v in CONTRACT_ENV.items():
        clean_env.setenv(k, v)
    clean_env.setenv("SFU_OTLP_TOKEN_FILE", str(token))
    s = Settings(_env_file=None)
    assert s.telemetry_export == "otlp"
    assert s.telemetry_otlp_endpoint == "http://intake.example:4318"
    assert (s.telemetry_zone, s.telemetry_environment, s.telemetry_service_version) == (
        "hr-enclave",
        "pilot",
        "abc1234",
    )
    assert s.telemetry_otlp_token_file == str(token)


def test_the_contract_names_win_over_the_deprecated_ones(
    clean_env: pytest.MonkeyPatch,
) -> None:
    clean_env.setenv("TELEMETRY_EXPORT", "console")
    clean_env.setenv("SFU_TELEMETRY_EXPORT", "otlp")
    clean_env.setenv("TELEMETRY_ZONE", "old-zone")
    clean_env.setenv("SFU_ZONE", "hr-enclave")
    s = Settings(_env_file=None)
    assert (s.telemetry_export, s.telemetry_zone) == ("otlp", "hr-enclave")


def test_there_is_no_default_endpoint(clean_env: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None).telemetry_otlp_endpoint == ""


@pytest.mark.parametrize("missing", ["telemetry_otlp_endpoint", "telemetry_zone"])
def test_export_stays_off_until_endpoint_and_zone_are_set(missing: str) -> None:
    from src.telemetry import telemetry_config

    s = Settings(
        _env_file=None,
        telemetry_export="otlp",
        telemetry_otlp_endpoint=(
            "" if missing == "telemetry_otlp_endpoint" else "http://intake.example:4318"
        ),
        telemetry_zone="" if missing == "telemetry_zone" else "hr-enclave",
    )
    assert telemetry_config(s, "api").export == "off"


def test_the_token_comes_from_its_file(tmp_path: Path) -> None:
    from src.telemetry import telemetry_config

    token = tmp_path / "otlp-token"
    token.write_text("t0k3n\n")
    cfg = telemetry_config(
        Settings(
            _env_file=None,
            telemetry_export="otlp",
            telemetry_otlp_endpoint="http://intake.example:4318",
            telemetry_zone="hr-enclave",
            telemetry_otlp_token_file=str(token),
        ),
        "api",
    )
    assert cfg.export == "otlp"
    assert cfg.otlp_headers() == {"authorization": "Bearer t0k3n"}


def _otlp_logs(
    resource_attrs: dict[str, Any], record_attrs: dict[str, str]
) -> dict[str, Any]:
    def a(k: str, v: Any) -> dict[str, Any]:
        return {"key": k, "value": {"stringValue": str(v)}}

    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [a(k, v) for k, v in resource_attrs.items()]
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": "1795860000000000000",
                                "severityText": "INFO",
                                "body": {"stringValue": "x"},
                                "attributes": [
                                    a(k, v) for k, v in record_attrs.items()
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }


@pytest.mark.parametrize("service", ["api", "worker", "frontend"])
def test_what_each_process_would_send_conforms(service: str) -> None:
    from sfu_telemetry.tracing import build_resource

    from src.telemetry import telemetry_config

    cfg = telemetry_config(
        Settings(
            _env_file=None,
            telemetry_export="otlp",
            telemetry_otlp_endpoint="http://intake.example:4318",
            telemetry_zone="hr-enclave",
            telemetry_environment="pilot",
            telemetry_service_version="abc1234",
        ),
        service,
    )
    attrs = {
        k: v
        for k, v in build_resource(cfg).attributes.items()
        if not k.startswith("telemetry.sdk")
    }
    body = _otlp_logs(attrs, {"event.name": "parse_resume.ok"})
    assert stc.check_otlp(body, "logs") == []
    assert attrs["sfu.data_class.max"] == "S"


def test_json_log_lines_conform() -> None:
    from sfu_telemetry import TelemetryConfig
    from sfu_telemetry.logs import JsonFormatter

    fmt = JsonFormatter(
        TelemetryConfig(service_name="recruiter-api", data_class_max="S")
    )
    lines = []
    for msg, args in (("parse_resume.ok job_id=%s", ("3f1c",)), ("plain message", ())):
        rec = logging.LogRecord("src.x", logging.INFO, __file__, 1, msg, args, None)
        lines.append(fmt.format(rec))
    assert stc.check_log_lines("\n".join(lines)) == []
    assert json.loads(lines[0])["event.name"] == "parse_resume.ok"
