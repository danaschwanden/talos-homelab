# Part 2 — Agent Substrate

This runbook deploys **Agent Substrate** onto the Talos + Cilium cluster built in [Part 1](01-talos-cluster.md), with external state (**PostgreSQL** + **RustFS**) on the Spark. Start after Part 1 checks pass (`python3 render.py && source cluster.env`). Terms follow [GLOSSARY.md](../GLOSSARY.md); see [ADR 0001](adr/0001-substrate-state-on-the-spark.md) for the Spark state rationale.

```mermaid
flowchart TB
    subgraph CP["cp-00 · System Infra (ate.dev/workloadType=ate-system-infra)"]
        api["ate-api-server + ate-controller"]
        router["atenet-router (mTLS SPIFFE) + atenet-egress (k8s.io)"]
        idp["ate-idp-server + podcert-ctrl"]
        ateletCP["atelet DaemonSet"]
    end

    subgraph Workers["wn-01 .. wn-04 · hardware=fw2b"]
        ateletW["atelet + objectstore-plugin\n(RustFS S3 + ate-storage-credentials)"]
        wrk["gVisor Worker Pods (ate.dev/v1 WorkerPool)\nCilium eBPF NetworkPolicies Enforced"]
    end

    subgraph Spark["The Spark · ${SPARK_IP} (Not a Cluster Node)"]
        pg["PostgreSQL 19 :5432\nTLS 1.3 · Pinned Leaf Cert"]
        s3["RustFS 1.0.7 :9000 / :9001\nS3 Snapshots (LAN HTTP)"]
    end

    ghcr["ghcr.io/agent-substrate/substrate\nPre-Built Multi-Arch OCI Images"]

    api -->|"TLS 1.3 verify-full"| pg
    api -->|"S3 Cleanup / Metadata"| s3
    ateletW -->|"S3 Snapshot Stream"| s3
    router -->|"SPIFFE mTLS"| wrk
    ateletW --- wrk
    CP -. "Pull Images" .-> ghcr
    Workers -. "Pull Images" .-> ghcr
```

All container images come straight from `${SUBSTRATE_IMAGE_REPO}:${SUBSTRATE_VERSION}` — no `ko` builds, no private container registry, no Spark root CA, and no `TrustedRootsConfig`.

---

## Phase 0 — Verify Cluster Preconditions

From the repo root on your workstation (with `KUBECONFIG`, `TALOSCONFIG`, and `cluster.env` sourced):

```bash
source cluster.env

# Cilium eBPF CNI and Hubble Relay healthy across all Nodes
cilium status

# Kubernetes 1.37 serves ClusterTrustBundle and PodCertificateRequest natively (GA)
kubectl api-resources --api-group=certificates.k8s.io

# Confirm control plane has the Substrate v1.0 system-infra label
kubectl get node "${CONTROLPLANE_HOSTNAME}" -L ate.dev/workloadType
# Expect: ate-system-infra

# Confirm all workers carry the placement label and gVisor sysctls
kubectl get nodes -l "hardware=${WORKER_HARDWARE_LABEL}"
talosctl -n "${WORKER_IPS_CSV}" get kernelparamstatus \
  | grep -E 'max_user_namespaces|max_map_count|proxy_arp'
# Expect: 11255, 262144, and 1 on all workers
```

> Workers must be able to reach `storage.googleapis.com` — `atelet` downloads the checksum-pinned gVisor `runsc` bundle defined by `SandboxConfig/gvisor-default` from the public `gs://gvisor` bucket and caches it locally in `/var/lib/ate/sandbox-asset-cache`.

---

## Phase 1 — The Spark (`${SPARK_IP}`)

Copy the rendered `build/substrate/spark/` directory **and** `cluster.env` onto the Spark (for example `/srv/substrate/spark/`), then run the following commands on the Spark from that directory:

```bash
source cluster.env
```

### 1.1 Generate a single pinned TLS certificate for PostgreSQL

Because PostgreSQL on `${SPARK_IP}` is the only TLS server on the Spark and `ate-api-server` is its only client, we generate **one** self-signed P-256 leaf certificate (`CA:FALSE`, `named_curve`, `IP:${SPARK_IP}`) and pin it directly in `ate-api-server` — no separate CA directory, CSR, or serial file:

