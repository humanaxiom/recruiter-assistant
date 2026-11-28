#!/usr/bin/env python3
"""Check telemetry against the SFU Telemetry Contract (contract/SPEC.md).

Python 3.10+, standard library only, so any repository or CI job can run it,
whatever language the producer is written in.

    stc_check.py events  <file.jsonl> [--schema stc-agent/1|stc-audit/1]
        local hash-chained records (SPEC §7): schema + chain
    stc_check.py logs    <file.jsonl>
        local JSON log lines (SPEC §6.1): schema; non-JSON lines are findings
    stc_check.py otlp    <payload.json> --signal logs|traces|metrics [--classification <csv>]
        an OTLP/HTTP JSON request body a producer would send (SPEC §4-§8)
    stc_check.py classification <csv> [--baseline <csv>]
        a classification table (SPEC §4): structure, values, ordering; with
        --baseline, that it is no looser than the baseline (a unit may only tighten)

Exit 0 when the input conforms, 1 when it does not, 2 on a usage error.
Each finding is printed as `<location>: <code>: <detail>`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTRACT = Path(__file__).resolve().parents[1]
CONVENTIONS: dict[str, Any] = json.loads((CONTRACT / "conventions.json").read_text(encoding="utf-8"))
SCHEMAS = {
    "stc-agent/1": CONTRACT / "schemas" / "stc-agent-1.schema.json",
    "stc-audit/1": CONTRACT / "schemas" / "stc-audit-1.schema.json",
    "stc-log/1": CONTRACT / "schemas" / "stc-log-1.schema.json",
}
GENESIS = "0" * 64
CLASSIFICATION_CSV = CONTRACT / "classification" / "classification.csv"

# ── classification table (SPEC §4; contract/classification/) ─────────────────
COLUMNS = ["code", "rank", "proposed_name", "sfu_level", "definition", "examples", "content_levels",
           "debug_environments", "export", "cross_unit", "model_use", "user_ids", "retention_logs_days",
           "retention_traces_days", "retention_provenance_years", "status", "decided_by", "decided_on", "notes"]  # fmt: skip
# Each rule column, its values from loosest to strictest.
STRICTNESS = {
    "export": ["records", "counts", "none"],
    "cross_unit": ["records", "counts", "none"],
    "model_use": ["any", "approved_hosts", "none"],
    "user_ids": ["pseudonymised", "none"],
}
CONTENT_LEVELS = ["minimal", "standard", "debug"]
ENVIRONMENTS = ["dev", "test", "pilot", "prod"]


def _set(cell: str) -> list[str]:
    return [] if cell.strip() in ("", "none") else [x.strip() for x in cell.split(";") if x.strip()]


def read_classification(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def classification_findings(rows: list[dict[str, str]], label: str = "classification",
                            baseline: list[dict[str, str]] | None = None) -> list[Finding]:  # fmt: skip
    """Structure, values and ordering of a classification table; with a
    baseline, that no class is looser than the baseline's (SPEC §4)."""
    out: list[Finding] = []
    if not rows:
        return [Finding(label, "empty", "no classes")]
    if list(rows[0].keys()) != COLUMNS:
        return [Finding(label, "columns", f"expected exactly {', '.join(COLUMNS)}")]
    codes = [r["code"] for r in rows]
    for n, r in enumerate(rows, start=2):
        where = f"{label}:{n}"
        if not re.fullmatch(r"[A-Z]", r["code"]):
            out.append(Finding(where, "bad_code", f"{r['code']!r} must be one capital letter"))
        if r["rank"] != str(n - 2):
            out.append(Finding(where, "bad_rank", "ranks must be 0, 1, 2 ... in row order (least to most restricted)"))
        levels = _set(r["content_levels"])
        if "minimal" not in levels or any(x not in CONTENT_LEVELS for x in levels):
            out.append(Finding(where, "bad_content_levels", f"{r['content_levels']!r}: minimal plus any of {CONTENT_LEVELS}"))
        envs = _set(r["debug_environments"])
        if any(x not in ENVIRONMENTS for x in envs) or (envs and "debug" not in levels):
            out.append(Finding(where, "bad_debug_environments", f"{r['debug_environments']!r}"))
        for col, values in STRICTNESS.items():
            if r[col] not in values:
                out.append(Finding(where, f"bad_{col}", f"{r[col]!r} is not one of {values}"))
        for col in ("retention_logs_days", "retention_traces_days", "retention_provenance_years"):
            if r[col] != "TBD" and not re.fullmatch(r"[0-9]{1,5}", r[col]):
                out.append(Finding(where, f"bad_{col}", f"{r[col]!r}: a whole number or TBD"))
        if r["status"] not in ("proposed", "confirmed"):
            out.append(Finding(where, "bad_status", f"{r['status']!r}: proposed or confirmed"))
        if r["status"] == "confirmed" and not (r["decided_by"].strip() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["decided_on"])):
            out.append(Finding(where, "unrecorded_decision", "a confirmed class needs decided_by and decided_on (YYYY-MM-DD)"))
    if len(set(codes)) != len(codes):
        out.append(Finding(label, "duplicate_code", ", ".join(codes)))
    # A more restricted class is never looser than a less restricted one.
    for lo, hi in zip(rows, rows[1:]):
        out += _looser(hi, lo, f"{label}:{hi['code']}", f"than {lo['code']}", "order_violation")
    if baseline is not None:
        if [r["code"] for r in baseline] != codes:
            out.append(Finding(label, "codes_changed", "a unit keeps the contract's codes and order; it may only tighten rules"))
        else:
            for mine, base in zip(rows, baseline):
                out += _looser(mine, base, f"{label}:{mine['code']}", "than the baseline", "looser_than_baseline")
    return out


