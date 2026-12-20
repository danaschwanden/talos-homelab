---
status: accepted
date: 2026-12-20
---

# ADR 0002: PXE unattended install to worker mSATA and self-syncing netboot stack

## Context & Constraints

```mermaid
flowchart LR
    subgraph Traps["Three Traps Verified on Live Metal"]
        t1["Deleting UnattendedInstallConfig on a blank\ndisk leaves system_disk undefined\n-> STATE fails: no such attribute: system_disk"]
        t2["Talos LinkAliasConfig is NOT\na kernel netdev rename\n-> breaks hostNetwork dnsmasq"]
        t3["Kubernetes subPath ConfigMaps\nnever hot-update\n-> stale nginx IP allowlist"]
    end

    subgraph Fixes["Chosen Architecture"]
        f1["worker-patch.yaml uses idempotent\nUnattendedInstallConfig (SATA mSATA)\n-> PXE once, boot from mSATA thereafter"]
        f2["dnsmasq uses except-interface\n(lo, cilium*, lxc*) + bind-dynamic\n-> auto-binds physical LAN NIC"]
        f3["configMapGenerator content hashes\n+ offline-cached fetch-assets\ninitContainer on nginx"]
    end

    t1 --> f1
    t2 --> f2
    t3 --> f3
```

## Decision

1. **PXE unattended install to worker mSATA (`UnattendedInstallConfig`):** Live-metal testing on Talos `v1.14.8` confirmed that true RAM-only netboot ([siderolabs/talos#11317](https://github.com/siderolabs/talos/issues/11317)) is not available yet and that `VolumeConfig` rejects custom provisioning on `STATE` (`provisioning config is not allowed for the "STATE" volume`). When `UnattendedInstallConfig` is deleted on a blank mSATA disk, Talos never creates `system_disk`, causing `block.VolumeManagerController` to fail continuously with `volume: STATE, error: error evaluating disk locator: no such attribute(s): system_disk`. [`talos/worker-patch.yaml`](../../talos/worker-patch.yaml) therefore configures Talos v1.14's idempotent `UnattendedInstallConfig` targeting `{{TALOS_WORKER_DISK_MATCH}}` (`disk.transport == "sata"`):
   - Blank (or wiped) FW2Bs PXE-boot `v1.14.8` from `cp-00`, install once to mSATA, and reboot directly from mSATA thereafter.
   - Factory-default BIOS boot order (`mSATA → PXE`) works out of the box on both AMI BIOS and coreboot.
   - Day-2 OS upgrades use `talosctl upgrade` (preserving `STATE` and `EPHEMERAL`), while `nginx`'s self-syncing `fetch-assets` keeps PXE assets up to date for zero-USB reprovisioning.
2. **`dnsmasq` interface auto-binding via `except-interface` + `bind-dynamic`:** Rather than hardcoding a volatile NIC name (`eno1` vs `enp0s31f6`) or using Talos `LinkAliasConfig`, [`netboot/dnsmasq.conf`](../../netboot/dnsmasq.conf) excludes `lo`, `cilium_host`, `cilium_net`, `cilium_vxlan`, and `lxc*` with `bind-dynamic` and `dhcp-range={{CLUSTER_SUBNET_ADDR}},proxy`. Talos's `LinkAliasConfig` is a Talos-internal logical alias, **not** a Linux kernel interface rename (`ip link set ... name`), so passing a Talos alias to a `hostNetwork` `dnsmasq` pod fails with `unknown interface`.
3. **Self-syncing `initContainer` + Kustomize `configMapGenerator`:** Instead of a one-shot `Job` that requires manual deletion on upgrades and a hidden bash script generating `boot.ipxe`:
   - [`netboot/nginx.yaml`](../../netboot/nginx.yaml) runs a version-aware `fetch-assets` `initContainer` that checks `/assets/version.txt` against `TALOS_VERSION` + `SCHEMATIC`. On normal reboots it exits immediately from cache; on version bumps it atomically downloads the new kernel and initramfs (`chmod 0644` for non-root `nginx`).
   - [`netboot/kustomization.yaml`](../../netboot/kustomization.yaml) generates content-hashed ConfigMaps from standalone `dnsmasq.conf`, `nginx.conf`, and `boot.ipxe` files so every parameter edit triggers a clean `Recreate` rollout (defeating Kubernetes's immutable `subPath` ConfigMap mount limitation).

## Considered Options

- **Delete `UnattendedInstallConfig` (`$patch: delete`) for netboot-every-boot:** Tested live on `wn-02` with Talos `v1.14.8` and rejected — on a blank disk, `STATE` fails with `error evaluating disk locator: no such attribute(s): system_disk` because `STATE` forbids custom `VolumeConfig` disk selectors and requires `system_disk`.
- **Talos `LinkAliasConfig` (`lan0`) + `interface=lan0` in `dnsmasq`:** Rejected after verification — `LinkAliasConfig` does not rename the kernel netdev, causing `dnsmasq` to crash on startup.
- **Separate `Job/fetch-assets` + static ConfigMaps:** Rejected — requires manual `kubectl delete job` on upgrades and silently leaves stale `nginx.conf` (`subPath`) and `dnsmasq.conf` running after `cluster.env` edits.

## Consequences

- **No cold-start netboot SPOF on power recovery:** Installed workers boot `v1.14.8` directly from mSATA in ~10s even while `cp-00` is still starting Cilium and `netboot` pods, then rejoin Kubernetes automatically once the API server is ready.
- **Zero-USB provisioning & reprovisioning:** Any blank or wiped FW2B still provisions unattended over PXE from `cp-00` with a single shared `worker.yaml`.
- **Explicit day-2 upgrades:** Worker OS upgrades run via `talosctl -n <ip> upgrade` (one node at a time) rather than a plain `talosctl reboot`.
