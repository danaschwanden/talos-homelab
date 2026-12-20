# talos-homelab

A single-control-plane **Talos Linux v1.14.8** (Kubernetes 1.37) bare-metal cluster with **Cilium v1.20.5** (kube-proxy-less eBPF + Hubble), netbooted Protectli FW2B workers, and **Agent Substrate v1.0.1** for zero-trust, gVisor-sandboxed, stateful AI agents (Actors).

- **Single config file:** All IPs, subnets, versions, ports, and sizing live once in [`cluster.env`](cluster.env).
- **Zero magic shell scripts:** [`render.py`](render.py) does pure `{{KEY}}` substitution into `build/`; every `talosctl`, `kubectl`, `helm`, `openssl`, `docker compose`, and `psql` command runs visibly in the runbooks.
- **100% Talos v1.14 multi-doc configs + Cilium eBPF + pre-built Substrate GHCR images.**

---

## Cluster Topology

```mermaid
flowchart TB
    router["Router / Gateway · 10.0.2.1\nDHCP Leases + Option 12 Hostnames"]

    subgraph LAN["LAN · 10.0.2.0/24"]
        cp["cp-00 · Intel NUC10FNH · 10.0.2.150\nTalos Control Plane (NVMe)\nCilium Operator + Hubble Relay\nNetboot (dnsmasq + nginx)\nSubstrate Control Plane"]
        spark["The Spark · NVIDIA DGX Spark · 10.0.2.160\nPostgreSQL 19 (TLS 1.3 pinned cert)\nRustFS 1.0.7 (S3 Snapshots)\nNot a cluster Node"]

        subgraph FW2B["Netbooted Workers · Protectli FW2B · hardware=fw2b"]
            w1["wn-01 · .151\nCilium + atelet + gVisor Worker"]
            w2["wn-02 · .152\nCilium + atelet + gVisor Worker"]
            w3["wn-03 · .153\nCilium + atelet + gVisor Worker"]
            w4["wn-04 · .154\nCilium + atelet + gVisor Worker"]
        end
    end

    router -->|"DHCP Leases"| cp
    router -->|"DHCP Leases + Hostnames"| FW2B
    cp -->|"proxyDHCP / TFTP / HTTP Netboot"| FW2B
    cp -->|"PostgreSQL TLS 1.3 :5432"| spark
    FW2B -->|"S3 Snapshots :9000"| spark
```

> **Not HA.** One control plane means no etcd quorum: if `cp-00` is down, the Kubernetes API is down and workers cannot netboot. Mitigated by etcd snapshots + recovery in [Part 3](docs/03-operations.md).

---

## Single-Source-of-Truth Config Flow

```mermaid
flowchart LR
    env["cluster.env\nIPs · Subnet · Versions\nPorts · Sizing · Images"]
    render["python3 render.py\nValidates IPs, CIDR, Ports\nPure {{KEY}} Substitution"]
    build["build/ (gitignored)\ntalos/ · cilium/\nnetboot/ · substrate/"]
    shell["source cluster.env\nExports Shell Variables"]
    cli["Visible CLI Commands\ntalosctl · helm · kubectl\nopenssl · docker compose · psql"]

    env --> render --> build --> cli
    env --> shell --> cli
```

```bash
$EDITOR cluster.env        # 1. Set your IPs, subnet, Spark IP, versions once
python3 render.py          # 2. Validate and render concrete configs into build/
source cluster.env         # 3. Load variables into your shell for every command
```

---

## Hardware Constraints & CPU Heterogeneity

```mermaid
flowchart LR
    nuc["cp-00 · Comet Lake\nAVX · AVX2 · BMI\nControl Plane & System Infra Only"]
    rule{"gVisor Memory Snapshot\nRecords Host CPU Feature Mask"}
    fw["wn-01 .. wn-04 · Airmont J3060\nSSE4.2 Only · 2 Cores · 8 GB RAM\nLabel: hardware=fw2b"]
    pool["Substrate WorkerPool\nnodeSelector: hardware=fw2b\nActors Migrate Freely Across All 4"]

    nuc -. "Never in WorkerPool" .-> rule
    rule --> fw --> pool
```

