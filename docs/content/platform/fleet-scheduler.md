---
title: Set Up the Fleet Scheduler
weight: 32
description: Create the FleetScheduler that places every model replica on a cluster, and choose the clusters and namespaces it covers.
---
**API:** [`modelplane.ai/v1alpha1` · FleetScheduler]({{< ref "/reference/fleetschedulers" >}}) · [`ModelReplicaBinding`]({{< ref "/reference/modelreplicabindings" >}})

A `FleetScheduler` decides which cluster each `ModelReplica` runs on. It places
every replica in one order, by
[priority]({{< ref "/platform/model-priority-class.md" >}}), and stops
lower-priority replicas to make room when the fleet has more work than GPUs.
Without one, nothing is placed. Every replica waits with the reason
`NoFleetScheduler`. A fleet normally has one, named `default`:

{{< manifests "concepts/fleet-scheduler.yaml" >}}

A FleetScheduler is cluster-scoped. This one sets every field to its default, so
`spec: {}` is the same scheduler. Its name can be at most 63 characters. [How it
schedules]({{< ref "/architecture/scheduling.md" >}}) describes how it decides.

## Select clusters and namespaces

`clusterSelector` and `namespaceSelector` each take up to 16 `matchLabels`. The
scheduler places the replicas of namespaces whose labels match onto
`InferenceCluster`s whose labels match, and only where a replica's own
`clusterSelector` matches too. A selector that's omitted or empty selects
everything.

You can change either selector. A selector stops matching when you edit it or
the labels it matches. A replica on a cluster that stops matching drains with
`ClusterUnsuitable`, then waits to be placed again. A replica in a namespace
that stops matching drains with `NotSelected`, then loses its binding and waits
with `NoFleetScheduler`.

## Placement timeout

`placement.timeoutSeconds` is how long a placed replica's pods have to all bind
to nodes. It defaults to 900 and takes 60 to 7200. A replica whose pods haven't
bound by then, and that isn't serving, goes back to waiting, keeping its place
in the order, and the scheduler places it again, on another cluster if one has
room. The clock starts at the placement, or when one of the replica's pods last
lost its node. For a replica that preempted others, whose pods can't bind until
its victims stop, it starts when their drain ends. The timeout should cover
their pods' termination grace period. A replica that's serving when the timeout
passes stays where it is, but the scheduler stops keeping room for its pods that
haven't bound. The timeout skips a replica on pools the cluster agent doesn't
report on, and one whose `ModelPodsScheduled` condition is `Unknown`.

A longer timeout leaves a pool time to add a node, and a shorter one moves a
replica sooner when its cluster binds pods differently than the scheduler
predicted.

## Drain period

`drain.periodSeconds` is how long routing has to stop sending a replica requests
before the replica stops. It defaults to 60 and takes 0 to 3600. When the
scheduler preempts a replica, or its cluster stops suiting it, it records the
drain in the replica's binding, and the replica's deployment withdraws its
`ModelEndpoint`. The replica keeps running until the period ends, then goes back
to waiting and its pods stop. Requests still in flight then have the engine
pods' termination grace period. A preempted replica's period starts when its
preemptor's binding was created.

## Run more than one

Several schedulers can split a fleet, one per region perhaps. Select disjoint
clusters and namespaces for each:

{{< manifests "concepts/fleet-scheduler-regional.yaml" >}}

{{< hint "important" >}}
Don't let two schedulers select the same clusters. They plan against the same
free GPUs without knowing about each other, so they race for capacity. The
replicas that lose sit Pending until their placement times out. A replica can
have only one scheduler. Crossplane lets only one composite resource control a
binding, so a second scheduler that selects the replica can't apply its binding.
That scheduler's `Synced` condition is False, and its events say which.
{{< /hint >}}

## Bindings

The scheduler records each placement in a `ModelReplicaBinding`, one per placed
replica, with the replica's name and namespace. A waiting replica has no
binding. Don't create them yourself. The
[reference]({{< ref "/reference/modelreplicabindings" >}}) has the full schema.

