# Connecting recruiter to an SFU observability zone

This is how a recruiter stack joins a zone of the SFU observability stack
(`sfu-aria/sfu-observability-stack`). It was first done on 2026-11-28 against
the lab on the dev box (`C:\Repos\sfu-observability-stack`). The decisions
behind it are in [ADR-048](../adr/048-sfu-telemetry-default-off-zone-export.md),
including the 2026-11-28 full-integration amendment.

"Full integration" means three paths, all inside one zone on the same box:

| Path | What crosses | Product side | Zone side |
|---|---|---|---|
| **Telemetry** | Spans, metrics and log lines. Metadata only (class S, content `minimal`) | `compose.telemetry.yml` | collector, zone Loki; the centre sees metrics and counts only |
| **Audit trail** | `audit_log` rows. The shipper pseudonymises actors and keeps digests of `context`/`details` | `compose.observability.yml`: Postgres joins the zone's audit network | audit-shipper, signed ledger, checkpoint relay |
| **Model calls** | Prompts and responses go to the zone gateway, which forwards them to the zone's model server | `compose.gateway.yml`: the worker calls the gateway with a key | model gateway, OPA policy, budgets, kill switch |

Nothing here leaves the box. The zone is the trust boundary.

## 0. Pick the zone: the data class decides

Recruiter handles candidate data, which is **class S**. It must run in a zone
whose `data_class_max` is S or higher (`registry/zones.yaml`).

On the lab host, **aria-lab-dev is class I**. Its gateway refuses recruiter's
calls with `zone_data_class_exceeded`, which is correct. Recruiter lives in
**`sfu-dc-sim`** (class S).

Never lower the key's class or raise a zone's ceiling to make a call pass.

## 1. Zone side (in the stack repo)

These steps are done once per zone. The zone side (recruiter's registration,
the per-zone routing, the models and audit networks, explicit subnets) is in
the stack's `main` through sfu-aria/sfu-observability-stack PR #13, which
merges the deployment branch (`58e8422` and after) into the canonical stack.
Use the stack's `main`, not that branch. The lab's env and secret files are
generated.

1. **Registry.** `registry/products.yaml`: recruiter's `zone` is the zone.
   `registry/models.yaml`: `gpt-oss:20b` and `nomic-embed-text` list that zone
   in `allowed_zones`. Restart the central control plane so the policy bundle
   carries them:
   `docker compose --project-directory central -f central/compose.yml restart control-plane`.
2. **Gateway routing.** Each zone can have its own routing file
   (`ZONE_GATEWAY_ROUTING` in `zone/env/<zone>.env`).
   `zone/gateway/routing.sfu-dc-sim.yaml` sends both models to the
   `recruiter-backend`:
   - in the lab, the recruiter stub at `http://recruiter-llmstub:8000/v1`;
   - on a GPU box, the zone's Ollama.

   The generic lab stub cannot stand in. Its embeddings are 3-d, and
   recruiter's Neo4j index is 768-d.
3. **Networks.** `ZONE_MODELS_NETWORK` and `ZONE_AUDIT_NETWORK` give the zone's
   internal models and audit networks fixed names (for example
   `sfu-models-sfu-dc-sim` and `sfu-audit-sfu-dc-sim`), so the product can
   join them. Every zone network needs an explicit subnet **outside the LAN**
   (see §5).
4. **Audit source.** Create a SELECT-only role in the product database. Run it
   against the product's Postgres. Put the password in a file under
   `zone/secrets/<zone>/`, written without a trailing newline (§5):

   ```sql
   CREATE ROLE sfu_audit_reader LOGIN PASSWORD :'pw';
   GRANT CONNECT ON DATABASE recruiter TO sfu_audit_reader;
   GRANT USAGE ON SCHEMA public TO sfu_audit_reader;
   GRANT SELECT ON audit_log TO sfu_audit_reader;
   ```

   Check it with `has_table_privilege('sfu_audit_reader','resumes','SELECT')`,
   which must be **false**.

   Then add a source to `zone/secrets/<zone>/shipper_sources.json`:

   ```json
   {"name": "recruiter-<stack>/audit_log", "kind": "recruiter_audit_log",
    "dsn": "postgresql://sfu_audit_reader:<pw>@<db-alias>:5432/recruiter",
    "product": "recruiter", "service": "recruiter-api", "zone": "<zone>"}
   ```

   Restart `sfu-zone-<zone>-audit-shipper-1`.
