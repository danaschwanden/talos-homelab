---
status: accepted
date: 2026-12-12
---

# ADR 0002: Netboot-every-boot workers with explicit `UnattendedInstallConfig` deletion and self-syncing netboot

## Context & Constraints

```mermaid
flowchart LR
    subgraph Traps["Three Traps This Design Avoids"]
        t1["Talos v1.14 gen config emits\nUnattendedInstallConfig by default\n-> would install to mSATA"]
        t2["Talos LinkAliasConfig is NOT\na kernel netdev rename\n-> breaks hostNetwork dnsmasq"]
        t3["Kubernetes subPath ConfigMaps\nnever hot-update\n-> stale nginx IP allowlist"]
    end

    subgraph Fixes["Chosen Architecture"]
        f1["worker.yaml explicitly deletes\nUnattendedInstallConfig\n(mSATA = STATE + EPHEMERAL only)"]
        f2["dnsmasq uses except-interface\n(lo, cilium*, lxc*) + bind-dynamic\n-> auto-binds physical LAN NIC"]
        f3["configMapGenerator content hashes\n+ offline-cached fetch-assets\ninitContainer on nginx"]
    end

    t1 --> f1
    t2 --> f2
    t3 --> f3
```

## Decision

1. **Netboot every boot, mSATA for `STATE` + `EPHEMERAL` only:** True RAM-only Talos netboot ([siderolabs/talos#11317](https://github.com/siderolabs/talos/issues/11317)) is still evolving; Talos requires a block device for `STATE` and `EPHEMERAL`. In Talos v1.14, `talosctl gen config` emits a default `UnattendedInstallConfig` document, so [`talos/worker-patch.yaml`](../../talos/worker-patch.yaml) explicitly applies `$patch: delete` to `UnattendedInstallConfig`. No bootloader is ever written to the FW2B mSATA, keeping worker OS upgrades a single reboot and worker rebuilds a single `talosctl reset`.
2. **`dnsmasq` interface auto-binding via `except-interface` + `bind-dynamic`:** Rather than hardcoding a volatile NIC name (`eno1` vs `enp0s31f6`) or using Talos `LinkAliasConfig`, [`netboot/dnsmasq.conf`](../../netboot/dnsmasq.conf) excludes `lo`, `cilium_host`, `cilium_net`, `cilium_vxlan`, and `lxc*` with `bind-dynamic` and `dhcp-range={{CLUSTER_SUBNET_ADDR}},proxy`. Talos's `LinkAliasConfig` is a Talos-internal logical alias, **not** a Linux kernel interface rename (`ip link set ... name`), so passing a Talos alias to a `hostNetwork` `dnsmasq` pod fails with `unknown interface`.
3. **Self-syncing `initContainer` + Kustomize `configMapGenerator`:** Instead of a one-shot `Job` that requires manual deletion on upgrades and a hidden bash script generating `boot.ipxe`:
   - [`netboot/nginx.yaml`](../../netboot/nginx.yaml) runs a version-aware `fetch-assets` `initContainer` that checks `/assets/version.txt` against `TALOS_VERSION` + `SCHEMATIC`. On normal reboots or power outages it exits immediately from cache (workers still netboot with no internet); on version bumps it atomically downloads the new kernel and initramfs (`chmod 0644` for non-root `nginx`).
   - [`netboot/kustomization.yaml`](../../netboot/kustomization.yaml) generates content-hashed ConfigMaps from standalone `dnsmasq.conf`, `nginx.conf`, and `boot.ipxe` files so every parameter edit triggers a clean `Recreate` rollout (defeating Kubernetes's immutable `subPath` ConfigMap mount limitation).

## Considered Options

- **Install Talos to worker mSATA (PXE for first provision only):** Rejected as default because it reintroduces per-node installer upgrades and drift; kept documented as a 1-block fallback if netboot ever proves flaky on a unit.
- **Talos `LinkAliasConfig` (`lan0`) + `interface=lan0` in `dnsmasq`:** Rejected after verification — `LinkAliasConfig` does not rename the kernel netdev, causing `dnsmasq` to crash on startup.
- **Separate `Job/fetch-assets` + static ConfigMaps:** Rejected — requires manual `kubectl delete job` on upgrades and silently leaves stale `nginx.conf` (`subPath`) and `dnsmasq.conf` running after `cluster.env` edits.

## Consequences

- **Cold-start dependency:** `cp-00` must finish booting Talos, Cilium, `dnsmasq`, and `nginx` before workers can netboot. The `goto retry` loop in `boot.ipxe`, cached `/var/lib/netboot/assets`, and closed `JPWR` jumpers make power recovery unattended (3–5 minutes) even without internet access.
- **Single-command worker staging:** Bumping `TALOS_VERSION` in `cluster.env` + `python3 render.py` + `kubectl apply -k build/netboot/` stages the new OS automatically.
