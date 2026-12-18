# WoL Webhook Service — Production Hardening Documentation

**Date:** 2026-12-15
**Node:** `monitoring-haproxy` (HAProxy frontend)
**Service:** `maas_wol_service` (Docker Swarm, 2 replicas on `rack-controller-u2` and `maas-rc`)
**Performed by:** Hardening session with Claude Code (repo: `maas_wol_webhook`, branch `dev`)

---

## 1. Background

The WoL webhook service exposes an HTTP API used to check machine status (GET),
wake machines via WoL magic packet (`POST /{MAC}/?op=start`) and shut machines
down via SSH (`POST /{MAC}/?op=stop`).

A production review on 2026-12-15 found:

- **Authentication is disabled in production** (no `--username/--password/--token`
  args in the swarm service spec; the app fails open when no credentials are set).
- **No firewalling** — `ufw` inactive, `iptables` policy ACCEPT on the HAProxy node.
- **Port 8282 (HAProxy) was reachable from the broader university network** —
  verified by an external request returning 200 before the change below.
- HAProxy log analysis across all rotated logs showed the service has only ever
  been called by `10.34.64.1` (rack controller) and `10.34.64.2` (region controller).

## 2. Implemented change — HAProxy source IP allowlist (Step 1)

### Change

File: `/etc/haproxy/haproxy.cfg` on `monitoring-haproxy`

```haproxy
frontend http_front
    bind *:8282
    acl allowed_callers src 10.34.64.1 10.34.64.2 127.0.0.1
    http-request deny if !allowed_callers
    default_backend wol_service
```

- Requests from `10.34.64.1`, `10.34.64.2` (MAAS controllers) and `127.0.0.1`
  (local diagnostics) are proxied as before.
- All other source IPs receive **403 Forbidden** at HAProxy; the request never
  reaches the WoL service.

### Procedure followed

1. Backup: `sudo cp /etc/haproxy/haproxy.cfg /etc/haproxy/haproxy.cfg.bak-20261215`
2. Inserted the ACL lines after `bind *:8282`.
3. Validated: `sudo haproxy -c -f /etc/haproxy/haproxy.cfg` → "Configuration file is valid"
4. Applied with zero downtime: `sudo systemctl reload haproxy`

### Verification

| Test | Source | Result |
|---|---|---|
| Health check via 8282 | `127.0.0.1` (allowed) | `200 OK`, routed to `wol_service/rack_controller` |
| External request | external client IP (not allowlisted) | `403`, log shows `<NOSRV>` / `PR--` (denied at HAProxy, never reached backend) |

Log line confirming the deny (before the change this returned 200):

```
<external-ip>:53168 ... http_front http_front/<NOSRV> ... 403 ... "GET /health HTTP/1.1"
```

### Rollback

```bash
sudo cp /etc/haproxy/haproxy.cfg.bak-20261215 /etc/haproxy/haproxy.cfg
sudo haproxy -c -f /etc/haproxy/haproxy.cfg && sudo systemctl reload haproxy
```

If a new legitimate caller needs access later, add its IP to the `allowed_callers`
ACL line and reload HAProxy.

## 3. Known remaining gaps (not yet implemented)

1. **Direct access to port 8181 on the workers.** The WoL containers use host
   networking and listen on `8181` directly on `rack-controller-u2` and `maas-rc`,
   bypassing HAProxy. Recommended: iptables/nftables rules on both workers
   allowing 8181 only from `10.34.64.1`, `10.34.64.2` and the monitoring node.
2. **MAC ↔ system_id cross-check — IMPLEMENTED (2026-12-15, commit `4ed5148`).**
   `get_ip_from_api()` now verifies the machine resolved by `System_id` owns the
   requested MAC (jq `select` on `interface_set[].mac_address`); mismatch returns
   no IP and logs an error. Verified in production: matching MAC → status
   resolved; wrong MAC → no IP resolved.