5. **Gateway key.** The lab generates one key per product and class. Recruiter
   uses `zone/secrets/<zone>/client-recruiter-s.key`.

Bring the zone up:

```bash
docker compose --project-directory zone -f zone/compose.yml -f zone/compose.lab.yml \
  --env-file zone/env/<zone>.env up -d
```

Add `--force-recreate model-stub model-gateway` the first time after the models
network is renamed. A container left on the old network fails with "network
… not found".

## 2. Product side

No `.env` change is needed for the zone. Everything comes from the shell
environment and three overlays:

```bash
export SFU_ZONE=sfu-dc-sim SFU_ENVIRONMENT=dev \
  SFU_TELEMETRY_NETWORK=sfu-telemetry-sfu-dc-sim \
  SFU_AUDIT_NETWORK=sfu-audit-sfu-dc-sim SFU_AUDIT_DB_ALIAS=recruiter-stress-db \
  SFU_MODELS_NETWORK=sfu-models-sfu-dc-sim \
  SFU_GATEWAY_KEY_FILE=C:/Repos/sfu-observability-stack/zone/secrets/sfu-dc-sim/client-recruiter-s.key
docker compose -p recruiter-stress -f docker-compose.yml -f docker-compose.stress.yml \
  -f compose.telemetry.yml -f compose.observability.yml -f compose.gateway.yml \
  -f compose.observability.stub.yml --profile stub up -d --build
```

- **`compose.telemetry.yml`:**
  - turns export on;
  - labels api, worker and frontend with `sfu.zone` and `sfu.data_class=S`;
  - joins them to the zone network.

  **`SFU_ZONE` is required.** Without the zone label, the log agent of whichever
  zone owns the host collects the lines. On the lab host that was class-I
  aria-lab-dev.
  `SFU_TELEMETRY_NETWORK` defaults to `sfu-telemetry`, which is right when a
  box runs one zone.
- **`compose.observability.yml`** (the audit trail): Postgres joins the audit
  network, and only Postgres.
- **`compose.gateway.yml`** (model calls):
  - The **worker**, the only process that calls a model, gets
    `LLM_BASE_URL=http://model-gateway:8080/v1`, `LLM_OLLAMA_NATIVE=false`
    (the gateway serves `/v1` only), and the key as a read-only file
    (`LLM_API_KEY_FILE`).
  - The API and frontend never see the key.
- **`compose.observability.stub.yml`** is for the lab only. The stub joins the
  zone's models network as `recruiter-llmstub`. Leave it out wherever a real
  model server sits behind the gateway.

A later `docker compose up` without these files and variables quietly drops
back to an unintegrated stack. Bring the stack up with the command above
every time.

## 3. Check it, in this order

What 2026-11-28 returned is in brackets.

1. **Smoke still passes through the gateway:**
   `SMOKE_NETWORK=recruiter-stress_default SMOKE_IMAGE=recruiter-stress-api SMOKE_EXPECT_JOB_PAGE=v2 ./scripts/smoke.sh`
   [23 passed]
2. **Logs land in the right zone and only there.** Query the zone Loki for
   `{service_name=~"recruiter.*"}` and check the stream labels
   `sfu_zone="sfu-dc-sim"` and `sfu_data_class="S"`. The host-owning zone's
   Loki must have no lines from the current containers' `container_id`.
   [sfu-dc-sim: api 136, frontend 230, worker 216; aria-lab-dev: none from
   the current containers]
