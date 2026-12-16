# Fast engine startup

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass

## Summary

A new engine pod spends minutes before it can answer a request, as [Snapshot's
measurements](https://github.com/ai-dynamo/snapshot/blob/main/docs/overview/performance.md)
show. It reads the model's weights into GPU memory, then initializes the engine:
CUDA context, kernel autotuning, CUDA graph capture, KV cache sizing. Every new
pod repeats that work, though every pod of an engine does the same work and ends
in the same state.

I propose speeding up both phases.

- **Weights.** Modelplane knows which storage backs each cluster's ModelCache,
  and sets [Model Streamer](https://github.com/dsx-ai-factory/model-streamer)
  settings measured on that storage on every engine that references a
  ModelCache. An engine uses them when it loads with `runai_streamer`.
- **Startup.** On a cluster with
  [Snapshot](https://github.com/ai-dynamo/snapshot) installed, Modelplane
  checkpoints an engine that opts in, GPU memory included, and restores its
  later pods from the checkpoint instead of starting them cold. In Snapshot's
  B200 measurements, a restore takes 4 to 30 seconds where a cold start takes
  one and a half to six and a half minutes.

The ML team opts in on the engine. The loader is in its command, and a
`checkpoint` block names the method and says how to prepare the engine for a
checkpoint and resume it:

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
        # Restore later pods from a checkpoint. snapshot: {} is enough. These
        # requests use vLLM's checkpoint routes to release the KV cache before
        # the checkpoint and take it back after a restore.
        checkpoint:
          method: Snapshot
          snapshot:
            preCheckpoint:
              httpPost:
                path: /checkpoint/prepare
                port: 8000
            checkpointReadinessProbe:
              httpGet:
                path: /checkpoint/status
                port: 8000
            lifecycle:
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
                image: vllm/vllm-openai:v0.35.0
                args:
                - "--model=Qwen/Qwen3-8B"
                - "--served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)"
                - "--load-format=runai_streamer"
                # vLLM's checkpoint routes release memory through sleep mode.
                - "--enable-sleep-mode"
                env:
                # Hugging Face Hub clients hold TCP connections open, and a
                # checkpoint can't contain one. Read the model from the cache.
                - name: HF_HUB_OFFLINE
                  value: "1"
```

## Background

Modelplane already moves weights close to the GPUs. A ModelCache stages a model
on ReadWriteMany storage on each cluster, and every engine pod mounts it at
`/mnt/models`, as [modelcache.md](./modelcache.md) describes.

A cache only helps if the engine reads it quickly. From an EFS-backed cache,
vLLM's default loader reads a large model's weights in tens of minutes. Model
Streamer reads SafeTensors files with many concurrent reads and hands tensors to
the engine as they arrive, and brings that load to minutes. Modelplane's
ModelCache docs recommend it on EFS. vLLM and SGLang use it with
`--load-format=runai_streamer`. Its throughput depends on more than 30
[environment
variables](https://github.com/dsx-ai-factory/model-streamer/blob/main/docs/src/env-vars.md),
whose right values depend on the storage, not the model. Today each ML team
finds them by trial and error.

Weights are only part of the startup. After loading, the engine initializes
CUDA, autotunes kernels, captures CUDA graphs and sizes its KV cache. That work
is the same for every pod of an engine version on the same hardware, and it
takes minutes. A pod pays it whenever it's created, as when an engine scales out
or a node fails.

Snapshot checkpoints a running GPU pod's process, CPU memory and GPU memory with
[CRIU](https://criu.org) and `cuda-checkpoint`, and restores it into a new pod.
Before it restores, it compares the new pod and node with the ones it
checkpointed, down to the image digest, kernel, CPU features, GPU model and
count, driver, limits and mounts. The integrator chooses which pods to
checkpoint, when, and which snapshot each new pod restores. NVIDIA Run:ai and
Dynamo integrate it this way today.

Engines are converging on one HTTP contract for a checkpoint, described in
[vLLM's RFC](https://github.com/vllm-project/vllm/issues/60422). An engine
releases its KV cache on `/checkpoint/prepare`, reports when it's safe to
checkpoint on `/checkpoint/status`, and takes its memory back on
`/checkpoint/restore`. vLLM serves all three from v0.34.0. A checkpoint of a
prepared engine leaves out the KV cache.

## Goals

- An engine loading from a ModelCache uses streamer settings tuned to its
  cluster's storage, with no tuning by the ML team.
- A single-node engine that opts in restores its later pods from a checkpoint,
  on either serving stack.
- A pod restores only onto hardware its checkpoint matches, and otherwise
  starts cold.
- The same ModelDeployment works on a cluster without Snapshot.
- Modelplane never recognizes an engine, rewrites its command or picks its
  loader.

## Proposal

### Streamer settings from the storage

Modelplane keeps Model Streamer settings measured on each kind of storage, keyed
by the CSI provisioner of the cache's StorageClass. The cluster agent reports
the provisioner in the InferenceCluster's `status.cache.provisioner`. Modelplane
sets the matching settings as env on every engine container that references a
ModelCache on that cluster. They start with `RUNAI_STREAMER_CONCURRENCY=16` for
`efs.csi.aws.com`, the concurrency Modelplane's ModelCache docs recommend on
EFS.

Model Streamer's benchmark and sweep tools measure the rest, starting with
Filestore. Storage with no measured settings gets none, and engines load as they
do today. Only Model Streamer reads these variables, so other engines ignore
them. An env var in the engine's template overrides Modelplane's. vLLM's
`--model-loader-extra-config` overrides the concurrency and memory limit.

### Opting an engine into checkpoints

A restored engine doesn't load weights at all, so streamer settings speed up
only the pods that start cold. Checkpoints speed up the rest.

An engine opts in with a `checkpoint` block. Its required `method` says how to
checkpoint and restore the engine, and `Snapshot` is the only method today. The
engine picks the method because each method's settings describe the engine. The
sibling `snapshot` block says how to prepare the engine for a checkpoint and
resume it, and `snapshot: {}` is enough:

- `preCheckpoint` is a request Modelplane sends the engine in the capture pod
  once it's ready.
- `checkpointReadinessProbe` says when it's safe to checkpoint. Without it,
  Snapshot uses the engine container's readiness probe.
- `lifecycle.postRestore` resumes the engine after a restore.

The last two are Snapshot's own types, passed through unchanged with Snapshot's
schema, pinned to the version Modelplane installs. An engine without checkpoint
routes uses `snapshot: {}`, and its checkpoint includes its KV cache. An engine
that opts in must close its network connections before it's checkpointed. The
example reads the model offline for that reason.

Snapshot restores single-node engines. An engine with more than one member
starts cold, and the replica's status says so.

### Supporting a method on a cluster

A cluster supports a method once its InferenceCluster names it. For `Snapshot`,
Modelplane installs Snapshot's chart, with its snapshot store on the cache's
StorageClass unless the `snapshot` block names another:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: eks-us-east
spec:
  checkpoint:
    method: Snapshot
    snapshot: {}
  cluster:
    source: Existing
    existing:
      secretRef:
        name: eks-us-east-kubeconfig
      cache:
        storageClassName: efs-sc
```

Snapshot runs a privileged agent on every GPU node and needs a recent driver,
container runtime and GPU Operator. It stages each checkpoint in the node's
memory. A GPU node needs memory for that on top of what its engine uses. The
InferenceCluster's `CheckpointReady` condition reports whether the agent runs on
the cluster's GPU nodes.

The fleet scheduler places replicas as it does today. A replica on a cluster
that doesn't support its engine's method starts cold, and its status says
`Unsupported`. The same ModelDeployment restores where it can and starts cold
everywhere else.

### Capture

A snapshot belongs to one version of an engine on one kind of node. Its key
combines the engine's pod spec, with the image resolved to its digest, and the
driver, kernel, GPU and CPU of the pool's nodes, which GPU Operator and Node
Feature Discovery publish as node labels. These are what Snapshot compares
before it restores. Every replica on the cluster with the same key shares one
snapshot. Snapshot's own restore key
([ai-dynamo/snapshot#1544](https://github.com/ai-dynamo/snapshot/issues/1544))
replaces Modelplane's once Snapshot publishes it, so the two can't disagree.

For a key with no snapshot, Modelplane runs one more copy of the engine as a
`SnapshotJob` on the pool. It sends the `preCheckpoint` request once the engine
is ready, and Snapshot checkpoints the engine and ends the copy. For those
minutes the capture uses one copy's GPUs. On a full pool it waits, and the
engine's pods keep starting cold. Modelplane deletes a snapshot once no replica
uses its key.

### Restore

Once a snapshot is ready, Modelplane renders the engine's pod template in
Snapshot's restore form, with node affinity for the labels in its key. The
restore form is part of the pod template. The Deployment rolls one pod at a time
to apply it, and each new pod restores. That's one rollout per engine version,
and an engine with one copy is down for one restore. From then on, a scale-out,
a pod replaced after a node failure and a pod rescheduled after a drain all
restore.

Upgrading a pool's nodes changes their labels and so the key. Pods restore on
nodes that still match, and the upgraded nodes get a snapshot of their own.

When restores for a key fail, Modelplane marks its checkpoint `Failed` and
renders the cold template again. It doesn't capture that key again, so a failure
can't loop. A new engine version or a node change makes a new key, which
captures afresh. An engine that exits in a restored pod crash-loops, since
Snapshot doesn't yet restore a restarted container
([ai-dynamo/snapshot#884](https://github.com/ai-dynamo/snapshot/pull/884)), and
a Deployment doesn't replace a crash-looping pod. Someone must delete the pod.

### Status

The ModelReplica reports each engine's checkpoint:

```yaml
status:
  engines:
  - name: qwen3-8b
    checkpoint:
      phase: Ready      # Capturing, Ready, Failed or Unsupported
      podSnapshot: qwen3-8b-7f3c9a1e
      message: ""
```

### Security

A checkpoint contains the engine's process memory, including any token in its
environment, and Snapshot doesn't encrypt it. Modelplane keeps checkpoints in
the cluster's own store and never copies them off the cluster.

vLLM serves its checkpoint routes on the engine's port without authentication,
so any client with network access to the port can pause the engine. Modelplane's
gateway doesn't forward `/checkpoint/` paths to an engine that opts in. Snapshot
tracks an API key for those routes in
[ai-dynamo/snapshot#850](https://github.com/ai-dynamo/snapshot/issues/850).

## Future improvements

**Multi-node engines.** Snapshot is adding group checkpoints of several pods.
Once it restores a group across nodes, a LeaderWorkerSet engine can restore as a
gang, with the same `checkpoint` block.

**Restore without a rollout.** Snapshot is adding a pod admission webhook
([ai-dynamo/snapshot#892](https://github.com/ai-dynamo/snapshot/pull/892)). If
Snapshot's own webhook picked the snapshot for a pod by key at admission,
Modelplane would stop editing the engine's template, and nothing would roll out
when a snapshot becomes ready.

**Snapshots across clusters.** A snapshot store in object storage could serve
every cluster with matching hardware, once Snapshot can import a snapshot into
another cluster. The scheduler could then prefer clusters and pools that already
have a ready snapshot.

**Streaming from object storage.** Model Streamer reads S3, GCS and Azure Blob
Storage directly. Engines could read weights from a bucket instead of a staged
cache, with settings measured on that object store. That changes how every
engine loads its weights, not only fast-starting ones, so it belongs in a design
for model delivery rather than in this one.

## Alternatives considered

### Choose the method per cluster or pool

An InferenceCluster or InferenceClass could choose the method, and engines would
carry method-neutral hooks. The platform team would pick the method once, and a
deployment would restore with whatever its pool supports. But each method needs
different settings, and they describe the engine. Snapshot needs the engine's
checkpoint routes, and GKE's Pod snapshots need the pod to run under GKE Sandbox
with a snapshot policy. Dynamo configures checkpoints on each component of a
deployment, Modal on each function, and AWS Lambda SnapStart on each function.

### Let Snapshot pick the snapshot

Snapshot could match each pod to a snapshot by key when its container starts,
and call a `preCheckpoint` hook itself. Modelplane would only declare the engine
restorable. Snapshot's lifecycle hooks design lists preparing the application
for capture as a non-goal, and no Snapshot proposal matches pods by key at
container start. Modelplane picks the snapshot itself, as Run:ai and Dynamo do.

### Add the restore annotation at pod admission

NVIDIA Run:ai adds `nvidia.com/restore-from` in a mutating webhook when it
admits each pod. The Deployment doesn't roll, and pods created before the
snapshot is ready start cold. Modelplane doesn't run admission webhooks on
workload clusters. A webhook is on the path of every pod creation, and needs its
own certificates, availability and failure policy. One rollout per engine
version costs less.

### Prepare with a capture-only flag

vLLM and SGLang can prepare on startup with `--checkpoint-prepare-on-startup`,
and then serve only after `/checkpoint/restore`. Cold pods share the engine's
template, so the flag would stop them serving, and adding it only in the capture
pod would mean Modelplane rewriting the engine's command. A `preCheckpoint`
request sent from a helper keeps the engine's command as the ML team wrote it.

### Checkpoint a serving pod

Snapshot can checkpoint a running pod directly, but the checkpoint ends the
pod's process. A serving pod would stop serving and need replacing. A
`SnapshotJob` runs a pod that never serves, at the cost of one copy's GPUs for a
few minutes.

### Recognize engines and inject their checkpoint settings

Modelplane could detect vLLM or SGLang from the image or command and add the
requests itself. Engines change their checkpoint routes and flags between
releases, and Modelplane would trail each one. The ML team already writes the
engine command, and the `checkpoint` block sits beside it.

### A streamer settings field on the cluster

The InferenceCluster's cache configuration could list the streamer env, and the
platform team would set it. The cache configuration exists only for an existing
cluster. A cluster Modelplane provisions would have no place for it, and every
platform team on the same storage would measure the same values. Settings keyed
by provisioner serve every cluster on that storage. A team that needs other
values sets them in the engine's env.

### Get Snapshot from Dynamo

[serving-stacks.md](./serving-stacks.md) prefers getting Snapshot from a Dynamo
deployment over rebuilding its machinery. Modelplane doesn't compose Dynamo
deployments. A Dynamo cluster runs multi-node engines on Grove and single-node
engines as Deployments. Composing Snapshot's own `SnapshotJob` and restore form
restores single-node engines on both stacks, and rebuilds none of Snapshot's
checkpoint or restore machinery.
