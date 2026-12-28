# Part 3 — Day-2 Operations, Troubleshooting & Risk Register

All day-2 commands are written explicitly — no wrapper scripts, no hidden loops. Run `source cluster.env` in your shell first so every `${...}` variable resolves from your single source of truth ([`cluster.env`](../cluster.env)).

---

## 1. Upgrading Talos Linux

### 1.1 Upgrade the workers (and keep PXE assets in sync)

```mermaid
flowchart LR
    E["1. Bump TALOS_VERSION\nin cluster.env"]
    R["2. python3 render.py\n& source cluster.env"]
    A["3. kubectl apply -k\nbuild/netboot/\n(syncs PXE assets)"]
    W["4. Per Worker:\ndrain -> talosctl upgrade\n-> wait Ready -> uncordon"]

    E --> R --> A --> W
```

Because workers are installed onto mSATA via PXE `UnattendedInstallConfig`, day-2 upgrades use Talos's native `talosctl upgrade` (preserving local `STATE`/`EPHEMERAL`), while syncing `build/netboot/` keeps PXE assets current for any future replacement or freshly wiped worker:

1. Bump `TALOS_VERSION` in `cluster.env`, re-render `build/`, and reload your shell:
   ```bash
   $EDITOR cluster.env     # update TALOS_VERSION
   python3 render.py
   source cluster.env
   ```
2. Sync the netboot stack so fresh/reprovisioned workers also get `${TALOS_VERSION}` (check Image Factory kernel args first if upgrading across minor releases):
   ```bash
   curl -fsSL "https://pxe.factory.talos.dev/pxe/${TALOS_SCHEMATIC}/${TALOS_VERSION}/metal-amd64"
   kubectl apply -k build/netboot/
   kubectl -n netboot rollout status deploy/nginx
   curl -fsS "http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}/assets/version.txt"
   ```
3. Upgrade each worker explicitly, one at a time, confirming it returns `Ready` before moving to the next (replace `<worker-name>` and `<worker-ip>` from `WORKER_NAMES` / `WORKER_IPS`):
   ```bash
   kubectl drain <worker-name> --ignore-daemonsets --delete-emptydir-data
   talosctl -n <worker-ip> upgrade \
     --image "factory.talos.dev/metal-installer/${TALOS_SCHEMATIC}:${TALOS_VERSION}"
   kubectl wait --for=condition=Ready "node/<worker-name>" --timeout=10m
   kubectl uncordon <worker-name>
   ```

### 1.2 Upgrade the control plane

Uses the exact same `TALOS_SCHEMATIC` and `TALOS_VERSION` from `cluster.env`:

```bash
talosctl -n "${CONTROLPLANE_IP}" upgrade \
  --image "factory.talos.dev/metal-installer/${TALOS_SCHEMATIC}:${TALOS_VERSION}"

talosctl -n "${CONTROLPLANE_IP}" health --wait-timeout 10m
kubectl get nodes -o wide
```

---

## 2. Upgrading Cilium

Update `CILIUM_VERSION` in `cluster.env`, re-render `build/`, reload your shell, and upgrade:

```bash
$EDITOR cluster.env     # update CILIUM_VERSION
python3 render.py
source cluster.env

helm repo update
helm upgrade cilium cilium/cilium \
  --version "${CILIUM_VERSION}" \
  --namespace kube-system \
  --values build/cilium/values.yaml

cilium status --wait
```

---

## 3. Upgrading Agent Substrate

