---
title: Define Hardware Classes
weight: 20
description: Hardware recipe defining devices and provisioning for a node pool.
---
**API:** [`modelplane.ai/v1alpha1` · InferenceClass]({{< ref "/reference/inferenceclasses" >}})

<!-- vale write-good.Passive = NO -->
An `InferenceClass` is a tested recipe for a GPU or CPU node pool. It bundles:


- **Devices**: the node's hardware as a list of Dynamic Resource Allocation (DRA)
  style devices, each with a driver, count, typed attributes, and capacity. The
  scheduler matches a member's `nodeSelector` against these devices, and GPUs
  bind to pods through DRA.
- **Provisioning** (optional): how to create a node pool of this class on a
  specific cloud. Classes without provisioning are for existing clusters where
  the pool already exists.

Different clouds and GPU types imply different classes. A GKE L4 pool is
`gke-l4-1x-g2`. A bare-metal H100 pool is `h100-8x-byo` (no provisioning).

## Describing devices

A class's `devices` follow Kubernetes
[Dynamic Resource Allocation](https://kubernetes.io/docs/concepts/scheduling-eviction/dynamic-resource-allocation/)
(DRA), the mechanism modern Kubernetes uses to match GPUs to pods. Each device
has a `driver` (the vendor that owns it, such as `gpu.nvidia.com`), a `count`
(how many a node has), typed `attributes` (such as `architecture`), and
`capacity` (quantities, such as `memory`). This mirrors what the GPU's DRA
driver publishes on a real node, so what you declare in a class is what an ML
team's `nodeSelector` matches against and what DRA binds at runtime.

You author the attribute and capacity keys, and there's no fixed list. Pick the
ones an ML team would reasonably select on, such as the GPU memory,
architecture, and compute capability, and use the same keys the driver reports.

## DRA and synthetic devices

Each device sets a `claim` discriminator:

- **`DRA`** (the default) is hardware a real DRA driver exposes, such as
  NVIDIA GPUs (`gpu.nvidia.com`), AMD GPUs (`gpu.amd.com`), or CPU cores
  (`dra.cpu`). Modelplane both schedules against it and binds it to pods.
- **`Synthetic`** is described for scheduling only, never claimed. Use it for
  hardware that matters for placement but has no DRA driver yet, like an
  InfiniBand fabric.

## The device contract

The `driver`, attribute keys, and capacity keys a class declares are a contract
with the ML team: a `ModelDeployment`'s `nodeSelector` matches a pool only if the
class publishes the attributes and capacity it asks for. ML teams write those
matches as [CEL](https://cel.dev/) selectors over the keys you publish here. For
GPUs, these keys should mirror what the DRA driver reports, so the same selector
that places a deployment on the pool also binds the right device.

Publish a device's real usable capacity, not its nominal spec. An `80GB` H100
reports about `81559Mi` of usable memory, so a class that declares `80Gi` would
let a `nodeSelector` asking for `>= 80Gi` match the pool but then fail to bind the
GPU.

## Local disk

Set `localDisk` in an EKS, GKE or AKS class's provisioning to give the pool's
NVMe disks to a local CSI driver. Engines use them through the
`modelplane-local` StorageClass to offload KV cache. Add a `Synthetic` device so
deployments can select the pool. Its driver name can be anything.

```yaml
spec:
  provisioning:
    provider: EKS
    eks:
      instanceType: p6-b300.48xlarge
      diskSizeGb: 200
      accelerator:
        type: nvidia-b300
        count: 8
      # Give the instance store to Modelplane's local disk driver.
      localDisk: {}  # Supports localDisk.localSSDCount on GKE only
  devices:
  - name: gpu
    # ...
  # Pure scheduling hint. Any name; Modelplane never reads it.
  - name: nvme
    claim: Synthetic
    driver: cooldisks.acme.org
    capacity:
      size: { value: "24Ti" }
```

A pool with local disk must be fixed-size: its `nodeCount`, `minNodeCount` and
`maxNodeCount` must be equal. On GKE, `localSSDCount` sets how many local NVMe
disks to attach. Omit it or set `0` for the disks that come with the machine
type, as on the `a3`, `a4` and `g2` series. To change `localDisk` on GKE, add
a new pool.

## Examples

{{< tabs >}}
{{< tab "GKE L4" >}}
{{< manifests "concepts/inference-class-gke-l4.yaml" >}}
{{< /tab >}}
{{< tab "EKS L4" >}}
{{< manifests "concepts/inference-class-eks-l4.yaml" >}}
{{< /tab >}}
{{< tab "AKS H100" >}}
{{< manifests "concepts/inference-class-aks-h100.yaml" >}}
{{< /tab >}}
{{< tab "Nebius H100" >}}
{{< manifests "concepts/inference-class-nebius-h100.yaml" >}}
{{< /tab >}}
{{< tab "Vultr L40S" >}}
{{< manifests "concepts/inference-class-vultr-l40s.yaml" >}}
{{< /tab >}}
{{< tab "Civo L40S" >}}
{{< manifests "concepts/inference-class-civo-l40s.yaml" >}}
{{< /tab >}}
{{< tab "CoreWeave RTX PRO 6000" >}}
{{< manifests "concepts/inference-class-coreweave-rtxp6000.yaml" >}}
{{< /tab >}}
{{< tab "UpCloud L40S" >}}
{{< manifests "concepts/inference-class-upcloud-l40s.yaml" >}}
{{< /tab >}}
{{< tab "H100 bare-metal" >}}
{{< manifests "concepts/inference-class-h100-byo.yaml" >}}
{{< /tab >}}
{{< /tabs >}}
<!-- vale write-good.Passive = YES -->