- **FW2B boot model:** True RAM-only Talos netboot ([talos#11317](https://github.com/siderolabs/talos/issues/11317)) is not yet available in Talos v1.14 — `STATE` requires a `system_disk` and rejects custom `VolumeConfig` provisioning. [`talos/worker-patch.yaml`](talos/worker-patch.yaml) therefore uses Talos v1.14's idempotent `UnattendedInstallConfig` (`disk.transport == "sata"`): blank FW2Bs PXE-boot from `cp-00`, install Talos once onto mSATA, and boot directly from mSATA on subsequent reboots (zero USB sticks, faster power-outage recovery, and native `talosctl upgrade`). Both AMI BIOS and coreboot work without reflashing.

---

## Default Pinned Stack (all configurable in `cluster.env`)

| Component | Default | Role |
|---|---|---|
| **Talos Linux** | `v1.14.8` | Immutable OS (Linux 6.18.67, containerd 2.3.8, etcd 3.7, `sandboxd`, KubePrism) |
| **Kubernetes** | `1.37` | `PodCertificateRequest` & `ClusterTrustBundle` are GA (`certificates.k8s.io/v1`) by default |
| **Cilium** | `1.20.5` | Kube-proxy-less eBPF CNI, `NetworkPolicy` enforcement, Hubble flow observability |
| **Agent Substrate** | `v1.0.1` | Zero-trust stateful Actor runtime (`ate.dev/v1`, official `ghcr.io` images) |
| **PostgreSQL** | `postgres:19-alpine` | Substrate state store on the Spark (TLS 1.3 pinned cert + SCRAM-SHA-256) |
| **RustFS** | `ghcr.io/rustfs/rustfs:1.0.7` | GA S3-compatible snapshot store on the Spark |
| **NGINX / dnsmasq / curl** | `1.31.11` / `v0.5.0-51` / `8.23.0` | Self-syncing netboot stack with Kustomize content-hashed ConfigMaps |

---

## Repository Layout

```text
talos-homelab/
├── cluster.env                            # Single source of truth for ALL parameters
├── render.py                              # Pure validator + {{KEY}} -> build/ renderer
├── README.md                              # Overview and topology
├── GLOSSARY.md                            # Shared domain vocabulary + concept map
├── docs/
│   ├── 01-talos-cluster.md                # Part 1: Talos v1.14.8 + Cilium v1.20.5 + netboot + workers
│   ├── 02-agent-substrate.md              # Part 2: Spark (Postgres 19 + RustFS 1.0.7) + Substrate v1.0.1
│   ├── 03-operations.md                   # Part 3: Upgrades, DR backups/restores, triage, risks
│   └── adr/
│       └── 0001..0005-*.md                # Five load-bearing Architecture Decision Records
├── talos/                                 # schematic.yaml, controlplane-patch.yaml, worker-patch.yaml
├── cilium/                                # values.yaml (eBPF kube-proxy replacement, socketLB, Hubble)
├── netboot/                               # kustomization.yaml, namespace.yaml, dnsmasq.{conf,yaml}, nginx.{conf,yaml}, boot.ipxe
└── substrate/                             # spark/{compose.yaml,pg_hba.conf,systemd/*}, substrate-install.yaml, homelab-component/, workerpool.yaml, counter-template.yaml
```

---

## Build Order

1. **[Part 1 — Talos Cluster, Cilium eBPF & Netboot Stack](docs/01-talos-cluster.md)**
2. **[Part 2 — Agent Substrate](docs/02-agent-substrate.md)** *(optional — run after Part 1 checks pass)*
3. **[Part 3 — Day-2 Operations, Disaster Recovery & Troubleshooting](docs/03-operations.md)**

---

## Architecture Decisions (ADRs)

| ADR | Decision |
|---|---|
| [ADR 0001](docs/adr/0001-substrate-state-on-the-spark.md) | Substrate state (PostgreSQL 19 + RustFS 1.0.7) lives on the Spark, behind a single pinned `CA:FALSE` TLS cert |
| [ADR 0002](docs/adr/0002-netboot-every-boot-and-self-syncing-netboot.md) | PXE unattended install to worker mSATA (`UnattendedInstallConfig`), `except-interface` dnsmasq, and `configMapGenerator` + `fetch-assets` initContainer |
| [ADR 0003](docs/adr/0003-cilium-ebpf-cni-and-talos-guardrails.md) | Cilium kube-proxy-less eBPF CNI with `socketLB.hostNamespaceOnly: true` and `bpf.masquerade: false` |
| [ADR 0004](docs/adr/0004-homogeneous-workerpool-and-talos-substrate-install.md) | Homogeneous FW2B WorkerPool placement and Talos-portable `atelet` credential-provider patching |
| [ADR 0005](docs/adr/0005-single-config-and-data-only-renderer.md) | Single `cluster.env` + data-only `render.py` → `build/` over `envsubst`, Kustomize replacements, or wrapper scripts |

Terms follow [GLOSSARY.md](GLOSSARY.md).