3. **MAAS API key in plaintext env var — IMPLEMENTED (2026-12-16, commit
   `d09a367`).** The key is now delivered as a Docker secret
   (`/run/secrets/maas_api_key` inside the container) instead of an env var,
   and the startup code no longer prints it to container stdout. The
   Jenkinsfile creates a per-build secret (`maas_api_key_${BUILD_NUMBER}`)
   from the Jenkins credential, so rotating the key = updating the
   'maas-api-key' credential; the next deploy packages it automatically.
   Rotating the actual MAAS key is still recommended (it was exposed in
   service inspect output and container logs before this change).
4. **SSH `AutoAddPolicy` — IMPLEMENTED (2026-12-16, commit `28b33f8`).**
   The shutdown SSH path now pins host keys trust-on-first-use: unknown keys
   are accepted once and saved to `/root/.ssh/known_hosts_wol` (in the
   already-mounted volume); a later key mismatch is rejected, closing the
   IP-spoofing/reassignment hole. Also fixed: the SSH client key path pointed
   at `id_ed25519.pub` (unusable as a client key) — now `id_ed25519`.
   Operational note: if a node is reinstalled, its host key changes and
   shutdowns fail by design until the stale line is removed from
   `known_hosts_wol` on both workers. See also section 3b (forced-command key).
   **Update (2026-12-18):** the mismatch is now handled automatically when
   MAAS can vouch for it — the service cross-checks the MAAS event log and
   rotates the pin when a `DEPLOYING -> DEPLOYED` transition is newer than
   the pinned key's timestamp (recorded in a `known_hosts_wol.pins` sidecar).
   A key change MAAS cannot explain still fails closed. This ends the
   manual `ssh-keygen -R` step after every reinstall.

### 3b. Node-side hardening: forced-command SSH key (curtin preseed)

The webhook's SSH key can do anything the `ubuntu` user can do on a node
(i.e. everything, via passwordless sudo). Restrict it to exactly one command:

1. **Dedicated keypair** `id_ed25519_wol` generated for the WoL service,
   private key distributed to `/root/.ssh/id_ed25519_wol` on both worker
   nodes (the service prefers it when present, falling back to
   `id_ed25519`).
2. **curtin_userdata** (`/var/snap/maas/current/preseeds/curtin_userdata` on
   the region controller) adds the public key to every newly deployed node
   with a forced command, so the key can only ever shut the node down:

   ```
   command="sudo shutdown now",no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... wol-shutdown-key
   ```

3. **Existing nodes** need the same line appended to
   `/home/ubuntu/.ssh/authorized_keys` manually (or via re-deployment) —
   done for yellow02 and verified end-to-end on 2026-12-16 (stop via webhook
   shut the node down through the restricted key).
4. **Verification**: the key is useless interactively — even a fully
   compromised webhook can only run `sudo shutdown now` on nodes.
