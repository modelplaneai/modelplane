# Restoring engines from checkpoints

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass

## Summary

A new engine pod spends minutes before it can answer a request. It reads the
model's weights into GPU memory, then initializes the engine: CUDA context,
kernel autotuning, CUDA graph capture, KV cache sizing. Every pod of an engine
does the same work and ends in the same state, and every new pod repeats it.

I propose that on a cluster that supports checkpoints, Modelplane checkpoints an
engine that opts in, GPU memory included, and restores its later pods from the
checkpoint instead of starting them cold. In
[Snapshot](https://github.com/ai-dynamo/snapshot) v0.3.2's
[benchmarks](https://github.com/ai-dynamo/snapshot/blob/v0.3.2/docs/development/benchmarks.md),
22 configurations of vLLM, SGLang and TensorRT-LLM on B200s with VAST NFS
(`nconnect=32`) restore in 4 to 43 seconds, where a cold start takes 87 seconds
to 18.5 minutes.

The platform team names the checkpoint method on the InferenceCluster. The ML
team opts an engine in with a `checkpoint` block that lists the engine's own
checkpoint requests:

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
        # vLLM's checkpoint routes. /checkpoint/status returns 503 until the
        # engine is prepared, then 200.
        checkpoint:
          prepare:
            httpPost:
              path: /checkpoint/prepare
              port: 8000
          prepared:
            httpGet:
              path: /checkpoint/status
              port: 8000
          resume:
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
                # vLLM serves its checkpoint routes only in sleep mode.
                - "--enable-sleep-mode"
                env:
                # A checkpoint can't hold an open connection to Hugging Face.
                # Read the model from the cache.
                - name: HF_HUB_OFFLINE
                  value: "1"
```

## Background

After loading its weights, an engine initializes CUDA, autotunes kernels,
captures CUDA graphs and sizes its KV cache. That work is the same for every pod
of an engine version on the same hardware, and it takes minutes. A pod pays it
whenever it's created, as when an engine scales out or a node fails. A
ModelCache stages the weights on each cluster, as
[modelcache.md](./modelcache.md) describes, and a restored engine doesn't load
weights at all.

Snapshot checkpoints a running GPU pod's process, CPU memory and GPU memory with
[CRIU](https://criu.org) and `cuda-checkpoint`, and restores it into a new pod.
Before it restores, it compares the new pod and node with the ones it
checkpointed, down to the image digest, kernel, CPU features, GPU model and
count, driver, limits and mounts, and refuses a mismatch. The integrator chooses
which pods to checkpoint, when, and which snapshot each new pod restores. NVIDIA
Run:ai and Dynamo integrate it this way.

Engines are converging on one HTTP contract for a checkpoint, described in
[vLLM's RFC](https://github.com/vllm-project/vllm/issues/60422). An engine
releases its KV cache on `/checkpoint/prepare`, reports on `/checkpoint/status`
when it's safe to checkpoint, and takes its memory back on
`/checkpoint/restore`. vLLM serves all three from v0.34.0 with
`--enable-sleep-mode`. A checkpoint of a prepared engine leaves out the KV
cache.

## Goals

- A single-node engine that opts in restores its later pods from a checkpoint,
  on either serving stack.
- A pod restores only onto nodes its checkpoint matches, and otherwise starts
  cold.
- The same ModelDeployment works on a cluster without checkpoint support.
- Modelplane never recognizes an engine or rewrites its command.

## Proposal

### Supporting checkpoints on a cluster

An InferenceCluster supports checkpoints once its `checkpoint` block names a
method. The required `method` enum says how the cluster checkpoints and restores
engines, and `Snapshot` is its only value today. An engine doesn't specify a
method. For `Snapshot`, Modelplane installs Snapshot's chart, with its snapshot
store on `snapshot.storageClassName`, which defaults to the cache's
StorageClass:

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

Snapshot needs GPU Operator 26.3 or newer, an NVIDIA kernel driver 580 or newer
and MIG disabled. Its restore proxy also needs containerd 2.2 or newer with NRI
v0.10. Without the proxy, a restore pod runs its own command next to the
restored process. Modelplane's EKS, GKE, AKS and Civo stacks install GPU
Operator v26.7.1 and Node Feature Discovery (NFD). Its Nebius, CoreWeave, Vultr
and UpCloud stacks install NVIDIA's DRA driver without GPU Operator, though
CoreWeave and Vultr run a GPU Operator of their own. On those four, the
InferenceCluster's `CheckpointReady` condition is False with a reason, and
engines start cold. Elsewhere `CheckpointReady` is True once Snapshot's agent
runs on the cluster's GPU nodes and they meet the restore proxy's requirements.

Snapshot runs a privileged agent on every GPU node. Its PageBroker requests 8
CPU and 32Gi, which covers 4 GiB of ring buffers per GPU. It also stages up to
56Gi of a checkpoint in memory. A GPU node needs that on top of what its engine
uses.

The fleet scheduler places replicas as it does today, and a replica on a cluster
without checkpoint support starts cold.

### Opting an engine in

An engine opts in with a `checkpoint` block of three required requests, each
with a `path` and `port`. `prepare` and `resume` change the engine's state, so
each is an `httpPost`. `prepared` only reads it, so it's an `httpGet`. The
requests describe the engine's own contract, so they work with any method:

- `prepare` readies the engine for a checkpoint.
- `prepared` succeeds once the engine is safe to checkpoint.
- `resume` returns the engine to serving after a restore.

For `Snapshot`, Modelplane maps `prepared` to Snapshot's
`checkpointReadinessProbe` and `resume` to its `lifecycle.postRestore`. Without
`checkpointReadinessProbe`, a SnapshotJob waits for a file that `vllm serve`
never writes. The required `prepared` request gives Snapshot that signal.

Only single-node engines restore. An engine with more than one member starts
cold. Prefill and decode engines can't opt in, which CEL enforces: their KV
transfer holds RDMA state and peer addresses that a checkpoint can't move to a
new pod. On the Dynamo stack, Modelplane doesn't set ModelExpress env on an
engine that opts in. A restored process keeps the capture pod's environment,
including `POD_NAME` and `POD_UID`, and it doesn't load weights.

### Capture

A snapshot belongs to one version of an engine on one kind of node. Its key
combines the engine's pod spec, with the image resolved to its digest, and the
pool's nodes: the GPU product and driver version from GPU Operator's labels, and
the CPU model from NFD's CPU model labels. The key uses the CPU model rather
than individual CPU flags, because Snapshot accepts a target with more flags
than the source. Snapshot's own checks at restore stay authoritative. Snapshot's
published restore key
([ai-dynamo/snapshot#1544](https://github.com/ai-dynamo/snapshot/issues/1544)),
whose draft takes the target node and has a version, replaces Modelplane's once
Snapshot releases it.

Replicas of one deployment can share a cluster. Every replica on the cluster
with the same key shares one snapshot, and Modelplane deletes the snapshot once
no replica there uses its key.

For a key with no snapshot, Modelplane runs one more copy of the engine as a
`SnapshotJob` on the pool. The job's `targetContainers` lists only the engine
container, and Snapshot checkpoints only that container. A native sidecar in the
capture pod waits for the engine to be ready, sends `prepare` once, and exits.
Snapshot checkpoints the engine once `prepared` succeeds, and ends the copy.
Restore pods don't include the sidecar. When the engine requests more than one
GPU, Modelplane adds the `nvidia.com/snapshot-multi-gpu: enabled` annotation to
the capture pod. It decides from the device count alone.

For those minutes the capture uses one copy's GPUs. On a full pool it waits, and
the engine's pods keep starting cold. Modelplane retries a capture that fails
before its pod runs, such as when the pool is full until the job's 3600-second
`activeDeadlineSeconds` runs out.

Snapshot records the image digest in its checkpoint and refuses a different
digest at restore. Modelplane renders the restore pod with the image by the
digest the capture pod ran, from its status `imageID`, so a moved tag can't
break a restore.

### Restore

Once a snapshot is ready, Modelplane renders the engine's pod template in
Snapshot's restore form, with node affinity for the labels in its key. Snapshot
doesn't inject its startup gate. The restore form adds a startup probe that
runs `cat /snapshot-control/restore-complete`, which keeps liveness from killing
a restore in progress.

The restore form is part of the pod template. The Deployment rolls one pod at a
time to apply it, and each new pod restores. That's one rollout per engine
version, and an engine with one copy is down for one restore. From then on, a
scale-out, a pod replaced after a node failure and a pod rescheduled after a
drain all restore.

All of a Deployment's pods share one template, and so one snapshot. While a
pool's nodes span more than one key, as during a node upgrade, Modelplane
renders the cold template. Once every node matches one key, Modelplane captures
for it and restores again.

Snapshot replaces a restore pod's command with its restore proxy. When Snapshot
refuses a restore or the restore fails, the proxy exits with code 112. The pod
has used its one restore, and doesn't fall back to a cold start. The first pod
whose restore fails this way marks the key's checkpoint `Failed`. Modelplane
then renders the cold template, and doesn't capture that key again, so a failure
can't loop. A new engine version or a node change makes a new key, which
captures afresh.

A restored engine that exits later can't restore again in the same pod
([ai-dynamo/snapshot#999](https://github.com/ai-dynamo/snapshot/issues/999)),
and a Deployment doesn't replace a crash-looping pod. Modelplane deletes such a
pod, and the Deployment creates a fresh restore pod in its place.

A restore skips initialization, but still reads the engine's GPU memory from
the store. Its time depends on the store.
<!-- Filled from the benchmark. -->
On one L4 with EFS, a restore took [TBD] against [TBD] cold.

### Status

The ModelReplica reports each engine's checkpoint. When an engine starts cold,
`message` says why, such as a multi-member engine, a cluster without checkpoint
support, or a pool whose nodes span two keys.

```yaml
status:
  engines:
  - name: qwen3-8b
    checkpoint:
      phase: Ready      # Capturing, Ready or Failed
      podSnapshot: qwen3-8b-7f3c9a1e
      message: ""
```

### Security

A checkpoint contains the engine's process memory unencrypted, including any
token in its environment. Modelplane keeps checkpoints in the cluster's own
store and never copies them off the cluster.

vLLM serves its checkpoint routes on the engine's port without authentication,
so any client with network access to the port can pause the engine. Snapshot
tracks an API key for those routes in
[ai-dynamo/snapshot#850](https://github.com/ai-dynamo/snapshot/issues/850).
Neither the fleet gateway nor the cluster gateway's per-replica route, which
forwards every path under `/<namespace>/<name>/`, forwards the paths that an
engine's `checkpoint` requests name.

## Future improvements

**Multi-node engines.** Snapshot is adding group checkpoints of several pods.
Once it restores a group across nodes, a LeaderWorkerSet engine can restore as a
gang, with the same `checkpoint` block.

**Restore without a rollout.** Snapshot is adding a pod admission webhook
([ai-dynamo/snapshot#892](https://github.com/ai-dynamo/snapshot/pull/892)). If
Snapshot's webhook picked the snapshot for each pod by key at admission,
Modelplane would stop editing the engine's template. Nothing would roll out when
a snapshot becomes ready, and a node upgrade wouldn't need a second rollout.

**Snapshots across clusters.** A snapshot store in object storage could serve
every cluster with matching hardware, once Snapshot can import a snapshot into
another cluster. The scheduler could then prefer clusters and pools that already
have a ready snapshot.

## Alternatives considered

### Choose the method per engine

The engine's `checkpoint` block could specify the method and carry that method's
settings. Dynamo configures checkpoints on each component of a deployment, Modal
on each function, and AWS Lambda SnapStart on each function, so the workload
choosing has precedent. Each of those systems has one method, though. In
Modelplane the method that works depends on what the cluster runs, and a second
method would mean editing every ModelDeployment that opts in.

### Let Snapshot pick the snapshot

Snapshot could match each pod to a snapshot by key when its container starts,
and send `prepare` itself. Modelplane would only declare the engine restorable.
Snapshot's lifecycle hooks design lists preparing the application for capture
as a non-goal, and no Snapshot proposal matches pods by key at container start.
Modelplane picks the snapshot itself, as Run:ai and Dynamo do.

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
pod would mean Modelplane rewriting the engine's command. A sidecar that sends
`prepare` keeps the engine's command as the ML team wrote it.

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

### Get Snapshot from Dynamo

[serving-stacks.md](./serving-stacks.md) prefers getting Snapshot from a Dynamo
deployment over rebuilding its machinery. Modelplane doesn't compose Dynamo
deployments. A Dynamo cluster runs multi-node engines on Grove and single-node
engines as Deployments. Composing Snapshot's own `SnapshotJob` and restore form
restores single-node engines on both stacks, and rebuilds none of Snapshot's
checkpoint or restore machinery.
