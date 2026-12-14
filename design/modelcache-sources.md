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
repository ID as it would with no cache, as in
`vllm serve Qwen/Qwen3-Coder-480B-A35B-Instruct`.
The fleet scheduler places replicas only on clusters the cache stages to. A
multi-node engine needs a cache, because every pod in its gang must load the
same weights, and uncoordinated downloads tear files and hit rate limits.

That assumes the weights come from Hugging Face, and that every cluster can
reach it. A team that fine-tunes a model often keeps the result in its own
registry or object store. A platform team may already have copied weights onto
a volume in each cluster with its own tooling. To use a ModelCache, either team
first uploads the weights to a Hugging Face repository, and every cluster then
downloads them again: about 960 GB each for Qwen3-Coder-480B.

A fleet with no internet access can't use a ModelCache at all, because its
hydration Jobs can't reach PyPI or Hugging Face. Without a cache, it has no
supported way to run a model that spans nodes.

Even with internet access, a cached model depends on Hugging Face at startup.
One user's engine, loading from a ModelCache, still checked the remote
repository when it started:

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
- Start a model from any cache offline, with docs and tests that show how.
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

It copies `hub` onto an NFS export in each data center, and creates a volume for
it on each cluster:

```yaml
apiVersion: v1
kind: PersistentVolume
metadata:
  name: qwen3-coder-weights
  labels:
    # The namespace whose caches may bind this volume.
    modelplane.ai/namespace: ml-team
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
              # Omitted for brevity: the recipe's other flags and EFA devices.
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
engine reads, such as a separate tokenizer. Weights that never came from Hugging
Face, such as a fine-tune, get a repository name of the team's choosing. The
team copies the files into `models--<org>--<name>/snapshots/<revision>/` under
any revision name, and writes that name to `refs/main`.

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

- **It's labelled for the cache's namespace.** Its `modelplane.ai/namespace`
  label, the label Modelplane already puts on mirrored namespaces, names the
  cache's namespace.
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
```

### The claim

On each matched cluster Modelplane composes a claim with `volumeName` set. It
copies the volume's storage class, volume mode and volume attributes class,
because Kubernetes leaves a claim `Pending` if any of them differs from its
volume's, plus its access modes and size. For
a volume without a class, the usual air-gapped case, the claim sets
`storageClassName: ""`. Left unset, the DefaultStorageClass admission plugin
would give it the cluster's default class and it would never bind.

A cluster's entry in `status.clusters[]` is `Pending` until the claim is
`Bound`, then `Ready`. The entry also records whether the claim has
`ReadWriteMany`, which the replica reads. There's no hydration Job and no
credential. Deleting the ModelCache deletes its claims and leaves each volume
`Released`, with its weights.

The volume's access modes decide how engines mount it:

- **ReadWriteMany** mounts read-write, as a Hugging Face cache does, because
  engines write tokenizer, compile and lock files into the model directory.
- **ReadOnlyMany** mounts read-only, with `readOnly: true` on both the pod's
  volume and its mount, as GKE requires. On GKE that lets one persistent disk
  serve many nodes without Filestore Enterprise, Modelplane's class there,
  whose shares start at 1 TiB. An engine then needs its own files pointed
  somewhere writable. A test for vLLM and SGLang finds the settings that do
  that, and the docs list them. An engine the test doesn't cover needs a
  ReadWriteMany volume.

### The replica

Today the replica treats every cache as a Hugging Face cache, and derives the
claim's name from the cache's without reading the cache.

Instead, the replica reads the referenced ModelCache from its own namespace. It
mounts the cache's claim at `/mnt/models` with the cache's `subPath`, read-only
unless the cluster's entry records `ReadWriteMany`. It sets `HF_HUB_CACHE` to
the mount for every source, because every source uses that layout. On a Dynamo
cluster it adds ModelExpress's variables for every source as well, because
ModelExpress finds the weights through `HF_HUB_CACHE`.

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

Placement ignores the `Failed` phase, because the TTL controller deletes a
failed hydration Job and Modelplane recreates it. The phase cycles between
`Hydrating` and `Failed`, and placement that read it would move replicas off the
cluster and back each time.

### Offline startup

A model can start from any cache with no access to Hugging Face. The docs cover
what that takes:

- **Every file the engine reads is in the cache**, including the weights,
  tokenizer, config and the loader's index, as [the layout](#the-layout) says.
  A Hugging Face cache downloads the whole repository by default.
- **The engine runs with `HF_HUB_OFFLINE=1`.** Modelplane sets it for every
  source but `HuggingFace`. With a Hugging Face cache, the ML team sets it in
  the engine container's `env`.
- **The engine passes the revision the cache staged** when the cache pins one,
  because a bare repository ID resolves through `refs/main`, which a pinned
  cache may lack.

End-to-end tests serve a Hugging Face cache and a filled volume with
`HF_HUB_OFFLINE=1`, each with the engine command of an uncached deployment.

