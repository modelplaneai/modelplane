# ModelCache sources

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass
**Issues:** [#698](https://github.com/modelplaneai/modelplane/issues/698), [#512](https://github.com/modelplaneai/modelplane/issues/512), [#530](https://github.com/modelplaneai/modelplane/issues/530)

Code paths below are relative to the repository root.

## Summary

A `ModelCache` stages from HuggingFace and nowhere else. This design adds
sources for storage the organization controls, and lets a cached model start
with no HuggingFace access.

The 0.8 release adds one source, an existing `PersistentVolume` the platform
team filled. Modelplane binds its own claim to that volume on each cluster that
has it, and places replicas only there. 0.8 also documents and tests offline
startup. A team with weights on a volume, or a fleet with no internet access,
can then serve from Modelplane:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelCache
metadata:
  name: kimi-k2
  namespace: ml-team
spec:
  source: PersistentVolume
  persistentVolume:
    volumeName: kimi-k2-weights
    subPath: hub
```

The engine command doesn't change. It still passes
`--model=moonshotai/Kimi-K2-Instruct`, as it would with a `HuggingFace` cache or
none.

OCI registries and object stores come after 0.8.

## Problem

`spec.source` has one value, `HuggingFace`
(`apis/modelcaches/definition.yaml:38`). A team whose weights live in
Artifact Registry, ECR or their own registry pushes them to HuggingFace first.
A team whose weights are already on a volume, and any fleet with no internet
access, can't use a ModelCache at all. A cached model also still contacts
HuggingFace when it starts (#530).

## Goals

- Serve a model from a volume the platform team filled, in 0.8.
- Place replicas only on clusters where the source can exist: a storage class
  for `HuggingFace`, the named volume for `PersistentVolume`.
- Start a model from a `HuggingFace` cache with no HuggingFace access,
  documented and tested.
- Leave room for OCI and object-store sources without reworking 0.8's API.

## Non-goals

- Modelplane creating or filling the platform team's volume.
- Moving weights between clusters.
- The mount contract from
  [#574](https://github.com/modelplaneai/modelplane/pull/574).
- ModelPack artifacts. The kubelet can't mount them without a separate CSI
  driver, and OCI images cover registries first.

## Background

The cache matches clusters that report a provider config and an effective RWX
StorageClass (`functions/compose-model-cache/function/fn.py:304`). On each it
composes a ReadWriteMany PVC in the mirrored namespace
(`child_name("mp", <namespace>)`, `fn.py:196`) and a hydration Job that
`hf download`s the repository into it (`fn.py:132`). The Job has a 180-second
TTL, and its Object keeps `Create`. The function recreates a failed Job
(`fn.py:97,106`). Each `status.clusters[]` entry has `name`, `phase`
(`Pending | Hydrating | Ready | Failed`) and `message`
(`apis/modelcaches/definition.yaml:115`). The mirrored namespace exists only
once some team object reaches the cluster
(`functions/compose-inference-cluster/function/fn.py:639`).

When a cache sets `huggingFace.authSecret`, the function copies only the
referenced key into a Secret on each cluster
(`functions/compose-model-cache/function/fn.py:374`, `fn.py:421`), holds the
Job back until it resolves (`fn.py:340`), and deletes the copy once the
cluster is `Ready`.

`compose-model-replica` never reads the cache's spec. The replica inherits
`modelCacheRef` verbatim from the deployment
(`apis/modelreplicas/definition.yaml:81`). The replica computes the PVC name
with `cache_pvc_name()`, mounts it read-write at `/mnt/models`
(`functions/compose-model-replica/function/backends/base.py:91`), and sets
`HF_HUB_CACHE=/mnt/models` (`base.py:113`), because engines write tokenizer,
compile and lock files into the model directory. On Dynamo, `modelexpress_env`
and `modelexpress_security_context` add the `MX_*` variables and `IPC_LOCK` for
any referenced cache, and rely on `HF_HUB_CACHE` (`base.py:154`, `base.py:198`).

Placement narrows candidates to the cache's selector and drops clusters
without cache storage. A replica then can't land where the PVC doesn't exist
(#186; `functions/compose-model-deployment/function/fn.py:255`).

## Proposal

### The PersistentVolume source (0.8)

`spec.source` gains `PersistentVolume`, with a sibling object required by CEL,
as `huggingFace` is. It takes `volumeName`, the cluster-scoped volume the
platform team created and filled on each workload cluster, and an optional
`subPath`. The platform team can create the volume
before the cache exists, with the same name on each cluster that holds the
weights. That is the air-gapped path: nothing in it reaches the internet.

**Layout.** The volume stores a HuggingFace cache tree at `subPath`, the layout
`hf download` writes without `--local-dir`:
`models--<org>--<name>/snapshots/<revision>/`, and `refs/main` naming that
revision, because a bare repository ID resolves through it offline. The tree
contains every repository the engine reads, such as a separate tokenizer. Every
source other than `HuggingFace` presents this layout. An engine command then
refers to the model the same way with any of them, or with no cache
([#407](https://github.com/modelplaneai/modelplane/issues/407)). A pinned
`HuggingFace` cache may have no `refs/main`. Its engine passes the revision.
Weights that never came from HuggingFace, such as a fine-tune, get a repository
name of the team's choosing.

**Matching.** The cache observes the named volume on each cluster its selector
picks. A volume is cluster-scoped, and the cache binds it only if it meets every
condition:

- It has the label `modelplane.ai/namespace` set to the cache's namespace, the
  label Modelplane already puts on mirrored namespaces.
- Its `persistentVolumeReclaimPolicy` is `Retain`. `Delete` and `Recycle` would
  remove the weights when the cache goes.
- Its access modes include `ReadWriteMany`, or `ReadOnlyMany` without
  `ReadWriteOnce`, so replicas on many nodes can mount it. CSI rejects a volume
  that has both `ReadOnlyMany` and `ReadWriteOnce`.
- It is `Available` with no `claimRef`, or its `claimRef` refers to this
  cache's claim with an empty UID or the claim's current UID.

The conditions gate only binding. Once the cache's claim is `Bound`, editing the
volume doesn't unmatch the cluster or delete the claim. A volume that fails a
condition leaves the cluster unmatched, such as one without the label, one
pre-bound to another claim, or one `Released`. The claim's name derives from the
cache's, so a `Released` volume's `claimRef` can refer to a recreated cache's
claim with an old UID. The cache's `ClustersMatched` condition names each
unmatched cluster and every condition its volume fails. After recreating a
cache, or narrowing then widening its selector, the platform team clears the
`claimRef` of the `Released` volume, and the condition says so. The cache
composes nothing on that cluster. `status.clusters[]` lists only matched
clusters, so placement drops the others the way it drops a cluster without
storage today. No replica can serve from a cluster without the volume, so this
evicts nothing.

**The claim.** On each matched cluster, Modelplane composes a claim in the
mirrored namespace with `volumeName` set, so it binds to that volume only. It
copies the volume's access modes, size, `storageClassName`, `volumeMode` and
`volumeAttributesClassName`, because the PV controller leaves a claim `Pending`
if any of the last three differs. For a volume with no class, the usual
air-gapped case, the claim sets `storageClassName: ""`. Left unset, the
DefaultStorageClass admission plugin would write the default class onto it.
Deleting the ModelCache deletes the claim and leaves the volume `Released`.

**Phase.** `Pending` until the claim is `Bound`, then `Ready`. The entry also
records whether the claim has `ReadWriteMany`, which the replica reads. There's
no hydration Job and no credential. An empty or incomplete volume fails only
when the engine starts.

**Access modes.** `ReadWriteMany` mounts read-write, as today. Without it the
volume mounts read-only, so a GKE persistent disk can serve many nodes without
Filestore's 1 TiB minimum. GKE needs `readOnly: true` on both the volume and
the mount. It works only for an engine that loads from a read-only path with
its own caches pointed elsewhere. 0.8 adds that test for vLLM and SGLang, and
the same test gates OCI. The docs list the variables the test finds that move
each engine's tokenizer, compile and lock files off the mount.

**The replica.** `compose-model-replica` reads the referenced ModelCache in its
own namespace as a required resource. `modelCacheRef` stays a reference. The
function mounts the cache's claim with its `subPath`, read-only unless its
cluster's entry records `ReadWriteMany`. `cache_env` sets `HF_HUB_CACHE` for
every source, because every source uses that layout. For every source other than
`HuggingFace` it also sets `HF_HUB_OFFLINE=1`. The cache is then the only source
of the weights. An engine with network access can't pull a newer commit from the
Hub, or another repository that shares a fine-tune's name. ModelExpress works
with every source, because it reads through `HF_HUB_CACHE` and keys on the
cache's name (`base.py:190`).

### Placement (0.8)

Placement changes in 0.8. `resolve_cache_footprint` returns the cache's matched
clusters from `status.clusters[]`, with its selector labels, for every source,
and placement drops its RWX storage-class filter. A `HuggingFace` cache already
lists only clusters with an RWX class, and an air-gapped cluster with the volume
and no RWX class then gets replicas. For `HuggingFace`, placement keeps matched
clusters whatever their phase. For `PersistentVolume`, it keeps a cluster only
once its entry is `Ready`, because a `Pending` claim can't mount, and there's no
Job to flap. `Failed` stays a status signal. The function recreates the
hydration Job after its TTL, so a placement rule on `Failed` would flap. The
`NoCacheStorage` message names each source's requirement.

### Offline startup (0.8 docs and test)

An air-gapped fleet has to start a model from a cache without HuggingFace. The
docs say what that takes:

- **The cache contains every file the engine reads**: weights, tokenizer,
  config, and the loader's index. A default cache downloads the whole
  repository. A second repository, like a gated tokenizer, needs its own cache
  first ([#281](https://github.com/modelplaneai/modelplane/issues/281)).
- **The engine gets `HF_HUB_OFFLINE=1`** in its container `env`, so
  `huggingface_hub` doesn't call huggingface.co. `HF_HUB_CACHE` already
  resolves the snapshot.
- **The engine passes the revision the cache staged.** A bare repository ID
  resolves at the default branch.

End-to-end tests serve a `HuggingFace` cache and a filled volume with
`HF_HUB_OFFLINE=1`, each with the engine command of an uncached deployment.

Modelplane doesn't set `HF_HUB_OFFLINE` for a `HuggingFace` cache. It would
break an engine that fetches a second repository at startup, like kimi-k2's
tokenizer.

### OCI (after 0.8)

A registry holds weights as a container image, which the kubelet mounts as an
image volume. OCI starts there, after 0.8's read-only test passes. The image
uses the same cache tree as a volume.

```yaml
spec:
  source: OCI
  oci:
    ref: us-docker.pkg.dev/ml-team/models/qwen3-8b@sha256:<digest>
```

**Pinning.** `ref` requires a digest. Nodes in a group then load the same
weights, and Modelplane doesn't run a per-cluster resolver.

**Matching.** The cache matches a cluster only if it can mount image volumes.
The InferenceCluster reports that capability in its status, and matching reads
it. The status comes from `cluster.<source>.cache.imageVolumes`, which the admin
sets to vouch for the runtime. `Existing` already has a `cache` block, beside
its `storageClassName`. Each provisioned source gains one, which holds both
fields, as `design/modelcache.md` describes for the override. On GKE and EKS
`imageVolumes` defaults to true from Kubernetes 1.35, where the `ImageVolume` feature gate is
on by default, because Modelplane chooses the node image, and so the runtime, on
those clouds. Elsewhere it defaults to false.

**Read-only.** The kubelet mounts image volumes read-only, so OCI waits for the
read-only test to pass. If it can't, OCI hydrates into a PVC instead, as #411
did.

**Credentials.** `authSecret` is optional. On GKE and EKS the kubelet pulls from
Artifact Registry and ECR with the node's identity, which Modelplane already
configures, and Modelplane doesn't copy a secret. ECR tokens expire after 12
hours, so a copied `.dockerconfigjson` would go stale. For other registries,
`authSecret` names a pull secret that Modelplane copies to each matched cluster
and keeps while the cache exists, because the kubelet pulls at every pod start.

**Pull scope.** The kubelet pulls as the node, so any namespace on a cluster
can mount any image the node can read. A member template's engine `image` and
`imagePullSecrets` already have that scope, so OCI doesn't widen access.

**Status.** `Ready` once matched. A failed pull at pod start is a pod event and
a replica condition, not cache status.

### Object stores (after 0.8)

One `ObjectStore` source stages like `HuggingFace`, with a different fetch
command. The URI's prefix uses the same cache tree as a volume, and the Job
copies it as-is. It takes a URI (`s3://`, `gs://`,
`az://`) and an optional endpoint, so MinIO, R2, Nebius and CoreWeave storage
don't need a new enum value. It needs the hydration image from
[#115](https://github.com/modelplaneai/modelplane/issues/115) first. The
hydration Job authenticates only with the cache's `authSecret`. Its service
account in the mirrored namespace has no cloud role, and binding one through
workload identity needs its own design.

```yaml
spec:
  source: ObjectStore
  objectStore:
    uri: s3://ml-team-weights/models/qwen3-8b/
    endpoint: https://storage.example.com
    sizeGiB: 200
```

### Immutability

A cache stages its content once, so the fields that name the content are
immutable, `spec.source` included. The content rules are on `spec` and use
`has()`. A transition rule on an optional field doesn't run when an update sets
or unsets it, such as a first `huggingFace.revision`. `authSecret` and
`clusterSelector` stay editable. The messages follow the repo's wording:
"spec.persistentVolume is immutable. Create a new ModelCache instead."
(`apis/capacityreservations/definition.yaml:61`). 0.8 adds one rule per
field: `spec.source`, `spec.persistentVolume`, and `huggingFace.repo` and
`huggingFace.revision`. `huggingFace.sizeGiB` stays editable, because a claim
can grow.

## Risks and mitigations

- **A volume name that differs per cluster** leaves that cluster unmatched. The
  docs say to use one name, and the cache's selector can narrow clusters.
- **An incomplete volume fails late**, at engine start. The docs list what the
  volume must hold, and the replica's condition reports the engine's error.
- **A volume in the wrong layout fails at engine start.** The docs show the
  `hf download` command that writes it, and the replica's condition reports
  the engine's error.
- **OCI on each node costs node disk, registry egress and cold-start time**,
  and image garbage collection can evict weights. OCI waits on the read-only
  test and keeps PVC hydration as its fallback.

## Alternatives considered

**A claim the user creates in the mirrored namespace.** The user can't create
it before the cache lists the cluster, and has to find a hashed namespace on
every cluster. Naming a cluster-scoped volume avoids both.

**Mount the volume through template volumes
([#691](https://github.com/modelplaneai/modelplane/pull/691)).** That works
without a new source, but it doesn't report per-cluster status, guide placement
or document offline startup.

**Copy the resolved claim into `modelCacheRef`.** It turns a reference into
resolved data and grows the field one source at a time. Reading the cache
keeps one source of truth.

**Evict on `Failed`.** It would move replicas off and back each time the
function recreates the hydration Job, and a replica on such a cluster may be
serving.

**Implement #574's mount contract first.** 0.8 needs only a claim and
`subPath`. The contract can take them over later.

**Hydrate OCI into the PVC ([#411](https://github.com/modelplaneai/modelplane/pull/411)).**
It keeps the RWX claim and its costs ([#204](https://github.com/modelplaneai/modelplane/issues/204),
[#414](https://github.com/modelplaneai/modelplane/issues/414)), but works with
engines that write into the model directory. It is the fallback.

**One enum value per object store or OCI artifact kind.** Vendors and kinds
multiply. A URI and a digest cover them.
