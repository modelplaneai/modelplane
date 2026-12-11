---
title: How it schedules
weight: 20
description: How the FleetScheduler places replicas across the fleet, which work waits or stops when GPUs run short, and the limits of that placement.
---
**API:** [`modelplane.ai/v1alpha1` · FleetScheduler]({{< ref "/reference/fleetschedulers" >}}) · [`ModelReplicaBinding`]({{< ref "/reference/modelreplicabindings" >}}) · [`ModelReplica`]({{< ref "/reference/modelreplicas" >}})
<!-- vale write-good.Passive = NO -->
When an ML team creates a [ModelDeployment]({{< ref "/models/model-deployment.md" >}}),
a [FleetScheduler]({{< ref "/platform/fleet-scheduler.md" >}}) picks the cluster
each replica runs on and the node pool each engine uses. When the fleet has more
work than GPUs, it also decides which work waits, and which stops to make room.
Platform teams don't drive it replica by replica, but what they publish, the
clusters, their labels, each pool's
[InferenceClass]({{< ref "/platform/inference-class.md" >}}) and the
[ModelPriorityClasses]({{< ref "/platform/model-priority-class.md" >}}), is
exactly what it matches and orders against. This page explains how it places
work and where it deliberately stops short, so you can reason about why a
deployment landed where it did, or why it's waiting.

## One scheduler places the whole fleet

A FleetScheduler plans every `ModelReplica` it selects in one pass, from every
`InferenceCluster` it selects with its published capacity, and the
`ModelPriorityClass` values. It records each placement in a `ModelReplicaBinding`
with the replica's name, along with any preemption or drain it decides on, and
in its own status why any replica waits, preempts or drains.
Deployments create replicas unplaced, and each runs on the cluster its binding
names.

Crossplane never reconciles one composite resource concurrently, so the
FleetScheduler is the only writer of placements, and each pass starts from the
bindings the last one composed. Deployments don't compete for
the same free GPUs, and waiting work runs in priority order rather than
whichever reconcile ran first.

A pass first keeps every placed replica where it runs. The scheduler never
moves a replica to improve the global picture, even if a better cluster appears
later, so placement doesn't churn underneath a running deployment. A placed
replica leaves its cluster only when:

- its cluster is deleted, or no longer matches the replica's `clusterSelector`
  or the scheduler's, or no longer has the cache storage a `ModelCache` needs
