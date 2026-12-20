# Part 1 — Talos Cluster, Cilium eBPF & Netboot Stack

This runbook builds the bare-metal cluster (control plane on NVMe + netbooted workers) running **Talos Linux**, **Kubernetes 1.37**, and **Cilium** (kube-proxy-less eBPF + Hubble). Every parameter comes from [`cluster.env`](../cluster.env), and every command is run visibly from the repo root (`talos-homelab/`).

```mermaid
flowchart LR
    P0["Pre-flight\ncluster.env\nrender.py\nRouter DHCP"]
    PA["Phase A\nSchematic\nGen & Validate\nConfigs + ISO"]
    PB["Phase B\nBootstrap cp-00\nInstall Cilium\n+ Hubble"]
    PC["Phase C\nDeploy Netboot\ndnsmasq + nginx\nVerify HTTP/403"]
    PD["Phase D\nFW2B Firmware\ncoreboot or AMI\nJPWR + WAN"]
    PE["Phase E\nBoot wn-01\nReboot Test\n(Netboot Check)"]
    PF["Phase F\nBoot wn-02..04\nCluster & Cilium\nVerification"]

    P0 --> PA --> PB --> PC --> PD --> PE --> PF
```

---

## Prerequisites

### 1. Configure `cluster.env`, render `build/`, and load your shell

Edit [`cluster.env`](../cluster.env) once with your subnet, IPs, hostnames, versions, and hardware labels, then render the concrete manifests into `build/` and load the same variables into your shell:

```bash
$EDITOR cluster.env        # set your IPs, subnet, Spark IP, versions, etc.
python3 render.py          # propagates cluster.env -> build/ (inspect build/ anytime)
source cluster.env         # loads all variables into this shell session
```

> Run `source cluster.env` in any new terminal you open for this build.

### 2. Router preparation (do this first)

1. Create **static DHCP reservations** matching `CONTROLPLANE_IP`, `WORKER_IPS`, and *(for Part 2)* `SPARK_IP` in `cluster.env`.
2. Set the **hostname** (DHCP option 12) in each worker reservation to match `WORKER_NAMES`. Because [`talos/worker-patch.yaml`](../talos/worker-patch.yaml) sets `HostnameConfig` to `auto: "off"` with no static name, all workers pick up their own hostname from DHCP and share a single `worker.yaml`.
3. **Confirm the router is NOT sending PXE options** (DHCP options 66 `next-server` and 67 `filename` must be empty). Your router serves IP leases; `dnsmasq` on the control plane runs in `proxy` mode and adds only the PXE options.

### 3. Workstation tools

Install or upgrade `talosctl` to **`v1.14.8+`** (`talosctl < v1.14.0` cannot parse `UnattendedInstallConfig`, `KubeNodeConfig`, `KubeFlannelCNIConfig`, `KubeProxyConfig`, or `SysctlConfig` and will fail at Step A3), plus `kubectl` 1.37, `helm`, `cilium`, and `hubble`:

```bash
# macOS (Homebrew — install or upgrade existing binaries)
brew install siderolabs/tap/talosctl kubernetes-cli helm cilium-cli hubble
brew upgrade siderolabs/tap/talosctl

talosctl version --client    # MUST match TALOS_VERSION (v1.14.8+, not v1.13.x)
kubectl version --client     # expect v1.37.x
helm version --short         # expect v3.17+ / v4.x
cilium version --client
```

---

## Phase A — Register Schematic & Generate Configs

### A1. Register the Image Factory schematic

[`talos/schematic.yaml`](../talos/schematic.yaml) adds `siderolabs/intel-ucode`. Register it and confirm the returned ID matches `TALOS_SCHEMATIC` in `cluster.env`:

```bash
curl -fsSL -X POST --data-binary @build/talos/schematic.yaml https://factory.talos.dev/schematics
echo "cluster.env TALOS_SCHEMATIC=${TALOS_SCHEMATIC}"
```

If you customize `talos/schematic.yaml`, update `TALOS_SCHEMATIC` in `cluster.env` and re-run `python3 render.py && source cluster.env`.

### A2. Generate cluster secrets

Generate secrets into a separate file first so you can re-render configs reproducibly later without rotating cluster CAs:

```bash
talosctl gen secrets -o secrets.yaml
```

> `secrets.yaml`, `talosconfig`, `controlplane.yaml`, `worker.yaml`, `kubeconfig`, and `build/` are all listed in [`.gitignore`](../.gitignore). Never commit secrets.

