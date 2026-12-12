---
status: accepted
updated: 2026-12-12
---

# ADR 0001: Substrate state lives on the Spark, with a pinned TLS certificate for PostgreSQL

## Architecture & Trust Boundary

```mermaid
flowchart LR
    subgraph Cluster["Disposable Talos Cluster"]
        api["ate-api-server\nPins exact postgres.crt\nsslmode=verify-full"]
        atelet["atelet DaemonSet\n(all Nodes)"]
        nodes["Cluster Nodes\nNo TrustedRootsConfig needed"]
    end

    subgraph External["Public OCI Registries"]
        ghcr["ghcr.io/agent-substrate/substrate\nOfficial Pre-Built Multi-Arch Images"]
    end

    subgraph Spark["Persistent Host · The Spark"]
        pg["PostgreSQL 19 :5432\nTLS 1.3 · CA:FALSE Leaf Cert\nSCRAM-SHA-256"]
        s3["RustFS 1.0.7 :9000\nS3 Snapshots (LAN HTTP)"]
    end

    nodes -->|"HTTPS Pull"| ghcr
    api -->|"TLS 1.3 + Exact Cert Pin"| pg
    atelet -->|"S3 PUT/GET"| s3
```

## Decision

Agent Substrate's state store (**PostgreSQL 19**) and snapshot store (**RustFS 1.0.7**) run as Docker Compose services on the Spark (`10.0.2.160`), outside the Kubernetes cluster, rather than as in-cluster workloads on `cp-00`.

The cluster Nodes are disposable (netbooted workers + single control plane), while the Spark has local NVMe capacity and survives a full cluster rebuild.

Because PostgreSQL sits outside the cluster, `ate-api-server` authenticates with dedicated SCRAM-SHA-256 logins over TLS 1.3 (`sslmode=verify-full`) using a **single self-signed P-256 leaf certificate** (`CA:FALSE`, `serverAuth`, `subjectAltName=IP:10.0.2.160`) pinned directly via `--ateapi-postgres-server-ca-file`. Because Agent Substrate v1.0+ publishes official multi-arch images to `ghcr.io`, no private Spark container registry, no 2-tier Spark CA, no macOS Keychain trust, and no Talos `TrustedRootsConfig` are needed.

## Considered Options

| Option | Verdict | Reason |
|---|---|---|
| **Bundled in-cluster Postgres on `cp-00`** | Rejected | Ties Actor state to the single control plane and splits Postgres from RustFS. |
| **2-tier self-signed Spark CA (`/srv/spark-ca/`)** | Superseded | Unnecessary once the private registry was removed; exact leaf-cert pinning (`CA:FALSE`) is simpler and stronger. |
| **Private `registry:3` + `ko` builds on Spark** | Superseded | Substrate v1.0+ publishes official multi-arch images on `ghcr.io`. |
| **TLS on RustFS** | Deferred | Plain HTTP on trusted LAN avoids custom `AWS_CA_BUNDLE` injection in `atelet`. |

## Consequences

- **Synchronized backups are mandatory:** PostgreSQL (Actor pointers) and RustFS (Snapshot blobs) live on one host and must be backed up and restored together (see [Part 3, §4](../../docs/03-operations.md#4-backups--disaster-recovery)).
- **Manual DB role maintenance:** `ate-setup` runs schema migrations, not role provisioning — re-check `pkg/postgressetup/setup.sql` on major Substrate upgrades.
- **One-command cert rotation:** Re-run the single `openssl req -x509` command on the Spark, restart Postgres, update `substrate/spark/postgres.crt`, and re-run `ate-setup deploy`.
