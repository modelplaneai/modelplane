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
snapshot instead of starting them cold. In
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
        copies: 1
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
                image: vllm/vllm-openai:v0.35.0@sha256:626d4b152473e627bf5e90e91e4e37a654e9e3701c27926e89acec55a6cc3c56
                args:
                - "--model=Qwen/Qwen3-8B"
                - "--served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)"
                # vLLM serves its checkpoint routes only in sleep mode.
                - "--enable-sleep-mode"
                env:
                # A snapshot can't hold an open connection to Hugging Face.
                # Read the model from the cache.
                - name: HF_HUB_OFFLINE
                  value: "1"
```

## Background

That work repeats on each scale-out and each pod that replaces one on a failed
node. A ModelCache stages the weights on each cluster, as
[modelcache.md](./modelcache.md) describes, but initialization costs more than
loading. I measured on one L4 on EKS with vLLM 0.31.0 and Snapshot v0.3.2's
vLLM example. A cold `vllm serve` of Qwen3-8B on EFS is ready in 149 seconds.
The engine's logs put 18 seconds in loading weights and 69 in compilation, CUDA
graphs and KV cache. The other 62 seconds cover pod scheduling, container
start, Python import and API server start.

Snapshot checkpoints a running GPU pod's process, CPU memory and GPU memory with
[CRIU](https://criu.org) and `cuda-checkpoint`, and restores it into a new pod.
Before it restores, it compares the new pod and node with the ones it
checkpointed, down to the image digest, kernel, CPU features, GPU model and
count, driver, limits and mounts, and refuses a mismatch. A `SnapshotJob` runs a
pod to checkpoint, and ends it once Snapshot writes the snapshot. A pod template
in Snapshot's restore form names a snapshot, and its pods restore from it. In a
restore pod, Snapshot's restore proxy replaces the pod's command and restores
the checkpointed process in its place. The integrator chooses which pods to
checkpoint, when, and which snapshot each new pod restores.
[NVIDIA Run:ai](https://www.nvidia.com/en-us/software/run-ai/) and
[Dynamo](https://github.com/ai-dynamo/dynamo) integrate it this way.

[vLLM's RFC](https://github.com/vllm-project/vllm/issues/60422) defines an HTTP
contract for a checkpoint. An engine releases its KV cache on
`/checkpoint/prepare`, reports on `/checkpoint/status` when it's safe to
checkpoint, and takes its memory back on `/checkpoint/restore`. vLLM serves all
three from v0.34.0 with `--enable-sleep-mode`. A snapshot of a prepared engine
leaves out the KV cache.

## Goals

- A single-node engine that opts in restores its later pods from a snapshot, on
  either serving stack.
- A pod restores only onto nodes its snapshot matches. A key that fails to
  restore falls back to cold starts and stops retrying.
- The same ModelDeployment works on a cluster without checkpoint support.
- An engine runs the command its ML team wrote, whatever the engine is.

## Proposal

### Supporting checkpoints on a cluster

An InferenceCluster supports checkpoints once its `checkpoint` block names a
method. The required `method` enum says how the cluster checkpoints and restores
engines, and `Snapshot` is its only value today. For `Snapshot`, Modelplane
installs Snapshot's chart, with its snapshot store on
`snapshot.storageClassName`, which defaults to the StorageClass ModelCaches use
on that cluster:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: eks-l4
spec:
  checkpoint:
    method: Snapshot
    snapshot: {}
  cluster:
    source: EKS
    eks:
      region: us-west-2
  nodePools:
  - name: gpu-l4
    className: eks-l4-1x-g6
    nodeCount: 2
    zones:
    - us-west-2a
```