- its cluster gains a `NoExecute` taint the replica doesn't tolerate
- no pool on its cluster satisfies a member's `nodeSelector`
- its namespace leaves the scheduler's `namespaceSelector`
- its pods haven't all bound within the
  [placement timeout](#placement-timeout), and it isn't serving
- it's [preempted](#preemption) for a more important replica

The pass then places the waiting replicas one at a time. It takes the highest
priority first, then the oldest, then by namespace and name. Among the clusters
a replica fits, it takes the one hosting the fewest of its deployment's
replicas, then the first by name, so it spreads before it packs. Only a Ready
cluster whose gateway has a hostname takes new replicas, though a degraded
cluster keeps the replicas it has.

## Two-level matching

The scheduler picks a `(cluster, pool)` for each replica in two stages, matching
against what the platform team published.

1. **Clusters** are filtered by `clusterSelector.matchLabels` against the
   standard Kubernetes labels on each `InferenceCluster`: tier, region, provider,
   compliance posture. This is organizational metadata, so string equality is
   enough. An unset selector matches every cluster.
2. **Pools** are filtered by matching each device request in a member's
   `nodeSelector.devices` against the devices a pool's `InferenceClass` publishes.
   A request is a real DRA request: a `count` and CEL selectors over a device's
   attributes and capacity, such as "a GPU with at least 141Gi of memory." A pool
   fits a member when it satisfies each request, with enough matching devices to
   cover its `count`.

The CEL is the same expression an ML engineer would write in a DRA
`ResourceClaim`, evaluated against the devices the `InferenceClass` declares. The
keys a platform team puts on a class are a contract with ML teams. A
`nodeSelector` matches a pool only if the class publishes the attributes and
capacity it asks for.

## Co-scheduling and pools

A replica is a set of engines placed together on one cluster. Within a replica,
every member of an engine is placed on **one** pool: each member has its own
`nodeSelector`, but the scheduler only places the engine on a pool that
satisfies them all.

It works this way because a gang's members coordinate over their pool's
interconnect fabric, and the scheduler can't reason about fabric. Pool identity
is the finest grain it has. An engine split across pools risks placing its
members on different fabrics. The collective then never forms, and the gang
stops responding with no clear error. To avoid that, the scheduler never splits
an engine. It doesn't schedule an engine on a cluster unless one pool satisfies
the whole engine. Different engines of the same replica can use different pools,
but all on the same cluster.

```mermaid
graph TD
    subgraph cluster ["One InferenceCluster"]
        subgraph pool1 ["Pool A"]
            L["prefill engine\nLeader + Worker\n(whole gang, one pool)"]
        end
        subgraph pool2 ["Pool B"]
            D["decode engine\nStandalone"]
        end
    end

    R["ModelReplica"] --> L
    R --> D
```

A member with no `nodeSelector` doesn't claim any devices. It matches the
engine's pool without taking any of its capacity, and the cluster's own
scheduler places its pods on any of the pool's nodes.

## Counting free devices

The scheduler places a replica only where each of its pods fits on a node with
enough of the devices it claims free. A member runs this many pods, each
claiming the devices its `nodeSelector` resolves:

```text
pods = copies × (1 for a Standalone or Leader, or worker.nodes for a Worker)
```

The cluster's scheduler is free to bind a gang's pods to one node, and the
FleetScheduler lets them share a node like any other pods.

A cluster agent, which the serving stack installs on every `InferenceCluster`,
reports how many of each pool's nodes have each number of free devices. The
`InferenceCluster` publishes that histogram in its status:

```yaml
status:
  schedulablePools:
  - name: gpu-l4x4-a
    nodes: 3          # The most nodes the pool can have.
    observedNodes: 1  # The nodes the pool has now, ready or not.
    nodesByFreeDevices:
    - freeDevices:
        gpu.nvidia.com: 1
      nodes: 1
    devices:
    - name: gpu
      claim: DRA
      driver: gpu.nvidia.com
      deviceClassName: gpu.nvidia.com
      count: 4
```

A replica claiming one GPU fits this pool's node, as do two replicas claiming
four GPUs each, on the two nodes the pool can still grow by. Pods share a node
whenever it has the devices for them, so four one-GPU replicas fit one four-GPU
node. A pod that claims GPUs and network devices fits only a node with enough
of both free. The histogram leaves out cordoned and unready nodes, and nodes
with taints Modelplane's pods don't tolerate. It counts the devices scheduled
pods hold as taken, and the scheduler doesn't charge a pool for them twice.

CPU replicas pack less tightly. The CPU DRA driver publishes one device per
NUMA node, with that node's cores as its capacity, and the agent counts a
device as taken once any pod claims some of its cores. A pool's nodes fit at
most one CPU replica per NUMA node, whatever number of cores each claims.

The scheduler counts a pool in whole nodes when the agent hasn't reported on it
or can't observe it. Such a pool publishes no `observedNodes`, and every node
it can have starts empty. A pod that claims any device takes a whole one.

## Pinning placement to a pool

The scheduler's pool choice is enforced, not advisory. Each scheduled pod has a
Kubernetes `nodeSelector` on the `modelplane.ai/pool` node label, which limits
it to the pool the scheduler chose. Without it, the cluster's scheduler could
place a pod on any pool whose devices match its DRA claim, and the accounting of
each pool would drift from where pods actually run.

Modelplane labels the nodes of every pool it provisions. On a BYO
(`source: Existing`) cluster it doesn't provision the nodes, so the operator must
label each pool's nodes `modelplane.ai/pool=<nodePools[].name>` themselves, or
worker pods for that pool stay `Pending`.

## Waiting replicas

A replica that fits no cluster waits. Its `ModelReplica` exists as soon as the
deployment's `spec.replicas` includes it, but it has no binding, and nothing runs
for it on any cluster. It counts in the deployment's
`status.replicas.total` and `status.replicas.waiting`. It keeps its name and
creation time, and with them its place in the order, when it's placed again.

A replica's `Scheduled` condition says whether it has a cluster, or why it
doesn't:

| Status | Reason | The replica |
|---|---|---|
| False | `NoFleetScheduler` | Has no binding, because no FleetScheduler selects its namespace |
| False | `NoMatchingCluster` | Can run on no Ready cluster, even an empty one, given its selector, tolerations, devices and cache |
| False | `InsufficientCapacity` | Matches clusters, but none has room, and preempting lower-priority replicas wouldn't make enough, or its class never preempts |
| False | `Queued` | Would fit the room clusters have, but replicas ahead of it in the order take that room first |
| False | `Unbinding` | Its previous binding is still being deleted, and it can have only one. It gets this after a move, such as when its pods don't bind in time |
| False | `PriorityClassNotFound` | Uses a `ModelPriorityClass` that doesn't exist |
| False | `ReplicaInvalid` | Has a `nodeSelector` that doesn't compile |
| True | `Scheduled` | Has a cluster |
| True | `Preempting` | Has a cluster, and keeps room on its victims' nodes until all its pods have bound |
| True | `Preempted` | Has a cluster, and is leaving it because a more important replica needs its room |
| True | `ClusterUnsuitable` | Has a cluster, and is leaving it because the cluster no longer suits it |
| True | `NotSelected` | Has a cluster, and is leaving it because its namespace no longer matches the scheduler's `namespaceSelector` |
| Unknown | `Pending` | Has no binding, and its FleetScheduler hasn't said why. The scheduler hasn't listed it yet or left it off a full `status.unsettled`, or its binding hasn't arrived |

A replica that waits reads its reason from the entry for it in its
FleetScheduler's `status.unsettled`, which also records the cluster it avoids
after a [placement timeout](#placement-timeout). A replica that's placed reads
it from its binding's `spec`. The scheduler records a preemption in the
preemptor's binding, and a drain in the binding of the replica that drains:

| The replica's reason | Its binding |
|---|---|
| `Scheduled` | Neither preempts nor drains |
| `Preempting` | Has `spec.preemption`, naming its victims and the room it keeps on their nodes until all its pods have bound |
| `Preempted`, `ClusterUnsuitable` or `NotSelected` | Has `spec.drain`, saying why its replica is leaving its cluster, and when |

A deployment's `ReplicasScheduled` condition is False while any replica waits,
with the reason its oldest waiting replica gives. A waiting replica's
`ModelAccepted`, `ModelServing` and `ModelReady` conditions are False, and the
deployment creates no `ModelEndpoint` for it.

## Preemption

When a replica fits no cluster, the scheduler looks for replicas of strictly
lower priority on one cluster whose GPUs would make room. It takes the lowest
priority first, then the most recently placed, and spares any replica it can
and still fit. Among clusters, it prefers the one whose victims have the lowest
priority, then the fewest victims. Replicas of equal priority never preempt each
other, a replica that's already draining isn't a candidate, and a replica whose
[class]({{< ref "/platform/model-priority-class.md#wait-instead-of-preempting" >}})
sets `preemptionPolicy: Never` preempts nothing.

The preempting replica gets its binding at once. Its `spec.preemption` names
each victim's binding, and holds the room it needs on the victims' nodes. Every
pass charges the hold against those nodes until the preemptor's pods have all
bound, so no other replica takes the room. From the next pass, the victims drain
while the preemptor's pods wait. When the victims' pods go, the preemptor's are
the highest-priority pending pods on the cluster, and the cluster binds them to
the freed GPUs first. Here a `production` replica preempts a `dev` one on a
cluster whose four GPUs are full:

```console
$ kubectl get modelreplicas -A
NAMESPACE   NAME              CLUSTER       CLASS        SCHEDULED    SERVING   SYNCED   READY   COMPOSITION                   AGE
ml-team     qwen3-8b-0        eks-us-east   production   Scheduled    True      True     True    modelreplicas.modelplane.ai   46m
ml-team     qwen3-8b-1        eks-us-east   production   Scheduled    True      True     True    modelreplicas.modelplane.ai   46m
ml-team     qwen3-8b-2        eks-us-east   production   Preempting   False     True     False   modelreplicas.modelplane.ai   9s
research    qwen3-8b-eval-0   eks-us-east   dev          Scheduled    True      True     True    modelreplicas.modelplane.ai   38m
research    qwen3-8b-eval-1   eks-us-east   dev          Preempted    True      True     True    modelreplicas.modelplane.ai   38m
```

The preemptor reports `Preempting` until all its pods have bound, and then
`Scheduled`. Its binding lists its victims, which can be in another namespace.

## Draining

A replica that leaves a cluster that still exists drains first, whether it's
preempted or its cluster no longer suits it. The scheduler records the drain in
the replica's binding, whose `spec.drain` says why and until when. Its
deployment withdraws its `ModelEndpoint` as soon as the binding has
`spec.drain`, and the gateway sends it no more requests. A drain lasts the
FleetScheduler's drain period, 60 seconds by default, from when the preemptor's
binding was created, or from the pass that finds the cluster no longer suits
the replica. Then the scheduler deletes the binding. The replica waits, and its
workload on the cluster is deleted:

```console
$ kubectl get modelreplicas -n research
NAME              CLUSTER       CLASS   SCHEDULED              SERVING   SYNCED   READY   COMPOSITION                   AGE
qwen3-8b-eval-0   eks-us-east   dev     Scheduled              True      True     True    modelreplicas.modelplane.ai   39m
qwen3-8b-eval-1                 dev     InsufficientCapacity   False     True     False   modelreplicas.modelplane.ai   39m
```

If the preemptor's pods all bind, or it leaves the cluster or is deleted, before
its victims finish draining, it stops preempting them, so they keep their
placements and their endpoints return. Once a
victim is waiting, the scheduler places it again like any other waiting
replica, and its model loads from scratch.

Not every move drains. A replica waits at once if its cluster is deleted, or if
its placement times out, since it isn't serving. If a template change means
its pools no longer meet its needs but others on the cluster could, the
scheduler places it again at once, because its pods restart anyway. A replica
whose namespace leaves the scheduler's selector drains, then loses its binding
and stops.

## Placement timeout

The cluster's scheduler can bind pods differently than the plan predicted, and a
pool may fail to grow. A placed replica that isn't serving, and whose pods
haven't all bound within the FleetScheduler's `placement.timeoutSeconds`, 15
minutes by default, goes back to waiting, keeping its place in the order, and
the scheduler places it again, on another cluster if one has room. It avoids the
cluster it left for another timeout, which its entry in `status.unsettled`
records as `avoidCluster`. The clock starts at the placement, and restarts when
a pod that had bound loses its node. A replica that preempted others starts it
when its victims' drain ends, because its pods can't bind until the victims
stop. The timeout should cover the victims' termination grace period.

The timeout acts only on what the cluster agent reports. A replica on a pool the
agent doesn't observe is left alone. The clock runs only while the replica's
`ModelPodsScheduled` condition is `False`, not while it's `Unknown` because the
replica can't tell whether its pods have bound, as before the agent reports on
them. A replica that reports serving isn't sent back to waiting, even if some of
its pods haven't bound, as when one of several copies loses its node. Once its
timeout passes, the scheduler stops keeping room for the pods that haven't
bound.

A replica moves by going back to waiting and being placed again, so it keeps its
name. Modelplane deletes what it composed on the cluster it left, and names what
it composes on its next cluster afresh, so a replica placed back on a cluster it
just left doesn't collide with its own objects still being deleted.

## Stockouts

A pool can grow while it has fewer nodes than it may have, so the scheduler
counts that room as capacity. When a cloud has no more of the instance type a
pool uses, the cluster autoscaler can't add a node. The cluster agent reports
that, and the `InferenceCluster` sets `scaleUpBlocked` on the pool in its
status. The scheduler then counts only the nodes the pool has. A replica that
needs a new node then preempts lower-priority replicas where it can, and waits
with `InsufficientCapacity` where it can't. It doesn't sit Pending for a node
that never arrives. A replica already placed on a node that never arrives, and
not serving, goes back to waiting when its placement times out.

The agent holds a pool blocked for 10 minutes after the autoscaler last said it
couldn't add a node, unless the autoscaler adds one meanwhile. Without the hold,
the pool would look free again once the pod that found the stockout was gone.
The hold is the agent's `--scale-up-block-hold` flag, and its 10 minute default
is twice the default 5 minute backoff the autoscaler applies after a failed
scale-up. The agent reads only events from the cluster autoscaler, so a BYO
cluster that another autoscaler grows, such as Karpenter, never reports a
stockout, and the scheduler goes on counting that pool's room to grow.

## Known limitations

The scheduler is built to be conservative and predictable rather than optimal,
and has these limits:

- **An engine can't span pools, even on one fabric**
  ([#149](https://github.com/modelplaneai/modelplane/issues/149)). Because the
  scheduler has no concept of fabric, it refuses to split a gang across pools at
  all. That forecloses a legitimate case, GPU workers on one pool and a no-GPU
  coordinator on another within the same fabric, until fabric-aware placement
  exists.
- **A wrong prediction can leave a replica Pending for a while.** The scheduler
  assumes each pod binds to the node with the most of its claimed devices free,
  and the cluster's scheduler may bind pods of different sizes differently. A
  replica without room for its pods is Pending until devices free up or the
  [placement timeout](#placement-timeout) moves it. Its `ModelPodsScheduled`
  condition says why.
- **A replica whose pods can never bind keeps moving.** The scheduler doesn't
  model everything that stops a pod binding, such as a memory request that's
  too big for any node, or an unbound PersistentVolumeClaim. Such a replica
  times out, avoids that cluster and is placed on the next. If it has to preempt
  to be placed, it preempts again each time, indefinitely. The scheduler
  remembers one avoided cluster per replica and doesn't back off.
- **A preemption can free less than planned.** Modelplane assumes it's the only
  user of a cluster's GPUs. If another workload uses some, the preempting
  replica waits until its placement times out.
- **Priority ranks work and doesn't cap it.** While demand exceeds supply,
  lower-priority work can wait for as long as more important work uses the GPUs,
  and Modelplane doesn't cap what a namespace or class claims.
- **A change can take seconds to reach the scheduler.** Crossplane rate limits
  the watch events that reconcile each composite resource, to about one update
  every two seconds after a burst of about 50. During a rollout a FleetScheduler
  exceeds that, and Crossplane drops its watch events and sets its `Responsive`
  condition False with the reason `WatchCircuitOpen`. That's expected.
  Crossplane doesn't drop the delay a function sets before it runs again. The
  scheduler asks to run again when its next drain or timeout is due, and within
  10 seconds while any replica waits. With the circuit open, Crossplane still
  admits one watch event every 30 seconds.
- **One scheduler binds a few thousand replicas.** Crossplane reads at most 4
  MiB back from a function, which holds about 6,600 bindings of single-engine
  replicas, or about 4,150 of prefill and decode replicas. Crossplane applies
  every composed resource on every pass, one at a time, so at a few hundred
  replicas a pass takes seconds. Split a larger fleet across FleetSchedulers
  that select different clusters and namespaces.
- **Scaling down doesn't drain.** A deployment that scales down removes the
  replica and its endpoint together, without a drain period.
- **A pool looks fuller than it should while its agent is down.** If the
  cluster agent stops reporting, the `InferenceCluster` keeps publishing what it
  last saw. The scheduler goes on charging every replica it places on the pool,
  and GPUs that replicas free still count as taken, until the agent reports
  again.
- **Modelplane doesn't request CPU or memory for engines.** Unless a deployment
  sets requests on its engine containers, replicas that share a node compete for
  both. Kubernetes evicts them first under memory pressure.
<!-- vale write-good.Passive = YES -->
