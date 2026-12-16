# Routing to data-parallel ranks

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass
**Issues:** [#500](https://github.com/modelplaneai/modelplane/issues/500), part of [#693](https://github.com/modelplaneai/modelplane/issues/693)

## Summary

Modelplane keeps the turns of a conversation on the replica that holds its
prompt prefix ([#693](https://github.com/modelplaneai/modelplane/issues/693)).
The fleet gateway picks the cluster ([#71](https://github.com/modelplaneai/modelplane/issues/71)),
and the cluster's endpoint picker picks the pod. That stops one level short
for engines with data-parallel (DP) attention. Such an engine runs several
ranks, each with a separate prefix cache, behind one HTTP server, and gives
each request to a rank by load. The turns of a session spread across ranks,
and the engine computes the same prefix again.

The user sets llm-d's annotation on the engine's server pod to the number of DP
ranks behind its HTTP server. The cluster's picker makes each rank an endpoint,
with its own load. It applies the same affinity policy to ranks that it applies
to pods, and names the rank it chose in the `X-Data-Parallel-Rank` header. The
engine runs the request on that rank. Only the picker reads the annotation.
Modelplane doesn't.

```yaml
engines:
- name: glm
  members:
  - role: Standalone
    template:
      metadata:
        annotations:
          llm-d.ai/data-parallel-size-local: "8"
        labels:
          llm-d.ai/engine-type: sglang
      spec:
        containers:
        - name: engine
          args:
          - --attn-dp-size=8
```

## Background

### Data-parallel attention

Large mixture-of-experts models with multi-head latent attention, such as
GLM-5.3 and DeepSeek, are often served with DP attention. The engine splits its
GPUs into ranks, on one node or several. Each rank runs attention on its own
batch of requests, and all ranks run the expert layers together. This gives
more KV cache and throughput than one attention group across all GPUs (tensor
parallelism).

Routing depends on how the ranks share work:

- **Each rank has its own prefix cache.** A rank reuses a prefix only if it
  computed that prefix.
- **The ranks step together.** Every rank waits for the others at each expert
  layer. The busiest rank sets the pace for all of them.

The engine picks a rank by load, which SGLang measures in requests or tokens
and vLLM in queue length and KV pressure, and never by the prompt. That keeps
ranks balanced and spreads a session across them.

SGLang, and vLLM with its default internal load balancer, run one HTTP server
on the first node for every rank, on one node or several. That matches how
Modelplane serves a multi-node engine today: from the leader pod. vLLM can also
run a server on every node, or one per rank, each on its own port.

### Where affinity stops today

Affinity has a level for each place the cache lives. The fleet gateway chooses
a cluster, and inside it the endpoint picker chooses a pod of the deployment's
InferencePool by prefix cache and queue depth. For a multi-node engine,
Modelplane routes to the leader pod. A DP-attention engine has several caches
behind each HTTP server, and the engine's balancer chooses between them.

We served GLM-5.3 NVFP4 with SGLang on one 8x B300 node through the Modelplane
gateway with a multi-turn agent workload. With one attention group (TP8), 96%
of prompt tokens came from cache. With eight DP ranks (DEP8) on the same node,
64% did.

## Goals

- The affinity [#693](https://github.com/modelplaneai/modelplane/issues/693)
  defines holds at the rank level once llm-d releases the rendezvous strategy: a
  conversation stays on one rank, and moves only when its pod fails or its rank
  is full.
- Rank routing doesn't add a policy of its own. Whatever the picker applies to
  pods, such as prefix scoring or an affinity key, applies to ranks.
- It works on one node on every backend, and across nodes wherever Modelplane
  gives each pod its rank, for any engine that meets one contract and whose load
  llm-d's picker reads.

Choosing the cluster is [#71](https://github.com/modelplaneai/modelplane/issues/71).

## Proposal

### Facts and policy

Rank routing needs two inputs. The number of ranks behind the engine's HTTP
server is a fact: the engine's flags set it, and any other value is wrong. How
to route over the ranks is policy, such as whether affinity is on and which key
it follows. Policy belongs to
[#693](https://github.com/modelplaneai/modelplane/issues/693), which sets it
once for clusters, pods, and ranks, including the operator's switch that turns
affinity off for a model. This design has the user state the fact beside the
flags that set it, on the server pod, and leaves the policy to #693.

### The engine contract

Modelplane already asks engines to meet a contract: an OpenAI API on the
serving port, and health on `/health`. An engine with DP ranks also meets these
terms:

- Its HTTP server, on the Standalone or Leader pod, serves every rank.
- A request with `X-Data-Parallel-Rank: i` runs on rank `i`, counted from 0
  across all the engine's pods.
- The server reports every rank's load as Prometheus series labelled with the
  rank.

vLLM meets them from v0.11.1 ([PR #24945](https://github.com/vllm-project/vllm/pull/24945))
with its internal load balancer. It labels each rank's series `engine` on
`/metrics`, including ranks on other nodes. SGLang meets them on its
OpenAI routes from [v0.5.10](https://github.com/sgl-project/sglang/pull/19832).
On one node its `/metrics` labels each rank `dp_rank`. Across nodes `/metrics`
covers only the leader's ranks, and `/v1/loads?format=prometheus` reports every
rank. An engine that ignores the header balances ranks itself, as it does today.

### Annotate the server

The engine's Standalone or Leader member sets llm-d's annotation
`llm-d.ai/data-parallel-size-local` in its template to the number of DP ranks
its HTTP server addresses, and the label `llm-d.ai/engine-type` to `vllm` or
`sglang`. Member templates pass both to the pod. The engine's flags set its
layout as they do today. Modelplane doesn't inject parallelism into an engine,
as the [unopinionated deployments design](./unopinionated-deployments.md)
decided. An engine without the annotation routes to the pod and leaves the rank
to the engine, as today.

Despite its name, the annotation counts every rank behind the server, however
the engine spreads them over pods. On one node that's the node's ranks. Across
nodes it's the total, both when the leader serves every rank, as SGLang and
vLLM's internal load balancer do, and when the leader runs only the HTTP server,
with `--data-parallel-size-local=0`.

The count equals the ranks the engine's flags set. For vLLM that's
`--data-parallel-size`, or `-dp`. For SGLang it's `--dp-size` times
`--attn-dp-size`. SGLang v0.5.23 deprecates the older `--dp-size=N
--enable-dp-attention` for `--attn-dp-size=N`, and both give `N`. llm-d
addresses at most 64 ranks behind one server, and gives a pod with a larger or
malformed count no endpoints.

This deployment serves GLM-5.3 with eight DP ranks on one node:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: glm-b300
  namespace: ml-team
spec:
  replicas: 1
  template:
    spec:
      modelCacheRef:
        name: glm-5.3-nvfp4-b300
      engines:
      - name: glm
        members:
        - role: Standalone
          nodeSelector:
            devices:
            - name: gpu
              count: 8
              selectors:
              - cel: device.driver == "gpu.nvidia.com" && device.attributes["gpu.nvidia.com"].architecture == "Blackwell"
          template:
            metadata:
              annotations:
                llm-d.ai/data-parallel-size-local: "8"
              labels:
                llm-d.ai/engine-type: sglang
            spec:
              containers:
              - name: engine
                image: lmsysorg/sglang:v0.5.23
                command: ["python3", "-m", "sglang.launch_server"]
                args:
                - --model-path=nvidia/GLM-5.3-NVFP4
                - --served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)
                - --quantization=modelopt_fp4
                - --tp-size=8
                - --attn-dp-size=8
                - --enable-metrics
                - --host=0.0.0.0
                - --port=8000
```

Across two nodes the leader sets the annotation to `"16"`, and the engine adds
a Worker member with `worker.nodes: 1`. Both members pass SGLang's flags for a
two-node launch: `--tp-size=16`, `--attn-dp-size=16`, `--nnodes=2`,
`--dist-init-addr` with the leader's address, and
`--node-rank=$(MODELPLANE_RANK)`. A vLLM engine on two nodes runs its leader
and a headless worker as the unopinionated deployments design shows, and sets
`"16"` because its leader's server addresses all 16 ranks.

### Route to ranks

The picker makes the engine's HTTP server one endpoint per rank. It runs the
same scorers and weights on rank endpoints that it runs on pods.

```mermaid
flowchart LR
    P["Endpoint picker"] -- "X-Data-Parallel-Rank: 9" --> S
    subgraph L["Leader pod"]
        S["HTTP server"] --> A["Ranks 0-7"]
    end
    subgraph W["Worker pod"]
        B["Ranks 8-15"]
    end
    S --> B
```

Each rank endpoint reads its own rank's load. Without an affinity key, the
prefix-cache and queue scorers place each request on a rank as they place
requests on pods. Once llm-d releases the rendezvous strategy that
[#722](https://github.com/modelplaneai/modelplane/pull/722) proposes, a
conversation stays on its home rank while the rank has room, and #693's off
switch covers ranks.

Rank routing needs [llm-d's picker v1.1.0](https://github.com/llm-d/llm-d-router/blob/d18aa23a/docs/data-parallel-ranks.md)
or later, which Modelplane's default picker runs since
[#728](https://github.com/modelplaneai/modelplane/pull/728). A user-written
picker older than v1.1.0 ignores rank routing.

The v1.1.0 picker splits any pod with the annotation into rank endpoints,
whatever its configuration. It sets `X-Data-Parallel-Rank` on every request it
sends to a rank and replaces any value the client sent. It reads each engine's
load by the `llm-d.ai/engine-type` label, and without the label reads vLLM's
metric names. vLLM's load comes from `/metrics`, and so does SGLang's on one
node. Modelplane's picker configuration doesn't change for vLLM, or for SGLang
on one node.

A two-node SGLang engine's `/metrics` covers only the leader's ranks, so the
default picker would see the worker's ranks as idle. Such an engine writes its
own picker, as below, that reads `/v1/loads` and sets the engine's KV block
size, which `/v1/loads` doesn't report. Modelplane's two-node SGLang recipe
includes that picker configuration.

Modelplane runs two pickers, and each learns prefixes only from the requests it
routes. A picker that hasn't seen a session's earlier turns routes it by load,
and the two pickers can settle the session on two ranks that both store its
prefix. The more endpoints the pickers choose between, the more often that
happens, and ranks add many. The rendezvous strategy from
[#722](https://github.com/modelplaneai/modelplane/pull/722) removes the gap,
because both pickers derive the same rank from the affinity key. Rank
routing releases before it, with the scorers alone.

A deployment that writes its own picker, with `serving.router: EndpointPicker`,
sets the load source in its own picker configuration.
Prefill and decode engines need a user-written picker today, so this is how
they use rank routing, with llm-d's routing sidecar at v1.1.0 or later to pass
the prefill rank.

### Acceptance

A busy rank costs more than a busy pod, because the ranks step together. The
weights stay as they are, and runs of the GLM-5.3 workload above, at one load
with two pickers, decide whether they hold. Modelplane publishes recipes for
SGLang on one node and on two, and runs vLLM across two nodes once. Each run
compares its engine and layout with and without the annotation, where the engine
balances its own ranks. For SGLang on one node, that baseline serves 64% of
prompt tokens from cache. With the scorers alone, a run passes when its cached
share is higher than its baseline's, and throughput and median and p99 time to
first token are no worse. The p99 shows a busy rank holding the others back. If
a run fails, rank routing releases with the rendezvous strategy instead. With
the rendezvous strategy, a run passes when at least 90% of prompt tokens come
from cache, with the same bar on throughput and time to first token. The recipes
set `--enable-cache-report`, which makes SGLang report cached tokens.

### Limits

- A rank endpoint has one destination. The gateway doesn't retry a request on
  another pod when the rank's pod fails before the response starts.
- The picker checks health per pod. A rank that stalls while its pod reports
  healthy keeps getting requests, and its load keeps its last value.
- One HTTP server takes every request for the engine's ranks, as it does today.
- Each rank endpoint scrapes the server's load URL. The server answers one
  scrape per rank per picker where it answered one. The acceptance runs measure
  the cost.
- The picker sees every engine's copies times its ranks as endpoints, up to 8
  engines times 64 copies times 64 ranks in a replica, and keeps a prefix index
  for each.
- Until llm-d releases the rendezvous strategy, the two pickers can split a
  conversation across two ranks. The acceptance runs bound the cost.
- Modelplane doesn't check the annotation against the engine's flags. A count
  above the engine's sends requests to ranks the engine rejects, and a count
  below it leaves ranks idle.
- The default picker reads a two-node SGLang engine's load from `/metrics`. It
  sees the worker's ranks as idle and sends them more requests, and because the
  ranks step together, the whole engine slows. Such an engine writes its own
  picker or leaves the annotation off.
- An engine with the annotation and without the `llm-d.ai/engine-type` label is
  read with vLLM's metric names. An SGLang engine then shows every rank with
  zero load.
- An engine without the annotation passes a client's `X-Data-Parallel-Rank` to
  the engine, as it does today.

## Future improvements

**More HTTP servers.** When one server limits throughput, vLLM can run a
server on every node or on every rank. Either changes which pods and
ports serve, and how the header counts ranks, which one annotation can't
describe. That would be a field on the engine.

**Engine-reported prefixes.** The picker can follow the engine's KV cache
events per rank instead of learning prefixes from its own routing. Both pickers
would then see the same cache.

## Alternatives considered

### Inject the layout

Modelplane could take a declared DP size and split it evenly over the
engine's pods, setting each pod's local size in a variable for its flags.
The size would then have one source. That reverses the unopinionated
deployments design, which leaves parallelism to the engine's flags, and an even
split doesn't describe a leader that runs only the HTTP server. Routing needs
only the ranks behind the server.

### A ranks field

An engine could declare `dataParallel.ranks`, and Modelplane would set the
annotation, choose the load source, and reject a count above 64, a missing
engine-type label, a replica that mixes load sources, and a count that differs
from the engine's flags. Those checks would catch real mistakes, at the cost of
an API field for a value llm-d already defines as a pod annotation. The flag
check also means parsing flags, which misses those set in a config file or a
shell command. With the annotation, the docs and Limits cover those cases. A
field can come when more HTTP servers need one, and bring the checks with it.

### Choose the load source for two-node SGLang

Modelplane could render the default picker to read `/v1/loads` when a replica's
engines are two-node SGLang with the annotation. Users of the published recipe
wouldn't write a picker. It would also mean Modelplane infers what a
deployment runs from its members and labels, which this design avoids. Prefill and decode
engines already write their own picker, and two-node SGLang does the same.

### A server placement enum

A field such as `frontend: Leader | PerPod` could cover vLLM's server on every
node from the start. It joins two facts, which pods serve and how many ranks
each one addresses, and a server per rank needs a third value that adds ports.
SGLang and vLLM both default to one server on the leader, across nodes too, so
this design supports that and leaves the others to a field designed with all
three.

### A router beside the engine

[#500](https://github.com/modelplaneai/modelplane/issues/500) started from SGLang's router, which hashes sessions to ranks with
`--dp-aware` and a consistent-hashing policy. Members can now run containers
beside `engine`, so the router can run as a sidecar on the serving port with no
API change. It serves only SGLang, and it's a
second router behind the cluster's picker, with its own view of prefixes and
load.

### Share the cache across ranks

SGLang's HiCache and LMCache can give ranks a shared tier in host memory or on
[local disk](./kv-cache-offload.md). A hit there still copies KV to the GPU,
and the setup differs per engine. Routing keeps hits in GPU memory, and a
deployment can use both.
