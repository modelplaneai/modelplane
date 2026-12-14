# KV cache offload

**Status:** Draft
**Date:** November 2026
**Author:** Dennis Ramdass

## Summary

An inference engine reuses a request's attention state, the KV cache, when a
later request starts with the same tokens. When GPU memory fills, the engine
can move entries to system memory and then to local disk. Modelplane already
provides system memory, but deployment authors need a way to find and mount
local disk on whichever cluster the fleet scheduler selects.

An InferenceClass turns on local disk in its provisioning block, and a
synthetic device advertises the disk to the fleet scheduler. A
ModelDeployment selects a pool by disk size and declares a generic ephemeral
volume in its pod template. Modelplane installs the same local-disk CSI driver
and StorageClass on EKS, GKE, and AKS. The engine uses its own flags for
offload. This design builds on [the base design](./design.md).

## Background

The engine computes a KV entry for each prompt token during prefill. Agent
sessions and multi-turn chat resend a growing history every turn. If the
engine still has the KV entries for that prefix, it can skip that part of
prefill. Offload keeps more entries available after eviction from GPU memory.

In a GLM-5.3 run on a `p6-b300.48xlarge`, both GPU KV and the system memory
tier filled at about 25 concurrent agent sessions. The system memory tier held
400 GB per rank, about 8.9 million tokens. Requests queued while GPUs were
40% to 75% busy. The node had eight unused 3.84 TB NVMe disks. Using them
required a DaemonSet to stripe the disks and an admission policy to mount them.

The system memory tier uses CPU RAM. The engine's Kubernetes memory request
covers the tier and the rest of the engine. Local disk needs both a pool with
enough capacity and a mounted volume. Each engine configures its tiers
differently.

| Engine | System memory | Local disk |
| --- | --- | --- |
| [vLLM][vllm] | `OffloadingConnector`, `cpu_bytes_to_use` | `TieringOffloadingSpec` with an `fs` tier at `root_dir` |
| [SGLang][sglang] | HiCache, `--hicache-size` per rank | `--hicache-storage-backend=file` |
| [TensorRT-LLM][trt] | `kv_cache_config.host_cache_size` | `disk_cache_size` at `disk_cache_path` |
| [LMCache][lmcache] in vLLM or SGLang | `max_local_cpu_size` | `local_disk`, `max_local_disk_size` |

Offload settings depend on the model and engine version. An SGLang bug report
shows incorrect output on a hybrid attention model when the engine reuses KV
from system memory. [SGLang issue][sglang-issue]

## Scope

Deployment authors configure KV offload to system memory and node-local disk.
Modelplane provides the storage and places members on eligible pools. The
engine controls cache policy and data movement. Shared storage across nodes and
cache retention across pod replacement are out of scope.

## Design

### Describe the pool

An InferenceClass turns on local disk with `localDisk: {}` under its
provider's `provisioning` block. On GKE, `localDisk.localSSDCount` sets the
number of Local SSDs, and 0 or no value means the machine type's bundled disks.
A separate `claim: Synthetic` device describes the disk to the fleet scheduler.
It's only a scheduling hint, and Modelplane never reads its driver name, so any
name works. Its `size` is the capacity available for volumes on an empty node,
within the driver's usable capacity for the instance type. The hint and
`localDisk` can disagree. A class can advertise disk without `localDisk`, or
on a provider that has no `localDisk`, and the fleet scheduler still places
deployments on its pools. The `modelplane-local` volume then never binds, and
the mismatch shows only as a Pending pod.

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
      # Give the instance store to Modelplane's local disk driver.
      localDisk: {}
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
  # A scheduling hint only. Modelplane never reads the driver name.
  - name: localdisk
    claim: Synthetic
    driver: nvme.example.org
    capacity:
      # Advertised capacity per node, within the driver's usable capacity.
      size: { value: "24Ti" }