def _looser(a: dict[str, str], b: dict[str, str], where: str, what: str, code: str) -> list[Finding]:
    """Findings where row a allows more than row b."""
    out = []
    for col, values in STRICTNESS.items():
        if a[col] in values and b[col] in values and values.index(a[col]) < values.index(b[col]):
            out.append(Finding(where, code, f"{col}={a[col]} is looser {what} ({b[col]})"))
    extra = set(_set(a["content_levels"])) - set(_set(b["content_levels"]))
    if extra:
        out.append(Finding(where, code, f"content_levels add {sorted(extra)} {what}"))
    extra = set(_set(a["debug_environments"])) - set(_set(b["debug_environments"]))
    if extra:
        out.append(Finding(where, code, f"debug_environments add {sorted(extra)} {what}"))
    return out


def load_classes(path: Path = CLASSIFICATION_CSV) -> dict[str, dict[str, str]]:
    rows = read_classification(path)
    bad = classification_findings(rows, path.name)
    if bad:
        raise SystemExit("invalid classification table:\n" + "\n".join(map(str, bad)))
    return {r["code"]: r for r in rows}


CLASSES = load_classes()


@dataclass(frozen=True)
class Finding:
    where: str
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.where}: {self.code}: {self.detail}"


# ── a small JSON Schema subset (what contract/schemas/ uses) ─────────────────
_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool, "null": type(None),
    "integer": int, "number": (int, float),
}  # fmt: skip


def _is_type(value: Any, name: str) -> bool:
    if name in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[name])


