# Glossary

Shared terminology used across `talos-homelab` runbooks and manifests.

## How the Concepts Fit Together

```mermaid
flowchart LR
    subgraph Control["Substrate API Logical Layer"]
        as["Atespace\n(e.g. homelab)"]
        tpl["ActorTemplate\nRecipe: image, probes, limits"]
        gold["Golden Snapshot\nInitial warm state"]
        act["Actor\nStateful agent instance"]
    end

    subgraph Compute["Kubernetes Compute Layer"]
        wp["WorkerPool · ate.dev/v1\nnodeSelector: hardware=fw2b"]
        wrk["Worker\nWarm gVisor Pod\n(holds <= 1 Actor)"]
        node["Node\nwn-01 .. wn-04 (FW2B)"]
    end

    subgraph State["The Spark · 10.0.2.160"]
        pg["PostgreSQL 19\nActor Metadata & Pointers"]
        s3["RustFS 1.0.7\nMemory + Disk Snapshots"]
    end

    as --> tpl
    as --> act
    tpl -->|"First boot"| gold --> s3
    tpl -->|"Clones from Golden"| act
    act -->|"Scheduled onto"| wrk
    wp -->|"Manages"| wrk -->|"Runs on"| node
    act -. "Suspend / Resume" .-> s3
    act -. "Tracked in" .-> pg
```

## Cluster

**Node**:
One machine that is a member of the Kubernetes cluster: `cp-00` or one of `wn-01`…`wn-04`.
_Avoid_: worker (unqualified, when referring to hardware), host, box.

**The Spark**:
The NVIDIA DGX Spark at `10.0.2.160`. It is **not** a cluster Node; it hosts Agent Substrate's state store (PostgreSQL 19) and snapshot store (RustFS 1.0.7).
_Avoid_: DGX, storage node.

## Agent Substrate

**Actor**:
One stateful agent instance that can be suspended out of memory to object storage and resumed on any compatible Worker.
_Avoid_: agent (when the managed Substrate instance is meant), sandbox, container.

**ActorTemplate**:
The recipe an Actor is created from: its container image(s), wakeup probe, resource limits, durable volumes, and snapshot settings. Lives in an Atespace via the Substrate API (not a Kubernetes CRD).
_Avoid_: template (unqualified), actor definition.

**Atespace**:
Substrate's logical grouping for Actors and ActorTemplates. Separate from a Kubernetes namespace, even when both share the name `homelab`.
_Avoid_: namespace (when the Substrate grouping is meant).

**Worker**:
A pre-started gVisor-sandboxed pod waiting for an Actor to be assigned to it. Holds at most one Actor at a time.
_Avoid_: worker node, sandbox pod.

**WorkerPool**:
A Kubernetes `ate.dev/v1` resource managing a set of homogeneous Workers with a shared shape and node placement (`hardware: fw2b`).
_Avoid_: pool (unqualified), node pool.

**Snapshot**:
A saved state of an Actor (process memory, filesystem, or both) stored in RustFS on the Spark.
_Avoid_: checkpoint, backup.

**Golden snapshot**:
The initial Snapshot captured from an ActorTemplate once its wakeup probe succeeds. New Actors clone from it instead of cold-booting.
_Avoid_: base image, template snapshot.