### A3. Generate `controlplane.yaml`, `worker.yaml`, and `talosconfig`

Two pure **Talos v1.14** multi-document files capture the entire cluster configuration — zero legacy `machine:` / `cluster:` blocks:

- **[`build/talos/controlplane-patch.yaml`](../talos/controlplane-patch.yaml):** `UnattendedInstallConfig`, `HostnameConfig`, `KubeNodeConfig` (removes `NoSchedule` taint + labels `ate.dev/workloadType=ate-system-infra`), deletes `KubeFlannelCNIConfig`, disables `KubeProxyConfig`.
- **[`build/talos/worker-patch.yaml`](../talos/worker-patch.yaml):** idempotent `UnattendedInstallConfig` (PXE-installs once to FW2B SATA mSATA so Talos creates `system_disk` for `STATE` + `EPHEMERAL`), `HostnameConfig` (`auto: "off"` for DHCP option 12), `KubeNodeConfig` (`hardware: ${WORKER_HARDWARE_LABEL}`), `KubeletConfig`, `SysctlConfig` (gVisor sysctls).

Because Talos v1.14 ships **Kubernetes 1.37**, `PodCertificateRequest` and `ClusterTrustBundle` are GA (`certificates.k8s.io/v1`) and enabled by default, and **KubePrism** (`localhost:7445`) is enabled by default.

> **Output location:** `build/talos/` only holds the rendered *patch* inputs (because `python3 render.py` wipes and recreates `build/` on every run). The command below passes `--output-dir .`, writing the generated full machine configs (`./controlplane.yaml`, `./worker.yaml`) and client config (`./talosconfig`) to the **repo root** (all gitignored).

```bash
talosctl gen config "${CLUSTER_NAME}" "https://${CONTROLPLANE_IP}:6443" \
  --with-secrets secrets.yaml \
  --talos-version "${TALOS_VERSION}" \
  --config-patch-control-plane @build/talos/controlplane-patch.yaml \
  --config-patch-worker @build/talos/worker-patch.yaml \
  --with-docs=false --with-examples=false --output-dir .
```

### A4. Strictly validate and sanity-check the generated configs

```bash
talosctl validate --config controlplane.yaml --mode metal --strict
talosctl validate --config worker.yaml       --mode metal --strict

# Control plane: NVMe unattended install, taint removed + system-infra label, Flannel removed, kube-proxy disabled
grep -A6 'kind: UnattendedInstallConfig' controlplane.yaml
grep -A5 'kind: KubeNodeConfig'          controlplane.yaml   # expect ate-system-infra label and NO taints block
grep -c  'kind: KubeFlannelCNIConfig'    controlplane.yaml   # expect 0
grep -A2 'kind: KubeProxyConfig'         controlplane.yaml   # expect enabled: false

# Workers: SATA unattended install + hardware placement label
grep -A6 'kind: UnattendedInstallConfig' worker.yaml         # expect disk.transport == "sata"
grep -A3 'kind: KubeNodeConfig'          worker.yaml         # expect hardware: ${WORKER_HARDWARE_LABEL}
```

### A5. Download the matching control-plane ISO and flash a USB drive

```bash
curl -fLO "https://factory.talos.dev/image/${TALOS_SCHEMATIC}/${TALOS_VERSION}/metal-amd64.iso"
```

Flash `metal-amd64.iso` to a USB stick (e.g., `diskutil list` + `sudo dd if=metal-amd64.iso of=/dev/rdiskN bs=4m status=progress` on macOS, or balenaEtcher / Rufus).

---

## Phase B — Install & Bootstrap the Control Plane, Then Install Cilium

### B1. Boot the control plane from USB

Boot the NUC from the USB stick. It starts in Talos maintenance mode and displays its IP on the console — confirm it matches `${CONTROLPLANE_IP}`.

> **Reprovisioning a NUC that already has an older Talos install on NVMe?** The Talos ISO ships with `talos.halt_if_installed=1`, which halts at `STAGE: Booting` before opening `:50000`. At the USB's **GRUB menu**, press **`e`**, remove `talos.halt_if_installed=1`, append `talos.experimental.wipe=system`, and press **`Ctrl+X`**. Talos wipes the old partitions and reboots (power-cycle if it pauses after `teardownLifecycle`); on the next normal USB boot it enters `STAGE: maintenance`.

### B2. Point `talosctl` at the control plane and confirm the install disk

