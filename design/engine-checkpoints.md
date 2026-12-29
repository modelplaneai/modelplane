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
                - name: HF_HUB_OFFLINE
                  value: "1"
```

## Background

Loading and initializing an engine repeats on each scale-out and each pod that
replaces one on a failed node. A ModelCache stages the weights on each cluster,
as [modelcache.md](./modelcache.md) describes, but initialization costs more
than loading. I measured on one L4 on EKS with Snapshot v0.3.2 and an unmodified
vLLM 0.35.0, through the flow this design proposes. A cold `vllm serve` of
Qwen3-8B on EFS is ready in 110 seconds. The engine's logs put 16 seconds in
loading weights and 43 in compilation, CUDA graphs and KV cache. Pod start,
imports and API server start take the other 51.

Snapshot checkpoints a running GPU pod's process, CPU memory and GPU memory with
[CRIU](https://criu.org) and `cuda-checkpoint`, and restores it into a new pod.
Before it restores, it compares the new pod and node with the ones it
checkpointed, down to the image digest, kernel, CPU features, GPU model and
count, driver, limits and mounts, and refuses a mismatch. A `SnapshotJob` runs a
pod to checkpoint, and ends it once Snapshot writes the snapshot as a
PodSnapshot. A pod whose restore annotation, `nvidia.com/restore-from`, names a
PodSnapshot restores from it. In a restore pod, Snapshot's restore proxy
replaces the pod's command and restores the checkpointed process in its place.
The integrator chooses which pods to checkpoint, when, and which snapshot each
new pod restores. [NVIDIA Run:ai](https://www.nvidia.com/en-us/software/run-ai/)
and [Dynamo](https://github.com/ai-dynamo/dynamo) integrate it this way.

[vLLM's RFC](https://github.com/vllm-project/vllm/issues/60422) defines an HTTP
contract for a checkpoint. An engine releases its KV cache on
`/checkpoint/prepare`, reports on `/checkpoint/status` when it's safe to
checkpoint, and takes its memory back on `/checkpoint/restore`. vLLM serves all
three from v0.34.0 with `--enable-sleep-mode`, and any engine that serves them
can opt in. A snapshot of a prepared engine leaves out the KV cache.

## Goals

- A single-node engine that opts in restores its later pods from a snapshot, on
  either serving stack.
- A pod restores only onto nodes its snapshot matches.
- A snapshot that fails to restore falls back to cold starts and stops retrying.
- The same ModelDeployment works on a cluster without checkpoint support.
- Modelplane never rewrites the ML team's command.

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
    # A g6.4xlarge: 1x L4, 64 GiB.
    className: eks-l4-1x-g6
    nodeCount: 3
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

Snapshot runs a privileged agent and a page broker on every GPU node. The page
broker's
[v0.3.2 chart defaults](https://github.com/ai-dynamo/snapshot/blob/v0.3.2/charts/snapshot/values.yaml)
request 8 CPUs and 32Gi of memory, and stage up to 56Gi in RAM, sized for an
eight-GPU node. Modelplane installs it with an 8Gi request, a 40Gi limit and
28Gi of staging, which ran a capture and restores on a 64 GiB L4 node. The
store holds about one snapshot of the engine's GPU memory per key, 20 GB for
Qwen3-8B.

Readiness is per pool. A pool qualifies when its nodes have driver 580 or newer,
MIG disabled, containerd 2.2 or newer for the restore proxy, and allocatable
memory that covers the agent's limit. Without the proxy, a restore pod would run
its own command next to the restored process, two engines on one GPU. An engine
on a pool that doesn't qualify starts cold, and its status gives that reason.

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
that probe, a SnapshotJob waits for a file `vllm serve` never writes. CEL
requires an opted-in engine's image by digest, so cold and restored pods run the
same build.

Only single-node engines restore, and one with more than one member starts cold.
Prefill and decode engines can't opt in, which CEL enforces: their KV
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

A snapshot belongs to one ModelDeployment's engine version on one kind of node.
Its key combines the ModelDeployment's namespace and name, the engine's pod spec
and the pool's nodes. From the nodes it takes the GPU product and driver version
from GPU Operator's labels, the kernel version from NFD's kernel version label,
and the CPU model from NFD's CPU model labels. The key covers the node
properties Snapshot checks, using the CPU model in place of the CPU feature
flags, because Snapshot accepts a node with more flags than the checkpointed
one. A pool that permanently mixes CPU models spans keys and starts cold.

A snapshot freezes environment values from a Secret or ConfigMap at capture, so
rotating one takes a template change to recapture. Replicas of one deployment on
a cluster with the same key share one snapshot.

For a key with no snapshot, Modelplane runs one more copy of the engine as a
`SnapshotJob` on the pool, which uses that copy's GPUs until the capture ends,
163 seconds for Qwen3-8B on the L4. A native sidecar in the capture pod sends
`prepare` once the engine is ready, then idles, because Kubernetes restarts a
native sidecar that exits. Snapshot checkpoints the engine once `prepared`
succeeds, and ends the copy. Restore pods leave out the sidecar, since Snapshot
checkpoints only the container the SnapshotJob names in `targetContainers`, and
the L4 test restored this way. On a full pool the capture waits, and the
engine's pods keep starting cold.

### Restore

Once a snapshot is ready, Modelplane renders the engine's pod template with the
restore annotation, and node affinity for the labels in its key. The Deployment
rolls one pod at a time to apply it, with the `maxSurge: 0` and
`maxUnavailable: 1` that Modelplane renders for an engine that opts in, and
each new pod restores. That's one extra rollout per engine version, after its
pods first start cold, and an engine with one copy is down for one restore. From
then on, every new pod restores, after a scale-out, node failure or drain.
Snapshot writes `restore-complete` before it sends `resume`, and a restore pod
holds readiness until its `resume` request succeeds.

All of a Deployment's pods share one template, and so one snapshot. While a
pool's nodes span more than one key, as during a node upgrade, Modelplane
renders the cold template, because with node affinity alone a pool that stays
mixed with fewer matching nodes than pods would leave restore pods Pending.
Once every node matches one key, Modelplane captures for it and restores again.
An engine whose nodes come from pools with one key treats them as one pool, and
pools with different keys start cold, like a mixed pool.

When Snapshot refuses a restore or the restore fails, the restore proxy exits
with Snapshot's restore-spent code, 112. The pod has used its one restore, and
doesn't fall back to a cold start. A restore pod that exits with 112 before it
first becomes Ready marks the key's checkpoint `Failed`, and so does a capture
that fails after its pod starts, as when `prepared` never succeeds or the
checkpoint fails. Modelplane retries a capture that fails before its pod runs,
or whose pod an eviction, drain or preemption ends before the checkpoint
finishes, and doesn't mark the key `Failed`. With the key `Failed`, Modelplane
renders the cold template and doesn't capture that key again, so a failure can't
loop. An engine with one copy is down for the failed restore and the cold
rollout.

A key's `Failed` record is its PodSnapshot, which Modelplane keeps, labelled
failed, until the deployment's engine template changes or the deployment goes
away. Every replica on that cluster shares it, and scaling to zero doesn't reset
it. Modelplane deletes only Ready snapshots that no replica uses. An ML team
retries by changing the engine template, which gives a new key.

A restored engine that exits after it becomes Ready isn't a restore failure. It
can't restore again in the same pod
([ai-dynamo/snapshot#999](https://github.com/ai-dynamo/snapshot/issues/999)), so
Modelplane replaces the pod with one that restores.

A restored engine skips initialization, and reads its weights from the snapshot
along with the rest of its GPU memory, instead of from the cache. On the L4 with
Qwen3-8B on EFS, a restore is ready in 21 to 22 seconds, against 110 cold, and
Snapshot's restore takes about 18 of them.

### Status

The ModelReplica reports each engine's checkpoint, and `podSnapshot` names the
PodSnapshot for its key. An engine that starts cold without a `Failed` key has
no `phase`, and `message` says why, such as a multi-member engine, a pool that
doesn't qualify, or pool nodes that span two keys.

```yaml
# The ModelReplica's status. Other fields omitted for brevity.
status:
  engines:
  - name: qwen3-8b
    checkpoint:
      phase: Failed     # Capturing, Ready or Failed
      podSnapshot: qwen3-8b-7f3c9a1e
      message: "Snapshot refused the restore (exit 112). Pods start cold. Change the engine template to retry."
