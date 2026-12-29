# Serving stacks: Standard and Dynamo

**Status:** Accepted
**Date:** August 2026
**Author:** Nic Cope
**Issue:** [#111](https://github.com/modelplaneai/modelplane/issues/111)

## Contract

An InferenceCluster selects its workload orchestrator with `spec.stack`.
Standard composes Deployments and LeaderWorkerSets with llm-d routing. Dynamo
composes one DynamoGraphDeployment per ModelReplica, with a component per
engine and a generated frontend. The Dynamo operator owns Grove workloads,
discovery and topology. Modelplane owns fleet placement and device claims.

Member PodTemplates are opaque to both stacks. Users author their engine
images, commands, arguments, probes and application sidecars. On Dynamo they
also author a restartable init container named `runtime` wherever a native
engine needs a Dynamo sidecar. Modelplane does not identify a backend from its
image or parse launch commands to construct runtime flags. An integrated Dynamo
worker may instead own its runtime inside the engine process.

This favors explicit configuration over universal portability. A template with
a Dynamo runtime or a stack-specific router is not promised to run on Standard.
Use InferenceCluster labels and `ModelDeployment.spec.template.spec.clusterSelector` to select
appropriate clusters. Scheduling applies the existing selectors, taints and
capacity rules. It does not interpret router choices or engine launches.

## API

`serving.router` has two explicit values: `Dynamo` selects the generated frontend
and `EndpointPicker` selects Standard's authored picker. Unified may omit it and
use the selected stack's default. PrefillDecode requires an explicit router.
`EndpointPicker` requires its existing configuration, and `Dynamo` forbids it.
A router incompatible with the resolved cluster fails replica composition.
There is no `serving.dynamo` block, backend selector or frontend template API.

For example, the cluster's label and deployment's selector make placement
explicit. The engine and runtime may evolve independently of Modelplane:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: gpu-east
  labels:
    serving-stack: dynamo
spec:
  stack: Dynamo
  cluster:
    source: Existing
    existing:
      secretRef:
        name: gpu-east
        key: kubeconfig
---
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: qwen
  namespace: ml-team
spec:
  replicas: 1
  template:
    spec:
      clusterSelector:
        matchLabels:
          serving-stack: dynamo
      serving:
        router: Dynamo
        mode: Unified
      engines:
      - name: main
        members:
        - role: Standalone
          nodeSelector:
            devices:
            - name: gpu
              count: 1
              selectors:
              - cel: device.driver == "gpu.nvidia.com"
          template:
            spec:
              initContainers:
              - name: runtime
                image: nvcr.io/nvidia/ai-dynamo/dynamo-sidecar-nightly:20261209-8d8c6cf
                command: [dynamo-vllm-sidecar]
                args: [--grpc-endpoint, "127.0.0.1:30001"]
                restartPolicy: Always
              containers:
              - name: engine
                image: vllm/vllm-openai:v0.32.0
                command: [vllm, serve]
                args:
                - Qwen/Qwen3-0.6B
                - --grpc-port=30001
                - --served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)
                env:
                - name: VLLM_USE_RUST_FRONTEND
                  value: "1"
                readinessProbe:
                  grpc:
                    port: 30001
```

The `runtime` init container requires `restartPolicy: Always`. Regular
containers named `main` or `runtime`, init containers named `main`, and engines
named `frontend` are reserved on Dynamo. Modelplane renames the authored
`engine` container to `main` for the operator. HTTP port validation is deferred
for explicit `router: Dynamo`. Omitted-router deployments retain the generic
HTTP API contract because admission does not resolve a cluster. Probe schemas
support `exec`, `grpc`, `httpGet` and `tcpSocket`, exactly one per probe.
Dynamo requires every named engine probe target to have an explicit port
declaration. Standard retains the implicit `http` port for Standalone and
Leader probes. Composition rejects collisions between bounded component names
or generated Grove clique names before creating a graph. A gang named `a`
expands into `a-ldr` and `a-wkr`, so a Standalone engine cannot also use either
clique name.

The native launch must expose the protocol expected by the authored runtime.
The author supplies model paths, context lengths, disaggregation flags, runtime
credentials, volumes and health checks. Modelplane neither verifies nor rewrites
these engine-specific settings. Native engine launches must use the existing
`MODELPLANE_SERVED_MODEL_NAME` variable so the ModelEndpoint rewrite targets the
registered model name.

## Lowering and ownership

A Standalone member becomes a component PodTemplate. Leader and Worker members
become explicit DGD role templates, with `worker.nodes` determining the worker
role count. Users choose which roles run a runtime: tensor-parallel compute
followers can omit it, while serving data-parallel workers or telemetry
followers can declare one. The adapter does not infer that choice from flags.

The pinned operator accepts sidecar role templates without `backendFramework`.
The graph therefore omits that field. Runtime images, entrypoints, arguments,
probe handlers and init-container order pass through unchanged. The operator
supplies its topology env, runtime defaults and system probes. Modelplane adds
node placement, DRA claims, fleet labels, ModelCache and ModelExpress wiring.
`MODELPLANE_LEADER_ADDRESS` and `MODELPLANE_RANK` alias the operator's topology
env. The pinned operator preserves env order so later authored entries can
reference those aliases.

The generated frontend uses KV routing and its operator-managed Service on port
8000. Native engines must emit compatible KV events for cache-aware routing.
Known Hugging Face env and all Secret-backed engine env, with their env
references, are forwarded to the frontend in authored order. Conflicting
credentials across serving members fail composition. Arbitrary engine mounts
and file credentials are not copied to the frontend's separate pod. Runtime
credentials and mounts remain in the authored runtime template.

ModelCache remains a Modelplane-managed PVC on both stacks. The engine and
frontend mount that cache. An authored runtime that needs the cache declares its
own mount of `model-cache` at `/mnt/models` and `HF_HUB_CACHE` env. ModelExpress
weight loading remains an engine opt-in through its own launch arguments.

## Scheduling and updates

Each multi-node engine has a separate Grove PodCliqueScalingGroup and its own
initial gang scheduling. The DGD's `Coherent` update strategy coordinates
prefill/decode availability across these groups during ordinary rolling updates.
The graph selects Modelplane's KAI scheduler queue. GPU power-limit annotations
are rejected because this integration binds devices through DRA.

Changing component names, phases, roles or node counts replaces the graph,
including its frontend. ModelDeployment propagates edits to all ModelReplicas in
one reconcile, so topology changes may interrupt all replicas simultaneously.
`ReplacingGraph` remains visible until the replacement serves. Coherent updates
do not stagger replacements across ModelReplicas. Images, backend commands,
copy counts, and other mutable PodTemplate fields retain the graph identity and
use ordinary operator rollouts.

## Version ownership and limits

The serving bundle pins operator chart `1.9.0-dev.20261209.g8d8c6cf` and a matching
frontend image tagged `20261209-8d8c6cf`. Component runtime version `1.9.0` enables
the pinned operator's ordered env behavior. Runtime images belong to authored
PodTemplates. Examples and CPU Mocker tests use the matching sidecar snapshot.
Native engine image versions belong to the author.

Multi-node sidecar support in this snapshot is experimental. Component
checkpoint, GPU-memory sharing, failover configuration and Snapshot
infrastructure are outside this API. DGD alone does not enable them.
Mid-stream recovery and real GPU/KV-transfer correctness are not validated by
the CPU Mocker integration tests.