```bash
export TALOSCONFIG="$PWD/talosconfig"
talosctl config endpoint "${CONTROLPLANE_IP}"
talosctl config node "${CONTROLPLANE_IP}"

# Confirm your install disk matches TALOS_CONTROLPLANE_DISK_MATCH (default: transport == nvme)
talosctl -n "${CONTROLPLANE_IP}" get disks --insecure -o yaml | grep -E 'id:|transport:|size:'
```

If your disk differs, update `TALOS_CONTROLPLANE_DISK_MATCH` in `cluster.env`, run `python3 render.py && source cluster.env`, and re-run **A3–A4** with `--force`.

> **Reprovisioning an existing NUC (e.g. migrating from Talos v1.13)?** Talos v1.14.8 refuses to overwrite a disk that already holds partitions when `wipe: false`. For a clean rebuild over an old install, temporarily set `TALOS_CONTROLPLANE_WIPE="true"` in `cluster.env`, re-run `python3 render.py` and Step **A3**, then set it back to `"false"` once installed.

### B3. Apply the control-plane config

```bash
talosctl apply-config --insecure -n "${CONTROLPLANE_IP}" -f controlplane.yaml
```

Remove the USB stick once the NUC installs to NVMe and reboots (2–4 minutes).

### B4. Bootstrap etcd (run once, ever) and fetch kubeconfig

```bash
talosctl -n "${CONTROLPLANE_IP}" bootstrap

talosctl -n "${CONTROLPLANE_IP}" kubeconfig ./kubeconfig
export KUBECONFIG="$PWD/kubeconfig"
```

At this point `kubectl get nodes` shows `${CONTROLPLANE_HOSTNAME}` as `NotReady` — that is expected because Flannel is disabled and Cilium has not been installed yet.

### B5. Install Cilium (kube-proxy-less eBPF + KubePrism + Hubble)

```mermaid
flowchart TB
    subgraph CP["cp-00 · Talos v1.14.8 (Kubernetes 1.37)"]
        kp["KubePrism\nlocalhost:7445 (built-in)"]
        cil["Cilium Agent (eBPF)\nkubeProxyReplacement=true\nsocketLB.hostNamespaceOnly=true"]
        op["Cilium Operator + Hubble Relay\nPinned to cp-00"]
        dns["CoreDNS + Talos forwardKubeDNSToHost\n(bpf.masquerade=false keeps DNS intact)"]
        nb["hostNetwork Netboot Pods\ndnsmasq (auto-bind NIC) + nginx :8080"]
    end

    cil -->|"API calls"| kp
    op -->|"Watches & Flows"| cil
    cil --- dns
    nb -. "Host NIC · LAN" .-> cil
```

Review [`build/cilium/values.yaml`](../cilium/values.yaml), then install Cilium:

```bash
helm repo add cilium https://helm.cilium.io/
helm repo update

helm upgrade --install cilium cilium/cilium \
  --version "${CILIUM_VERSION}" \
  --namespace kube-system \
  --values build/cilium/values.yaml

cilium status --wait
```

Verify `${CONTROLPLANE_HOSTNAME}` is now `Ready` on Kubernetes `1.37`, carries `ate.dev/workloadType=ate-system-infra`, and has no `NoSchedule` taint:

```bash
kubectl get nodes -o wide --show-labels
kubectl describe node "${CONTROLPLANE_HOSTNAME}" | grep -A3 Taints
```

---

## Phase C — Deploy the Self-Syncing Netboot Stack

```mermaid
sequenceDiagram
    autonumber
    participant W as FW2B Worker (wn-01..04)
    participant R as Router (DHCP)
    participant D as dnsmasq on cp-00 (proxyDHCP + TFTP)
    participant N as nginx on cp-00 (:8080)

    W->>R: DHCPDISCOVER (broadcast)
    R-->>W: IP Reservation + Option 12 Hostname
    D-->>W: ProxyDHCPOFFER (PXE boot options only)

    alt AMI BIOS (legacy PXE ROM)
        W->>D: TFTP GET undionly.kpxe
        D-->>W: iPXE binary (Stage 1)
        W->>D: iPXE DHCPDISCOVER (Option 175)
    else coreboot (built-in iPXE ROM)
        Note over W,D: Skips Stage 1 TFTP — Option 175 sent immediately
    end

    D-->>W: Boot URL http://cp-00:8080/boot.ipxe
    W->>N: HTTP GET /boot.ipxe
    W->>N: HTTP GET /assets/vmlinuz-amd64 & initramfs-amd64.xz
    W->>N: HTTP GET /config/worker.yaml (IP-allowlisted)
    N-->>W: 200 OK (403 for all non-worker IPs)
    Note over W: Installs Talos once to mSATA, reboots from disk & joins K8s
```

