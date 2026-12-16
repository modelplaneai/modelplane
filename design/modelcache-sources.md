# ModelCache sources beyond Hugging Face

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass

This document proposes that a `ModelCache` serve weights from storage the
organization controls, starting with a volume the platform team has already
filled. It also proposes how to start a cached model with no access to Hugging
Face. It extends the [ModelCache design](./modelcache.md).

## Background

A ModelCache stages one Hugging Face repository onto each InferenceCluster its
selector matches. On each cluster a hydration Job installs `huggingface_hub`
from PyPI and downloads the repository into a ReadWriteMany claim, in Hugging
Face's cache layout. Engine pods mount the claim at `/mnt/models`, and
Modelplane points `HF_HUB_CACHE` at it. An engine loads the model by the same
repository ID as it would with no cache, as in `vllm serve
Qwen/Qwen3-Coder-480B-A35B-Instruct`. The fleet scheduler places replicas only
on clusters the cache stages to. Without a cache, every pod of a multi-node
engine downloads the same weights, hundreds of GB each, and the downloads hit
Hugging Face's rate limits.

That assumes the weights come from Hugging Face, and that every cluster can
reach it. A team that fine-tunes a model often keeps the result in its own
registry or object store. A platform team may already have copied weights onto
a volume in each cluster with its own tooling. To use a ModelCache, either team
first uploads the weights to a Hugging Face repository, and every cluster then
downloads them again: about 960 GB each for Qwen3-Coder-480B at BF16.

A fleet with no internet access can't use a ModelCache at all, because its
hydration Jobs can't reach PyPI or Hugging Face. Without a cache, it has no
supported way to run a model that spans nodes.

Even with internet access, a cached model depends on Hugging Face at startup.
An engine loading from a ModelCache still checks the remote repository when it
starts, for every model and user. vLLM logs:

```text
No consolidated.safetensors.index.json found in remote
```

Setting `HF_HUB_OFFLINE=1` stops those calls. Modelplane doesn't set it, and
nothing documents how to start a cached model offline or what the cache must
contain for that to work.

## Goals

I want an organization to serve a model from storage it controls, even in a
fleet with no internet access. This design should:

- Serve a model from a volume the platform team filled, without downloading
  anything or needing a credential.
- Keep an engine's command the same whichever source its cache uses, or with no
  cache.
- Place replicas only on clusters where the cache's weights can mount.
- Start a model offline from any cache that contains every repository its
  engine reads, with docs and tests that show how.
- Leave room for registries and object stores as later sources, without
  reworking the API.

It's not a goal for Modelplane to create or fill volumes, or to copy weights
between clusters.

## Proposal

I propose a second ModelCache source, `PersistentVolume`. The platform team
creates a PersistentVolume of weights under the same name on each workload
cluster that should serve them, and the ML team's ModelCache refers to it.
Modelplane binds a claim to the volume on each cluster where it's free, and the
fleet scheduler places replicas only there. Every source presents Hugging
Face's cache layout, so the engine's command doesn't change.

Take an air-gapped fleet of two clusters, `dc1` and `dc2`, serving
Qwen3-Coder-480B as a two-node gang. On a machine with internet access, the
platform team downloads the model in Hugging Face's cache layout, the layout
`hf download` writes without `--local-dir`:

```shell
hf download Qwen/Qwen3-Coder-480B-A35B-Instruct --cache-dir ./hub
```

It copies `hub`, symlinks intact, onto an NFS export in each data center, and
creates a volume for it on each cluster:

```yaml
apiVersion: v1
kind: PersistentVolume
metadata:
  name: qwen3-coder-weights
  labels:
    # Marks the volume as one a ModelCache may bind.
    modelplane.ai/model-cache: "true"
spec:
  capacity:
    storage: 1100Gi
  accessModes:
  - ReadWriteMany
  # Keep the volume and its weights when the ModelCache deletes its claim.
  persistentVolumeReclaimPolicy: Retain
  # No storageClassName, so the volume has no class.
  nfs:
    server: nfs.dc1.example.com  # nfs.dc2.example.com on dc2.
    path: /exports/models
```