```

### Install the driver

The serving stack installs [Azure/local-csi-driver][driver] and publishes
`modelplane-local` with the provisioner `localdisk.csi.acstor.io`,
`WaitForFirstConsumer` binding and a `Delete` reclaim policy. The CSI driver
enables storage capacity tracking through `CSIDriver.spec.storageCapacity`.
The CSI driver runs its node component only on pools whose class sets
`localDisk`. It uses eligible raw NVMe disks and stripes them into a volume
group.

| Managed provider | Disk setup |
| --- | --- |
| EKS | Leave the EC2 instance store raw. The driver's default filter matches `Amazon EC2 NVMe Instance Storage`. [Driver disk selection][disk-selection] |
| GKE | Configure raw block Local SSD on the pool. The driver's default filter has no Google disk model, so Modelplane configures it to select the Local SSD models `nvme_card0` to `nvme_card31`. GCE persistent disks report `nvme_card-pd`, so the boot disk stays out. [GKE Local SSD][gke-disks], [driver disk selection][disk-selection] |
| AKS | Use VM sizes with raw local NVMe. The default filter matches `Microsoft NVMe Direct Disk` and `Microsoft NVMe Direct Disk v2`. [Driver disk selection][disk-selection] |

EKS and GKE run an extra driver and give it raw NVMe instead of assigning those
disks to a RAID array for kubelet ephemeral storage. Size the node's other
storage for container images, writable layers, logs and ordinary `emptyDir`
volumes.

Modelplane provisions clusters on EKS, GKE, AKS, Nebius, Vultr, Civo, CoreWeave,
and UpCloud. EKS, GKE, and AKS are the initial targets for managed disk setup
because they expose raw local NVMe and have a disk discovery path for this
driver. To add a provider, verify how it exposes the disks, how the driver
finds them and how the autoscaler handles volume requests. Only the EKS, GKE
and AKS provisioning blocks have `localDisk`. With `source: Existing`, the
operator supplies the same StorageClass contract on the pools that need it.
[Supported providers][providers]

### Select a pool and mount a volume

The member's CEL selector checks for at least as much capacity per node as
the member needs. The pod template requests the actual volume size. Keep the
two values aligned. A selector can admit a pool whose nodes are too small for
a larger PVC. Kubernetes then leaves the pod Pending. The fleet scheduler
uses the advertised size to select a pool. It has no report of the free disk
on each node. The workload cluster's scheduler checks the PVC against the
driver's per-node `CSIStorageCapacity`. The driver allocates the volume on
the selected node. [Kubernetes storage capacity][capacity]

This design requires member templates to pass volumes and mounts through to
the pod. The deployment author chooses the volume name and mount path, then
points the engine at that path. This example gives GLM-5.3 a 20 TiB disk
volume and SGLang 400 GB of system memory per rank for HiCache.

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
            - name: disk
              selectors:
              - cel: >-
                  device.driver == "nvme.example.org" &&
                  device.capacity["nvme.example.org"].size.compareTo(quantity("20Ti")) >= 0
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
                # GPU, then 400 GB of system memory per rank, then files on the local volume.
                - --enable-hierarchical-cache
                - --hicache-size=400
                - --hicache-storage-backend=file
                # Cap the files below the volume size. Each rank that
                # writes has its own cap, and on this MLA model one rank writes.
                - '--hicache-storage-backend-extra-config={"max_size":"19T"}'
                # Omitted for brevity: parsers, prefill chunking, metrics.
                - --host=0.0.0.0
                - --port=8000
                env:
                - name: SGLANG_HICACHE_FILE_BACKEND_STORAGE_DIR
                  value: /kv-cache/hicache
                volumeMounts:
                - name: kv-cache
                  mountPath: /kv-cache
                resources:
                  requests:
                    memory: 3500Gi   # 8 ranks × 400 GB of HiCache, plus the engine
              volumes:
              - name: kv-cache
                ephemeral:
                  volumeClaimTemplate:
                    spec:
                      accessModes: [ReadWriteOnce]
                      storageClassName: modelplane-local
                      resources:
                        requests:
                          storage: 20Ti
```

Set the engine's disk cache cap below the volume size to leave room for the
file system. SGLang applies the cap per writing rank. This model writes from
one rank. A model that writes from eight ranks needs to divide the disk budget
among them.

Kubernetes creates the PVC for the pod and deletes it with the pod. A
container restart in the same pod keeps the volume. A backend that replaces
the pod starts with an empty volume. In a multi-node engine, each pod gets its
own volume on its own node. The engine determines whether it can use a disk
tier in that topology. The generated claim is subject to the workload
namespace's PVC quotas. [Kubernetes ephemeral volumes][ephemeral]

### Scale disk pools

The InferenceCluster keeps disk pools at a fixed size. It rejects a pool whose
class sets `localDisk` unless its `nodeCount`, `minNodeCount` and
`maxNodeCount` match. Autoscaling a disk pool needs a `CSIStorageCapacity` for
`modelplane-local` for each pool, which Modelplane doesn't publish yet. Its
topology selector matches the pool's `modelplane.ai/pool` label and
`cluster-autoscaler.kubernetes.io/template-node=true`. When disk pools
autoscale, `localDisk` gains a `size` that sets this template capacity.
Modelplane never reads the synthetic device. A class then states its size
twice: on the device for the fleet scheduler and on `localDisk` for the
template. The cluster scheduler uses the capacity from the driver for real
nodes. The autoscaler uses the template capacity for simulated nodes.
Upstream Cluster Autoscaler 1.35.1 supports the template label, and the
upstream project also includes it in 1.34.4 and backports it to the 1.33
branch. [Autoscaler 1.35.1 FAQ][ca], [1.34.4 FAQ][ca134], [1.33 backport][ca133]