3. **The gateway serves recruiter in the zone.** In the central Prometheus
   (127.0.0.1:47490):
   `sum by (sfu_zone, product, outcome) (sfu_gateway_requests_total{product="recruiter"})`.
   [sfu-dc-sim ok 16. The `upstream_http_500` results are the lab stub
   refusing the skill-family classifier prompt it has no answer for. That was
   true before the gateway too, and the classifier is best-effort.]
   Without a key the gateway returns 401. Embeddings come back 768-d.
4. **The ledger matches the table.** The shipper logs
   `ledger.verified … rows: N, chain_ok: true, divergence: 0` with
   N = `SELECT count(*) FROM audit_log`. Rows written since telemetry was
   turned on carry a `trace_id`. [27 = 27, 10 with a trace id]
5. **Nothing personal reached the logs.** Search the zone Loki for e-mail and
   phone shapes. [none]
6. **Doctor:** `COMPOSE_PROJECT_NAME=recruiter-stress ./scripts/doctor.sh`.
   On a CAS-off stack, the only finding should be `deploy.auth_disabled`.

## 4. Live (pilot box) differences

- **ADR-048's production obligations are open.** The collector has no named
  owner, SFU infrastructure is not confirmed, and the privacy officer has not
  reviewed the attribute list. The product owner chose to connect the pilot
  regardless, and recorded this in HANDOFF.
- **Models.** Live uses the real `gpt-oss:20b` on **aria-gb10, on the LAN**
  (`192.168.1.74`, `aria-gb10.local`). The tailnet is no longer used
  (product owner, 2026-11-28).
  - The zone gateway **can** reach the LAN. It sits on the zone network,
    which is not internal (only its `models` and `backend` networks are), and
    the stack's `registry/egress.yaml` lists the zone's Ollama as the
    gateway's model backend. An earlier version of this page said otherwise;
    that was most likely written while a Docker network covered the LAN's
    range (§5), which cut every container off from the LAN.
  - Live still calls aria-gb10 **directly** today for a different reason:
    sfu-dc-sim's routing (`zone/gateway/routing.sfu-dc-sim.yaml` in the
    stack's `main`, after stack PR #13) sends `gpt-oss:20b` and `nomic-embed-text` to the stress stub. To
    put live behind the gateway, point that routing's `recruiter-backend`
    at aria-gb10's Ollama (a stack change), then add `compose.gateway.yml`.
  - Until then live takes `compose.observability.yml` (audit) and leaves out
    `compose.gateway.yml`. The live command is in OPERATOR-NOTES §3.
- **Airgap posture:** live also takes `compose.airgap.yml`, which forces
  Taleo off (product owner, 2026-11-29).
- **Audit source:** a separate source entry (`recruiter-live/audit_log`) and
  alias, with its own `sfu_audit_reader` password.

## 5. Gotchas, each found the hard way on 2026-11-28

- **A Docker network on the LAN's range makes the LAN unreachable from every
  container.**
  - Docker's default pool handed the lab network `sfu-zone-rcg-sim_agent`
    `192.168.0.0/20`, which covers the LAN (`192.168.1.0/24`). From then on,
    `curl 192.168.1.74:11434` worked from the host and timed out from every
    container.
  - Check with
    `for n in $(docker network ls -q); do docker network inspect $n --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}}{{end}}'; done | grep 192.168.`.
  - The fix is explicit subnets outside the LAN for every zone network.
- **Windows tools write `\r\n`.** A password from `openssl rand` on this host
  ended in `\r`, and the shipper refused its whole config with "Invalid
  control character". Strip `\r` from every secret you write. The recruiter
  key reader strips it for you.
- **A container created before you add the labels keeps its old logging
  config.** Recreate api, worker and frontend (`--force-recreate`).
- **Lines logged just before a redeploy can arrive late in the old zone.**
  Check by `container_id`, not by a time window.

## 6. Roll back

Bring the stack up without the three overlays and the variables. Then remove
the source from `shipper_sources.json` and restart the shipper. The rows
already in the ledger stay there, because the ledger is append-only. They
hold pseudonyms and digests, no content.