The ML team creates a ModelCache that refers to the volume and the cache tree
in it:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelCache
metadata:
  name: qwen3-coder
  namespace: ml-team
spec:
  source: PersistentVolume
  persistentVolume:
    # The PersistentVolume on each workload cluster. Required.
    volumeName: qwen3-coder-weights
    # The directory to mount at /mnt/models. Defaults to the volume's root.
    subPath: hub
```

The ModelDeployment references the cache as it would a Hugging Face one, and
its engines load the model by repository ID:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: qwen3-coder
  namespace: ml-team
spec:
  replicas: 1
  template:
    spec:
      modelCacheRef:
        name: qwen3-coder
      engines:
      - name: qwen3-coder
        members:
        - role: Leader
          nodeSelector:
            devices:
            - name: gpu
              count: 8
              selectors:
              - cel: |
                  device.driver == "gpu.nvidia.com" && device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("120Gi")) >= 0
          template:
            spec:
              containers:
              - name: engine
                image: vllm/vllm-openai:v0.23.0
                command:
                - /bin/sh
                - -c
                - >-
                  exec vllm serve Qwen/Qwen3-Coder-480B-A35B-Instruct
                  --served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)
                  --tensor-parallel-size=8
                  --pipeline-parallel-size=2
                  --distributed-executor-backend=mp
                  --nnodes=2 --node-rank=$(MODELPLANE_RANK)
                  --master-addr=$(MODELPLANE_LEADER_ADDRESS)
                  --port=8000
              # Omitted for brevity: other flags and network devices.
        - role: Worker
          worker:
            nodes: 1
          # Omitted for brevity. The same as the Leader, with --headless.
```

### The layout

A `PersistentVolume` cache holds a Hugging Face cache tree at its `subPath`:
`models--<org>--<name>/snapshots/<revision>/` for each repository, and
`models--<org>--<name>/refs/main` naming the revision, because a bare repository
ID resolves through `refs/main` offline. The tree contains every repository the
engine reads, such as a separate tokenizer. Loading by path instead, as in `vllm
serve /mnt/models`, would tie each engine's command to its cache's source.
Weights that never came from Hugging Face, such as a fine-tune, get a repository
name of the team's choosing, under any revision name:

```text
hub/models--acme--qwen3-coder-ft/
├── refs/main                 # "v1", with no trailing newline
└── snapshots/v1/
    ├── config.json
    ├── model-00001-of-00040.safetensors
    └── ...
```

The engine then serves it as `vllm serve acme/qwen3-coder-ft`.

Modelplane can't tell whether a volume contains a whole model, so an empty or
incomplete volume fails only when the engine starts. The docs show the
`hf download` command above, and list what the tree must contain.

### Matching clusters

A PersistentVolume is cluster-scoped and binds to one claim at a time, which
its `claimRef` records by namespace, name and UID. Under the `Retain` reclaim
policy, deleting the claim leaves the volume `Released` with the `claimRef` in
place, and no other claim can bind it until someone clears the `claimRef`.

The cache reads the named volume on each cluster its selector matches, and
matches the cluster only where the volume passes four checks:

- **It's labelled as a ModelCache volume.** Its `modelplane.ai/model-cache`
  label is `"true"`, so a cache can't bind an arbitrary volume by mistake, and
  the platform team can list its weight volumes by label. Any namespace's cache
  can bind it, as any claim can bind a pre-provisioned volume in Kubernetes.
- **Its reclaim policy is `Retain`.** `Delete` and `Recycle` would remove the
  weights when the cache goes.
- **Replicas on many nodes can mount it.** Its access modes include
  `ReadWriteMany`, or `ReadOnlyMany` without `ReadWriteOnce`. CSI rejects a
  volume that has both.
- **It's free or already the cache's own.** That means `Available` with no
  `claimRef`, or a `claimRef` naming this cache's claim with no UID or the
  claim's current UID.

The checks gate only binding. Once the claim is `Bound`, editing the volume
doesn't unmatch the cluster or delete the claim.

On a cluster whose volume fails a check, the cache composes nothing, and the
`ClustersMatched` condition names the cluster and the checks its volume fails.

