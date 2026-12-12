---
status: accepted
date: 2026-12-12
---

# ADR 0004: Homogeneous FW2B WorkerPool placement and Talos-portable Substrate installation

## Context & Constraints

```mermaid
flowchart LR
    subgraph Placement["1. CPU Heterogeneity Rule"]
        nuc["cp-00 · Comet Lake\nAVX · AVX2 · BMI\nLabel: ate-system-infra"]
        fw["wn-01..04 · Airmont J3060\nSSE4.2 Only\nLabel: hardware=fw2b"]
        snap["gVisor Memory Snapshot\nRefuses restore on fewer CPU features"]
        nuc -. "Excluded from WorkerPools" .-> snap
        snap --> fw
    end

    subgraph TalosPatch["2. Portable atelet Patch on Talos RO Root"]
        gke["Upstream GKE base\nhostPath: /home/kubernetes/bin\nhostPath: /etc/srv/kubernetes/cri_auth_config.yaml"]
        fix["homelab-component\nhostPath: null + emptyDir\n+ empty CredentialProviderConfig (subPath)\nZero edits to atelet args"]
        gke --> fix
    end
```

## Decision

1. **Pin every Substrate `WorkerPool` exclusively to `hardware: fw2b` (never include `cp-00`):** The NUC10FNH (Comet Lake: AVX, AVX2, BMI) and Protectli FW2Bs (Airmont: SSE4.2 only) sit at opposite ends of x86 CPU feature sets. gVisor memory Snapshots capture host CPU features ([google/gvisor#11486](https://github.com/google/gvisor/issues/11486)), and Substrate refuses to restore a Snapshot onto a Worker whose CPU lacks those features. An Actor snapshotted on `cp-00` would be permanently stranded on `cp-00`. Pinning all Workers to `hardware: fw2b` guarantees every Actor can suspend on any FW2B and resume on any of the other three.
2. **Satisfy `atelet`'s GKE credential-provider flags via portable volumes (`hostPath: null`), never by replacing `args:`:** Upstream's `manifests/ate-install/base` mounts GKE host paths (`/home/kubernetes/bin`, `/etc/srv/kubernetes/cri_auth_config.yaml`) which fail on Talos's read-only root filesystem. Rather than deleting the mounts (leaving dangling CLI flags that crash `atelet`) or wholesale-replacing `atelet`'s `args:` list (which silently drifts whenever upstream adds a flag), [`substrate/homelab-component/kustomization.yaml`](../../substrate/homelab-component/kustomization.yaml) clears `hostPath: null` on both volumes, mounts `emptyDir: {}` for `bin`, and mounts [`empty-credential-provider.yaml`](../../substrate/homelab-component/empty-credential-provider.yaml) (`CredentialProviderConfig` with `providers: []`) via `subPath: config.yaml`. *(Note: Kustomize strategic-merge patches silently ignore `$patch: replace` inside `volumes:` list items — `hostPath: null` is load-bearing and verified with `kubectl kustomize`.)*
3. **Install pinned GA `v1.0.1` via `ate-setup` + official `ghcr.io` images:** We pull pre-built multi-arch images from `ghcr.io/agent-substrate/substrate:v1.0.1` and pre-built `kubectl-ate` release binaries, keeping `ate-setup` as the verified GA installer for `v1.0.1` rather than targeting upstream's unreleased remote `release/system?ref=<tag>` Kustomize layout or OCI Helm charts (tracked post-`v1.0.1` in `#3170`/`#3176`).

## Considered Options

- **Add `cp-00` to the `fw2b` WorkerPool for extra capacity:** Rejected — breaks cross-Node Actor restore from `cp-00` to the FW2Bs. If a Node of a newer CPU generation is added later, give it its own separate `WorkerPool`.
- **Replace `atelet`'s `args:` list in `homelab-component`:** Rejected — strategic-merge replacement of `args:` breaks whenever upstream adds or renames an `atelet` flag.
- **Install via speculative `kubectl apply -k https://github.com/agent-substrate/substrate//release/system?ref=v1.0.1` or third-party Helm charts:** Rejected — not verified as released on upstream `v1.0.1`; wait for official upstream Helm/`release/` GA before switching.

## Consequences

- **Four Workers total (1 per FW2B):** Each Worker is sized at 3 GiB RAM (request = limit) and 500m–1500m CPU, fitting a 2 GiB / 1 CPU coding-agent Actor with headroom on 8 GiB / 2-core hardware.
- **One local upstream checkout (`~/src/substrate`) remains for `ate-setup`:** Until upstream ships official OCI Helm charts or standalone `release/` manifests, `ate-setup` reads `manifests/ate-install/base` from a shallow tag clone (`--branch v1.0.1`).