```bash
sudo mkdir -p /srv/substrate/certs
sudo chmod 700 /srv/substrate/certs

sudo openssl req -x509 -new -nodes -newkey ec \
  -pkeyopt ec_paramgen_curve:prime256v1 \
  -pkeyopt ec_param_enc:named_curve \
  -keyout /srv/substrate/certs/postgres.key \
  -out    /srv/substrate/certs/postgres.crt \
  -days   825 \
  -subj   "/CN=postgres.spark" \
  -addext "basicConstraints=critical,CA:FALSE" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=serverAuth" \
  -addext "subjectAltName=IP:${SPARK_IP}"

# postgres:19-alpine runs as UID/GID 70 and refuses a key readable by group/other
sudo chown 70:70 /srv/substrate/certs/postgres.key /srv/substrate/certs/postgres.crt
sudo chmod 0600  /srv/substrate/certs/postgres.key
sudo chmod 0644  /srv/substrate/certs/postgres.crt

# Verify the SAN is IP:${SPARK_IP} and CA is FALSE
openssl x509 -in /srv/substrate/certs/postgres.crt -noout -subject -ext basicConstraints,subjectAltName -dates
```

Copy the **public** certificate `/srv/substrate/certs/postgres.crt` back to your workstation as `substrate/spark/postgres.crt` (safe to commit — contains no private key).

### 1.2 Generate Spark service secrets (never committed)

Generate URL-safe hex passwords (avoiding `+`, `/`, `=` so connection strings never need URL-encoding):

```bash
umask 077
openssl rand -hex 24 > postgres-password
printf 'RUSTFS_ACCESS_KEY=%s\nRUSTFS_SECRET_KEY=%s\n' "${RUSTFS_ACCESS_KEY}" "$(openssl rand -hex 24)" > rustfs.env
```

Save the `RUSTFS_SECRET_KEY` value from `rustfs.env` — you will put it into a Kubernetes Secret in Phase 3.

### 1.3 Start PostgreSQL and RustFS

```bash
sudo docker compose -f compose.yaml up -d
sudo docker compose -f compose.yaml ps
curl -fsSI "http://${SPARK_IP}:${RUSTFS_PORT}/health"
```

Wait until `postgres` shows `healthy`, `rustfs` shows `running`, and `curl` confirms port `${RUSTFS_PORT}` is answering. (The RustFS web console is available on the LAN at `http://${SPARK_IP}:${RUSTFS_CONSOLE_PORT}`.)

### 1.4 Provision Substrate's PostgreSQL schema and roles

Upstream's `ate-setup` runs migrations against an external database, but does not create the schema or logins. Fetch `setup.sql` from the pinned `${SUBSTRATE_VERSION}` release tag, inspect it, and apply it with two fresh hex passwords:

```bash
curl -fsSLO "https://raw.githubusercontent.com/agent-substrate/substrate/${SUBSTRATE_VERSION}/pkg/postgressetup/setup.sql"
less setup.sql   # inspect before running

OWNER_PW="$(openssl rand -hex 24)"
READWRITE_PW="$(openssl rand -hex 24)"
printf 'OWNER_PW=%s\nREADWRITE_PW=%s\n' "$OWNER_PW" "$READWRITE_PW"   # save in your password manager

sudo docker compose -f compose.yaml exec -T postgres \
  psql -U postgres -d "${POSTGRES_DB}" -1 -v ON_ERROR_STOP=1 \
    -v substrate_schema="${POSTGRES_SCHEMA}" \
    -v substrate_owner_role="${POSTGRES_OWNER_ROLE}" \
    -v substrate_owner_user="${POSTGRES_OWNER_USER}" \
    -v substrate_owner_password="$OWNER_PW" \
    -v substrate_readwrite_role="${POSTGRES_READWRITE_ROLE}" \
    -v substrate_readwrite_user="${POSTGRES_READWRITE_USER}" \
    -v substrate_readwrite_password="$READWRITE_PW" \
    -f - < setup.sql
```

### 1.5 Create the snapshot bucket in RustFS

Run from the Spark or your workstation (requires the AWS CLI):

