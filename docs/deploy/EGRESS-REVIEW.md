# Egress review for an airgapped deployment, 2026-11-28

The product owner's direction (2026-11-28): **no tailnet**. The GPU host
aria-gb10 is reached on the LAN, and the target is an airgapped deployment.

This review lists every outbound connection the product, its build and its
tooling make. For each one it gives the state on the live pilot box today and
what airgap requires. The live values were read from the running containers'
environment, not from `.env`.

**Legend:**
- ✅ in-box or LAN only
- ⚠️ leaves the box for SFU infrastructure
- ❌ leaves for the internet

## Runtime: the running product

| # | Path | Where | Live today | Airgap | Action |
|---|---|---|---|---|---|
| R1 | Model calls (worker → Ollama) | `LLM_BASE_URL` | ❌→✅ `http://100.88.247.106:11434/v1`, aria-gb10 **over the tailnet** | LAN only: `http://192.168.1.74:11434/v1` | **Move live to the LAN.** Blocked until the lab's Docker network stops covering the LAN (§Blockers). `.env.example`, compose comments, CLAUDE.md and the operator notes now say LAN. |
| R2 | Model calls via the zone gateway | `compose.gateway.yml` | stress only | ✅ in-box | Live keeps calling the GPU host directly until sfu-dc-sim's gateway routing points recruiter's models at it (today they go to the stress stub). The gateway can reach the LAN. |
| R3 | **Neo4j usage reporting** | Neo4j default | ❌ the live `debug.log` says "Anonymous Usage Data is being sent to Neo4j" | must be off | **Fixed on this branch:** `NEO4J_dbms_usage__report_enabled=false`. Takes effect on live at the next deploy. |
| R4 | Neo4j APOC plugin | `NEO4J_PLUGINS` | ✅ installed from the image's bundled `labs/` jar, with no download (live log) | ✅ | none |
| R5 | **Taleo job import** (ADR-046, carve-out #1) | `tre.tbe.taleo.net` | ❌ **`TALEO_ENABLED=true` on live** | impossible | **Decided (PO, 2026-11-29): off.** `compose.airgap.yml` forces `TALEO_ENABLED=false` on api and worker, overriding `.env`. Manual Taleo PDF and roster upload keep working. |
| R6 | **CAS sign-in** | `CAS_SERVER_URL=https://cas.sfu.ca/cas`: the browser is redirected there and the API validates tickets server-side (`routes/auth.py`) | ⚠️ SFU's CAS | Works only if the airgap boundary includes SFU's CAS | **Decided (PO, 2026-11-29): an exception for the current environment.** CAS is reachable within SFU, so sign-in stays on SFU CAS. Revisit before a deployment whose boundary excludes SFU's network: that one needs a local identity provider and its own ADR. |
| R7 | Telemetry export | `OTEL_EXPORTER_OTLP_ENDPOINT` | ✅ zone collector on the same box (carve-out #2, ADR-048) | ✅ | none. The zone's *central* forwarding is the stack's concern. |
| R8 | Audit ledger | zone audit-shipper reads `audit_log` | ✅ same box | ✅ | none |
| R9 | Browser assets | templates | ✅ none external (no CDN fonts or scripts) | ✅ | none |
| R10 | Frontend → API, API ↔ Postgres/Neo4j/Redis | compose network | ✅ | ✅ | none |

## Build and deploy

| # | Path | Today | Airgap | Action |
|---|---|---|---|---|
| B1 | Base images (`python:3.11-slim`, `postgres:16-alpine`, `neo4j:5-community`, `redis:7-alpine`) | ❌ Docker Hub | pull where online, `docker save` → copy → `docker load` | Add images to the release bundle (FRESH-INSTALL §10), or run a local registry |
| B2 | `apt-get install git curl` (core/Dockerfile) | ❌ Debian mirrors | prebuilt image | Build the app image online and ship it as an image; or bake a base image |
| B3 | `pip install -r requirements*.txt`: PyPI, plus the OpenTelemetry packages the vendored `sfu-telemetry` wheel pulls | ❌ PyPI | `pip --no-index --find-links ./wheelhouse` | A wheelhouse, as the stack does (`scripts/build-wheelhouse.sh`) |
| B4 | Code | ❌ GitHub (`git pull`, `gh`) | the git bundle (FRESH-INSTALL §1b) | already documented |
| B5 | Models | ❌ `ollama pull` | copy model blobs to the GPU host | The model host's runbook |

## Development tooling (not on the deployed box)

| # | Path | Note |
|---|---|---|
| D1 | `scripts/verify.sh` | Pulls `python:3.11-slim` and pip-installs from PyPI on **every** run. Dev only; an airgapped box would need the wheelhouse. |
| D2 | CI, Dependabot, PRs | GitHub. Dev only. |
| D3 | `scripts/model-check.sh`, `quickstart.ps1` | Call `LLM_BASE_URL`, so they follow R1. |
| D4 | Docker Desktop | Update checks and usage statistics are host settings. Turn them off on the deployed box. |

## Blockers and decisions

1. **RESOLVED: the lab's Docker network covered the LAN (it blocked R1).**
   `sfu-zone-rcg-sim_agent` had `192.168.0.0/20`, so no container could reach
   `192.168.1.74`. Two fixes went in on 2026-11-29:
   - Every zone network now has an explicit subnet in 10.247–10.255 (stack
     commit `b04c66c`).
   - With the product owner's approval, Docker Desktop's
     `default-address-pools` is `10.200.0.0/16` (`~/.docker/daemon.json`), so
     no future network can take the LAN's range.

   Containers reach aria-gb10 on the LAN again.
2. **DECIDED: Taleo (R5) is off** (PO, 2026-11-29), through `compose.airgap.yml`.
3. **DECIDED: CAS (R6) is an exception for the current environment** (PO,
   2026-11-29). It is reachable within SFU. A deployment whose boundary
   excludes SFU's network needs a local IdP, which needs its own ADR.
4. **Images and wheels (B1–B3):** extend the release bundle so a box with no
   internet can be built. Recommended next, before the first airgapped
   install.