### C1. Cross-check `boot.ipxe` kernel arguments against Image Factory

[`build/netboot/boot.ipxe`](../netboot/boot.ipxe) holds the complete iPXE script in plain sight (mounted via Kustomize's content-hashed `configMapGenerator`). Verify its kernel flags against Image Factory's live script:

```bash
curl -fsSL "https://pxe.factory.talos.dev/pxe/${TALOS_SCHEMATIC}/${TALOS_VERSION}/metal-amd64"
```

### C2. Create the `netboot` namespace, create `machine-config` Secret, inspect & apply

Create the namespace (with PSA `privileged` labels) and the `machine-config` Secret first so `nginx` mounts `worker.yaml` cleanly on its very first boot, then inspect the full Kustomization and apply it in one command:

```bash
kubectl apply -f build/netboot/namespace.yaml

kubectl -n netboot create secret generic machine-config \
  --from-file=worker.yaml=./worker.yaml

# Preview every manifest before applying
kubectl kustomize build/netboot/

# Deploy dnsmasq (auto-binds physical LAN NIC) and nginx (with self-syncing fetch-assets initContainer)
kubectl apply -k build/netboot/
```

### C3. Watch the `fetch-assets` initContainer and rollouts

On first boot, `nginx`'s `fetch-assets` `initContainer` atomically downloads `vmlinuz-amd64` and `initramfs-amd64.xz` from Talos Image Factory into `/var/lib/netboot/assets` and writes `version.txt`. On future reboots or power-outage recoveries, it sees `version.txt` already matches and exits in milliseconds without needing internet access.

```bash
kubectl -n netboot rollout status deploy/dnsmasq
kubectl -n netboot rollout status deploy/nginx
kubectl -n netboot logs deploy/nginx -c fetch-assets
```

### C4. Verify every netboot HTTP endpoint from your workstation

Verify before touching any worker so you never debug two layers at once:

```bash
NETBOOT_URL="http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}"

curl -fsS  "${NETBOOT_URL}/boot.ipxe"
curl -fsS  "${NETBOOT_URL}/assets/version.txt"
curl -fsSI "${NETBOOT_URL}/assets/vmlinuz-amd64"      | head -n 5
curl -fsSI "${NETBOOT_URL}/assets/initramfs-amd64.xz" | head -n 5

# Must return 403 Forbidden (only WORKER_IPS are allowlisted)
curl -s -o /dev/null -w '%{http_code}\n' "${NETBOOT_URL}/config/worker.yaml"
```

### C5. Open a live `dnsmasq` log tail for Phase E

In a second terminal:

```bash
kubectl -n netboot logs -f deploy/dnsmasq
```

---

## Phase D — Protectli FW2B Firmware (Physical Access, All Units)

Connect HDMI or an RJ45 serial console at **115200 8N1**. Power on and check which firmware is installed:
- **coreboot / SeaBIOS** shows a SeaBIOS banner and responds to `F11`.
- **AMI BIOS** shows an AMI setup prompt and responds to `Delete`.

### Path D-core — coreboot (no reflash needed)

Protectli's coreboot build includes an **iPXE ROM in flash**, which skips TFTP chainloading entirely. `dnsmasq` detects option 175 on the first DHCP request and immediately hands back `http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}/boot.ipxe`.

1. Power on and press `F11` to verify a network / iPXE boot entry is listed.
2. On a blank mSATA, SeaBIOS falls straight through to iPXE automatically (or press `F11` to select iPXE once). Once `UnattendedInstallConfig` installs Talos to mSATA, subsequent boots run directly from mSATA in ~10 seconds — no BIOS gymnastics needed.
   - If your coreboot build lacks a flash iPXE ROM: boot `ipxe.usb` (from <https://boot.ipxe.org/>) on a **rear USB 2.0 port** for initial provisioning, or flash AMI BIOS and follow Path D-ami.

### Path D-ami — AMI BIOS

1. Power on and press `Delete` to enter setup.
2. Go to **Advanced → CSM Configuration → Network → Legacy** (exposes the Intel i211 NICs as PXE boot devices).
3. Press `F4` (**Save & Exit**) and reboot.
4. Keep **mSATA first, Network second** (factory default): a blank mSATA falls through to PXE for unattended install, and every subsequent boot starts directly from mSATA. (Or press `F11` to force PXE once.)

### Common to both firmwares (all units)

1. Close the internal **`JPWR`** jumper so the unit powers back on automatically after a power cut.
2. **Cable only the `WAN` NIC** (leave `LAN` unplugged) so the boot interface and DHCP reservation MAC are always deterministic.
3. Keep all worker units on the same firmware if possible.

---

## Phase E — Provision the First Worker via PXE Unattended Install

Bring up your **first** worker first (e.g. first entry of `WORKER_NAMES` / `WORKER_IPS`) and watch the full PXE-to-mSATA install flow.

> **Reprovisioning a worker that already has an older Talos install (e.g. v1.13) on mSATA?** Either wipe its mSATA first (at its local boot menu press `e`, append `talos.experimental.wipe=system`, boot, then power-cycle after `teardownLifecycle`), **or** temporarily set `TALOS_WORKER_WIPE="true"` in `cluster.env`, re-run `python3 render.py` + Step A3 + `machine-config` Secret update, and force PXE once via `F11` (then set `TALOS_WORKER_WIPE="false"` afterward).

```bash
FIRST_WORKER_IP="${WORKER_IPS%% *}"
```

1. Power on the first worker. In your `dnsmasq` log terminal, expect `DHCPDISCOVER` → `PXE ... proxy` → (on AMI: TFTP `undionly.kpxe`, skipped on coreboot) → `http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}/boot.ipxe`.
2. Watch `nginx` serve the boot files and machine config:
   ```bash
   kubectl -n netboot logs -f deploy/nginx -c nginx
   ```
   Expect `200` responses from `${FIRST_WORKER_IP}` for `GET /boot.ipxe`, `GET /assets/vmlinuz-amd64`, `GET /assets/initramfs-amd64.xz`, and `GET /config/worker.yaml`.
3. Talos runs `UnattendedInstallConfig` once onto the SATA mSATA SSD, reboots into **`Talos ${TALOS_VERSION}`** directly from mSATA, and joins Kubernetes. Watch it become `Ready`:
   ```bash
   kubectl get nodes -w
   ```
4. Inspect the volumes provisioned on its mSATA (`BOOT`, `META`, `STATE`, `EPHEMERAL`) and confirm its Talos version:
   ```bash
   talosctl -n "${FIRST_WORKER_IP}" version
   talosctl -n "${FIRST_WORKER_IP}" get volumestatus
   ```
5. **Reboot test** — verify it reboots cleanly into `${TALOS_VERSION}` from mSATA and returns `Ready` without waiting on PXE:
   ```bash
   talosctl -n "${FIRST_WORKER_IP}" reboot
   kubectl get nodes -w
   ```

---

## Phase F — Bring Up Remaining Workers & Verify the Cluster

Power on the remaining workers one at a time. No per-Node config is required — each receives its hostname from DHCP and shares `worker.yaml`.

Run the full post-build verification checks:

```bash
# All Nodes Ready on Kubernetes 1.37
kubectl get nodes -o wide

# Talos-level cluster health
talosctl -n "${CONTROLPLANE_IP}" health --wait-timeout 10m

# Cilium eBPF datapath, kube-proxy replacement, and Hubble Relay healthy on all Nodes
cilium status --wait

# All workers carry the load-bearing placement label
kubectl get nodes -l "hardware=${WORKER_HARDWARE_LABEL}"

# Verify mSATA volumes on every worker
talosctl -n "${WORKER_IPS_CSV}" get volumestatus

# Netboot stack running on the control plane only
kubectl -n netboot get pods -o wide

# Config server still rejects non-workers (expect 403)
curl -s -o /dev/null -w '%{http_code}\n' "http://${CONTROLPLANE_IP}:${NETBOOT_HTTP_PORT}/config/worker.yaml"

# Confirm pod scheduling and cross-Node eBPF networking work
kubectl create deployment smoke-nginx --image="${NGINX_IMAGE}" --replicas=4
kubectl rollout status deployment/smoke-nginx
kubectl get pods -l app=smoke-nginx -o wide
kubectl delete deployment smoke-nginx
```

Back up `secrets.yaml` and `talosconfig` in a password manager right now — they cannot be regenerated.

**Next:** Proceed to [Part 2 — Agent Substrate](02-agent-substrate.md).