```bash
set -a && source rustfs.env && set +a
export AWS_ACCESS_KEY_ID="${RUSTFS_ACCESS_KEY}"
export AWS_SECRET_ACCESS_KEY="${RUSTFS_SECRET_KEY}"
export AWS_REGION="${RUSTFS_REGION}"
# Required with AWS CLI v2.23+ against RustFS to avoid SigV4 SignatureDoesNotMatch
export AWS_REQUEST_CHECKSUM_CALCULATION=when_required
export AWS_RESPONSE_CHECKSUM_VALIDATION=when_required

aws --endpoint-url "http://${SPARK_IP}:${RUSTFS_PORT}" s3api create-bucket --bucket "${SNAPSHOT_BUCKET}"
aws --endpoint-url "http://${SPARK_IP}:${RUSTFS_PORT}" s3 ls
```

---

## Phase 2 — Workstation Tooling & Manifest Preparation

Back on your workstation from the `talos-homelab` repo root (`source cluster.env`):

### 2.1 Install the pre-built `kubectl-ate` plugin

Download the official release binary for `${WORKSTATION_ARCH}` and verify its SHA-256 checksum:

```bash
BINARY="kubectl-ate-${WORKSTATION_ARCH}"

curl -fsSLO "https://github.com/agent-substrate/substrate/releases/download/${SUBSTRATE_VERSION}/${BINARY}"
curl -fsSLO "https://github.com/agent-substrate/substrate/releases/download/${SUBSTRATE_VERSION}/${BINARY}.sha256"
shasum -a 256 -c "${BINARY}.sha256"

chmod +x "${BINARY}"
sudo install -m 0755 "${BINARY}" /usr/local/bin/kubectl-ate
rm -f "${BINARY}" "${BINARY}.sha256"

kubectl ate --help
```

### 2.2 Clone `agent-substrate/substrate` pinned to `${SUBSTRATE_VERSION}`

`ate-setup` reads the release's base Kustomize manifests from a local checkout (requires Go installed on your workstation; once upstream ships its standalone `release/` Kustomize layout and OCI Helm charts in a future release, this checkout can be replaced directly with `kubectl apply -k` / `helm`):

```bash
git clone --depth 1 --branch "${SUBSTRATE_VERSION}" https://github.com/agent-substrate/substrate.git ~/src/substrate
```

### 2.3 Attach the rendered homelab Kustomize Component (explicit, no script)

```mermaid
flowchart LR
    up["Upstream Base\nmanifests/ate-install/base\n(GKE defaults)"]
    comp["build/substrate/homelab-component\n1. ate-api-server & atelet objectstore-plugin -> S3 RustFS\n2. atelet volumes -> emptyDir + empty ConfigMap\n3. Delete GKE PodMonitoring\n4. ate-otel-config -> console only"]
    out["Rendered Kubernetes YAML\nVerified via kubectl kustomize\nApplied by ate-setup"]

    up --> out
    comp --> out
```

Add the rendered component explicitly and **inspect both the git diff and the rendered Kubernetes YAML** before deploying:

```bash
HOMELAB_REPO="$PWD"
```

Open `~/src/substrate/manifests/ate-install/base/kustomization.yaml` and add the relative path to `${HOMELAB_REPO}/build/substrate/homelab-component`:

```yaml
components:
  - ../../../Labs/talos-homelab/build/substrate/homelab-component   # adjust relative path to your checkout
```

Verify the exact diff and preview the rendered manifests with `kubectl kustomize`:

```bash
git -C ~/src/substrate diff manifests/ate-install/base/kustomization.yaml

# Inspect rendered objectstore-plugin S3 wiring, PodMonitoring removal, and zero GKE hostPaths
kubectl kustomize --load-restrictor=LoadRestrictionsNone ~/src/substrate/manifests/ate-install/base | grep -A 25 'name: objectstore-plugin'
kubectl kustomize --load-restrictor=LoadRestrictionsNone ~/src/substrate/manifests/ate-install/base | grep -n 'PodMonitoring' || echo "PodMonitoring removed"
kubectl kustomize --load-restrictor=LoadRestrictionsNone ~/src/substrate/manifests/ate-install/base | grep -nE '/home/kubernetes|/etc/srv/kubernetes' || echo "No GKE hostPaths remain"
```