The cache's claim is in the team's namespace on each cluster, which mirrors its
control-plane namespace under a hashed name like `mp-ml-team-51733`. The claim's
name derives from the cache's. When the ML team recreates a cache, or narrows
its selector and then widens it again, the cache finds the volume `Released` to
a claim with its own name but an old UID. Suppose the ML team recreates
`qwen3-coder`, and the platform team has cleared the volume on `dc1` but not on
`dc2`:

```yaml
status:
  conditions:
  - type: ClustersMatched
    status: "True"
    reason: Matched
    message: >-
      Skipped dc2: PersistentVolume qwen3-coder-weights is Released, with
      claimRef mp-ml-team-51733/modelcache-ml-team-qwen3-coder-c65e4. Clear its
      claimRef to use it.
  # Omitted for brevity.
  clusters:
  - name: dc1
    phase: Ready
    accessModes: [ReadWriteMany]
```

### The claim

On each matched cluster Modelplane composes a claim with `volumeName` set. It
copies the volume's access modes, size, storage class, volume mode and volume
attributes class. Kubernetes leaves a claim `Pending` if any of the last three
differs from its volume's. For a volume without a class, the usual air-gapped
case, the claim sets `storageClassName: ""`. Left unset, the
DefaultStorageClass admission plugin would give it the cluster's default class
and it would never bind.

A cluster's entry in `status.clusters[]` is `Pending` until the claim is
`Bound`, then `Ready`. The entry's `accessModes` copies the bound claim's, for
every source, and the replica reads it. There's no hydration Job and no
credential. Deleting the ModelCache deletes its claims and leaves each volume
`Released`, with its weights.

The volume's access modes decide how engines mount it:

- **ReadWriteMany** mounts read-write, as a Hugging Face cache does, because
  engines write tokenizer, compile and lock files into the model directory.
- **ReadOnlyMany** mounts read-only, with `readOnly: true` on both the pod's
  volume and its mount, as GKE requires. On GKE that lets one persistent disk
  serve many nodes without Filestore Enterprise, Modelplane's class there,
  whose shares start at 1 TiB.

  A read-only engine needs its own files pointed somewhere writable. A read-only
  test for vLLM and SGLang finds the settings, and the docs list them. Another
  engine fails at startup when it writes to the mount, and its replica reports
  the error.

### The replica

Today the replica treats every cache as a Hugging Face cache, and derives the
claim's name from the cache's without reading the cache.

Instead, the replica reads the referenced ModelCache from its own namespace. It
mounts the cache's claim at `/mnt/models` with the cache's `subPath`, read-only
unless the cluster's entry lists `ReadWriteMany` in `accessModes`. It sets
`HF_HUB_CACHE` to the mount for every source, because every source uses that
layout. On a Dynamo cluster it adds ModelExpress's variables for every source as
well, because ModelExpress finds the weights through `HF_HUB_CACHE`.

For every source but `HuggingFace`, the replica also sets `HF_HUB_OFFLINE=1`.
The cache is then the only place the engine reads weights from. An engine with
network access can't pull a newer commit from the Hub, or a public repository
that happens to share a fine-tune's name.

### Placement

Today placement narrows a deployment's clusters to its cache's
`clusterSelector`, then drops clusters without a ReadWriteMany storage class.
That approximates where a Hugging Face cache stages, but not a PersistentVolume
cache. An air-gapped cluster with the volume and no such class wouldn't get
replicas, and a cluster with the class and no volume would.

Instead, placement takes the clusters in the cache's `status.clusters[]`, for
every source, and drops the storage class filter. A Hugging Face cache already
lists only clusters with a ReadWriteMany class, so it places as before, whatever
a listed cluster's phase. A PersistentVolume cache's cluster qualifies once its
entry is `Ready`, since a replica can't mount a claim that hasn't bound. When no
cluster qualifies, the deployment's `NoCacheStorage` message says what the
cache's source needs.

Placement ignores the `Failed` phase, which cycles with `Hydrating` while
Modelplane recreates a failed hydration Job.

### Offline startup