5. **Performance — IMPLEMENTED (2026-12-15, commit `49a3ddf`; TTL extended
   2026-12-16, commit `73ed463`).** The MAAS machine list is cached
   (`MACHINE_CACHE_TTL = 300` s) and filtered in Python; stale-cache fallback
   on refresh failure. Status requests dropped from 15–23 s to ~1–7 ms on a
   warm cache. Note: each swarm replica warms its own cache independently, so
   the first request after a deploy (or after the TTL expires) still pays one
   full fetch (~5–13 s).

   Discovery (2026-12-16): the yellow nodes' power type in MAAS is
   **`webhook`** — MAAS itself uses this service as its power driver. That
   means every "Check power" in the MAAS UI calls the webhook's status path,
   so the original 30 s TTL expired between MAAS's power polls and each check
   paid a full uncached machine-list fetch (~15 s). With the 300 s TTL,
   "Check power" is ~ms on a warm cache (build #36). Related consequences:
   - After an out-of-band SSH shutdown, the MAAS UI power state stays stale
     until MAAS's next power poll through the webhook driver.
   - Future improvement option: have the UI call MAAS's own power actions
     (`op=power_off`) instead of the webhook directly, so MAAS tracks the
     expected power state itself.
   - Ping wait capped at 2 s (`ping -W 2`, commit `1f51a9d`): status checks
     for powered-off nodes take ~2 s instead of ~10 s, which also speeds up
     MAAS release/power-verify flows on offline machines.
   - `op=stop` is idempotent (commit `5ffb2b0`): MAAS release runs a power-off
     even when the node is already down and has no IP in MAAS — the endpoint
     returns 200 "already stopped" in that case instead of a 500 that failed
     the release ("Failed to power off node").
6. **Rate limiting — IMPLEMENTED (2026-12-16, commit `38367b1`).** Per-client-IP
   limit of `RATE_LIMIT_MAX_REQUESTS` (default 30) requests per
   `RATE_LIMIT_WINDOW_SECONDS` (default 10 s), both env-configurable. Floods
   get `429 Too Many Requests` + `Retry-After`; `GET /health` is exempt so
   HAProxy health checks never flap. Verified in production: a 60-request
   burst yields 30×200 + 30×429 with /health unaffected. Note the per-IP
   bucket is per replica (each of the 2 replicas counts independently).
7. **Direct 8181 exposure on the workers — IMPLEMENTED (2026-12-16).**
   The containers bind `0.0.0.0:8181` (host network), so the service was
   reachable directly on both workers, bypassing the HAProxy allowlist.
   Fixed with iptables INPUT rules on each worker:

   ```
   -A INPUT -s 10.34.64.1/32 -p tcp --dport 8181 -j ACCEPT
   -A INPUT -s 10.34.64.2/32 -p tcp --dport 8181 -j ACCEPT
   -A INPUT -s 10.34.64.3/32 -p tcp --dport 8181 -j ACCEPT
   -A INPUT -p tcp --dport 8181 -j DROP
   ```

   - Persisted via `/usr/local/bin/wol_8181_firewall.sh` (idempotent) +
     enabled systemd unit `wol-8181-firewall.service` on both workers
     (no extra packages needed; workers had no netfilter-persistent/ufw).
   - Verified: HAProxy health checks (10.34.64.3 → 8181) return 200 on both
     workers; status polls through HAProxy unaffected.
   - Rollback: `iptables -D INPUT -p tcp --dport 8181 -j DROP` on a worker
     (or disable the systemd unit). To add a new caller, insert its ACCEPT
     rule **before** the DROP rule.
   - Negative test (from any machine outside the allowlist that can route to
     the workers): `curl -m 5 http://10.34.64.1:8181/health` must time out.
   - `op=stop` is idempotent (commit `5ffb2b0`): MAAS release runs a power-off
     even when the node is already down and has no IP in MAAS — the endpoint
     returns 200 "already stopped" in that case instead of a 500 that failed
     the release ("Failed to power off node").

## 3a. CI/CD repair notes (2026-12-15, during Step 2 deployment)

The Jenkins pipeline on `monitoring-haproxy` had multiple pre-existing breakages,
all fixed during this session:

1. **Hourly cron trigger was broken** — `/var/lib/jenkins/workspace/WOL` was
   missing, so every trigger failed with "No such file or directory". Fixed by
   re-cloning the repo into the workspace (`sudo -u jenkins git clone ...`).
2. **Test stage failed**: `/var/log/maas/wol` was not writable by the `jenkins`
   user (`Permission denied` at module import). Fixed with
   `sudo chown -R jenkins:jenkins /var/log/maas/wol`.
3. **Deploy stage failed**: `/var/log/docker_auto_update.log` was not writable
   by `jenkins`. Fixed with `sudo chown jenkins:jenkins`.
4. **Final "Clean Docker images" stage always fails** (`docker rmi -f` on
   in-use images — it even attempts to delete the just-deployed image). This
   marks the whole pipeline FAILURE **after** a successful deploy. Recommend
   removing or replacing this stage.

After fixes, build #28 successfully: ran 8/8 tests, built and pushed the image,
recreated the swarm service (new digest `4dcf5200...`), 2/2 replicas running.

## 4. Production topology reference

```
UI / metrics exporter (on MAAS controllers 10.34.64.x)
        │
        ▼
monitoring-haproxy :8282  (HAProxy, round-robin, /health checks)
        │
        ├──▶ 10.34.64.1:8181  (rack-controller, host network, 2/2 replicas share)
        └──▶ 10.34.64.2:8181  (region-controller)
```

- Swarm service: `maas_wol_service` (image `amarocket/wol_webhook_server:latest`),
  constraint `node.labels.role == worker`, host network, no published ports.
- Deployed via the Jenkins pipeline in this repository.