---

## Phase 3 — Deploy Agent Substrate

### 3.1 Create the `${SUBSTRATE_NAMESPACE}` namespace and S3 credentials Secret

```bash
kubectl create namespace "${SUBSTRATE_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -

kubectl -n "${SUBSTRATE_NAMESPACE}" create secret generic ate-storage-credentials \
  --from-literal=AWS_ACCESS_KEY_ID="${RUSTFS_ACCESS_KEY}" \
  --from-literal=AWS_SECRET_ACCESS_KEY="<RUSTFS_SECRET_KEY from rustfs.env>" \
  --dry-run=client -o yaml | kubectl apply -f -
```

### 3.2 Export PostgreSQL TLS connection strings and run `ate-setup`

Every setting is visible: non-secret settings live in [`build/substrate/substrate-install.yaml`](../substrate/substrate-install.yaml), DB passwords stay in environment variables, and the pinned Postgres certificate + egress + ingress SPIFFE security flags are passed explicitly on the CLI:

```bash
export OWNER_PW="<OWNER_PW from step 1.4>"
export READWRITE_PW="<READWRITE_PW from step 1.4>"

DSN_OPTS="sslmode=verify-full&sslrootcert=/run/postgres-server-ca/server-ca.pem"
export ATE_API_POSTGRES_OWNER_CONNECTION_STRING="postgresql://${POSTGRES_OWNER_USER}:${OWNER_PW}@${SPARK_IP}:${POSTGRES_PORT}/${POSTGRES_DB}?${DSN_OPTS}"
export ATE_API_POSTGRES_READ_WRITE_CONNECTION_STRING="postgresql://${POSTGRES_READWRITE_USER}:${READWRITE_PW}@${SPARK_IP}:${POSTGRES_PORT}/${POSTGRES_DB}?${DSN_OPTS}"

cd ~/src/substrate
go run ./cmd/ate-setup deploy ate-system \
  --config "${HOMELAB_REPO}/build/substrate/substrate-install.yaml" \
  --ateapi-postgres-server-ca-file="${HOMELAB_REPO}/substrate/spark/postgres.crt" \
  --credential-provider='{"name":"k8s.io"}' \
  --ingress-allowed-spiffe-ids="spiffe://cluster.local/ns/${SUBSTRATE_NAMESPACE}/sa/atenet-client"
```

> **Always deploy with `deploy ate-system`.** Single-component subcommands bypass `manifests/ate-install/base` and would drop your homelab Component.

### 3.3 Verify the control plane, node agents, and Cilium NetworkPolicies

```bash
# Control-plane pods pinned to ${CONTROLPLANE_HOSTNAME}; atelet DaemonSet running on all Nodes
kubectl -n "${SUBSTRATE_NAMESPACE}" get pods -o wide

# Confirm ate-api-server connected over TLS 1.3 and migrated PostgreSQL on the Spark
kubectl -n "${SUBSTRATE_NAMESPACE}" logs deploy/ate-api-server | grep -i -m 10 migrat

# Confirm Substrate's default-deny NetworkPolicies are installed (and enforced by Cilium eBPF)
kubectl -n "${SUBSTRATE_NAMESPACE}" get networkpolicies

# Confirm upstream's default gVisor SandboxConfig (ate.dev/v1) is installed
kubectl get sandboxconfig gvisor-default -o yaml
```

---

## Phase 4 — Deploy the WorkerPool & Run the Smoke Test

```mermaid
sequenceDiagram
    autonumber
    participant U as Workstation (curl + kubectl ate proxy)
    participant R as atenet-router (mTLS)
    participant W1 as wn-01 (gVisor Worker)
    participant W2 as wn-02 (gVisor Worker)
    participant S as The Spark (RustFS + Postgres)

    U->>R: POST / (authenticated via atenet-client SPIFFE)
    R->>W1: Route to my-counter-1
    W1-->>U: mem=1 disk=1 -> mem=2 disk=2

    U->>W1: kubectl ate suspend actor
    W1->>S: Stream RAM + durableDir Snapshot to RustFS & record in Postgres

    Note over U,W1: kubectl cordon wn-01 (force migration)

    U->>R: POST / (wakes suspended Actor)
    R->>W2: Assign warm Worker on wn-02
    S-->>W2: Stream Snapshot from RustFS into gVisor
    W2-->>U: mem=3 disk=3 -> mem=4 disk=4 (state survived move!)
```

