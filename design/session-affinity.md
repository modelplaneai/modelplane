# Session affinity

**Status:** Draft
**Date:** December 2026
**Author:** Dennis Ramdass
**Issues:** [#693](https://github.com/modelplaneai/modelplane/issues/693), with [#71](https://github.com/modelplaneai/modelplane/issues/71) and [#500](https://github.com/modelplaneai/modelplane/issues/500)

## Summary

A multi-turn session sends its whole conversation on every turn. When a turn
reaches the engine that served the turn before, the engine reuses the cached
prefix and computes only the new messages. When it reaches another engine, that
engine computes the whole conversation again. Modelplane spreads a model's
requests across replicas, pods, and data-parallel ranks, and nothing keeps a
session's turns together at any of those levels.

Modelplane resolves one affinity key per request at the fleet gateway, a hash
of how the conversation starts, its caller, and its session ID when it has one.
Every level routes by it. The fleet gateway hashes the key to a replica. Inside
the replica, the endpoint picker hashes it to a pod or a data-parallel rank. A
conversation moves only when its target fails or, inside a replica, is full.
One field on the `ModelService` turns affinity off for a model.

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelService
metadata:
  name: glm
  namespace: ml-team
spec:
  endpoints:
  - name: stable
    selector:
      matchLabels:
        modelplane.ai/deployment: glm-b300
  affinity:
    type: Session   # None turns affinity off
```

## Background

### Cache placement

An engine keeps the KV cache of the prompts it has served and reuses it when a
later prompt starts with the same tokens. Turn N of a session is turn N-1 plus a
few new messages, so on the right engine it costs the new messages, and on any
other engine it costs the whole conversation. For an agent with a 100,000-token
context, that's most of the request's prefill work.

Modelplane routes a request in two hops. The fleet gateway picks a
`ModelEndpoint`, which is one replica of a deployment, by weight and priority.
Inside the replica's cluster, the replica's endpoint picker picks an engine pod
by prefix cache and queue depth. An engine with data-parallel (DP) attention
holds a separate cache per rank, and
[the DP routing design](https://github.com/modelplaneai/modelplane/pull/721)
proposes making each rank a picker endpoint. The cache is on one rank of one
pod of one replica, so affinity has to hold at every hop.

### What breaks it today

- **The fleet hop ignores the session.** With four endpoints, the gateway sends
  75% of follow-up turns to an endpoint other than the one that served the
  turn before.
- **Each picker learns prefixes from its own traffic.** Each replica runs
  two pickers for availability. A picker that hasn't seen a session's earlier
  turns routes it by load, and the two pickers can settle a session on two pods.
- **A prefix many sessions share pulls them to one place.** Every session of one
  application starts with the same system prompt and tool list. Routing by
  prefix alone favours the engine that holds it.

Callers already say which requests belong together. Claude Code sends
`x-claude-code-session-id`, OpenCode sends `x-session-affinity`, and Codex sends
`session-id`.

## Goals

- Every turn of one conversation goes to the same replica, pod, and rank, whether
  or not the caller sends a session ID, for a single-tier service on Modelplane's
  default picker.
- Common agent harnesses work without changes, and their session headers split
  conversations that start the same way. Other callers send `x-session-id` to
  split them.
- A conversation moves only when its target fails or leaves the fleet, or when
  its pod or rank is full, and a prefix many sessions share doesn't pull them
  all to one target.
- An operator can turn affinity off for a model.
- Metrics show where keys come from, how often requests leave their home, and
  the share of prompt tokens served from cache.

Moving KV cache between engines, routing to a different model for a warm cache,
and moving conversations off a full replica are out of scope. A multi-tier
service gets affinity inside each replica only, and a replica with its own
router, such as Dynamo's or a user-written picker, places requests its own way.

## Proposal

Each level hashes the same key over its own targets:

```mermaid
flowchart LR
    C[Caller] --> G["Fleet gateway<br/>resolves the key<br/>Maglev over endpoints"]
    G --> R1["Replica A<br/>endpoint picker<br/>rendezvous over pods and ranks"]
    G -. "fails" .-> R2[Replica B]
    R1 --> P1[Pod 1]
    R1 --> P2["Pod 2, rank 3"]
```

### One affinity key

The fleet gateway resolves one key per request. The key is a SHA-256 digest of
the request's start, its system prompt and first user message, together with its
session ID when it has one and its caller. The session ID is the first of these
headers that's present: `x-session-id`, then an agent harness's session header,
`x-claude-code-session-id`, `x-session-affinity`, or `session-id`.

Each part of the key splits what the other groups. A harness sends its parent's
session ID with each subagent's requests. Each subagent starts with its own
messages and gets a key of its own. Conversations that start the same way get
one key per session, so an evaluation that runs many sessions of
one template spreads across endpoints. A harness that Modelplane doesn't know
still gets a key per distinct start.

The key changes when the conversation's start changes, such as after its
harness compacts it, and the engine has no cache for the new start anyway. It
also changes when a harness continues a conversation under a new session ID,
as `claude --resume --fork-session` does, which costs one cache miss per fork.
The digest covers the messages' content, not their encoding, with one rule for the
Chat Completions and Messages APIs. The system prompt is the Messages API's
top-level `system` field, or the Chat Completions `system` and `developer`
messages. Each message contributes its text and other parts in order, without
per-part options such as `cache_control`. A caller that moves its cache marker
each turn keeps its key.

The gateway writes the key to `x-modelplane-affinity-key` and replaces any value
the caller sent. The digest bounds the header's length. The gateway removes the
header before it sends a request to a provider Modelplane doesn't run, as it
removes `x-modelplane-caller` today. A request without messages, such as an
embedding request, gets a key only when it has a session ID, from that ID and
its caller. A request without messages or a session ID doesn't get a key. The
pickers route it as they do today, and the fleet hop as the next section says.
Identical single-turn requests, such as an evaluation that repeats one prompt,
share a key and go to one replica, where each one after the first is a full
cache hit.

The caller is the identity the gateway already derives as `x-modelplane-caller`,
or empty when a request has none. The gateway trusts it only behind `auth` or a
fronting gateway that sets it. Elsewhere a client sets its own, and the caller
doesn't separate probes. Prefix caching lets a request see, by its latency,
whether its engine stores a prefix. Without the caller in the key, affinity
would send another caller's probe to the engine that stores a conversation's
start every time. With it, callers who send identical prompts don't share a
home. Tenants that must not share a cache at all still need separate
deployments.

A router that picks the model for a request, such as one that sends
`model: auto` to a cheap or a strong model, runs before the fleet hop. It can
key its choice on the same header. A conversation then keeps one model, and
each of its subagents can get a model of its own.

### The fleet hop

For a hashing service, a `ModelService` with affinity whose endpoints share
one priority in its spec, every gateway picks an endpoint by consistent hashing
of the key over the service's endpoints. The hash is Maglev, Envoy's consistent
hash. It's a function of the endpoint set and weights alone,
so gateways that see the same endpoints in service compute the same endpoint
without talking to each other. Weight becomes a share of conversations rather
than of requests, and a 90/10 canary sends one conversation in ten to the
canary. This design updates the `ModelService` API reference and the fleet
gateway design to say so.

A conversation moves in these cases:

- **Its endpoint fails a request.** The gateway retries, as it does today, on
  connect failure, reset, 429, and 503. Every gateway retries a given key to
  the same other endpoint.
- **Its endpoint leaves the hash.** Five consecutive 5xx eject an endpoint from
  a gateway, and Modelplane removes an endpoint whose replica stops serving.
  Either way the endpoint leaves the hash. Its conversations move, and Maglev
  moves a few percent of the others as it rebuilds its table. Ejection is per
  Envoy, so until Modelplane removes the endpoint, a gateway that ejected it
  and one that didn't send its conversations to different places. Each
  gateway's route also drops unusable endpoints on its own, so gateways can
  disagree briefly while an endpoint's state settles.

A full replica keeps its conversations and queues their requests, as every
replica does today when all are full. Hashing spreads conversations over
replicas by weight, so with many conversations per replica their load evens
out. A replica that serves a few very long conversations can run hotter than
the rest. No replica reports to the gateway that it's full, so the gateway
keeps sending it those conversations. #693 asks that requests move off an
overloaded replica. This design moves them only between a replica's pods and
ranks, and the alternatives cover spilling at the fleet.

The gateway sends every conversation that shares a key to one replica, where
its pods share the load. That happens with identical single-turn requests, and
with an application whose requests open with the same system prompt and first
message and have no session ID. Callers of such a service send a session ID, or
the service sets `type: None`.

Envoy's hashing picks the priority tier from the hash as well, and a retry
doesn't step to the next tier. A tier gives way to the next only when the
gateway ejects or Modelplane removes its endpoints. So the fleet hop hashes
only for a service whose endpoints share one priority. A service with several
tiers keeps least-request at the fleet hop, which keeps per-request failover
to a lower tier, and still sends the key to every replica.

For a hashing service, the gateway spreads a request without a key at random in
proportion to weight, rather than to the endpoint with the fewest requests in
flight. Services that
serve mostly keyless traffic, such as embeddings, set `type: None`.

When a failed endpoint recovers, its conversations move back. Keeping them where
they moved needs per-conversation state shared across gateways, which puts a
store in every request's path. Moving back causes one cache miss per moved
conversation that's still active, as many as the failure caused. A replica that
fails in bursts while it reports that it's serving cycles through ejection, and
each cycle moves its conversations away and back. Envoy lengthens each ejection
up to five minutes, and the cycle ends only when the replica stops failing or
reports that it isn't serving.

`spec.affinity` reaches each gateway through the service's `ModelRoute`, as the
other routing fields do. Modelplane adds a load balancing policy to each route
of a hashing service, and merges it into the gateway's policy so the route keeps
the gateway's retries and ejection. Other services keep the gateway's policy alone.

This needs two changes to agent-router, which Modelplane runs as the fleet
gateway's AI layer and which already reads every request's body to find its
model. It resolves the key into the header. It also gives Envoy one identity per
endpoint, the `ModelEndpoint`'s namespace and name, with the endpoint's weight.
Modelplane derives each backend's name from its gateway's route, so the backend
name differs between gateways. By default Envoy places a host in the hash by
address. Replicas on one cluster share a gateway address, a cluster gateway
behind a load balancer resolves to several addresses that gateways can resolve
differently, and a changed address would move conversations. Modelplane upgrades
agent-router to a release that has both changes before it turns affinity on. Key
resolution is the change every level depends on: without it, nothing has
affinity. Without the endpoint identity, the fleet hop keeps least-request and
the pickers still follow the key.

### Inside the replica

The endpoint picker keeps a conversation on one endpoint, a pod or a rank, by
rendezvous hashing of the key. Rendezvous hashing ranks every endpoint for a
key, and the request goes to the first endpoint in that order with room, which
is the conversation's home unless the home is full. An endpoint has room while
its queue of waiting requests is under a limit. KV cache use doesn't count,
because a busy engine runs with its cache nearly full. The order depends on the
key and the endpoint set alone, so both pickers choose the same endpoint without
sharing state. A turn served away from home misses the cache there. The
conversation returns home on the next turn the home has room for, and the home
recomputes only the messages it missed.

llm-d's [session affinity filter](https://github.com/llm-d/llm-d-router/blob/v1.1.0/pkg/epp/framework/plugins/scheduling/filter/sessionaffinity/README.md)
either returns the chosen pod in a response header for the client to send back,
which API clients don't do, or pins a session to a pod in each picker's memory,
even when that pod's queue is long. llm-d's multi-cluster router already hashes
sessions to clusters with its stateless
[`rendezvous` package](https://github.com/llm-d/llm-d-router/tree/v1.1.0/pkg/epp/framework/plugins/scheduling/util/rendezvous).
We'll propose a strategy for the session affinity filter that uses that package
with its key read from a header and a queue limit for room. Modelplane's default
picker configuration runs it, reading `x-modelplane-affinity-key`, ahead of the
prefix-cache and queue scorers. A request without a key goes to the scorers, as
today. Until the strategy is in a llm-d release, the default picker routes by
prefix and load, as it does now.

The header, not the llm-d strategy, is what a replica's router depends on. Any
endpoint picker for the Gateway API Inference Extension can follow it, and a
deployment that writes its own picker, with `serving.router: EndpointPicker`,
decides in its configuration whether to. A replica that routes through another
frontend, such as Dynamo's, keeps the fleet hop's affinity and places requests
inside the replica its own way.

Data-parallel ranks are picker endpoints in the
[rank routing design](https://github.com/modelplaneai/modelplane/pull/721), and
the same rule applies to them. A conversation stays on its home rank while the
rank has room.

### The off switch

`ModelService.spec.affinity.type` is `Session`, the default, or `None`. With
`None`, the gateway doesn't resolve a key and removes any key header the caller
sent. The fleet hop goes back to least-request, and the pickers route by prefix
and load. The pickers follow the key the gateway sends. The one field turns their
affinity off too.

`type` is a required discriminator whenever a service sets `affinity`, so a
later strategy can add its own settings beside it.

### Scale

- **State.** No component stores anything per conversation. Gateways and
  pickers recompute every placement from the key and the endpoint set, so memory
  doesn't grow with the number of conversations, and either can scale out
  without coordinating.
- **Endpoints.** Envoy's Maglev table has 65,537 entries, enough to hold each
  endpoint's weight closely for a service with hundreds of replicas. The picker
  ranks every endpoint for each request, up to 64 copies times 64 ranks, which
  costs a hash per endpoint.
- **Autoscaling.** Adding a replica moves its share of conversations to it, each
  with one cache miss, and removing one moves its own conversations and a few
  percent of the others. An autoscaler that adds and removes replicas often
  costs a miss per moved conversation each time.
- **Regions.** A service's endpoints can span regions. Hashing places a
  conversation by key, not by distance, as weights do today. A service that
  should stay in a region selects only that region's endpoints, as the fleet
  gateway design describes.
- **Gateway cost.** The key hashes the system prompt and the first user message
  on every request. agent-router already reads the body to find the model, so
  this adds one hash of those two messages.

### Metrics

Affinity adds two metrics, and reads the gateway's retries and ejections that
[#536](https://github.com/modelplaneai/modelplane/issues/536) collects per
service:

| Metric | Labels | Source |
|---|---|---|
| `modelplane_frontend_affinity_keys_total` | `service`, `source` of the session ID (`x-session-id`, `harness`, `content` for none, `none` for no key) | agent-router, as it resolves the key |
| `modelplane_affinity_spills_total` | `deployment` | The picker, when a request goes past a full home endpoint |

The outcome affinity exists for, the share of prompt tokens served from cache,
already exists per deployment: `modelplane_prefix_cache_hits_total` divided by
`modelplane_prefix_cache_lookups_total`.

### Acceptance

The acceptance runs measure the cache share from the test client, which counts
cached tokens in each response after a conversation's first turn:
`usage.prompt_tokens_details.cached_tokens` on Chat Completions and
`usage.cache_read_input_tokens` on the Messages API. The engines run with
SGLang's `--enable-cache-report` or vLLM's `--enable-prompt-tokens-details`.

- A multi-turn agent workload against a model served from two clusters, through
  two gateways. Every gateway sends each conversation to the same endpoint, and
  at least 90% of prompt tokens after the first turn come from cache. Stopping
  one replica moves each of its active conversations once, and fewer than 5% of
  the others.
- The data-parallel recipe from [the DP routing
  design](https://github.com/modelplaneai/modelplane/pull/721), with two pickers
  and the rendezvous strategy, also serves at least 90% of prompt tokens after
  the first turn from cache.
- The docs describe the default, the key sources, the off switch, and when a
  conversation moves.

### Rollout

Each step releases on its own:

1. Modelplane makes data-parallel ranks picker endpoints
   ([#721](https://github.com/modelplaneai/modelplane/pull/721)), on the v1.1.0
   picker it runs since [#728](https://github.com/modelplaneai/modelplane/pull/728).
2. agent-router resolves the key and gives each endpoint a stable identity and
   weight. Modelplane upgrades to that release from the v1.3.0 it runs since
   [#723](https://github.com/modelplaneai/modelplane/pull/723), and adds
   `spec.affinity` and the key metric. Affinity defaults on, so the fleet hop of
   every single-tier service changes from least-request to hashing on upgrade.
3. llm-d adds the rendezvous strategy and its spill metric. Then Modelplane's
   default picker uses it, and the two pickers agree.

## Alternatives considered

### llm-d's multi-cluster router at the fleet

llm-d's router can run as a hub whose endpoints are clusters. It hashes sessions
to clusters weighted by ready pods, spills when a cluster is full, and fails
over when its metrics go stale, which covers most of this design's fleet hop.
It routes only to clusters that run llm-d, not to the external providers a
`ModelService` can include, and it would be a second router behind the fleet
gateway. This design uses its algorithm inside the replica instead.

### Hash the start of the prompt

The fleet could hash the first bytes of the request, as
[#71](https://github.com/modelplaneai/modelplane/issues/71) proposed. That
doesn't need a key from the caller. The start of a request is the system prompt
and tool list, which every session of an application shares, so every session would
reach one endpoint. The key also hashes the first user message, which tells
those sessions apart.

### Use the session ID alone

The key could be the session ID when a request has one, and a caller could
group conversations that start differently on one endpoint. Harnesses don't
use the ID that way: they send one ID for a session and all its subagents, and
OpenCode sets `x-session-id` itself. A session's subagents would share one home
and one order of endpoints. Once the home filled, their turns would move
between pods and miss the cache.

### Remember each conversation's target

A shared table from conversation to endpoint, or a cookie the client echoes,
would keep moved conversations where they moved after a recovery. A shared table
puts a store in every request's path across regions, and API clients don't echo
cookies or headers. Hashing gets the same placement without state, and pays one
cache miss per moved conversation on recovery.

### Bounded-load hashing at the fleet

Envoy can cap each host at a multiple of the average load and spill the rest,
which would move conversations off a hot replica. Each gateway measures load
from its own requests and would spill different conversations, disagreeing
exactly when load is high, and Envoy Gateway doesn't expose the setting. A
replica's picker spills between its own pods with a load signal every picker
shares.

### Shed load from a full replica

The replica's picker could hold requests while its engines report saturation
and answer 429 after a wait. The gateway would then retry them on another
replica. llm-d's flow control does this. Its saturation detectors judge the
replica as a whole, which fits once the pickers spill between pods. It would
also send 429s to callers of a single-endpoint service, whose requests queue
today. A deployment's picker serves every `ModelService` that selects it,
whatever their `type`, so one service's choice would shed another's requests.
This design doesn't shed load at the fleet hop.

### Score prefixes from the engine's cache events

The pickers could follow each engine's KV cache events instead of learning
prefixes from their own routing. Both pickers would then see the same cache,
which fixes the split inside a replica without a key. It needs an event stream
from every engine and does nothing for the fleet hop, where the gateway can't
see any engine's cache.

### A switch per level

The `ModelService` could control the fleet hop and the deployment could control
the pickers. Those switches would need to agree. An operator turns affinity off
for a model name, which maps to a `ModelService`, and the key header takes that
choice to every level.