Each provider needs the template capacity, including for pools at zero
nodes. If the template capacity is larger than a node's disk, the autoscaler
can add nodes that cannot satisfy the PVC. A simulation that fits one pod per
node can add four unusable nodes for four pending pods. If the template
capacity stays the same, later loops can add nodes up to the pool's maximum.
The workload cluster still checks each real node's capacity.

Modelplane allows only fixed-size disk pools until the provider's autoscaler
passes the storage checks. Test a deployment with both its GPU claim and local
PVC. Check that the pool grows from zero and adds a node when the existing
nodes run out of disk. Check that a request larger than the template capacity
leaves the pool at its current size. The driver guide describes the failure
when the autoscaler lacks capacity for the simulated node.
[Driver limitations][driver-limits]

Google's docs leave the CSI template label unspecified for both managed
autoscaling and node pool auto-creation. Test scale-up on a
Modelplane-provisioned pool before enabling it on GKE. Node pool auto-creation
needs a separate test if Modelplane uses it for disk pools.
[GKE cluster autoscaler][gke-ca], [GKE node pool auto-creation][gke-nap]

## Alternatives considered

### Claim a volume through the device selector

A `Volume` claim could use `capacity.requests` as one input to fleet placement
and volume sizing. Modelplane would render the volume, mount and accounting
for each provider. That keeps the requested size in one field. It also makes
the selector configure the pod and gives Modelplane another volume API to
maintain. The shared StorageClass keeps scheduling and pod configuration
separate. The template uses Kubernetes volume and mount fields.

### Use each provider's storage directly

EKS and GKE can use their kubelet RAID array for disk-backed `emptyDir`, with
an `ephemeral-storage` request for scheduling. AKS can use a generic ephemeral
volume on a local CSI driver. That saves a driver on EKS and GKE, but one
template cannot describe both volume types and the fleet chooses the cluster.
[EKS nodeadm][nodeadm], [GKE Local SSD][gke-disks]

### Configure the engine through an offload resource

A `KVOffloadTier` resource could render each engine's offload settings. Those
settings vary by engine and release. Owning connector flags would also make
Modelplane responsible for combining offload with connectors for other
features, such as disaggregated serving.

[vllm]: https://docs.vllm.ai/en/latest/features/kv_offloading_usage/
[sglang]: https://docs.sglang.io/docs/advanced_features/hicache_design
[sglang-issue]: https://github.com/sgl-project/sglang/issues/39830
[trt]: https://nvidia.github.io/TensorRT-LLM/latest/llm-api/reference/KvCacheConfig.html
[lmcache]: https://docs.lmcache.ai/kv_cache/storage_backends/local_storage.html
[driver]: https://github.com/Azure/local-csi-driver
[disk-selection]: https://github.com/Azure/local-csi-driver/blob/main/docs/user-guide.md#disk-selection
[driver-limits]: https://raw.githubusercontent.com/Azure/local-csi-driver/main/docs/user-guide.md
[gke-disks]: https://docs.cloud.google.com/kubernetes-engine/docs/concepts/local-ssd
[providers]: ../docs/content/platform/providers.md
[capacity]: https://kubernetes.io/docs/concepts/storage/storage-capacity/
[ephemeral]: https://kubernetes.io/docs/concepts/storage/ephemeral-volumes/#generic-ephemeral-volumes
[ca]: https://github.com/kubernetes/autoscaler/blob/cluster-autoscaler-1.35.1/cluster-autoscaler/FAQ.md#how-can-i-enable-scale-up-when-a-csi-driver-uses-node-specific-csistoragecapacity-objects
[ca134]: https://github.com/kubernetes/autoscaler/blob/cluster-autoscaler-1.34.4/cluster-autoscaler/FAQ.md#how-can-i-enable-scale-up-when-a-csi-driver-uses-node-specific-csistoragecapacity-objects
[ca133]: https://github.com/kubernetes/autoscaler/pull/9794
[gke-ca]: https://docs.cloud.google.com/kubernetes-engine/docs/concepts/cluster-autoscaler
[gke-nap]: https://docs.cloud.google.com/kubernetes-engine/docs/concepts/node-auto-provisioning
[nodeadm]: https://awslabs.github.io/amazon-eks-ami/nodeadm/doc/api/