```

The InferenceCluster's `CheckpointReady` condition is True once Snapshot runs,
and `status.checkpoint.pools` reports whether each pool qualifies:

```yaml
status:
  conditions:
  - type: CheckpointReady
    status: "True"
  checkpoint:
    pools:
    - name: gpu-l4
      ready: true
    - name: gpu-l4-small  # g6.xlarge, 16 GiB
      ready: false
      reason: InsufficientMemory
```

### Security

A snapshot contains the engine's process memory unencrypted, including any token
in its environment. Modelplane keeps snapshots in the cluster's own store and
never copies them off the cluster. PodSnapshot is a namespaced resource, and
the restore annotation resolves only a PodSnapshot in the pod's own namespace.
A snapshot restores only into the namespace that captured it. CEL rejects the
restore annotation in member templates, so only Modelplane renders it.

vLLM serves its checkpoint routes on the engine's port without authentication,
so any client with network access to the port can pause the engine. Each
replica's HTTPRoute forwards every path under `/<namespace>/<name>/`, so
Modelplane adds a higher-precedence match on the paths the engine's
`checkpoint` requests name, which rejects them. In-cluster callers can reach
those paths, as they can already send the engine any request.

## Future improvements

**Multi-node engines.** Snapshot is adding group checkpoints of several pods.
Once it restores a group across nodes, a LeaderWorkerSet engine can restore as a
gang, with the same `checkpoint` block.

**Restore without a rollout.** Once Snapshot's own admission webhook picks each
pod's snapshot by key, Modelplane stops rendering the restore annotation, and
nothing rolls out when a snapshot becomes ready.

**Snapshot's own key.** Snapshot's restore key
([ai-dynamo/snapshot#1547](https://github.com/ai-dynamo/snapshot/pull/1547))
reads CPU flags as `/proc/cpuinfo` spells them, which Modelplane can't read from
node labels. Once Snapshot's node agent labels each node with its part of the
key, Modelplane uses that key in place of its own, so the two can't disagree
about which pods a snapshot fits.

**Snapshots across clusters.** Once Snapshot can import a snapshot into another
cluster, a store in object storage could serve every cluster with matching
hardware. The scheduler could then prefer clusters with a ready snapshot.

**Engine port ingress.** A NetworkPolicy could restrict in-cluster ingress to
the engine's port, including its checkpoint routes.

## Alternatives considered

### Keep starting cold

Engines could keep starting cold, with weights from a ModelCache, plus
ModelExpress on the Dynamo stack. That keeps the privileged agent, the staging
memory and the extra rollout off every cluster, but leaves initialization
untouched, the larger cost that Background measures.

### Choose the method per engine

The engine's `checkpoint` block could specify the method and carry that method's
settings. Dynamo configures checkpoints on each component of a deployment, and
[Modal](https://modal.com/docs/guide/memory-snapshot) and
[AWS Lambda SnapStart](https://docs.aws.amazon.com/lambda/latest/dg/snapstart.html)
on each function, so the workload choosing has precedent. Each of those has one
method. In Modelplane the method that works depends on what the cluster runs,
and a second method would mean editing every ModelDeployment that opts in.

### Pick the snapshot at pod admission

A mutating webhook could add the restore annotation as it admits each pod. The
Deployment wouldn't roll, and pods created before the snapshot is ready would
start cold. NVIDIA Run:ai runs such a webhook, and Snapshot is adding one
([ai-dynamo/snapshot#892](https://github.com/ai-dynamo/snapshot/pull/892)).
Until Snapshot's webhook picks a pod's snapshot by key, Modelplane would run its
own, and it doesn't run admission webhooks on workload clusters. A webhook is on
the path of every pod creation, and needs its own certificates, availability and
failure policy. Snapshot's
[lifecycle hooks design](https://github.com/ai-dynamo/snapshot/blob/v0.3.2/docs/proposals/411-application-lifecycle-hooks/README.md)
lists preparing the application for capture as a non-goal, so Modelplane sends
`prepare` either way. One rollout per engine version costs less.

### Prepare with a capture-only flag

vLLM can prepare on startup with `--checkpoint-prepare-on-startup`, and then
serve only after `/checkpoint/restore`. Cold pods share the engine's template,
so the flag would stop them serving, and adding it only in the capture pod would
mean Modelplane rewriting the engine's command. A sidecar that sends `prepare`
keeps the engine's command as the ML team wrote it.

### Checkpoint a serving pod

Snapshot can checkpoint a serving pod directly, but the checkpoint ends the
pod's process. A `SnapshotJob` runs a pod that never serves, at the cost of one
copy's GPUs for the capture.

### Recognize engines and inject their checkpoint settings

Modelplane could detect vLLM or SGLang from the image or command and add the
requests itself. Engines change their checkpoint routes and flags between
releases, and Modelplane would trail each one. The ML team already writes the
engine command, and the `checkpoint` block sits beside it.

### Get Snapshot from Dynamo

[serving-stacks.md](./serving-stacks.md) prefers getting Snapshot from a Dynamo
deployment over rebuilding its machinery. Modelplane doesn't compose Dynamo
deployments. Composing Snapshot's own `SnapshotJob` and restore annotation
rebuilds none of Snapshot's checkpoint or restore machinery.