`kubectl get mrb` shows where each replica runs. Here a `production` replica has
preempted a `dev` one:

```console
$ kubectl get mrb -A
NAMESPACE   NAME              CLUSTER       CLASS        DRAIN       UNTIL                  SYNCED   READY   COMPOSITION                          AGE
ml-team     qwen3-8b-0        eks-us-east   production                                      True     True    modelreplicabindings.modelplane.ai   46m
ml-team     qwen3-8b-1        eks-us-east   production                                      True     True    modelreplicabindings.modelplane.ai   46m
ml-team     qwen3-8b-2        eks-us-east   production                                      True     True    modelreplicabindings.modelplane.ai   9s
research    qwen3-8b-eval-0   eks-us-east   dev                                             True     True    modelreplicabindings.modelplane.ai   38m
research    qwen3-8b-eval-1   eks-us-east   dev          Preempted   2026-12-02T10:05:12Z   True     True    modelreplicabindings.modelplane.ai   38m
```

`DRAIN` says why a replica is leaving its cluster, `Preempted`,
`ClusterUnsuitable` or `NotSelected`, and `UNTIL` when it stops. Both come from
the binding's `spec.drain`. While a replica waits for the GPUs of the replicas
it preempts, its binding's `spec.preemption` names them, and
`kubectl get mrb -o wide` lists them under `PREEMPTS`. Here is the draining
binding:

```yaml {nocopy=true}
apiVersion: modelplane.ai/v1alpha1
kind: ModelReplicaBinding
metadata:
  name: qwen3-8b-eval-1
  namespace: research
spec:
  clusterName: eks-us-east
  drain:
    reason: Preempted
    until: "2026-12-02T10:05:12Z"
  # Other fields omitted for brevity.
```

ML teams see the matching `Scheduled` reasons on their replicas. [How it
schedules]({{< ref "/architecture/scheduling.md#waiting-replicas" >}}) explains
each.

Every binding has `modelplane.ai/cluster`, `modelplane.ai/deployment` and
`modelplane.ai/fleet-scheduler` labels. Select on them to list the replicas on a
cluster:

```bash
kubectl get mrb -A -l modelplane.ai/cluster=eks-us-east
```

## Check why replicas wait

A waiting replica has no binding, so the scheduler's `status.unsettled` says why
it waits. It lists every replica whose placement isn't settled, in the order
the scheduler considered them, and the scheduler rebuilds it every pass. A
replica waits with `NoMatchingCluster`, `InsufficientCapacity`, `Queued`,
`PriorityClassNotFound`, `ReplicaInvalid` or `Unbinding`, which means its
previous binding is still being deleted. A replica whose placement timed out
also avoids that cluster for a while:

```yaml {nocopy=true}
status:
  unsettled:
  - namespace: research
    name: qwen3-8b-eval-1
    reason: InsufficientCapacity
  - namespace: ml-team
    name: llama-70b-3
    reason: Queued
    avoidCluster:
      name: gke-europe
      until: "2026-12-02T10:19:40Z"
  # Entries for placed replicas omitted for brevity.
```

A placed replica's entry says it's `Preempting`, or why it drains.

The list takes at most `512Ki`, which is fewer than 2,000 entries, so the
FleetScheduler stays within etcd's object size limit. When more don't fit, the
scheduler leaves out the entries of placed replicas first, since their bindings
say the same, then the last waiting ones, whose `Scheduled` condition reads
`Pending`.

`kubectl get fleetscheduler` counts the replicas for the whole scheduler.
`PLACED` includes the replicas that are draining, which `DRAINING` counts:

```console
$ kubectl get fleetschedulers
NAME      PLACED   WAITING   DRAINING   SYNCED   READY   COMPOSITION                     AGE
default   212      9         1          True     True    fleetschedulers.modelplane.ai   3d
```

## Delete a scheduler

Deleting a FleetScheduler deletes its bindings, so every replica it placed stops
at once, without draining. With no other scheduler selecting its namespace, a
replica then waits with `NoFleetScheduler`.
