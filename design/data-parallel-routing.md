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

An engine declares how many DP ranks its HTTP server addresses. Modelplane
makes each rank an endpoint of the cluster's picker, with its own
load. The picker applies the same affinity policy to ranks that it applies to
pods, and names the rank it chose in the `X-Data-Parallel-Rank` header. The
engine runs the request on that rank.

```yaml
engines:
- name: glm
  dataParallel:
    ranks: 8
  members:
  - role: Standalone
    template:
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
  gives each pod its rank, for any engine that meets one contract.

Choosing the cluster is [#71](https://github.com/modelplaneai/modelplane/issues/71).

## Proposal

### Facts and policy

Rank routing needs two inputs. The number of ranks behind the engine's HTTP
server is a fact: the engine's flags set it, and any other value is wrong. How
to route over the ranks is policy, such as whether affinity is on and which key
it follows. Policy belongs to [#693](https://github.com/modelplaneai/modelplane/issues/693),
which sets it once for clusters, pods, and ranks, including the operator's
switch that turns affinity off for a model. This design adds the fact, on the
engine that the fact describes, and leaves the policy to #693.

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

### Declare the ranks

An engine sets `dataParallel.ranks` to the number of DP ranks its HTTP server
addresses. That's the one fact routing needs. The engine's flags set its layout
as they do today. Modelplane doesn't inject parallelism into an engine, as the
[unopinionated deployments design](./unopinionated-deployments.md) decided. An
engine without `dataParallel` routes to the pod and leaves the rank to the
engine, as today.

The count is the same however the engine spreads its ranks over pods. An
engine on one node sets the ranks on that node. An engine across nodes whose
leader serves every rank, as SGLang and vLLM's internal load balancer do, sets
the total. So does an engine whose leader runs only the HTTP server, with
`--data-parallel-size-local=0`, and puts every rank on its workers.

`ranks` is from 2 to 64. Sixty-four is the most ranks llm-d's picker addresses
behind one server, and the API rejects a larger count rather than route to the
pod without saying so. `dataParallel` is a struct so that it can grow: placing
HTTP servers on more pods than the leader would add a field beside `ranks`.

In every layout above, `ranks` equals the ranks the engine's flags set. For
vLLM that's `--data-parallel-size`, or `-dp`. For SGLang it's `--dp-size` times
`--attn-dp-size`, also spelled `--data-parallel-size` and
`--attention-data-parallel-size`. SGLang v0.5.23 deprecates the older
`--dp-size=N --enable-dp-attention` for `--attn-dp-size=N`, and both give `N`.
When the Standalone or Leader member's arguments set these flags, as
`--attn-dp-size=8` or `--attn-dp-size 8`, the API rejects a `ranks` that
differs. It matches whole flag names, so `--data-parallel-size-local` doesn't
count. The flags can also come from a config file or a shell command, and there
the count stays the one source.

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
        dataParallel:
          ranks: 8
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

Across two nodes the engine sets `ranks: 16` and adds a Worker member with
`worker.nodes: 1`. Both members pass SGLang's flags for a two-node launch:
`--tp-size=16`, `--attn-dp-size=16`, `--nnodes=2`, `--dist-init-addr` with the
leader's address, and `--node-rank=$(MODELPLANE_RANK)`. A vLLM engine on two
nodes runs its leader and a headless worker as the unopinionated deployments
design shows, and sets `ranks: 16` because its leader's server addresses all 16
ranks.

### Route to ranks

Modelplane makes the engine's HTTP server `ranks` endpoints of the picker, one
per rank. The picker runs the same scorers and weights on rank endpoints that
it runs on pods.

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

llm-d reads the ranks behind a pod's server from the pod annotation
`llm-d.ai/data-parallel-size-local`. Modelplane sets it to `ranks` on the
Standalone or Leader pod of an engine with `dataParallel`. The v1.1.0 picker
splits any pod with the annotation into rank endpoints, whatever its
configuration. The API rejects the annotation in a member template unless the
deployment writes its own picker. The picker sets `X-Data-Parallel-Rank` on
every request it sends to a rank and replaces any value the client sent.

Modelplane renders the default picker's configuration, one per replica. It
reads each engine's load from where the engine reports it, by the
`llm-d.ai/engine-type` label the picker already uses to read engine metrics.
Without the label, or with a value it doesn't know, the picker reads vLLM's
metric names. With the default picker, the API requires an engine with
`dataParallel` to set the label to `vllm` or `sglang` on its Standalone or
Leader member. vLLM's load comes from `/metrics`, and so does
SGLang's on one node. For an SGLang engine with `dataParallel` and a Worker
member, the picker reads `/v1/loads`, whose metric names differ. Modelplane
already gives the picker the engine's KV block size from its flags, which
`/v1/loads` doesn't report. A picker reads every endpoint's load from one path,
so the API rejects a replica that has such an engine beside any engine read from
`/metrics`. Supporting another engine adds an entry for its type.

Modelplane runs two pickers, and each learns prefixes only from the requests it
routes. A picker that hasn't seen a session's earlier turns routes it by load,
and the two pickers can settle the session on two ranks that both store its
prefix. The more endpoints the pickers choose between, the more often that
happens, and ranks add many. The rendezvous strategy from
[#722](https://github.com/modelplaneai/modelplane/pull/722) removes the gap,
because both pickers derive the same rank from the affinity key. Rank
routing releases before it, with the scorers alone.

### Acceptance

A busy rank costs more than a busy pod, because the ranks step together. The
weights stay as they are, and runs of the GLM-5.3 workload above, at one load
with two pickers, decide whether they hold. Modelplane publishes recipes for
SGLang on one node and on two, and runs vLLM across two nodes once. Each run
compares its engine and layout with and without `dataParallel`, where the engine
balances its own ranks. For SGLang on one node, that baseline serves 64% of
prompt tokens from cache. With the scorers alone, a run passes when its cached
share is higher than its baseline's, and throughput and median and p99 time to
first token are no worse. The p99 shows a busy rank holding the others back.
If a run fails, rank routing releases with the rendezvous strategy instead.
With the rendezvous strategy, a run passes when at least 90% of prompt tokens
come from cache, with the same bar on throughput and time to first token. The recipes set `--enable-cache-report`, which makes SGLang report
cached tokens.

A deployment that writes its own picker, with `serving.router: EndpointPicker`,
gets the annotation, and its own picker configuration sets the load source.
Prefill and decode engines need a user-written picker today, so this is how
they use rank routing, with llm-d's routing sidecar at v1.1.0 or later to pass
the prefill rank.

### Limits

- A rank endpoint has one destination. The gateway doesn't retry a request on
  another pod when the rank's pod fails before the response starts.
- The picker checks health per pod. A rank that stalls while its pod reports
  healthy keeps getting requests, and its load keeps its last value.
- One HTTP server takes every request for the engine's ranks, as it does today.
- Each rank endpoint scrapes the server's load URL. The server answers `ranks`
  scrapes per picker where it answered one. The acceptance runs measure
  the cost.
- The picker sees every engine's copies times its ranks as endpoints, up to 8
  engines times 64 copies times 64 ranks in a replica, and keeps a prefix index
  for each.
- Until llm-d releases the rendezvous strategy, the two pickers can split a
  conversation across two ranks. The acceptance runs bound the cost.
- A `ranks` that doesn't match a DP size set outside the engine's arguments
  isn't detected. A count above the engine's sends requests to ranks the engine
  rejects, and a count below it leaves ranks idle.
- An engine without `dataParallel` passes a client's `X-Data-Parallel-Rank` to
  the engine, as it does today.

## Future improvements

**More HTTP servers.** When one server limits throughput, vLLM can run a
server on every node or on every rank. Either changes which pods and
ports serve, and how the header counts ranks. That's a new field in
`dataParallel` beside `ranks`.

**Engine-reported prefixes.** The picker can follow the engine's KV cache
events per rank instead of learning prefixes from its own routing. Both pickers
would then see the same cache.

## Alternatives considered

### Inject the layout

Modelplane could take the engine's DP size and split it evenly over the
engine's pods, setting each pod's local size in a variable for its flags.
The size would then have one source. That reverses the unopinionated
deployments design, which leaves parallelism to the engine's flags, and an even
split doesn't describe a leader that runs only the HTTP server. Routing needs
only the ranks behind the server.

### Let the user set the annotation

Member templates pass annotations through, so a user could set llm-d's
annotation and get rank routing from the v1.1.0 picker with no new field, as
users already set `llm-d.ai/engine-type`. The default picker would then route to
ranks without Modelplane knowing it. Modelplane couldn't choose the load source,
so a two-node SGLang engine would read `/metrics`, which covers only the
leader's ranks. It also couldn't reject a replica that mixes load sources, or
check the count against the engine's flags. Modelplane renders the default
picker's configuration, so it needs the count.

### The ranks in the routing policy

#693's routing policy could store each engine's rank count next to the session
key and the off switch, so one block would describe a model's routing. The
policy would list engines by name and repeat the engine list. The count would
also sit apart from the engine whose flags set it. The count describes the
engine, like a member's `nodes`, so it stays on the engine, and the policy
controls whether affinity applies to ranks.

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

### Read the engine's flags

Modelplane already reads the KV block size from `--block-size` or
`--page-size`. It could read the DP size flags the same way. The count can also come
from a config file or a shell command. Each miss loses rank
routing without an error. A declared count makes rank routing a choice the
deployment shows, and Modelplane checks it against the flag where it finds one.