1. Review the release notes for the target tag — especially `pkg/postgressetup/setup.sql`, WorkerPool `NetworkPolicy` changes, and `atelet.yaml` flags.
2. Bump `SUBSTRATE_VERSION` in `cluster.env` (updates both `substrate-install.yaml` and `workerpool.yaml` in one edit), then run `python3 render.py && source cluster.env`.
3. Fetch and check out `${SUBSTRATE_VERSION}` in `~/src/substrate`, re-add the `components:` entry pointing to `build/substrate/homelab-component`, and inspect the rendered YAML with `kubectl kustomize --load-restrictor=LoadRestrictionsNone ~/src/substrate/manifests/ate-install/base`.
4. Re-run `go run ./cmd/ate-setup deploy ate-system ...` (from [Part 2, Phase 3](02-agent-substrate.md#phase-3--deploy-agent-substrate)) and `kubectl apply -f build/substrate/workerpool.yaml`.
5. Update `kubectl-ate` to `${SUBSTRATE_VERSION}` (Part 2, Step 2.1).

---

## 4. Backups & Disaster Recovery

```mermaid
flowchart TB
    subgraph CPDR["Path A · Control Plane etcd Recovery"]
        c1["talosctl etcd snapshot\n+ secrets.yaml + talosconfig"]
        c2["Wipe EPHEMERAL or\ninstall fresh NVMe"]
        c3["talosctl service etcd\n(state: Preparing)"]
        c4["talosctl bootstrap\n--recover-from=etcd.db"]
        c1 --> c2 --> c3 --> c4
    end

    subgraph SPDR["Path B · Synchronized Spark Recovery"]
        s1["Nightly 03:00 systemd timer\npg_dump + aws s3 sync"]
        s2["Scale ate-api-server &\nate-controller to 0"]
        s3["pg_restore (preserving roles)\n+ aws s3 sync --delete"]
        s4["Scale writers back to 1\n& verify kubectl ate get actors"]
        s1 --> s2 --> s3 --> s4
    end
```

### 4.1 Back up the control plane (etcd)

Because the control plane is single-node with no etcd quorum, three artifacts make a rebuild a 30-minute job instead of starting from scratch:
1. `secrets.yaml`
2. `talosconfig`
3. A recent etcd snapshot:

```bash
talosctl -n "${CONTROLPLANE_IP}" etcd snapshot "etcd-$(date +%F).db"
```

Store all three off-cluster.

### 4.2 Restore the control plane from an etcd snapshot

- **Recovering an existing control plane whose etcd is corrupted:** wipe only `EPHEMERAL` so Talos preserves machine identity and waits for recovery:
  ```bash
  talosctl -n "${CONTROLPLANE_IP}" reset --graceful=false --reboot \
    --system-labels-to-wipe=EPHEMERAL
  ```
- **Rebuilding on a replacement NVMe / NUC:** boot the Talos ISO, regenerate `controlplane.yaml` using your backed-up `secrets.yaml` (Part 1, Step A3), and run `talosctl apply-config --insecure -n "${CONTROLPLANE_IP}" -f controlplane.yaml`.

Once the control plane boots back up, verify `etcd` is waiting in `Preparing` and recover directly from your snapshot:

```bash
talosctl -n "${CONTROLPLANE_IP}" service etcd
# Wait until STATE is Preparing

talosctl -n "${CONTROLPLANE_IP}" bootstrap --recover-from="./etcd-YYYY-MM-DD.db"
talosctl -n "${CONTROLPLANE_IP}" health --wait-timeout 10m
kubectl get nodes -o wide
```

### 4.3 Back up Agent Substrate state on the Spark (manual & nightly systemd timer)

PostgreSQL (Actor metadata & active Snapshot pointers) and RustFS (Snapshot blobs) **must be backed up and restored together** ([ADR 0001](adr/0001-substrate-state-on-the-spark.md)).

**Manual one-off backup** on the Spark (from `${SPARK_STACK_DIR}` holding `compose.yaml` and `cluster.env`):

```bash
source cluster.env
sudo install -d -m 0700 "${SPARK_BACKUP_DIR}"

sudo docker compose -f compose.yaml exec -T postgres \
  pg_dump -U postgres -d "${POSTGRES_DB}" --format=custom \
  > "${SPARK_BACKUP_DIR}/substrate-$(date +%F).pgdump"

set -a && source rustfs.env && set +a
AWS_ACCESS_KEY_ID="${RUSTFS_ACCESS_KEY}" \
AWS_SECRET_ACCESS_KEY="${RUSTFS_SECRET_KEY}" \
AWS_REGION="${RUSTFS_REGION}" \
AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
AWS_RESPONSE_CHECKSUM_VALIDATION=when_required \
aws --endpoint-url "http://${SPARK_IP}:${RUSTFS_PORT}" s3 sync \
  "s3://${SNAPSHOT_BUCKET}/" "${SPARK_BACKUP_DIR}/${SNAPSHOT_BUCKET}/" --delete
```

**Automated nightly backup (03:00, 14-day Postgres retention):** Install the rendered, plain-text systemd units from `build/substrate/spark/systemd/` on the Spark and copy `${SPARK_BACKUP_DIR}` off-host (e.g., rsync/restic to a NAS):

```bash
sudo install -m 0644 systemd/substrate-backup.service systemd/substrate-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now substrate-backup.timer

# Trigger one test run right away and verify logs
sudo systemctl start substrate-backup.service
sudo journalctl -u substrate-backup.service -n 50 --no-pager
sudo systemctl list-timers substrate-backup.timer
```

### 4.4 Restore Agent Substrate state on the Spark (synchronized)

Always restore PostgreSQL and RustFS from the **same backup point** while Substrate's control-plane writers are paused:

```bash
# 1. On your workstation: pause Substrate writers so nothing mutates state mid-restore
kubectl -n "${SUBSTRATE_NAMESPACE}" scale deploy/ate-api-server deploy/ate-controller --replicas=0

# 2. On the Spark (from ${SPARK_STACK_DIR} with `source cluster.env`):
#    If restoring onto a brand-new Postgres instance, run setup.sql (Part 2 Step 1.4)
#    first so the substrate_* roles exist, then restore preserving role ownership:
sudo docker compose -f compose.yaml exec -T postgres \
  pg_restore -U postgres -d "${POSTGRES_DB}" --clean --if-exists \
  < "${SPARK_BACKUP_DIR}/substrate-YYYY-MM-DD.pgdump"

# 3. On the Spark: restore RustFS bucket contents to match that backup
set -a && source rustfs.env && set +a
export AWS_ACCESS_KEY_ID="${RUSTFS_ACCESS_KEY}"
export AWS_SECRET_ACCESS_KEY="${RUSTFS_SECRET_KEY}"
export AWS_REGION="${RUSTFS_REGION}"
export AWS_REQUEST_CHECKSUM_CALCULATION=when_required
export AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
aws --endpoint-url "http://${SPARK_IP}:${RUSTFS_PORT}" s3 sync \
  "${SPARK_BACKUP_DIR}/${SNAPSHOT_BUCKET}/" "s3://${SNAPSHOT_BUCKET}/" --delete

# 4. On your workstation: resume Substrate and verify Actors
kubectl -n "${SUBSTRATE_NAMESPACE}" scale deploy/ate-api-server deploy/ate-controller --replicas=1
kubectl -n "${SUBSTRATE_NAMESPACE}" rollout status deploy/ate-api-server deploy/ate-controller
kubectl ate get actors -a "${SUBSTRATE_ATESPACE}"
```

---

## 5. Rebuilding a Worker From Scratch

Wipe `STATE` and `EPHEMERAL` on any worker — it reboots, fetches `worker.yaml` over HTTP, and rejoins cleanly:

```bash
talosctl -n <worker-ip> reset --graceful=false --reboot \
  --system-labels-to-wipe STATE \
  --system-labels-to-wipe EPHEMERAL
```

---

## 6. Updating `worker.yaml` on Live Workers

Whenever you change `cluster.env` or [`talos/worker-patch.yaml`](../talos/worker-patch.yaml):

```bash
python3 render.py
source cluster.env

# 1. Regenerate only worker.yaml (preserves your configured ./talosconfig)
talosctl gen config "${CLUSTER_NAME}" "https://${CONTROLPLANE_IP}:6443" \
  --with-secrets secrets.yaml \
  --talos-version "${TALOS_VERSION}" \
  --config-patch-worker @build/talos/worker-patch.yaml \
  --with-docs=false --with-examples=false \
  --output-types worker --output worker.yaml --force

# 2. Validate strictly
talosctl validate --config worker.yaml --mode metal --strict

# 3. Update the Secret served by nginx
kubectl -n netboot create secret generic machine-config \
  --from-file=worker.yaml=./worker.yaml \
  --dry-run=client -o yaml | kubectl apply -f -

# 4. Apply live (Talos v1.14 defaults to no-reboot apply) or reboot each worker one at a time
```

---

## 7. Hardening Beyond the `nginx` IP Allowlist

The worker IP allowlist rendered into [`netboot/nginx.conf`](../netboot/nginx.conf) is a speed bump, not a security boundary (LAN IPs are spoofable). `talosctl gen config` strips CA private keys from `worker.yaml`, so only `machine.token` and `cluster.token` cross the wire (`controlplane.yaml` never leaves your workstation). Stronger options, in order of effort:

1. **Dedicated cluster VLAN:** Put cluster ports on untagged access ports (i211 PXE ROMs are not 802.1Q-aware) and firewall LAN → cluster down to `tcp/6443` and `tcp/50000`, blocking `tcp/${NETBOOT_HTTP_PORT}`, `udp/69`, and `udp/67`.
2. **Bind nginx to the cluster VLAN IP** (`listen <vlan-ip>:${NETBOOT_HTTP_PORT}`) with `net.ipv4.ip_nonlocal_bind: "1"` in the control plane's `SysctlConfig`.
3. **`talos.config.auth.*` OAuth2** if you already operate an OIDC provider.

---

## 8. Troubleshooting

### Quick-Triage Decision Tree

```mermaid
flowchart TD
    S{"Where is the failure?"}

    S -->|"Worker won't netboot"| NB{"Seeing DHCPDISCOVER\nin dnsmasq logs?"}
    NB -->|"No"| NB1["Check router DHCP options 66/67 off\nCheck FW2B CSM/coreboot & WAN cable"]
    NB -->|"Yes"| NB2{"HTTP status in\nnginx logs?"}
    NB2 -->|"403"| NB3["DHCP IP not in WORKER_IPS\nCheck router reservation"]
    NB2 -->|"Timeout / Init error"| NB4["Check nginx fetch-assets logs\n& /assets/version.txt"]
    NB2 -->|"no such attribute: system_disk"| NB5["Verify UnattendedInstallConfig in\nworker.yaml matches SATA mSATA"]

    S -->|"Substrate pod / Actor failing"| SUB{"Which component?"}
    SUB -->|"ate-api-server"| SUB1["Check Postgres SAN IP:${SPARK_IP}\n& sslmode=verify-full + DSN users"]
    SUB -->|"atelet CrashLoop"| SUB2["Check kubectl kustomize for\n/home/kubernetes hostPaths"]
    SUB -->|"Proxy 403 or Drops"| SUB3["Check --ingress-allowed-spiffe-ids\n& hubble observe --verdict DROPPED"]
```

### Talos, Cilium & Netboot

| Symptom | Likely cause | Check |
|---|---|---|
| Control plane stays `NotReady` right after bootstrap | Expected before Cilium is installed | Complete Part 1 Step B5 (`helm upgrade --install cilium ...`) and run `cilium status --wait` |
| `PXE-E53: No boot filename received` | proxyDHCP not answering on LAN NIC | `kubectl -n netboot logs deploy/dnsmasq` and verify `except-interface` in `build/netboot/dnsmasq.conf` did not exclude your NIC |
| No PXE device in FW2B boot menu (AMI) | CSM Network not set to Legacy | Redo Part 1 Path D-ami step 2 |
| No network entry in `F11` menu (coreboot) | coreboot build lacks iPXE ROM | Boot `ipxe.usb` from a rear USB 2.0 port |
| TFTP never appears in `dnsmasq` log on coreboot | **Expected** — flash iPXE skips stage 1 | Not an error; check `nginx` logs for `/boot.ipxe` |
| iPXE loops loading iPXE forever | Missing `tag:!ipxe-ok` on `pxe-service` | Inspect `build/netboot/dnsmasq.conf` |
| iPXE times out reaching `:${NETBOOT_HTTP_PORT}` | `nginx` not running on hostNetwork | `kubectl -n netboot get pods -o wide` and `curl http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}/boot.ipxe` |
| `nginx` stuck in `Init:CrashLoopBackOff` | `fetch-assets` `initContainer` could not reach `factory.talos.dev` | `kubectl -n netboot logs deploy/nginx -c fetch-assets` |
| Worker stops in Talos maintenance mode | `/config/worker.yaml` fetch failed | `kubectl -n netboot logs deploy/nginx -c nginx` (`403` = wrong DHCP IP; `404` = wrong Secret key) |
| Pods rejected: `violates PodSecurity "baseline"` | `netboot` namespace labels missing | `kubectl apply -f build/netboot/namespace.yaml` |
| `dnsmasq` `CrashLoopBackOff` (`address already in use`) | Previous pod still bound UDP/67 | `strategy: Recreate` is set; if stuck, `kubectl -n netboot scale deploy/dnsmasq --replicas=0` then `1` |

#### Reprovisioning a worker from scratch (zero USB)

To cleanly wipe a worker and let it PXE-reinstall from `cp-00`:

```bash
# If the worker is reachable via talosctl:
talosctl -n <worker-ip> reset --graceful=false --reboot
```

If an old incompatible Talos install (e.g. v1.13) is stuck on mSATA and cannot be reached via `talosctl`, reboot the unit, press `e` at its local boot menu, append `talos.experimental.wipe=system`, boot (power-cycle if it stalls after `teardownLifecycle`), and let it fall through to PXE for a clean `v1.14` unattended install.

### Agent Substrate & NetworkPolicies

| Symptom | Likely cause | Check |
|---|---|---|
| `ate-api-server` logs `certificate is not valid for ${SPARK_IP}` | Postgres cert missing `IP:${SPARK_IP}` SAN | `openssl x509 -in /srv/substrate/certs/postgres.crt -noout -ext subjectAltName` |
| `ate-api-server` logs `no pg_hba.conf entry` | Plaintext attempt, wrong username, or cross-subnet NAT changing source IP | Confirm `sslmode=verify-full`, `${POSTGRES_OWNER_USER}` / `${POSTGRES_READWRITE_USER}`, and that `pg_hba.conf` matches the source IP Postgres sees |
| `atelet` `CrashLoopBackOff` (`read-only file system`) | GKE host-path mount still present in `atelet` | `kubectl kustomize --load-restrictor=LoadRestrictionsNone ~/src/substrate/manifests/ate-install/base \| grep -n /home/kubernetes` |
| `ate-setup` fails with `unknown setting` | Typo or removed key in `substrate-install.yaml` | Compare keys against `~/src/substrate/docs/guides/operator-install.md` |
| `ate-setup` fails with `no matches for kind PodMonitoring` | Homelab Component not attached to `base` | Check `git -C ~/src/substrate diff manifests/ate-install/base/kustomization.yaml` |
| `kubectl ate proxy actor` returns `403` / rejected | Missing `--ingress-allowed-spiffe-ids` | Confirm `spiffe://cluster.local/ns/${SUBSTRATE_NAMESPACE}/sa/atenet-client` was passed to `ate-setup` |
| Unexpected dropped packets in `${SUBSTRATE_NAMESPACE}` or `${SUBSTRATE_WORKLOAD_NAMESPACE}` | Cilium enforcing a `NetworkPolicy` (note: in-cluster callers outside `${SUBSTRATE_NAMESPACE}` need namespace label `ate.dev/api-access=true` to reach `ate-api-server`) | `hubble observe --verdict DROPPED -n "${SUBSTRATE_NAMESPACE}"` or `-n "${SUBSTRATE_WORKLOAD_NAMESPACE}"` |
| Actor fails to restore after cordoning a Node | No free Worker on remaining worker Nodes | `kubectl ate get workers` |
| Suspend/resume takes ~15–20 s for a 2 GiB Actor | Expected on 1GbE LAN | 2 GiB ÷ ~115 MB/s ≈ 18 s each way |

---

## 9. Risk Register

1. **Single control plane:** No etcd quorum — if `cp-00` is down, the Kubernetes API is unavailable (workers still boot from local mSATA, and rejoin automatically once `cp-00` recovers). Mitigate with regular `talosctl etcd snapshot` backups plus off-host copies of `secrets.yaml` and `talosconfig`.
3. **8 GB RAM / 2 cores per FW2B:** Keep resource requests and limits explicit on every workload. Never run databases, Cilium Operator, Hubble Relay, or storage engines on the FW2Bs.
4. **Router DHCP dependency:** Losing router reservations breaks worker hostnames and the `nginx` IP allowlist. Back up your router configuration.
5. **The Spark is a single point of failure for Actor state:** PostgreSQL and RustFS live on one machine. Back them up together.
6. **1GbE bounds large memory Snapshot latency:** Sub-second resume applies to small memory footprints; a full 2 GiB memory Snapshot takes ~18–20 seconds over 1GbE.
7. **External PostgreSQL role/grant upgrades:** `ate-setup` runs schema migrations, not role provisioning. Re-check `pkg/postgressetup/setup.sql` on Substrate upgrades.
8. **Strict Cilium NetworkPolicies on Substrate upgrades:** Because Cilium genuinely enforces every `NetworkPolicy` (unlike Flannel), review upstream `NetworkPolicy` changes before upgrading Substrate (e.g., `v1.1+` restricts WorkerPool egress strictly to `atenet-egress` and DNS) and inspect any drops with `hubble observe --verdict DROPPED`.
