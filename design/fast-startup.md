# Fast engine startup

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass

## Summary

A new engine pod spends minutes before it can answer a request, as [Snapshot's
measurements](https://github.com/ai-dynamo/snapshot#readme) show. It reads the
model's weights into GPU memory, then initializes the engine: CUDA context,
kernel autotuning, CUDA graph capture, KV cache sizing. Every new pod pays that
cost again, though every pod of an engine does the same work and ends in the
same state.

I propose speeding up both phases.

- **Weights.** An InferenceCluster's cache configuration lists the
  [Model Streamer](https://github.com/dsx-ai-factory/model-streamer) settings
  that suit its storage. Modelplane sets them on every engine that references a
  ModelCache, and an engine uses them when it loads with `runai_streamer`.
- **Startup.** On a cluster with
  [Snapshot](https://github.com/ai-dynamo/snapshot) installed, Modelplane
  checkpoints an engine that opts in once it's ready, GPU memory included.
  Later pods of that engine restore the checkpoint instead of starting cold.
  Snapshot's vLLM benchmark on B200 restores in seconds where a cold start
  takes minutes.

The ML team opts in on the engine, with the loader in its command and a
`snapshot` block that says how to checkpoint it:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: qwen3-8b
  namespace: ml-team
spec:
  replicas: 2
  template:
    spec:
      modelCacheRef:
        name: qwen3-8b
      engines:
      - name: qwen3-8b
        copies: 4
        # Checkpoint this engine once it's ready, and restore later pods from
        # the checkpoint. The hooks are optional. vLLM's checkpoint routes
        # say when it's safe to checkpoint, and resume it after a restore.
        snapshot:
          checkpointReadinessProbe:
            httpGet:
              path: /checkpoint/status
              port: 8000
          postRestore:
            httpPost:
              path: /checkpoint/restore
              port: 8000
        members:
        - role: Standalone
          nodeSelector:
            devices:
            - name: gpu
              count: 1
              # Selectors omitted for brevity.
          template:
            spec:
              containers:
              - name: engine
                image: vllm/vllm-openai:v0.23.0
                args:
                - "--model=Qwen/Qwen3-8B"
                - "--served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)"
                - "--load-format=runai_streamer"
                - "--checkpoint-prepare-on-startup"
                env:
                # Read the model from the cache only, as Snapshot's examples do.
                - name: HF_HUB_OFFLINE
                  value: "1"
```

## Background

Modelplane already moves weights close to the GPUs. A ModelCache stages a model
on ReadWriteMany storage on each cluster, and every engine pod mounts it at
`/mnt/models`, as [modelcache.md](./modelcache.md) describes. On a Dynamo
cluster, ModelExpress lets later pods pull weights from a peer over RDMA.

A cache only helps if the engine reads it quickly. With its default loader an
engine reads a large model from shared file storage slowly enough that a cache
can make startup slower than fetching the model directly. Model Streamer reads
SafeTensors files with many concurrent reads and hands tensors to the engine as
they arrive. vLLM and SGLang use it with `--load-format=runai_streamer`, and
Modelplane's docs already recommend it for EFS-backed caches. Its throughput
depends on more than 30 [environment
variables](https://github.com/dsx-ai-factory/model-streamer/blob/main/docs/src/env-vars.md),
for read concurrency, queue depth, I/O strategy and memory limits. The right
values depend on the storage, which the platform team chooses, not on the model,
which the ML team chooses. Today each ML team finds the values by trial and
error.

Weights are only part of the startup. After loading, the engine initializes
CUDA, autotunes kernels, captures CUDA graphs and sizes its KV cache. That work
is the same for every pod of an engine version on the same GPU, and it takes
minutes for a large model. A pod pays it whenever it's created, as when an
engine scales out or a node fails.

Snapshot checkpoints a running GPU pod's process, CPU memory and GPU memory with
[CRIU](https://criu.org) and `cuda-checkpoint`, and restores it into a new pod
on any node with the same GPU model and driver. It provides the checkpoint and
restore primitives and leaves to its integrator which pods to checkpoint, when,
and which pods restore. NVIDIA Run:ai and Dynamo integrate it today. A Dynamo
deployment turns it on per component, and Dynamo's operator captures and
restores that component's pods. Modelplane knows each engine's pod template, the
pool it runs on and when its pods become ready, which is what an integrator
needs on a cluster without Dynamo.

## Goals

- An engine loading from a ModelCache uses streamer settings tuned to its
  cluster's storage, with no tuning by the ML team.
- A single-node engine that opts in restores later pods from a checkpoint, on
  either serving stack.
- The same ModelDeployment works on a cluster without Snapshot or without
  tuned streamer settings.
- Modelplane never rewrites an engine's command or picks its loader.

Multi-node engines start cold as they do today.

## Proposal

### Streamer settings on the cluster

The cache block of an InferenceCluster gains `loaderEnv`, a list of environment
variables Modelplane sets on every engine container that references a ModelCache
on that cluster:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: eks-us-east
spec:
  # Install Snapshot, with its store on the cache StorageClass unless
  # storageClassName says otherwise.
  snapshot: {}
  cluster:
    source: Existing
    existing:
      secretRef:
        name: eks-us-east-kubeconfig
      cache:
        storageClassName: efs-sc
        # The EFS concurrency Modelplane's ModelCache docs recommend.
        # Engines that load with runai_streamer read it. Others ignore it.
        loaderEnv:
        - name: RUNAI_STREAMER_CONCURRENCY
          value: "16"
```

Only Model Streamer reads these variables. Setting them on every engine is safe,
as setting the ModelExpress variables is on a Dynamo cluster. An ML team can
still override a value for one model. An env var in the engine's template
overrides `loaderEnv`, and vLLM's `--model-loader-extra-config` overrides both,
because vLLM writes it into the environment.

For storage Modelplane provisions itself, such as Filestore on GKE, Modelplane
sets `loaderEnv` to values measured on that storage with Model Streamer's
benchmark tools. On an existing cluster the platform team sets them. On a Dynamo
cluster, later pods load weights from peers through ModelExpress, so the
streamer settings speed up only the first pods.

### Checkpoint and restore with Snapshot

An InferenceCluster opts into Snapshot with the `snapshot` block shown above.
Modelplane installs one Snapshot per cluster, with its store on ReadWriteMany
storage. On a Dynamo cluster it also turns on the Dynamo operator's checkpoint
support, which uses that install. A checkpoint contains the engine's process
memory, including any token in its environment, so Modelplane limits the store's
`allowedNamespaces` to the namespaces it serves engines in.

An engine opts in with a `snapshot` block. `snapshot: {}` is enough. The block
can also contain Snapshot's own lifecycle hooks: a `checkpointReadinessProbe`
saying when the engine is safe to checkpoint, and a `postRestore` action that
resumes it. Without a probe, Snapshot checkpoints once the container is Ready.
An engine that writes Snapshot's sentinel files instead of serving HTTP routes
sets `file` in place of `httpGet` and `httpPost`.

Snapshot applies to an engine with one member, on a cluster that installs
Snapshot. Elsewhere Modelplane ignores the block, and reports why in the
replica's status. Each serving stack restores in its own way, and a
ModelDeployment that spans both stacks restores on each.

#### On a Standard cluster

Modelplane passes the hooks to Snapshot unchanged. The engine's life on a
cluster goes like this.

1. Modelplane composes the engine's Deployment as it does today, and its pods
   start cold.
2. Alongside it, Modelplane composes a Snapshot `SnapshotJob` from the same
   pod template. The job runs one more copy of the engine on the same pool,
   waits for the checkpoint readiness probe, checkpoints it into a
   `PodSnapshot` and exits. For those minutes it uses one copy's worth of
   GPUs. On a full pool its pod waits Pending, and the engine's pods keep
   starting cold until it runs.
3. Once the `PodSnapshot` is ready, Modelplane renders the engine's pod
   template in Snapshot's restore shape: the `nvidia.com/restore-from`
   annotation, the control volume, and a startup gate that holds the engine's
   probes until the restore completes. The Deployment rolls, one pod at a
   time, and each new pod restores. An engine with one copy is down for one
   restore.
4. Every pod the Deployment creates after that restores: scale-out, a pod
   replaced after a node failure, and a pod rescheduled after a drain.

The snapshot belongs to one version of the engine on one pool, and every replica
on that pool shares it. Modelplane names it for a hash of the engine's pod spec,
without its metadata, and the pool. An edit to the template, or a move to a pool
with different GPUs, captures a new one. Pods start cold until it's ready.
Modelplane deletes a version's snapshot once no pod of that version remains.

A restore that fails falls back to a cold start. Snapshot's agent runs the
container's own command in the same pod. The pod comes up as it would without
Snapshot. That covers a node whose driver differs from the one the checkpoint
ran on. A restored engine that later exits starts again cold, from its own
command, in the same pod.

#### On a Dynamo cluster

Each engine is a component of the replica's Dynamo deployment. Modelplane sets
the component's `experimental.checkpoint.enabled` with `startupPolicy:
Immediate`, and Dynamo's operator does the rest. Pods start cold while the
capture runs, and only pods created after it restore, without restarting the
running ones. Dynamo's own engine wrapper decides when vLLM or SGLang is safe to
checkpoint, so Dynamo ignores the hooks.

Dynamo names a checkpoint for its Dynamo deployment, and Modelplane composes one
per replica. So each replica on a Dynamo cluster captures its own snapshot, at
the cost of one copy's GPUs per replica.

#### Status

The ModelReplica's status reports each engine's snapshot. Here a two-node engine
asked for one:

```yaml
status:
  engines:
  - name: glm
    snapshot:
      phase: Unsupported   # Capturing, Ready, Failed or Unsupported
      message: Snapshot restores engines with one member only.
```

A restored pod skips the weight load, since its weights come back with its GPU
memory. The streamer settings speed up the pods that still start cold: the first
pods of each engine version, and the capture itself.

## Future improvements

**Multi-node engines.** Snapshot checkpoints groups of pods together with a
`PodGroupSnapshot`. Once it restores across nodes, a LeaderWorkerSet engine can
restore as a gang, with the same `snapshot` block.

**Restore on a new cluster.** A snapshot store in object storage can serve
every cluster whose pools share a GPU model and driver. The first pods of a
replica on a new cluster could then restore instead of starting cold.

**Snapshot-aware placement.** The scheduler could prefer a pool that already
has a ready snapshot for the engine. A new replica there starts warm.

**Streaming from object storage.** Model Streamer reads S3, GCS and Azure Blob
Storage directly. A ModelCache source could reference a bucket that engines
stream from, with no staging, using the same `loaderEnv`.

## Alternatives considered

### Add the restore annotation at pod admission

NVIDIA Run:ai adds `nvidia.com/restore-from` in a mutating webhook when it
admits each pod. The Deployment's template never changes, so the switch to
restoring rolls no pods, and pods created before the snapshot is ready start
cold.

Modelplane doesn't run admission webhooks on workload clusters. A webhook is on
the path of every pod creation, and needs its own certificates, availability and
failure policy. Rendering the restore annotation, volume and startup gate into
the template costs one rollout per engine version, and each pod in that rollout
restores.

### Checkpoint a serving pod

Snapshot can checkpoint a running pod directly. Checkpointing quiesces the
engine, so a serving pod would drop out of its pool for the length of the
checkpoint. A `SnapshotJob` runs a pod that never serves, at the cost of one
copy's GPUs for a few minutes.

### Recognize engines and inject their checkpoint settings

Modelplane could detect vLLM or SGLang from the image or command and add the
checkpoint flag and hooks itself. Engines change their checkpoint flags and
routes between releases, and Modelplane would trail each one. The ML team
already writes the engine command, and the `snapshot` block sits beside it.

### Typed streamer fields

Modelplane could validate typed fields, such as `concurrency` and `queueDepth`,
in place of `loaderEnv`. Typed fields would trail Model Streamer by a release,
since it adds variables between releases. An env list passes through what the
platform team measured.

### Get Snapshot only from Dynamo

Modelplane could restore engines only on Dynamo clusters, where Dynamo already
integrates Snapshot. A Standard cluster composes Deployments, and has no Dynamo
deployment to integrate it. Snapshot's `SnapshotJob` and restore annotation do
the checkpoint and restore work, so on Standard Modelplane composes Snapshot's
own objects and rebuilds none of its machinery. Requiring Dynamo would leave
Standard clusters starting every pod cold.