A model doesn't need Hugging Face to start when its cache contains every
repository its engine reads. The docs cover what that takes:

- **Every file the engine reads is in the cache**, including the weights,
  tokenizer, config and the loader's index, as [the layout](#the-layout) says.
  A Hugging Face cache downloads the whole repository by default.
- **The engine runs with `HF_HUB_OFFLINE=1`.** With a Hugging Face cache, the ML
  team sets it in the engine container's `env`. Modelplane doesn't set it there,
  because an engine may fetch a second repository at startup, such as a separate
  tokenizer, that the one cache a deployment references doesn't contain.
- **The engine passes the revision the cache staged** when the cache pins one,
  because a bare repository ID resolves through `refs/main`, and pinning a
  revision writes no `refs/main`.

End-to-end tests serve a Hugging Face cache and a filled volume with
`HF_HUB_OFFLINE=1`, each with the engine command of an uncached deployment.

### Immutable content

The fields that name a cache's content are immutable: `spec.source`,
`spec.persistentVolume`, `huggingFace.repo` and `huggingFace.revision`. A
Hugging Face cache drops its hydration Job once it's `Ready`, so a changed
`repo` or `revision` would leave it serving the old weights while its spec named
new ones. Setting or unsetting one of these fields counts as a change too.
`huggingFace.authSecret`, `huggingFace.sizeGiB` and `clusterSelector` stay
editable.

## Future improvements

Modelplane could create the volumes a `PersistentVolume` cache binds, from
volumes an InferenceCluster lists for its cluster, so the platform team doesn't
create one on each cluster by hand. It would still not fill them.

A `HuggingFace` cache could also stage the other repositories its engine
reads, such as a separate tokenizer. With every file in the cache, Modelplane
could set `HF_HUB_OFFLINE=1` for every source.

Each later source adds an enum value and a sibling object, as
`PersistentVolume` does, and presents the same cache tree.

An `OCI` source would mount a container image of weights read-only as an
[image volume](https://kubernetes.io/docs/concepts/storage/volumes/#image).
`spec.oci.ref` would require a digest, pinning the weights across nodes without
Modelplane resolving a tag per cluster. The cache would match a cluster once its
InferenceCluster reports that it can mount image volumes. The kubelet mounts image
volumes read-only, so OCI waits on the read-only test. If engines can't load
from a read-only path, OCI hydrates the image into a claim instead.

On GKE and EKS the kubelet would pull the image as the node, as it does engine
images. For other registries, Modelplane would keep the pull secret named by an
optional `authSecret` on each matched cluster for as long as the cache exists.
Each node pulls its own copy at every pod start, which costs node disk, egress
and cold start time. [ModelPack](https://github.com/modelpack/model-spec)
artifacts need the [model CSI
driver](https://github.com/modelpack/model-csi-driver), which takes one set of
registry credentials for the whole cluster, so this design leaves them out.

An `ObjectStore` source would stage like `HuggingFace`, with a different
download command. `spec.objectStore` would take a URI (`s3://`, `gs://` or
`az://`), an optional endpoint and `sizeGiB`, so MinIO, R2, Nebius and CoreWeave
storage don't each need an enum value. Its hydration Job would need an image
with the store's tools, and would authenticate with the cache's `authSecret`.

## Alternatives considered

### Limit a volume to one namespace

A label that specifies a namespace could let only that namespace's caches bind
a volume, so one team's cache can't take another team's weights. It would make a
cluster-scoped object act namespaced, which Kubernetes doesn't do for
pre-provisioned volumes. A volume the wrong cache binds is visible in its
`claimRef` and the cache's status, so the limit can come later if that happens
in practice.

### Member template volumes

The member template of a ModelDeployment accepts volumes, so the ML team could
mount an NFS export or a claim there with no new source. That works today, in
an air-gapped fleet too. But a template is the same on every cluster a
deployment uses, so its storage must be identical on all of them, such as one
NFS server they all share. Placement doesn't know which clusters have that
storage, so a replica can land where the mount fails, and no status reports
which clusters can serve. A volume name gives each cluster's storage one handle
that matching and placement can check.
