---
title: Register a Cluster
weight: 30
description: A Kubernetes cluster registered with Modelplane for model serving.
---
**API:** [`modelplane.ai/v1alpha1` · InferenceCluster]({{< ref "/reference/inferenceclusters" >}})
<!-- vale write-good.Passive = NO -->
An `InferenceCluster` represents a Kubernetes cluster configured for model
serving. Platform teams create these to provide GPU capacity.


Each cluster has:

- A **cluster source**: `GKE`, `EKS`, `AKS`, `Nebius`, `Vultr`, `Civo`,
  `CoreWeave` or `UpCloud` (Modelplane
  provisions the full cluster) or `Existing` (bring a cluster you manage yourself). See
  [Supported Providers]({{< ref "platform/providers.md" >}}) for the clouds and
  neoclouds Modelplane runs on.
- One or more **node pools**, each referencing an `InferenceClass` for its
  hardware capabilities and provisioning recipe.
- **Labels** for organizational metadata: tier, region, provider. These are the
  matching surface for `ModelDeployment.clusterSelector`.

Modelplane installs a serving stack on every cluster it manages, including
existing clusters, which it assumes are solely for its use.

## Ownership and requirements

Modelplane assumes exclusive ownership of every `InferenceCluster`. The fleet
scheduler's capacity accounting relies on Modelplane being the only thing placing
GPU workloads on the cluster, so dedicate each cluster to Modelplane rather than
sharing it with other workloads.

