---
status: accepted
date: 2026-12-12
---

# ADR 0003: Cilium kube-proxy-less eBPF CNI with `socketLB.hostNamespaceOnly` and `bpf.masquerade: false`

## Context & Non-Obvious Settings

```mermaid
flowchart TB
    req["Requirement: Enforce Agent Substrate\ndefault-deny NetworkPolicies\n(ate-system + per-WorkerPool)"]
    flan["Talos Default: Flannel + kube-proxy\nIgnores ALL NetworkPolicies"]
    cil["Chosen: Cilium v1.20.5\nkubeProxyReplacement=true\nKubePrism localhost:7445 + Hubble"]

    g1["Guardrail 1: socketLB.hostNamespaceOnly=true\nPrevents premature ClusterIP rewrites\ninside gVisor sandboxes & Envoy proxies"]
    g2["Guardrail 2: bpf.masquerade=false (default)\nPrevents known Talos forwardKubeDNSToHost\nconflict that breaks CoreDNS"]
    g3["Guardrail 3: Operator (1 replica) & Hubble Relay\npinned to cp-00 (preserves FW2B RAM)"]

    req -. "Cannot satisfy" .-> flan
    req --> cil
    cil --> g1
    cil --> g2
    cil --> g3
```

## Decision

We disable Talos's bundled Flannel CNI (`KubeFlannelCNIConfig` `$patch: delete`) and `kube-proxy` (`KubeProxyConfig: enabled: false`) in [`talos/controlplane-patch.yaml`](../../talos/controlplane-patch.yaml), and install **Cilium `v1.20.5`** via [`cilium/values.yaml`](../../cilium/values.yaml) with three deliberate, load-bearing settings:

1. **`kubeProxyReplacement: true` over Talos KubePrism (`localhost:7445`):** Eliminates `kube-proxy` and `iptables` chains, reducing overhead on the 2-core FW2Bs while giving us real kernel-level eBPF enforcement of Agent Substrate's `ate-system` and per-`WorkerPool` `NetworkPolicy` objects (plus live flow visibility via Hubble).
2. **`socketLB.hostNamespaceOnly: true`:** Disables Cilium's socket-level ClusterIP translation inside pod network namespaces so gVisor sandboxes and `atenet` Envoy proxies always see original ClusterIP destinations and process traffic cleanly at the `tc` layer. **Do not remove this setting** when tuning Cilium.
3. **`bpf.masquerade` kept `false` (default):** Sidero Labs documents a known conflict where enabling Cilium's `bpf.masquerade: true` alongside Talos's default `forwardKubeDNSToHost: true` breaks CoreDNS packet flows. Leaving `bpf.masquerade` off while keeping Cilium's default `enableIPv4Masquerade: true` SNATs pod egress to the Spark cleanly with zero CoreDNS breakage and zero extra Talos DNS overrides.

## Considered Options

- **Keep Talos's default Flannel + `kube-proxy`:** Rejected — Flannel silently ignores Kubernetes `NetworkPolicy`, leaving Agent Substrate's default-deny ingress policies and per-`WorkerPool` egress restrictions unenforced.
- **Cilium with `bpf.masquerade: true` + disabling `forwardKubeDNSToHost` in Talos:** Rejected for now — adds extra Talos DNS configuration across all nodes for negligible benefit on a 1GbE homelab.
- **Cilium native routing (`routingMode: native` + BGP):** Rejected — requires router BGP/static-route config; default tunnel mode with `ipam.mode: kubernetes` works out of the box on a flat LAN.
- **Bake Cilium into Talos `inlineManifests`:** Rejected — embeds thousands of lines of rendered YAML into `controlplane.yaml` and makes Day-2 Cilium upgrades painful compared to a 1-line `helm upgrade`.

## Consequences

- **Control plane stays `NotReady` until Cilium installs:** Expected right after `talosctl bootstrap`; Part 1 Step B5 installs Cilium immediately before deploying netboot.
- **Real policy enforcement on Substrate upgrades:** Future in-cluster callers outside `ate-system` need namespace label `ate.dev/api-access=true` to reach `ate-api-server`, and Substrate `v1.1+` WorkerPool egress policies will be genuinely enforced (inspect any drops via `hubble observe --verdict DROPPED`).