Snapshot needs GPU Operator 26.3 or newer. Modelplane supports Snapshot where it
installs [NVIDIA GPU Operator](https://github.com/NVIDIA/gpu-operator): the
EKS, GKE, AKS and Civo cluster sources, which install GPU Operator v26.7.1 and
[Node Feature Discovery](https://github.com/kubernetes-sigs/node-feature-discovery)
(NFD). Elsewhere the InferenceCluster's `CheckpointReady` condition is False
with a reason, and engines start cold. That includes Existing, which installs
AMD's GPU operator rather than NVIDIA's, and CoreWeave and Vultr, which run
their own GPU Operator at a version Modelplane doesn't manage.

Snapshot runs a privileged agent on every GPU node. Its
[v0.3.2 chart](https://github.com/ai-dynamo/snapshot/blob/v0.3.2/charts/snapshot/values.yaml)
requests 8 CPU and 32Gi for it, which covers 4 GiB of ring buffers per GPU and
stays reserved. During a checkpoint or restore the agent also stages up to 56Gi
in a memory-backed `emptyDir`. The store holds about one snapshot of the
engine's GPU memory per key, 19 GB for Qwen3-8B.

Readiness is per pool. On a supported cluster source, `CheckpointReady` is True
once Snapshot runs, and the InferenceCluster's status lists the pools that
qualify. A pool qualifies when its nodes have driver 580 or newer, MIG
disabled, containerd 2.2 or newer for the restore proxy, and allocatable memory
that covers the agent's request plus its staging limit. Without the proxy, a
restore pod would run its own command next to the restored process, two engines
on one GPU. An engine on a pool that doesn't qualify starts cold, and its
status gives that reason.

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
never writes. The required `prepared` request gives Snapshot that signal. For an
engine that opts in, CEL requires its image by digest, so cold and restored pods
run the same build.

Only single-node engines restore. An engine with more than one member starts
cold. Prefill and decode engines can't opt in, which CEL enforces: their KV
transfer holds RDMA state and peer addresses that a snapshot can't move to a new
pod.

A restored process keeps the per-pod values of the pod Snapshot checkpointed:
`POD_NAME`, `POD_UID`, the hostname and anything else it read at start.
Before a restore, Snapshot writes the restore pod's environment to
`refresh-environment` in the pod's control directory, readable only by the user
the container starts as. An engine that needs its own values reads that file
after the restore and applies them itself. On the Dynamo stack, Modelplane
doesn't inject [ModelExpress](https://github.com/ai-dynamo/modelexpress) env
into an engine that opts in, because every restored pod would register with
ModelExpress under one pod's `POD_NAME` and `POD_UID`.

### Capture

A snapshot belongs to one ModelDeployment's engine version on one kind of node,
and deployments never share one. Its key combines the ModelDeployment's
namespace and name, the engine's pod spec and the pool's nodes. From the nodes
it takes the GPU product and driver version from GPU Operator's labels, the
kernel version from NFD's kernel version label, and the CPU model from NFD's CPU
model labels. The key contains every node property Snapshot checks that node
labels expose. Snapshot's own checks at restore stay authoritative.

A snapshot freezes environment values from a Secret or ConfigMap at capture, so
rotating one takes a template change to recapture. Replicas of one deployment on
a cluster with the same key share one snapshot, and Modelplane deletes the
snapshot once no replica there uses its key. It keeps a `Failed` key's record
in the ModelReplica's status, so that cleanup never resets the key.

For a key with no snapshot, Modelplane runs one more copy of the engine as a
`SnapshotJob` on the pool, which uses that copy's GPUs until the capture ends,
202 seconds for Qwen3-8B on the L4. A native sidecar in the capture pod waits
for the engine to be ready, sends `prepare` once, and exits. Snapshot
checkpoints the engine once `prepared` succeeds, and ends the copy. Restore pods
don't include the sidecar. On a full pool the capture waits, and the engine's
pods keep starting cold. Modelplane retries a capture that fails before its pod
runs, or whose pod an eviction, drain or preemption ends before the checkpoint
finishes, and doesn't mark the key `Failed`.

### Restore

Once a snapshot is ready, Modelplane renders the engine's pod template in
Snapshot's restore form, with node affinity for the labels in its key. The
Deployment rolls one pod at a time to apply it, and each new pod restores.
That's one extra rollout per engine version, after its pods first start cold,
and an engine with one copy is down for one restore. From then on, a scale-out,
a pod replaced after a node failure and a pod rescheduled after a drain all
restore.

All of a Deployment's pods share one template, and so one snapshot. While a
pool's nodes span more than one key, as during a node upgrade, Modelplane
renders the cold template, because with node affinity alone a pool that stays
mixed with fewer matching nodes than pods would leave restore pods Pending.
Once every node matches one key, Modelplane captures
for it and restores again.

When Snapshot refuses a restore or the restore fails, the restore proxy exits
with code 112. The pod has used its one restore, and doesn't fall back to a cold
start. The first such failure marks the key's checkpoint `Failed`, and so does a
capture that fails after its pod starts, as when `prepared` never succeeds or
the checkpoint fails. Modelplane then renders the cold template and doesn't
capture that key again, so a failure can't loop. An engine with one copy is down
for the failed restore and the cold rollout. Any template change, or deleting
the snapshot, resets the key.

A restored engine that exits later can't restore again in the same pod
([ai-dynamo/snapshot#999](https://github.com/ai-dynamo/snapshot/issues/999)),
and a Deployment doesn't replace a crash-looping pod. Modelplane deletes such a
pod, and the Deployment creates a fresh restore pod in its place. Once 3
restored pods of the same key exit, Modelplane marks the key `Failed`.

A restored engine skips initialization, and reads its weights from the snapshot
along with the rest of its GPU memory, instead of from the cache. On the L4 with
Qwen3-8B on EFS, a restore is ready in 23 seconds, against 149 cold.

### Status

The ModelReplica reports each engine's checkpoint, and `podSnapshot` names the
snapshot for its key. An engine that starts cold without a `Failed` key has no
`phase`, and `message` says why, such as a multi-member engine, a pool that
doesn't qualify, or pool nodes that span two keys.

```yaml
status:
  engines:
  - name: qwen3-8b
    checkpoint:
      phase: Failed     # Capturing, Ready or Failed
      podSnapshot: qwen3-8b-7f3c9a1e
      message: "Snapshot refused the restore (exit 112). Pods start cold. Delete snapshot qwen3-8b-7f3c9a1e to retry."
```

### Security

A snapshot contains the engine's process memory unencrypted, including any token
in its environment. Modelplane keeps snapshots in the cluster's own store and
never copies them off the cluster. PodSnapshot is a namespaced resource, and
Snapshot's restore annotation resolves only a PodSnapshot in the pod's own
namespace. A snapshot restores only into the namespace that captured it.
Member templates accept pod annotations, so Modelplane's API rejects Snapshot's
restore annotation in member templates with CEL. Only Modelplane renders it.

vLLM serves its checkpoint routes on the engine's port without authentication,
so any client with network access to the port can pause the engine. Each
replica's HTTPRoute forwards every path under `/<namespace>/<name>/`, so
Modelplane adds a higher-precedence match on the paths the engine's
`checkpoint` requests name, which rejects them. In-cluster callers can reach
those paths the same way they reach the engine's other routes.

## Future improvements

**Multi-node engines.** Snapshot is adding group checkpoints of several pods.
Once it restores a group across nodes, a LeaderWorkerSet engine can restore as a
gang, with the same `checkpoint` block.

**Restore without a rollout.** Snapshot is adding a pod admission webhook
([ai-dynamo/snapshot#892](https://github.com/ai-dynamo/snapshot/pull/892)). If
Snapshot's webhook picked the snapshot for each pod by key at admission,
Modelplane would stop editing the engine's template. Nothing would roll out when
a snapshot becomes ready, and a node upgrade wouldn't need a second rollout.

**Snapshot's own key.** Snapshot can publish the key it restores by
([ai-dynamo/snapshot#1547](https://github.com/ai-dynamo/snapshot/pull/1547)),
covering the pod template and the target node. Modelplane would then use
Snapshot's key in place of its own, so the two can't disagree about which pods
a snapshot fits.

**Snapshots across clusters.** A snapshot store in object storage could serve
every cluster with matching hardware, once Snapshot can import a snapshot into
another cluster. The scheduler could then prefer clusters and pools that already
have a ready snapshot.

**Engine port ingress.** A NetworkPolicy could restrict in-cluster ingress to
the engine's port, including its checkpoint routes.

## Alternatives considered

### Keep starting cold

Engines could keep starting cold, with weights from a ModelCache, plus
ModelExpress on the Dynamo stack. That keeps the privileged agent, the staging
memory and the extra rollout off the cluster, and it works on every cluster, but
it leaves initialization untouched, the larger cost that Background measures.

### Choose the method per engine

The engine's `checkpoint` block could specify the method and carry that method's
settings. Dynamo configures checkpoints on each component of a deployment,
[Modal](https://modal.com/docs/guide/memory-snapshot) on each function, and
[AWS Lambda SnapStart](https://docs.aws.amazon.com/lambda/latest/dg/snapstart.html)
on each function, so the workload choosing has precedent. Each of those systems
has one method, though. In Modelplane the method that works depends on what the
cluster runs, and a second method would mean editing every ModelDeployment that
opts in.

### Let Snapshot pick the snapshot

Snapshot could match each pod to a snapshot by key when its container starts,
and send `prepare` itself, so Modelplane would only declare the engine
restorable. Snapshot's [lifecycle hooks design](https://github.com/ai-dynamo/snapshot/blob/v0.3.2/docs/proposals/411-application-lifecycle-hooks/README.md)
lists preparing the application for capture as a non-goal, and no Snapshot
proposal matches pods by key at container start. Modelplane picks the snapshot
itself, as Run:ai and Dynamo do.

### Add the restore annotation at pod admission

NVIDIA Run:ai adds `nvidia.com/restore-from` in a mutating webhook when it
admits each pod. The Deployment doesn't roll, and pods created before the
snapshot is ready start cold. Modelplane would run that webhook itself, and it
doesn't run admission webhooks on workload clusters. A webhook is on the path of
every pod creation, and needs its own certificates, availability and failure
policy. One rollout per engine version costs less.

### Prepare with a capture-only flag

vLLM can prepare on startup with `--checkpoint-prepare-on-startup`, and then
serve only after `/checkpoint/restore`. Cold pods share the engine's template,
so the flag would stop them serving, and adding it only in the capture pod would
mean Modelplane rewriting the engine's command. A sidecar that sends `prepare`
keeps the engine's command as the ML team wrote it.

### Checkpoint a serving pod

Snapshot can checkpoint a running pod directly, but the checkpoint ends the
pod's process. A serving pod would stop serving and need replacing. A
`SnapshotJob` runs a pod that never serves, at the cost of one copy's GPUs for
the capture.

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