Return to your `talos-homelab` repo directory (`cd "${HOMELAB_REPO}"`).

### 4.1 Deploy the `WorkerPool` (plain `kubectl apply`)

[`build/substrate/workerpool.yaml`](../substrate/workerpool.yaml) uses `apiVersion: ate.dev/v1` and the pre-built `${SUBSTRATE_IMAGE_REPO}/ateworker-gvisor:${SUBSTRATE_VERSION}` image:

```bash
kubectl apply -f build/substrate/workerpool.yaml

kubectl -n "${SUBSTRATE_WORKLOAD_NAMESPACE}" get pods -o wide
kubectl -n "${SUBSTRATE_WORKLOAD_NAMESPACE}" get networkpolicies
kubectl ate get workers
```

### 4.2 Create the Atespace and `counter` ActorTemplate

[`build/substrate/counter-template.yaml`](../substrate/counter-template.yaml) runs an Envoy-compliant HTTP/1.1 Python server tracking both an in-memory integer (`mem=`) and an `fsync`ed durable-volume file (`disk=`):

```bash
kubectl ate create atespace "${SUBSTRATE_ATESPACE}"
kubectl ate create actor-template -f build/substrate/counter-template.yaml

# Wait until the Golden snapshot finishes building
kubectl ate get actor-template counter -a "${SUBSTRATE_ATESPACE}" -o yaml
```

### 4.3 Create an Actor and talk to it over authenticated mTLS (`kubectl ate proxy`)

```bash
kubectl ate create actor my-counter-1 -a "${SUBSTRATE_ATESPACE}" --template counter

# Run the proxy in a second terminal
kubectl ate proxy actor my-counter-1 -a "${SUBSTRATE_ATESPACE}" --port 8080
```

*(Optional, in a third terminal)* Watch live Cilium eBPF flows and NetworkPolicy verdicts for your Actor in real time with Hubble:

```bash
cilium hubble port-forward &
hubble observe --namespace "${SUBSTRATE_WORKLOAD_NAMESPACE}" --follow
```

In your main terminal, increment the counter twice:

```bash
curl -fsS -X POST http://localhost:8080/    # expect: mem=1 disk=1
curl -fsS -X POST http://localhost:8080/    # expect: mem=2 disk=2
```

### 4.4 The real test: suspend, verify Snapshot in RustFS, resume, and migrate Nodes

```bash
# 1. Note which worker Node currently hosts the Actor
kubectl ate get actor my-counter-1 -a "${SUBSTRATE_ATESPACE}"

# 2. Suspend the Actor (checkpoints RAM + filesystem to RustFS on the Spark)
kubectl ate suspend actor my-counter-1 -a "${SUBSTRATE_ATESPACE}"

# 3. Confirm Snapshot objects landed in RustFS
aws --endpoint-url "http://${SPARK_IP}:${RUSTFS_PORT}" s3 ls "s3://${SNAPSHOT_BUCKET}/${SUBSTRATE_ATESPACE}/counter/" --recursive

# 4. Resume on demand — both mem and disk must continue at 3
curl -fsS -X POST http://localhost:8080/    # expect: mem=3 disk=3

# 5. Force cross-Node migration: suspend, cordon the current worker, resume on another worker
kubectl ate suspend actor my-counter-1 -a "${SUBSTRATE_ATESPACE}"
kubectl cordon <current-worker-node>

curl -fsS -X POST http://localhost:8080/    # expect: mem=4 disk=4 on a DIFFERENT worker Node
kubectl ate get actor my-counter-1 -a "${SUBSTRATE_ATESPACE}"

kubectl uncordon <current-worker-node>
```

If `mem=4 disk=4` survives a suspend and a move to a different worker while Hubble confirms clean `FORWARDED` verdicts and zero unauthorized egress, every layer is proven end-to-end.
