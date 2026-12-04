# KV cache offload

**Status:** Draft
**Date:** November 2026
**Author:** Dennis Ramdass

This document proposes how a ModelDeployment gets node-local storage for KV
cache offload. It builds on the base design in [design.md](./design.md).

## Summary

An inference engine keeps each request's attention state, the KV cache, in GPU
memory, and reuses it when a later request shares the prefix. Engines can now
spill that cache to host memory and local disk instead of throwing it away.
Modelplane already gives an engine host memory. Local disk takes more work.
Modelplane has to set up the disks on the nodes that have them, then schedule
and mount the engine to match.

I propose that local disk be a device, described and requested the way GPUs are.
The InferenceClass describes a node's local disk, which the node pool sets up,
and a member requests an amount of it with DRA's consumable capacity shape.
Modelplane places the member on a pool whose disk covers the request, and mounts
a volume of that size into the engine, at `/mnt/scratch` for a request named
`scratch`. The engine's own flags decide what to put there.

GLM-5.3 on an 8× B300 node, with SGLang's hierarchical cache (HiCache) using 400
GB of host memory per rank and 20 TiB of local NVMe:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: glm-b300
  namespace: ml-team
spec:
  replicas: 1
  template:
    spec:
      modelCacheRef:
        name: glm-5.3-nvfp4-b300
      engines:
      - name: glm
        members:
        - role: Standalone
          nodeSelector:
            devices:
            - name: gpu
              count: 8
              selectors:
              - cel: device.driver == "gpu.nvidia.com" && device.attributes["gpu.nvidia.com"].architecture == "Blackwell"
            - name: scratch
              capacity:
                requests:
                  size: 20Ti
              selectors:
              - cel: device.driver == "localdisk.modelplane.ai"
          template:
            spec:
              containers:
              - name: engine
                image: lmsysorg/sglang:v0.5.23
                args:
                - --model-path=nvidia/GLM-5.3-NVFP4
                - --served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)
                - --quantization=modelopt_fp4
                - --kv-cache-dtype=fp8_e4m3
                - --tp-size=8
                - --context-length=524288
                - --mem-fraction-static=0.90
                # GPU, then 400 GB of host memory per rank, then files on scratch.
                - --enable-hierarchical-cache
                - --hicache-size=400
                - --hicache-storage-backend=file
                # Cap the files below the scratch request. Each rank that
                # writes has its own cap, and on this MLA model one rank writes.
                - '--hicache-storage-backend-extra-config={"max_size":"19T"}'
                # Omitted for brevity: parsers, prefill chunking, metrics.
                - --host=0.0.0.0
                - --port=8000
                env:
                - name: SGLANG_HICACHE_FILE_BACKEND_STORAGE_DIR
                  value: $(MODELPLANE_SCRATCH_DIR)/hicache
                resources:
                  requests:
                    memory: 3500Gi   # 8 ranks × 400 GB of HiCache, plus the engine
