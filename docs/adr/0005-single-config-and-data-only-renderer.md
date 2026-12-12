---
status: accepted
date: 2026-12-12
---

# ADR 0005: Single `cluster.env` and data-only `render.py` → `build/` over `envsubst` or wrapper scripts

## Context & Tradeoffs

```mermaid
flowchart LR
    env["cluster.env\n1. Valid bash/zsh KEY=VALUE\n2. One place for all IPs, ports,\n   versions, sizing, images"]
    py["render.py (pure stdlib)\n- Zero subprocesses / zero CLI calls\n- Validates CIDR, IPs, ports, dupes\n- Derives WORKER_REPLICAS & nginx allowlist\n- Replaces {{KEY}} -> build/"]
    sh["source cluster.env\nPopulates every visible CLI command\nin docs/01, 02, 03"]

    env --> py --> b["build/ (gitignored)\nConcrete, inspectable YAML/conf/systemd"]
    env --> sh --> c["Visible CLI Execution\ntalosctl · helm · kubectl\nopenssl · docker compose · psql"]
```

## Decision

All configurable parameters live once in [`cluster.env`](../../cluster.env) and propagate through two strictly separated paths:
1. **Static configs (`talos/`, `cilium/`, `netboot/`, `substrate/`):** Use unmistakable `{{KEY}}` placeholders rendered into gitignored `build/` by [`render.py`](../../render.py) (pure Python 3 standard library, zero third-party packages, zero subprocesses or CLI execution). `render.py` also validates IPv4 CIDR/address syntax, subnet membership, duplicate IPs, port ranges, and derives `CLUSTER_SUBNET_ADDR`, `WORKER_REPLICAS`, and indented `NGINX_WORKER_ALLOW_LINES` automatically from `CLUSTER_SUBNET` and `WORKER_IPS`.
2. **Interactive commands (`docs/01`–`03`):** Load the exact same `cluster.env` via `source cluster.env` so every `talosctl`, `kubectl`, `helm`, `openssl`, `docker compose`, `psql`, and `aws` command runs directly and visibly with zero hardcoded values.

## Considered Options

- **GNU `envsubst`:** Rejected — not pre-installed on macOS, does no IP/CIDR/missing-variable validation, and silently corrupts iPXE's `${base}` and shell's `${TALOS_VERSION}` inside `netboot/` unless every variable name is manually allowlisted.
- **Kustomize `replacements:` alone:** Rejected — cannot interpolate substrings inside `nginx.conf`, `dnsmasq.conf`, `pg_hba.conf`, Talos configs, `SubstrateInstall`, or systemd unit files, leaving ~75% of parameters still duplicated.
- **Terraform / Helm wrapper / Ansible / shell install scripts:** Rejected — blackboxes operational commands (`talosctl`, `kubectl`, `helm`, `openssl`) behind a heavy orchestration layer, violating the repo's core goal that every step be transparent, readable, and directly executable.
- **In-place `sed` edits across tracked files:** Rejected — mutates git-tracked files, leaves partial edits on failure, and cannot derive `WORKER_REPLICAS` or multi-line `nginx` allowlists cleanly.

## Consequences

- **One upfront step (`python3 render.py && source cluster.env`)** before running or upgrading, with every concrete artifact inspectable in `build/` before touching the cluster.
- **Zero drift across arbitrary cluster sizes and networks:** Changing `SPARK_IP`, moving subnets, or scaling from 4 workers to 3 or 6 is a one-file edit in `cluster.env` (verified by an automated alternate-config zero-leak test).
- **Hard boundary on `render.py`:** `render.py` must remain strictly data-only (validation + string substitution into `build/`). Operational CLI commands must never be moved into it.