### Immutable content

The fields that name a cache's content are immutable: `spec.source`,
`spec.persistentVolume`, `huggingFace.repo` and `huggingFace.revision`. A
Hugging Face cache drops its hydration Job once it's `Ready`, so a changed
`repo` or `revision` would leave it serving the old weights while its spec named
new ones. The rules belong to `spec` and test each field with `has()`, so they
also reject setting or unsetting an optional field, such as a first `revision`.
`authSecret` and `clusterSelector` stay editable, and so does `sizeGiB`,
because a claim can grow. A rejected change reads "spec.persistentVolume is
immutable. Create a new ModelCache instead.", matching CapacityReservation's
wording.

## Future improvements

Each later source adds an enum value and a sibling object, as
`PersistentVolume` does, and presents the same cache tree.

An `OCI` source would mount a container image of weights read-only as an
[image volume](https://kubernetes.io/docs/concepts/storage/volumes/#image).
`spec.oci.ref` would require a digest, pinning the weights across nodes without
Modelplane resolving a tag per cluster. The cache would match a cluster once its
InferenceCluster reports that it can mount image volumes. The admin sets that
for each cluster, and on GKE and EKS it defaults on from Kubernetes 1.35,
because Modelplane chooses the node image there. The kubelet mounts image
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
`az://`), an optional endpoint and `sizeGiB`, so MinIO, R2, Nebius and
CoreWeave storage don't each need an enum value. Its hydration Job would need
an image with the store's tools, where today's Job installs `huggingface_hub`
at run time. The Job would authenticate only with the cache's `authSecret`. It
runs as a service account in the team's namespace on each cluster, which
nothing binds to a cloud role today, and binding one through workload identity
needs a design of its own.

## Alternatives considered

### Hugging Face only

With one source, a team can already push its weights to a private Hugging Face
repository and stage them with an `authSecret`, and nothing in Modelplane
changes. But that routes the weights through Hugging Face and downloads them
again on every cluster, and a fleet with no internet access still can't stage
at all.

### Load by path

A `PersistentVolume` cache could hold the model's files at any directory, and
the engine would load them by path, as in `vllm serve /mnt/models`. That's
simpler for the platform team, which could copy a model directory as it is. But
the engine's command would then depend on the cache's source, and moving a
deployment between a Hugging Face cache and a volume would mean editing every
member's command. ModelExpress, which finds weights through `HF_HUB_CACHE`,
wouldn't work with such a cache either. Requiring one layout keeps the command
the same everywhere. It costs one `hf download` flag for weights on the Hub,
and building the tree by hand for weights that aren't.

### Member template volumes

The member template of a ModelDeployment accepts volumes, so the ML team could
mount an NFS export or a claim there with no new source. That works today, in
an air-gapped fleet too. But a template is the same on every cluster a
deployment uses, so its storage must be identical on all of them, such as one
NFS server they all share. Placement doesn't know which clusters have that
storage, so a replica can land where the mount fails, and no status reports
which clusters can serve. A volume name gives each cluster's storage one handle
that matching and placement can check.

### A claim instead of a volume

The ModelCache could refer to a claim the platform team creates and binds. The
claim would have to be in the team's namespace on each cluster, whose hashed
name Modelplane creates only once something of the team's targets that cluster.
Because a cache targets a cluster only once it matches, the claim couldn't
exist before the cache matched, and the platform team would have to find the
hashed namespace on every cluster. Being cluster-scoped, a volume can exist
before any ModelCache does.

### Orphaned claims

Modelplane could leave its claims behind when someone deletes a cache. A
recreated cache would then find the volume still bound to a claim with its
name, and nobody would have to clear a `Released` volume's `claimRef` by hand.
But deleting a cache would also leave a claim on every cluster it matched, with
nothing to remove it.

### Resolved mounts

The replica could learn what to mount without reading the cache. The deployment
could copy the claim and `subPath` into the replica's `modelCacheRef`. That
turns a reference into resolved data, and the replica would infer the source
from the fields present. Or the cache's status could publish, for each cluster,
the pod volumes and environment that read its weights there, and the replica
would copy them without knowing the source. That keeps all knowledge of sources
in one function, but the published schema would grow with each source to cover
`subPath`, read-only mounts, image volumes and pull secrets. For one new source,
reading the cache is smaller, and a published mount can replace it later.

### `HF_HUB_OFFLINE` for Hugging Face caches

Modelplane could set `HF_HUB_OFFLINE=1` on every engine that references a
Hugging Face cache too, making offline startup the default for every source.
That breaks an engine that fetches a second repository at startup, such as a
separate tokenizer, while a deployment can reference only one cache. A volume
contains whatever repositories its tree has, so the same risk doesn't apply
there. Documenting the setting for Hugging Face caches leaves the choice to the
ML team, which knows what its engine fetches.