```

## Background

An engine computes a KV entry for every token of a prompt during prefill, and
keeps the entries in GPU memory while it generates. Prefix caching keeps them
after the request ends, so a request that starts with the same tokens skips that
part of prefill. Agent sessions and multi-turn chat resend a growing history
every turn, so most of each prompt is a prefix the engine has seen. A cache hit
turns seconds of prefill into a lookup.

GPU memory holds the cache only until newer entries evict it. Each engine can
now keep evicted entries in larger, slower tiers: host memory, then local disk,
then a store shared across nodes.

| Engine | Host memory | Local disk |
| --- | --- | --- |
| vLLM | [`OffloadingConnector`](https://docs.vllm.ai/en/latest/features/kv_offloading_usage/), `cpu_bytes_to_use` | `TieringOffloadingSpec`, an `fs` tier at `root_dir` |
| SGLang | [HiCache](https://docs.sglang.io/advanced_features/hicache_design.html), `--hicache-size` per rank | `--hicache-storage-backend=file` |
| TensorRT-LLM | [`kv_cache_config.host_cache_size`](https://nvidia.github.io/TensorRT-LLM/latest/llm-api/reference/KvCacheConfig.html) | `disk_cache_size` at `disk_cache_path` |
| LMCache, in vLLM or SGLang | `max_local_cpu_size` | `local_disk`, `max_local_disk_size` |

The flags differ, but the tiers are the same everywhere, and so are the needs
the engine can't meet by itself. The pod must have the memory for a host tier,
and a fast local disk, mounted at a path with room for the cache, for a disk
tier.

The second need is the hard one on Modelplane today. GLM-5.3 on an 8× B300
`p6-b300.48xlarge` showed why. At about 25 concurrent agent sessions, HiCache's
host pool filled (400 GB per rank, about 8.9M tokens) and GPU KV was full too.
Freeing GPU memory meant evicting through a host pool with nowhere to evict to,
so requests queued while the GPUs sat 40% to 75% busy. The node has eight 3.84
TB NVMe disks that nothing used, because Modelplane doesn't set up a node's
instance store and the ModelDeployment template can't mount one. Using them took
a DaemonSet to stripe the disks and an admission policy to add a `hostPath`,
both outside Modelplane.

Whether to offload, and how, is an engine tuning decision, which Modelplane
leaves to the engine's flags. Its effect depends on the model and the engine
version. On the same node, SGLang's direct IO backend corrupted output, and its
host tier gave wrong answers for a hybrid linear-attention model
([sglang#39830](https://github.com/sgl-project/sglang/issues/39830)). Tiers are
also not always faster: [Red Hat's
measurements](https://developers.redhat.com/articles/2026/11/02/benchmarking-tiered-kv-cache-offloading-h100-gpus-openshift-ai-3-5)
show a 3.3× throughput gain from a host tier for one model and a worse TTFT for
another. A deployment author tunes these per model. Modelplane provides the
memory and the disk.

## Goals

- An engine can use host memory and node-local disk as KV cache tiers, through
  its own flags.
- A platform team describes a node's local disk once, in its InferenceClass,
  and Modelplane sets the disks up on EKS, GKE, and AKS.
- The fleet scheduler places a deployment that needs local disk on a pool that
  has enough.
- Modelplane injects no engine flags.

Shared tiers that span nodes, such as Mooncake Store, KV transfer between
clusters, and disk tiers that persist across pods are out of scope.

## Proposal

Local disk gets a new kind of device claim. The InferenceClass describes the
disk, the member requests part of it, and Modelplane mounts that part into the
engine. Host memory needs nothing new.

### Local disk in the InferenceClass

An InferenceClass describes local disk as a device with `claim: Volume`, the
driver `localdisk.modelplane.ai`, and one capacity, `size`. Here is the B300
class with its eight 3.84 TB disks, striped into one array:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceClass
metadata:
  name: eks-b300-8x-p6
spec:
  description: "EKS p6-b300.48xlarge, 8x NVIDIA B300 288GB, 24Ti local NVMe"
  provisioning:
    provider: EKS
    eks:
      instanceType: p6-b300.48xlarge
      diskSizeGb: 200
      accelerator:
        type: nvidia-b300
        count: 8
  devices:
  - name: gpu
    claim: DRA
    driver: gpu.nvidia.com
    deviceClassName: gpu.nvidia.com
    count: 8
    attributes:
      architecture: { string: Blackwell }
      cudaComputeCapability: { version: "10.3.0" }
    capacity:
      memory: { value: "250Gi" }
  - name: localdisk
    claim: Volume
    driver: localdisk.modelplane.ai
    capacity:
      # 8 × 3.84 TB is 27.9Ti. Less the kubelet's 10% eviction threshold
      # and room for images, pods can use about 24Ti.
      size: { value: "24Ti" }
```

`Volume` joins `DRA` and `Synthetic` as a way Modelplane treats a device. A
`DRA` device becomes a request in a ResourceClaim, and a `Synthetic` one is for
scheduling only. Modelplane claims a `Volume` device itself: it gives each pod
that requests one a volume of the requested size. `localdisk.modelplane.ai` is
the first `Volume` driver, and Modelplane rejects drivers it doesn't support.
Other kinds of volume, such as one backed by memory, or one that lives as long
as the node for staging model weights, are new drivers with their own lifetime,
not new fields.

