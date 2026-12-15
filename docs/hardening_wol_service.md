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
2. **MAC ↔ system_id cross-check (Step 2).** For `op=stop` the SSH target is
   resolved solely from the `System_id` header; the MAC in the URL is not
   verified against the machine MAAS returned. A stale/mismatched header shuts
   down the wrong node without error. Fix in `maas_webhook_2_5_4.py`.
3. **MAAS API key in plaintext env var** — visible via `docker service inspect`
   to anyone with node access. Recommended: Docker secret + key rotation.
4. **SSH `AutoAddPolicy`** — the service accepts any SSH host key when connecting
   to shut nodes down. Recommended: pinned `known_hosts` for the managed nodes.
5. **Performance** — each status request lists all MAAS machines via two `curl`
   subprocesses (observed 9–18 s per request). Recommended: cache the machine
   list for 30–60 s.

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