def schema_errors(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    errs: list[str] = []
    types = schema.get("type")
    if types is not None:
        names = types if isinstance(types, list) else [types]
        if not any(_is_type(value, t) for t in names):
            return [f"{path}: expected {'/'.join(names)}"]
    if "const" in schema and value != schema["const"]:
        errs.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errs.append(f"{path}: shorter than {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append(f"{path}: does not match {schema['pattern']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "minimum" in schema:
        if value < schema["minimum"]:
            errs.append(f"{path}: below {schema['minimum']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errs.append(f"{path}: missing {key!r}")
        props = schema.get("properties", {})
        for key, sub in value.items():
            if key in props:
                errs.extend(schema_errors(sub, props[key], f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected {key!r}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errs.extend(schema_errors(item, schema["items"], f"{path}[{i}]"))
    return errs


def load_schema(name: str) -> dict[str, Any]:
    return json.loads(SCHEMAS[name].read_text(encoding="utf-8"))


# ── local records (SPEC §6.1, §7) ────────────────────────────────────────────
def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def chain_hash(prev: str, record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k not in ("prev_hash", "row_hash")}
    return hashlib.sha256(prev.encode() + canonical(body)).hexdigest()


def _json_lines(text: str, label: str) -> tuple[list[tuple[int, Any]], list[Finding]]:
    rows, findings = [], []
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append((n, json.loads(line)))
        except json.JSONDecodeError as exc:
            findings.append(Finding(f"{label}:{n}", "not_json", exc.msg))
    return rows, findings


def check_events(text: str, schema_name: str | None = None, label: str = "events") -> list[Finding]:
    rows, findings = _json_lines(text, label)
    prev = GENESIS
    for n, rec in rows:
        where = f"{label}:{n}"
        if not isinstance(rec, dict):
            findings.append(Finding(where, "not_object", "each line must be a JSON object"))
            continue
        name = schema_name or rec.get("schema") or rec.get("schema_version")
        if name not in ("stc-agent/1", "stc-audit/1"):
            findings.append(Finding(where, "unknown_schema", f"{name!r}"))
            continue
        findings += [Finding(where, "schema", e) for e in schema_errors(rec, load_schema(name))]
        if rec.get("prev_hash") != prev:
            findings.append(Finding(where, "chain_broken", "prev_hash is not the previous record's row_hash"))
        elif chain_hash(prev, rec) != rec.get("row_hash"):
            findings.append(Finding(where, "chain_broken", "row_hash does not match the record"))
        if isinstance(rec.get("row_hash"), str):
            prev = rec["row_hash"]
    return findings


def check_log_lines(text: str, label: str = "logs") -> list[Finding]:
    rows, findings = _json_lines(text, label)
    schema = load_schema("stc-log/1")
    for n, rec in rows:
        findings += [Finding(f"{label}:{n}", "schema", e) for e in schema_errors(rec, schema)]
        if isinstance(rec, dict):
            findings += _privacy(rec.get("attrs") or {}, f"{label}:{n}.attrs")
    return findings


# ── OTLP/JSON payloads (SPEC §4-§8) ──────────────────────────────────────────
def _value(v: dict[str, Any]) -> Any:
    for k in ("stringValue", "boolValue", "intValue", "doubleValue"):
        if k in v:
            return v[k]
    if "arrayValue" in v:
        return [_value(x) for x in v["arrayValue"].get("values", [])]
    if "kvlistValue" in v:
        return {x["key"]: _value(x.get("value", {})) for x in v["kvlistValue"].get("values", [])}
    return None


def _attrs(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a.get("key", ""): _value(a.get("value", {})) for a in (items or [])}


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    return []


def _privacy(attrs: dict[str, Any], where: str) -> list[Finding]:
    out = []
    forbidden = re.compile(CONVENTIONS["forbidden_attribute_keys"])
    for key, value in attrs.items():
        if forbidden.search(key):
            out.append(Finding(where, "forbidden_key", key))
        for label, pattern in CONVENTIONS["forbidden_value_patterns"].items():
            if any(re.search(pattern, s) for s in _strings(value)):
                out.append(Finding(where, f"forbidden_value:{label}", f"in {key}"))
    return out


def _resource(attrs: dict[str, Any], where: str, classes: dict[str, dict[str, str]]) -> list[Finding]:
    out = []
    for key, rule in CONVENTIONS["resource_attributes"].items():
        value = attrs.get(key)
        if value is None:
            if rule.get("required"):
                out.append(Finding(where, "missing_resource_attribute", key))
            continue
        if not isinstance(value, str):
            out.append(Finding(where, "bad_resource_attribute", f"{key} must be a string"))
        elif rule.get("values") == "classification":
            continue  # checked against the classification table below
        elif "enum" in rule and value not in rule["enum"]:
            out.append(Finding(where, "bad_resource_attribute", f"{key}={value!r}"))
        elif "pattern" in rule and not re.search(rule["pattern"], value):
            out.append(Finding(where, "bad_resource_attribute", f"{key}={value!r}"))
    level = attrs.get("sfu.content_level", "minimal")
    cls, env = attrs.get("sfu.data_class.max"), attrs.get("deployment.environment.name")
    if cls is not None and cls not in classes:
        out.append(Finding(where, "bad_data_class", f"sfu.data_class.max={cls!r}"))
    elif cls is not None and level in CONTENT_LEVELS:
        rule = classes[cls]
        if level not in _set(rule["content_levels"]):
            out.append(Finding(where, "content_level_refused", f"{level} with class {cls}"))
        elif level == "debug" and env not in _set(rule["debug_environments"]):
            out.append(Finding(where, "content_level_refused", f"{level} in environment {env}"))
    out += _privacy({k: v for k, v in attrs.items() if k not in CONVENTIONS["resource_attributes"]}, where)
    return out


def check_otlp(payload: Any, signal: str, label: str = "payload",
               classes: dict[str, dict[str, str]] | None = None) -> list[Finding]:  # fmt: skip
    keys = {"logs": ("resourceLogs", "scopeLogs", "logRecords"),
            "traces": ("resourceSpans", "scopeSpans", "spans"),
            "metrics": ("resourceMetrics", "scopeMetrics", "metrics")}  # fmt: skip
    if signal not in keys:
        raise ValueError(f"unknown signal {signal!r}")
    classes = classes or CLASSES
    top, scope_key, item_key = keys[signal]
    if not isinstance(payload, dict) or not isinstance(payload.get(top), list):
        return [Finding(label, "not_otlp", f"expected an object with a {top} list")]
    out: list[Finding] = []
    event_re = re.compile(CONVENTIONS["record_attributes"]["event.name"]["pattern"])
    reserved = re.compile(CONVENTIONS["reserved_metric_names"])
    for r, res in enumerate(payload[top]):
        rwhere = f"{label}.{top}[{r}]"
        rattrs = _attrs((res.get("resource") or {}).get("attributes"))
        out += _resource(rattrs, f"{rwhere}.resource", classes)
        max_cls = rattrs.get("sfu.data_class.max")
        for s, scope in enumerate(res.get(scope_key, [])):
            for i, item in enumerate(scope.get(item_key, [])):
                where = f"{rwhere}.{scope_key}[{s}].{item_key}[{i}]"
                attrs = _attrs(item.get("attributes"))
                if signal == "metrics":
                    name = item.get("name", "")
                    if reserved.search(name):
                        out.append(Finding(where, "reserved_metric_name", name))
                    if max_cls in classes and classes[max_cls]["export"] == "none":
                        out.append(Finding(where, "class_not_exportable", f"class {max_cls}: export=none"))
                    for kind in ("gauge", "sum", "histogram", "exponentialHistogram", "summary"):
                        for d, point in enumerate((item.get(kind) or {}).get("dataPoints", [])):
                            out += _privacy(_attrs(point.get("attributes")), f"{where}.{kind}.dataPoints[{d}]")
                    continue
                cls = attrs.get("sfu.data_class", max_cls)
                if cls is not None and cls not in classes:
                    out.append(Finding(where, "bad_data_class", f"{cls!r}"))
                elif cls is not None and classes[cls]["export"] != "records":
                    out.append(Finding(where, "class_not_exportable",
                                       f"class {cls}: export={classes[cls]['export']}, so no individual records"))  # fmt: skip
                if signal == "logs":
                    if "severityText" not in item and "severityNumber" not in item:
                        out.append(Finding(where, "missing_severity", "severityText or severityNumber"))
                    if "timeUnixNano" not in item and "observedTimeUnixNano" not in item:
                        out.append(Finding(where, "missing_timestamp", "timeUnixNano"))
                    name = attrs.get("event.name")
                    if name is not None and not (isinstance(name, str) and event_re.search(name)):
                        out.append(Finding(where, "bad_event_name", f"{name!r}"))
                out += _privacy(attrs, where)
    return out


# ── command line ─────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="stc_check.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("events")
    e.add_argument("file")
    e.add_argument("--schema", choices=["stc-agent/1", "stc-audit/1"])
    lg = sub.add_parser("logs")
    lg.add_argument("file")
    o = sub.add_parser("otlp")
    o.add_argument("file")
    o.add_argument("--signal", required=True, choices=["logs", "traces", "metrics"])
    o.add_argument("--classification", help="a unit's classification table (default: the contract's)")
    c = sub.add_parser("classification")
    c.add_argument("file")
    c.add_argument("--baseline", help="table this one may only tighten (e.g. the contract's)")
    a = ap.parse_args(argv)
    path = Path(a.file)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"{path}: {exc.strerror}", file=sys.stderr)
        return 2
    if a.cmd == "classification":
        base = read_classification(Path(a.baseline)) if a.baseline else None
        findings = classification_findings(read_classification(path), path.name, base)
    elif a.cmd == "events":
        findings = check_events(text, a.schema, path.name)
    elif a.cmd == "logs":
        findings = check_log_lines(text, path.name)
    else:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            print(f"{path.name}: not_json: {exc.msg}")
            return 1
        classes = None
        if a.classification:
            rows = read_classification(Path(a.classification))
            bad = classification_findings(rows, Path(a.classification).name, read_classification(CLASSIFICATION_CSV))
            if bad:
                for f in bad:
                    print(f)
                return 2
            classes = {r["code"]: r for r in rows}
        findings = check_otlp(payload, a.signal, path.name, classes)
    for f in findings:
        print(f)
    print(f"{'conforms' if not findings else 'does not conform'}: {path.name} ({len(findings)} finding(s))")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