Modelplane also expects the cluster to provide a recent Kubernetes version and
GPUs exposed through Dynamic Resource Allocation. On a provisioned cluster
Modelplane meets these requirements for you. On an existing cluster you meet them
yourself, as [Requirements for an existing
cluster](#requirements-for-an-existing-cluster) sets out.

## Provisioned and existing clusters

The `cluster.source` discriminator picks one of two models:

- **Provisioned (`GKE`, `EKS`, `AKS`, `Nebius`, `Vultr`, `Civo`, `CoreWeave`,
  `UpCloud`).** Modelplane creates the cluster and its GPU node
  pools from each pool's `InferenceClass`, labels the pool's nodes so the
  scheduler's placement is enforced, and provisions the storage class for model
  weights. It also injects a non-GPU **system pool** with opinionated defaults to
  run the inference stack, so you only declare the GPU pools you want.
- **Existing (`Existing`).** A kubeconfig `Secret` provides access to a cluster
  you run yourself. Modelplane installs the serving stack it needs but doesn't
  provision infrastructure, and each pool's `InferenceClass` provides hardware
  capabilities for scheduling only. You're responsible for the cluster meeting
  [Modelplane's requirements](#requirements-for-an-existing-cluster).

## Requirements for an existing cluster

Modelplane installs a device stack for each DRA driver a pool's
`InferenceClass` claims: NVIDIA's DRA driver for `gpu.nvidia.com`, the AMD GPU
operator in DRA mode for `gpu.amd.com`, and `dra-driver-cpu` for `dra.cpu`. The
AMD stack installs only on an existing cluster. Beyond that, an existing cluster
must meet what Modelplane would otherwise set up for you:

- **Kubernetes 1.34.2 or newer, or 1.36 for a CPU pool.** Modelplane binds
  devices with the generally available Dynamic Resource Allocation API
  (`resource.k8s.io/v1`), first served in Kubernetes 1.34, and NVIDIA's DRA
  driver wants 1.34.2. A CPU pool's cores are claimed as consumable capacity,
  which Kubernetes enables by default from 1.36. Prefer a [maintained
  release](https://kubernetes.io/releases/).
- **NVIDIA GPU nodes that already run the NVIDIA driver.** Modelplane installs
  NVIDIA's DRA driver, but not the GPU driver itself. Its
  [prerequisites](https://dra-driver-nvidia-gpu.sigs.k8s.io/docs/prerequisites/)
  call for NVIDIA GPU driver v565 or newer and NVIDIA Container Toolkit v1.18.0
  or newer, which provides the CDI the driver uses to expose GPUs to the
  container runtime. A provisioned cluster's node image includes this.
- **No NVIDIA device plugin on nodes that use NVIDIA's DRA driver.** The
  plugin and the DRA driver can both assign the same GPUs. eksctl installs
  the plugin whenever it creates a GPU node group, so create GPU node groups
  with `eksctl create nodegroup --install-nvidia-plugin=false`, or delete the
  `nvidia-device-plugin-daemonset` DaemonSet in `kube-system` with `kubectl`
  after each one.
- **AMD GPU nodes that already run the amdgpu kernel driver.** The AMD GPU
  operator Modelplane installs has its driver management turned off.
- **A `modelplane.ai/cpu=true` label on CPU pool nodes.** `dra-driver-cpu` runs
  only on nodes with that label, so without it a CPU pool doesn't publish its
  cores.
- **A `modelplane.ai/pool=<pool-name>` label on each pool's nodes**, matching the
  pool's `name`. Modelplane provisions no nodes here, so you apply the label
  yourself. The [scheduler pins each pool's pods to
  it]({{< ref "/architecture/scheduling.md#pinning-placement-to-a-pool" >}}), so
  worker pods stay Pending without it.
- **The `nvidia.com/gpu`, `amd.com/gpu` or `modelplane.ai/cpu` taint key, if you
  taint pool nodes.** Modelplane's engine pods tolerate those keys, and a
  different taint keeps them off the nodes. The AMD operator's per-node
  components tolerate only `amd.com/gpu` and `dra-driver-cpu` only
  `modelplane.ai/cpu`, so taint AMD and CPU nodes with their own key or not at
  all.
- **No AMD GPU operator or `dra-driver-cpu` of your own** for a driver a class
  claims. Modelplane installs its own, which would run a second copy beside
  yours.
- **A load balancer.** Modelplane exposes the cluster's serving gateway through a
  `LoadBalancer` Service. The cluster needs a load balancer that assigns the
  Service an external address.
- **No conflicting Gateway controller.** Modelplane installs Envoy Gateway and
  owns its `GatewayClass`. Don't run another controller claiming the same class.
- **A `ReadWriteMany` StorageClass**, if you use a `ModelCache`. See
  [Cache storage](#cache-storage).
- **Any multi-node fabric you need.** For multi-node serving you provide and
  configure the RDMA or InfiniBand fabric and its drivers. Modelplane installs
  those only on the clouds it provisions.
- **A DCGM exporter, if you want NVIDIA GPU metrics.** Modelplane doesn't
  install one here because your cluster may already run one, as a GPU Operator
  install does by default, and a second exporter would collect every GPU twice.
  Without one, NVIDIA pools' `modelplane_gpu_*` series are empty. The AMD stack
  brings its own exporter. [GPUs]({{< ref "/platform/telemetry.md#gpus" >}})
  describes how the collector discovers the exporter, the DCGM fields it
  needs, and how to check what yours publishes.

## Provisioning status

An `InferenceCluster` reports how far provisioning has got through four
conditions, one for each stage:

| Condition | Covers | Reasons while not `True` |
|---|---|---|
| `Accepted` | The node pools' classes and capacity reservations exist and suit the cloud, and the classes claim devices the cloud supports. | `WaitingForClasses`, `WaitingForReservations`, `InvalidNodePool`, `UnsupportedDevices` |
| `ClusterReady` | The network, control plane, system nodes and cluster add-ons. | `Pending`, `Provisioning`, `Failed` |
| `NodePoolsReady` | The node pools in `spec.nodePools`. | `Pending`, `Provisioning`, `Failed` |
| `ServingStackReady` | The serving stack. | `Pending`, `Provisioning` |

A stage that's done is `True` with the reason `Available`. A stage is `Pending`
while it waits for an earlier one, so while a new cluster provisions, the first
condition that isn't `True` names the stage it's in. Once a stage has started,
it reports its own state: on a running cluster, the serving stack stays
`Available` while a node pool you add is `Provisioning`.

`Provisioning` means Modelplane is creating or updating the stage's resources.
`ClusterReady`'s message counts how many of them are ready, and
`NodePoolsReady`'s counts the ready pools.

`Failed` means the cloud provider reports that its last create, update or
delete of one of the stage's resources failed. `ClusterReady`'s message is the
provider's error, prefixed with the resource's name. `NodePoolsReady`'s message
names the failed pools, and each pool's error is in `status.nodePools`. Only
resources the cloud provider creates asynchronously, such as the control plane
and node groups, report failures this way. A failed IAM role, Helm release or
in-cluster object leaves its stage `Provisioning`.

An `Existing` cluster reports `ClusterReady` and `NodePoolsReady` with the
reason `Existing`, because Modelplane doesn't provision it.

`kubectl get` shows each stage's reason:

```bash
kubectl get ic eks-us-east
```

```text
NAME          SOURCE   CLUSTER     POOLS          STACK     GATEWAY   SYNCED   READY   COMPOSITION                          AGE
eks-us-east   EKS      Available   Provisioning   Pending             True     False   inferenceclusters.modelplane.ai      24m
```

## Serving stack

`spec.stack` selects the serving capabilities the cluster installs: `Standard` (the default)
or `Dynamo`. The field is immutable, so recreate the cluster to change it.

Standard composes a single-node engine as a Deployment and a multi-node gang as
a LeaderWorkerSet. An endpoint picker selects an engine for each request
through an InferencePool.

Standard uses Deployments and LeaderWorkerSets with llm-d routing. Dynamo uses
one `DynamoGraphDeployment` per `ModelReplica`, including a generated frontend
and a component for every engine. The operator owns runtime discovery, workloads
and Grove scheduling. Modelplane owns device claims and placement.

Each multi-node prefill or decode engine has its own `PodCliqueScalingGroup`.
Modelplane selects Grove's `Coherent` update strategy so rolling updates
coordinate availability across prefill and decode. The pinned operator
accepts this through the DGD annotation
`nvidia.com/grove-update-strategy: Coherent`.

A deployment requests Dynamo routing with `serving.router: Dynamo`. Placement
considers only Dynamo clusters for that router. Explicit `EndpointPicker`
routing requires Standard. Unified with no router uses the selected stack's
default: the existing llm-d picker on Standard and a generated frontend on Dynamo.
PrefillDecode requires an explicit router. Placement and retained assignments
exclude stacks incompatible with the native template. An HTTP-only template
uses Standard. A compatible deployment with no router can span both stacks
under one ModelService, with different routing policy, readiness and metrics.
Set an explicit router when the deployment requires the same router for every replica.
When an edited template is invalid on every selected stack, Modelplane keeps
existing valid replicas on their selected clusters and reports `InvalidTemplate`
in `ReplicasScheduled` and `ReplicasReady`. Their accepted specs keep serving
until the template is fixed. Removing a cluster or pool, draining a cluster, or
scaling down still removes replicas. With no valid children to keep, the
usual placement failure is reported. A valid template can move to another
compatible stack.

Supply native vLLM, SGLang or TensorRT-LLM engine images, commands and arguments. Modelplane
recognizes the backend from a native launcher, falling back to an identifiable
engine image name. All engines in one graph must use the same backend. An
unrecognized or mixed backend is ineligible for Dynamo before placement and
fails direct replica composition before workload creation. Standard accepts
arbitrary engine images and launches.

Serving members must enable their native gRPC listener. Declare its `grpc`
container port or a concrete `--grpc-port`; a declared gRPC readiness port is
also accepted. Conflicting declarations fail composition. Modelplane preserves
engine flags and authored probes. It injects a matching native init sidecar
named `runtime` with `restartPolicy: Always`. vLLM/SGLang Workers receive no
runtime, even when they share native gRPC flags with the Leader. TensorRT-LLM
data-parallel Workers declaring a gRPC listener receive a telemetry sidecar.
Tensor-parallel Workers running only `sshd` have no listener and receive none.
OpenEngine identifies a telemetry follower without registering another
inference worker.
Names `main` and `runtime` are reserved across
regular and init containers; engine name `frontend` is reserved for the router.
Application sidecars and other init containers pass through.

TensorRT-LLM must enable `--grpc --grpc-protocol openengine`; its native `--port`
selects the gRPC listener. Modelplane recognizes `trtllm-serve`,
`python -m tensorrt_llm.commands.serve` and TensorRT-LLM image names. It copies
the positional model source into the sidecar's `--model-path`, and a supplied
`--max_seq_len` into `--context-length`. Without an authored readiness probe,
it generates an OpenEngine `Control.Health` check.

Set the native TensorRT-LLM flag
`--served_model_name=$(MODELPLANE_SERVED_MODEL_NAME)` to use the deployment's
served name, just as native vLLM and SGLang launches do. The sidecar registers
the name OpenEngine reports through `GetModelInfo`. Modelplane's existing
ModelEndpoint rewrite targets that served name on both stacks.

Modelplane generates one frontend replica with KV routing and its HTTP Service
on port 8000. Enable matching KV events in the native engine for complete cache
routing data. Modelplane preserves the engine flags you supply.
Do not supply `EndpointPicker` configuration with `router: Dynamo`. The API has no
`serving.dynamo` block and no frontend, backend or runtime-version override.
The stack pins operator chart `1.9.0-dev.20261209.g8d8c6cf` and matching frontend
and sidecar nightly images tagged `20261209-8d8c6cf`. Modelplane supplies runtime
version `1.9.0` for those dated image tags. Engine image versions are independent.

This integration does not expose component checkpoint, GPU-memory sharing or
failover configuration, or install Snapshot infrastructure. Using DGD does not
enable those features automatically. Mid-stream request recovery has not been
validated here.

The collector scrapes the native engine's declared `http` or `metrics` port and
the runtime sidecar's `system` port. Enable the engine's Prometheus endpoint in
its own launch configuration and declare its port:

```yaml
ports:
- name: metrics
  containerPort: 8001
```

Modelplane does not add engine metrics flags. The runtime sidecar and frontend
share the configured ModelCache for model metadata; their
authored volume mounts are preserved. The runtime shares engine mounts. Known
Hugging Face credential variables and every Secret-backed engine env entry,
along with referenced env dependencies, reach generated model consumers in
authored order. Conflicting settings across serving members are rejected.
The frontend runs in a separate pod without arbitrary engine volumes or file
credentials. Hub protocols remain limited to those the pinned Dynamo runtime
supports.

Changing the inferred backend, component set, roles, or node count replaces the
graph because those fields are immutable in DGD. Commands, copy counts and
image updates keep the graph identity. Replacement releases the old graph's
GPUs and can interrupt serving until the new frontend and engines are ready.
ModelDeployment propagates the edit to all ModelReplicas in one reconcile, so
all replicas may be interrupted at once, even across clusters. Increasing
`spec.replicas` does not protect against this deployment-wide outage.
During that interruption, `ModelServing` and `ModelReady` report `ReplacingGraph`.
The reason remains after the old graph is deleted, until the new graph can serve.
`Coherent` coordinates ordinary rolling updates within one graph; it does not
stagger graph replacements across ModelReplicas. GPU power-limit annotations
are rejected because Modelplane binds devices through DRA claims.

For a multi-node Dynamo engine, `$(MODELPLANE_LEADER_ADDRESS)` and
`$(MODELPLANE_RANK)` alias the operator's topology variables. Use the aliases in
`command`, `args`, or later `env` entries. The pinned operator preserves authored
environment order and puts topology values before the aliases. Each member template defines its native command and probes, with a separate
node pool and DRA claim. Modelplane injects the runtime sidecars. Multi-node sidecar support in the pinned nightly is experimental.
See [multi-node serving on Dynamo]({{< ref "/guides/serving-multi-node-on-dynamo.md" >}}).

Dynamo engines can opt into peer-to-peer weight loading with
`--load-format modelexpress`. See
[model caching]({{< ref "/models/model-cache.md#accelerating-with-modelexpress" >}}).

## Capacity reservations

Large GPU machines are often only available through a capacity reservation. On
GKE and EKS a node pool can consume one you've already bought. Register the
reservation as a `CapacityReservation`, then reference it from the pool's
`reservationRef`:

{{< manifests path="concepts/capacity-reservation-gke.yaml" apply="false" >}}

A pool that references a reservation only gets nodes from that reservation, and
never falls back to on-demand capacity. Keep its `nodeCount` within the
reserved instance count. On GKE, restrict the pool's `zones` to the
reservation's zone. On EKS, restrict them to the reservation's Availability
Zone.

A `CapacityReservation` describes any GKE reservation, including a future
reservation in calendar mode once its reservation period starts. On EKS it
describes a Capacity Block for ML (`type: CapacityBlock`) or an On-Demand
Capacity Reservation (`type: OnDemand`). Modelplane doesn't create, change, or
delete the reservation itself. It blocks deleting a `CapacityReservation`, or an
`InferenceClass`, while a node pool references it.

When a Capacity Block or a calendar-mode reservation ends, the cloud removes
the nodes that consume it. A pool's reservation can't change, and neither can
a `CapacityReservation`'s. To move to a new reservation, add a node pool that
references it, ideally before the old reservation ends, then remove the old
pool.

## Examples

{{< tabs >}}
{{< tab "GKE" >}}
{{< manifests path="concepts/inference-cluster-gke.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "EKS" >}}
{{< manifests path="concepts/inference-cluster-eks.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "AKS" >}}
{{< manifests path="concepts/inference-cluster-aks.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "Nebius" >}}
{{< manifests path="concepts/inference-cluster-nebius.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "Vultr" >}}
{{< manifests path="concepts/inference-cluster-vultr.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "Civo" >}}
{{< manifests path="concepts/inference-cluster-civo.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "CoreWeave" >}}
{{< manifests path="concepts/inference-cluster-coreweave.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "UpCloud" >}}
{{< manifests path="concepts/inference-cluster-upcloud.yaml" apply="false" >}}
{{< /tab >}}
{{< tab "Existing" >}}
{{< manifests path="concepts/inference-cluster-existing.yaml" apply="false" >}}
{{< /tab >}}
{{< /tabs >}}

## Cache storage

A [ModelCache]({{< ref "/models/model-cache.md" >}}) stages model weights on a
`ReadWriteMany` (RWX) StorageClass on the workload cluster. Where that comes from
depends on the source:

<!-- vale Google.Acronyms = NO -->
- **`GKE`** (Filestore Enterprise), **`EKS`** (EFS), **`AKS`** (Azure Files),
  **`Nebius`** (shared filesystem), and **`CoreWeave`** (Distributed File
  Storage): auto-provisioned. Those classes are fixed; nothing for the admin
  to do.
- **`Vultr`**, **`Civo`** and **`UpCloud`**: none. VKE's built-in RWX class
  (Vultr File System) isn't usable on GPU nodes, Civo's `civo-volume` class
  is `ReadWriteOnce` only, UpCloud's File Storage NFS has no CSI driver (it
  only supports statically provisioned volumes), and Modelplane doesn't
  provision an alternative on any of them. Deploy single-node engines
  without a `ModelCache` and let them pull weights directly from the model
  source.
- **`Existing`**: bring your own. Create an RWX StorageClass on the cluster, with
  any backend that supports automatic PVC provisioning (WekaIO, NetApp Trident,
  `FSx` for NetApp, and similar), and name it in
  `cluster.existing.cache.storageClassName`.
<!-- vale Google.Acronyms = YES -->

The ML team's `ModelCache` and `ModelDeployment` specs are the same regardless of
which backing storage a cluster uses.
<!-- vale write-good.Passive = YES -->
