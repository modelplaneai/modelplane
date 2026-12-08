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
- Any number of **node pools**, each referencing a class for its hardware
  capabilities and provisioning recipe: an `InferenceClass` for Inference
  pools, a `SystemClass` for System pools. A cluster may declare none at
  all and just host the inference gateway.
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
  run the inference stack, so you only declare the Inference pools you want,
  if any. To size the system pool yourself, declare one - see
  [System node pools](#system-node-pools).
- **Existing (`Existing`).** A kubeconfig `Secret` provides access to a cluster
  you run yourself. Modelplane installs the serving stack it needs but doesn't
  provision infrastructure, and each pool's `InferenceClass` provides hardware
  capabilities for scheduling only. You're responsible for the cluster meeting
  [Modelplane's requirements](#requirements-for-an-existing-cluster).

## System node pools

A provisioned cluster has a **system pool**: a few non-GPU nodes that run
the inference stack. Modelplane creates one with sensible defaults, so most
clusters never mention it.

To pick the machine size or node counts yourself, declare a pool with
`role: System` referencing a `SystemClass`. A `SystemClass` is the System
pool's counterpart to `InferenceClass`, with each cloud's own sizing
fields - an instance type on EKS, a platform and preset on Nebius, a disk
size where the cloud takes one - and no devices, because system nodes
don't serve models. A class's `provisioning` is immutable, so changing
a pool's shape means creating a new class. On GKE, AKS and Nebius,
point the pool's `className` at it. On EKS, declare a new System pool
for it instead: a node group's instance type and disk size are
create-only, so pointing the existing pool at the new class is
refused. On Vultr and Civo,
recreate the cluster: the inline pool is create-only.

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: SystemClass
metadata:
  name: eks-m6i-2xlarge
spec:
  provisioning:
    provider: EKS
    eks:
      instanceType: m6i.2xlarge
      diskSizeGb: 200
---
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: eks-h100
spec:
  cluster:
    source: EKS
    eks:
      region: us-west-2
  nodePools:
    - name: infra
      role: System
      className: eks-m6i-2xlarge
      minNodeCount: 1
      maxNodeCount: 3
    - name: h100-pool
      className: h100-8x
```

Declaring one or more System pools replaces the pool Modelplane would
otherwise create. With `maxNodeCount` set, the pool autoscales between
`minNodeCount` (keep it at 1 or higher) and `maxNodeCount`; without it,
the pool is fixed-size at the larger of `nodeCount` and `minNodeCount`.
Prefer autoscaling: cloud maintenance can cordon the whole pool before
draining it, and a fixed pool leaves the evicted serving pods Pending
until a node comes back, while an autoscaled pool adds one for them. On
Civo a System pool is always fixed-size, because it maps to the cluster's
create-only inline pool, which the cluster autoscaler cannot scale, so
`maxNodeCount` is rejected there. AKS, Vultr and Civo take at most one
System pool: one pool goes inline on the cluster, and `nodePools` is a
map keyed by name, so list order couldn't say which of several pools
that would be. On GKE the cluster
is regional and a System pool spans the region's default zones, where the
node count and the autoscaling bounds apply per zone, so a pool with
`maxNodeCount: 3` can run up to three nodes in each zone.

Declaring a System pool on a running cluster moves the serving stack:

- On GKE, EKS, and Nebius the injected pool is kept until the declared
  pool is Ready, then deleted, and the serving stack reschedules onto the
  new nodes.
- On AKS the declared pool becomes the cluster's default node pool, which
  AKS rotates through a temporary pool, recycling every node in it. The
  rotation also happens when the pool's `className` moves to a
  `SystemClass` with a different VM size.
- On Vultr and Civo, System pools map to the cluster's create-only inline
  pool, so they are immutable: declare them when you create the cluster,
  and recreate it to change them.
- Renaming or removing a declared System pool deletes it right away, with
  no handover: declare the replacement pool first, and drop the old one
  once the new one is Ready. Dropping every declared System pool brings
  the injected default back, in the same reconcile that deletes them.

Each of these moves drains the serving-path pods and reschedules them onto
the new nodes, so expect a brief window where requests through the
cluster's gateway fail.

Inference pools are optional too. Omit `nodePools` entirely, or declare
only a System pool, for a cluster that doesn't serve models of its own,
such as one that only hosts the inference gateway. The system pool and the
serving stack still come up, and `status.schedulablePools` is empty, so no
`ModelDeployment` schedules there.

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

`spec.stack` selects the serving layer the cluster runs: `Standard` (the default)
or `Dynamo`. The field is immutable, so recreate the cluster to change it.

Both stacks compose a single-node engine the same way, as a Deployment, and front
it the same way, with Gateway API and an endpoint picker. They differ in how they
run a multi-node gang and distribute its weights:

- **Standard** composes a gang as a LeaderWorkerSet. It has no gang scheduler, so
  the pods schedule independently.
- **Dynamo** installs NVIDIA's [Grove](https://github.com/ai-dynamo/grove) and the
  [KAI Scheduler](https://github.com/NVIDIA/KAI-Scheduler) in place of the
  LeaderWorkerSet controller, and composes a gang as a Grove `PodCliqueSet` that
  they gang-schedule all-or-nothing and topology-aware. It also runs a
  [ModelExpress](https://github.com/ai-dynamo/modelexpress) server that moves
  weights between replicas over the fabric. A later replica pulls a model from a
  peer's GPU rather than reading storage again.

A `ModelDeployment` looks the same on either stack. On `Dynamo` an engine can
opt into peer-to-peer weight loading with `--load-format modelexpress`. An
engine that does this will work on `Standard` too, but won't load weights
peer-to-peer. See
[model caching]({{< ref "/models/model-cache.md#accelerating-with-modelexpress" >}})
for more details.

{{< hint "note" >}}
A multi-node gang on `Dynamo` derives its node rank from Grove's
`GROVE_PCLQ_POD_INDEX`, because Modelplane doesn't inject `$(MODELPLANE_RANK)`
there yet. This is a temporary gap, not by design:
[#418](https://github.com/modelplaneai/modelplane/issues/418) tracks closing it,
so a gang command reads the same on both stacks.
[Multi-node deployments]({{< ref "/models/model-deployment.md#multi-node" >}}) show
the rank a gang computes until then.
{{< /hint >}}

Composing a full Dynamo graph deployment, for its frontend and request routing,
is planned.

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