`size` is what pods can use. On providers where the array also holds the
kubelet's ephemeral storage and container images, that's less than the raw disk,
and the class leaves room for both. The platform team keeps `size` true to the
instance type, as it does a GPU's `memory`. If a class overstates it, the
cluster's scheduler still counts each volume against the node's real disk, so
the pod stays Pending and `ModelPodsScheduled` gives the reason. On EKS and AKS
scale-up costs more. With no node in the pool, the autoscaler builds its
template from the class and believes each pod fits. Its binpacking estimate
adds a node for every pending pod one template node can hold, so `replicas: 4`
on an empty pool can get four nodes that can't hold them. On EKS the autoscaler
then builds the template from a real node, whose disk is true, and keeps it in
memory. Once scale-down removes those nodes and the autoscaler restarts with
the pool empty, it builds the template from the tags again and repeats the
overshoot. On AKS a template built from a real node still has the
`template-node=true` label, so the `CSIStorageCapacity` keeps matching and each
loop can add another node, up to `maxNodeCount`. A true `size` is the only
guard.

A pool whose class has a local disk device gets its disks set up when Modelplane
provisions it. Modelplane also accounts for each volume with the cluster's own
scheduler, so two pods can't overcommit one array. It chooses the mechanism per
provider:

| Provider | Disk Setup | Volume and Accounting |
| --- | --- | --- |
| EKS | nodeadm [`localStorage.strategy: RAID0`](https://awslabs.github.io/amazon-eks-ami/nodeadm/doc/api) moves the kubelet's ephemeral storage onto the array | `emptyDir` with a `sizeLimit`, and an `ephemeral-storage` request |
| GKE | [`ephemeralStorageLocalSsdConfig`](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/local-ssd) on the node pool does the same | As EKS |
| AKS | [Azure Container Storage](https://learn.microsoft.com/azure/storage/container-storage/use-container-storage-with-local-disk), installed with the serving stack, stripes the NVMe | Generic ephemeral volume, scheduled against the driver's per-node `CSIStorageCapacity` |
| Existing | The platform team puts the kubelet's ephemeral storage on the disk the class describes | As EKS |

The InferenceCluster reports `UnsupportedDevices` when a pool's class has a
local disk device on a provider without a row above.

On the `emptyDir` providers, Modelplane always sets the engine container's
`ephemeral-storage` request and limit. Each is the user's value, or the request
when the user sets no limit, plus each volume's size. The kubelet evicts a pod
whose `emptyDir` use passes the sum of its containers' limits, and the engine's
limit always covers the volumes, so another container's limit, init containers
included, can't evict it. A LimitRange default no longer applies to the engine
either. In exchange, the kubelet compares the pod's total use, including
writable layers, logs and every disk-backed `emptyDir`, against that sum. A
memory-backed `emptyDir`, such as `dshm` or a host-memory KV tier in
`/dev/shm`, counts as memory instead. With no user value the limit is just the
volumes' sizes. The weights a member without a `modelCacheRef` downloads count
against it too. When the weights plus the tier's use pass the volumes'
size, the kubelet evicts the pod. If the weights alone pass it, that happens
partway through every download, and each replacement pod starts the download
again. Such a member should set its own `ephemeral-storage` to cover its
weights. On the `emptyDir` providers that room comes out of the same disk, so
the fleet scheduler counts it against `size` (see the fit rule below). A
member asking for a 24Ti volume and 2Ti for weights on a 24Ti class doesn't fit,
and the scheduler reports it unschedulable instead of placing a pod that can't
schedule.

Every ModelReplica sets `EphemeralStorageSized` from its first reconcile. It
reports `False` with `WaitingForCluster` until the InferenceCluster has a
`status.providerConfigRef.name`. Once it knows the provider, it reports `True`
with `NoLocalDisk` on any provider if no member requests local disk. On AKS, a
replica with a local disk request reports `True` with `OSDiskEphemeralStorage`.
On an `emptyDir` provider, any member that requests local disk and has neither
a `modelCacheRef` nor its own `ephemeral-storage` makes the condition `False`
with `EphemeralStorageUnset` and the member's name in the message. The member
still deploys, because the user may have sized the volumes to leave room.
If every member that requests disk has a `modelCacheRef` or sets an
`ephemeral-storage` request or limit, the replica reports `True`. It uses
`UserSized` if any such member sets `ephemeral-storage`, even with a
`modelCacheRef`, and `ModelCached` if they all rely on their model caches.

At `replicas: 0`, the ModelDeployment reports `EphemeralStorageSized` as `True`
with `NoReplicasDesired`. Otherwise the message is `n of m replicas sized`,
where `n` counts placed replicas that report `True` and `m` is `spec.replicas`.
The deployment reports `True` with `AllReplicasSized` when `n` reaches `m`.
It reports `False` with `NoReplicasScheduled` if it has no placements. If a
replica reports `EphemeralStorageUnset`, the deployment reports `False` with
that reason and adds the member's name to the message. Otherwise it reports
`False` with `Scheduling` if all placed replicas report `True`. Otherwise it
reports `False` with `WaitingForCluster` if any placed replica reports it, and
`ModelStarting` if not, as `ReplicasReady` does for a replica with no condition
yet.

The cluster autoscaler grows a pool from a template node, which must have the
disk too. GKE's reads local SSD ephemeral storage from the node pool. On EKS,
Modelplane tags the node group with
[`k8s.io/cluster-autoscaler/node-template/resources/ephemeral-storage`](https://github.com/kubernetes/autoscaler/blob/16f9f6dd6dc2bdc0865606a3cc0f4e0368ea8c63/cluster-autoscaler/cloudprovider/aws/aws_manager.go#L271-L340)
set to `size`, without which the template has none. On AKS, it writes one
`CSIStorageCapacity` of `size` per pool, for template nodes labelled
`cluster-autoscaler.kubernetes.io/template-node=true` and with the pool's
`modelplane.ai/pool` label, so pools with different sizes don't share one. The
autoscaler
[can't scale up](https://github.com/kubernetes/autoscaler/blob/16f9f6dd6dc2bdc0865606a3cc0f4e0368ea8c63/cluster-autoscaler/FAQ.md#how-can-i-enable-scale-up-when-a-csi-driver-uses-node-specific-csistoragecapacity-objects)
for a volume that has no capacity on a template node. [Azure/local-csi-driver#505](https://github.com/Azure/local-csi-driver/pull/505),
still open, would publish these per agent pool, and may make Modelplane's own
object redundant.

### Requesting scratch

A member requests local disk in its `nodeSelector`, with a selector on the
driver and the amount it needs in `capacity.requests`. The field mirrors a DRA
`DeviceRequest`'s [consumable
capacity](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/dra-features/#consumable-capacity),
where several claims each take part of one device's capacity:

```yaml
nodeSelector:
  devices:
  - name: scratch
    capacity:
      requests:
        size: 20Ti
    selectors:
    - cel: device.driver == "localdisk.modelplane.ai"
```

A pool matches when its device's `size` covers the request, and requests for the
same device must fit in it together. On the `emptyDir` providers, where the
node's allocatable ephemeral storage is roughly `size`, the engine's own
`ephemeral-storage` counts too. That's its request, or its limit when it sets
only a limit. Kubernetes defaults a missing request to the limit. On AKS the
engine's ephemeral storage is on the OS disk, so only the volumes' requests
count. The scheduler records the matched requests with the member's placement,
and the ModelReplica turns each into a volume. `capacity.requests` sizes `Volume`
devices only, and a `dra.cpu` claim still takes its size from the engine's `cpu`
request. A request for a local disk device must set `size`, and one that sets
`capacity.requests` must match a `Volume` device. The scheduler checks both when
it matches the member, since only then is the device known, and reports an
unschedulable deployment otherwise. A request's name must be a DNS label, as a
DRA `DeviceRequest`'s name must be. The XRD also rejects a name that clashes
with one of Modelplane's volumes, such as `model-cache` or `dshm`, or with its
`/mnt` paths, such as `/mnt/models`.

The pool histogram that the fleet scheduler fits replicas against counts free
DRA devices, not disk. So the scheduler charges a member that requests local
disk its whole node: the member fits only a node with every device free, and
takes all of them. That costs most with small requests. A 1-GPU member with 50Gi
of scratch, such as a compile cache, gets one replica per 8-GPU node, against
[free-gpu-scheduling.md](./free-gpu-scheduling.md)'s goal of letting small
replicas share a node.

### The volumes

Modelplane mounts each volume into the engine container at `/mnt/<name>`, where
`<name>` is the request's name, and sets `MODELPLANE_<NAME>_DIR` to that path,
with the name in upper case and each `-` as `_`. A request named `scratch`
mounts at `/mnt/scratch` and sets `MODELPLANE_SCRATCH_DIR`. A member that needs
two volumes, such as a KV tier and a compile cache, makes two requests.
Modelplane's environment comes before the user's, so the engine's environment
can build on it, as the GLM example does with
`$(MODELPLANE_SCRATCH_DIR)/hicache`.

This design expects a separate feature
([#691](https://github.com/modelplaneai/modelplane/pull/691), for
[#631](https://github.com/modelplaneai/modelplane/issues/631)) that passes the
template's `volumes`, `volumeMounts` and `initContainers` to the pod. Modelplane
reserves the names of its own volumes, such as `model-cache`, and of each
request's volume. It also reserves the paths where it mounts them on the engine,
such as `/mnt/models` and `/mnt/scratch`. A template can't define a volume with
a reserved name, or mount anything on the engine at a reserved path. Any
container, init containers and sidecars included, can mount a request's volume
or Modelplane's volumes by name, so an init container can stage weights onto it.
Modelplane doesn't force such a mount read-only, so the template's author
chooses, and can set `readOnly: true`.

The volume belongs to the pod. A Standalone member runs in a Deployment, and
when its engine container crashes and restarts, the volume and its files stay.
An engine that indexes its files on start then resumes warm, as SGLang's
[file backend](https://github.com/sgl-project/sglang/blob/e7347d6abfd2e43961502f025729d28e79810293/python/sglang/srt/mem_cache/storage/file/lru_file_evictor.py)
does. The llm-d backend runs a Leader/Worker engine as a LeaderWorkerSet, which
by default recreates every pod in a group when one of its containers restarts,
so there a crash empties each member's volume. On a Dynamo cluster the Grove
backend runs it as a PodCliqueSet. There the kubelet restarts a crashed container
in place and the volume stays. Grove deletes a gang's pods only once
`MinAvailableBreached` has lasted `terminationDelay`
([gangterminate.go](https://github.com/ai-dynamo/grove/blob/v0.1.0-alpha.12-rc2/operator/internal/controller/podcliqueset/components/podcliquesetreplica/gangterminate.go#L92-L97)),
which `grove.py` sets to `4h`. A gang that recovers within that keeps every
pod's volume, and one that doesn't loses them all. When the pod goes, the volume goes
with it. KV entries encode the prompts that produced them, and each pod reads
only its own scratch.

If an engine writes past the volume's size, the kubelet evicts its pod on the
`emptyDir` providers, and the write fails with `ENOSPC` on AKS. So the engine's
cap on its disk tier must sit below the request, as `max_size` does in the GLM
example. SGLang applies `max_size` to each rank that writes, so a model that
writes from all eight ranks, unlike MLA, needs an eighth of the cap. SGLang's file
backend takes `max_size`, TensorRT-LLM
[`disk_cache_size`](https://github.com/NVIDIA/TensorRT-LLM/blob/v1.3.0/tensorrt_llm/llmapi/llm_args.py),
and LMCache `max_local_disk_size`. vLLM's `fs` tier documents no cap, and KServe
runs an evictor beside it. An engine that sizes its tier from free space would
see the whole array and overshoot.

On a multi-node engine, every member that requests scratch gets its own volume
on its own node. Whether the engine can use a disk tier across nodes is the
engine's concern. [vLLM's secondary
tiers](https://docs.vllm.ai/en/latest/features/kv_offloading_usage/) refuse to
start on an engine whose workers span nodes.

### Host memory

A host memory tier doesn't need a new API. The engine's `memory` request already
reserves the node's memory, and it has to cover the tier: `3500Gi` in the GLM
example. Engines that place the tier in `/dev/shm` already get a memory-backed
`/dev/shm` from Modelplane, with no size limit of its own.

## Future improvements

### Shared tiers

A store that pools memory and disk across nodes, such as [Mooncake
Store](https://kvcache-ai.github.io/Mooncake/deployment/mooncake-store-deployment-guide.html),
lets one engine reuse a prefix another engine computed. It needs a control plane
on the cluster (Mooncake's master), and often RDMA. It can follow ModelExpress:
the Dynamo serving stack runs ModelExpress's server, and Modelplane sets its
address in each engine under the names its client reads, such as
`MX_SERVER_ADDRESS`. The engine opts in to a shared tier through its flags.

### Host memory and disk in the histogram

The fleet scheduler doesn't consider memory requests today. A `3500Gi` request
can go to a pool whose nodes have less, and stay pending. Describing host memory
in the class, and matching on it the way this design matches local disk, would
place it correctly. If the cluster agent also reports each node's free local
disk, members with small disk requests can share a node instead of each taking
a whole one.

### Tier-aware routing

A prefix in host memory or on disk is still a hit, but an endpoint picker that
counts only GPU KV scores it as a miss. llm-d's [tiered prefix cache
guide](https://github.com/llm-d/llm-d/blob/main/guides/tiered-prefix-cache/README.md)
scores the host tier with a second prefix scorer. Modelplane's default picker
configuration could do the same for deployments that offload.

## Alternatives considered

### An offload tier resource that configures the engine

A `KVOffloadTier` resource would pick a backend (LMCache, Mooncake, NIXL,
HiCache), and Modelplane would render the engine's connector flags from it, as
KServe's
[`kvCacheOffloading`](https://github.com/kserve/kserve/blob/master/pkg/apis/serving/v1alpha2/llm_inference_service_types.go)
does for vLLM. That makes Modelplane model engine behavior, which the base
design rules out: the flags differ per engine and change between releases, and
owning `--kv-transfer-config` blocks combining offload with another connector,
such as NIXL for disaggregated serving.

### Pass-through instead of a device request

A class could describe the disk with a device that drives disk setup and
placement, and the member template could add the volume: an `emptyDir` with a
`sizeLimit` and an `ephemeral-storage` request on EKS and GKE, or a generic
ephemeral volume on Azure Container Storage on AKS. That keeps placement and
setup, and needs no new volume code. But the fleet scheduler picks the cluster
and one member template serves every placement, so no single volume works on
both EKS and AKS. The author either gives up portability or pins the deployment
to one provider. They also write the mount and a matching request in every
deployment, and get no `MODELPLANE_SCRATCH_DIR`.

### A scratch field on the member

A `scratch.size` field beside `nodeSelector` reads more plainly, but it needs its
own matching rule and its own way for a class to describe the disk. A device
request reuses both.

### A local volume provisioner or a DRA driver

[TopoLVM](https://github.com/topolvm/topolvm) or a DRA driver for local disk
would give one mechanism on every provider. On EKS and GKE, the kubelet's
ephemeral storage already sits on the array and already accounts for it, so
the proposal uses it there. Only AKS, where the kubelet can't use the NVMe,
gets a provisioner. A DRA driver for local disk would also publish its own
driver name and capacity keys, so moving to it would change classes and
requests.

### A node directory kept across pods

A `hostPath` directory per deployment would keep the disk tier warm across
rollouts. It needs a privileged Pod Security level and a node agent to clean up,
and the next pod on the node could read another team's cache. A Standalone
pod's volume already survives container restarts, the common case on the B300.

### Sizing scratch from the ephemeral-storage request

Scratch could size itself from `ephemeral-storage`, as a `dra.cpu` claim does
from `cpu`. On AKS the kubelet charges that request to the OS disk, so a 20Ti request would
never schedule.
