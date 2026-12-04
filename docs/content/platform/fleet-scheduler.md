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
`spec: {}` is the same scheduler. [How it
schedules]({{< ref "/architecture/scheduling.md" >}}) describes how it decides.

## Select clusters and namespaces

`clusterSelector` and `namespaceSelector` each take up to 16 `matchLabels`. The
scheduler places the replicas of namespaces whose labels match onto
`InferenceCluster`s whose labels match, and only where a replica's own
`clusterSelector` matches too. A selector that's omitted or empty selects
everything.

Changing a selector moves work. A replica on a cluster that no longer matches
drains, then waits for another cluster. A replica in a namespace that no longer
matches drains, then loses its binding and stops.

## Placement timeout

`placement.timeoutSeconds` is how long a placed replica's pods have to all bind
to nodes. It defaults to 900 and takes 60 to 7200. A replica whose pods haven't
bound by then goes back to waiting, keeping its place in the order, and the
scheduler places it again, on another cluster if one has room. The clock starts
at the placement, or when one of the replica's pods last lost its node. For a
replica that preempted others, whose pods can't bind until its victims stop, it
starts when their drain ends. The timeout should cover their pods' termination
grace period.

A longer timeout leaves a pool time to add a node, and a shorter one moves a
replica sooner when its cluster binds pods differently than the scheduler
predicted.

## Drain period

`drain.periodSeconds` is how long routing has to stop sending a replica requests
before the replica stops. It defaults to 60 and takes 0 to 3600. When the
scheduler preempts a replica, or its cluster stops suiting it, the replica's
deployment withdraws its `ModelEndpoint` at once. The replica keeps running
until the period ends, then goes back to waiting and its pods stop. Requests
still in flight then have the engine pods' termination grace period.

## Run more than one

Several schedulers can split a fleet, one per region perhaps. Select disjoint
clusters and namespaces for each:

{{< manifests "concepts/fleet-scheduler-regional.yaml" >}}

{{< hint "important" >}}
Don't let two schedulers select the same clusters. They plan against the same
free GPUs without knowing about each other, so they race for capacity. The
replicas that lose sit Pending until their placement times out. A replica can
have only one scheduler. A second scheduler that selects it fails to bind it and
reports the error.
{{< /hint >}}

## Bindings

The scheduler records each decision in a `ModelReplicaBinding`, one per replica,
with the replica's name and namespace. A binding either places its replica on a
cluster or says why it waits. Don't create them yourself. The
[reference]({{< ref "/reference/modelreplicabindings" >}}) has the full schema.

`kubectl get mrb` shows where each replica runs, and why any doesn't. Here a
`production` replica has preempted a `dev` one, and another `dev` replica waits:

```console
$ kubectl get mrb -A
NAMESPACE   NAME                  CLUSTER       WAITING                DRAINING    FROZEN   SYNCED   READY   COMPOSITION                          AGE
ml-team     qwen3-8b-e3ea5        eks-us-east                                               True     True    modelreplicabindings.modelplane.ai   46m
ml-team     qwen3-8b-0533c        eks-us-east                                               True     True    modelreplicabindings.modelplane.ai   9s
research    qwen3-8b-eval-49bc1   eks-us-east                                               True     True    modelreplicabindings.modelplane.ai   38m
research    qwen3-8b-eval-d23b3   eks-us-east                          Preempted            True     True    modelreplicabindings.modelplane.ai   38m
research    qwen3-8b-eval-9a3f1                 InsufficientCapacity                        True     True    modelreplicabindings.modelplane.ai   38m
```

`WAITING`, `DRAINING` and `FROZEN` hold the reasons. A replica waits with
`NoMatchingCluster`, `InsufficientCapacity`, `Queued`, `PriorityClassNotFound`,
`PriorityClassInvalid` or `ReplicaInvalid`. It drains with `Preempted`,
`ClusterUnsuitable` or `NotSelected`. Its placement is frozen with
`ReplicaInvalid`, `PriorityClassInvalid` or `ClusterInvalid` while the scheduler
can't read the replica, its class or its cluster, and the scheduler leaves it
where it is until it can. [How it schedules]({{< ref
"/architecture/scheduling.md#waiting-replicas" >}}) explains each. ML teams see
the same reasons on their replicas and deployments.

A binding has a `modelplane.ai/cluster` label while it places a replica, and
`modelplane.ai/deployment` and `modelplane.ai/fleet-scheduler` labels always.
Select on them to list the replicas on a cluster:

```bash
kubectl get mrb -A -l modelplane.ai/cluster=eks-us-east
```

`kubectl get fleetscheduler` counts them for the whole scheduler. `PLACED`
includes the replicas that are draining:

```console
$ kubectl get fleetschedulers
NAME      PLACED   WAITING   DRAINING   SYNCED   READY   COMPOSITION                     AGE
default   212      9         1          True     True    fleetschedulers.modelplane.ai   3d
```

## Retire a scheduler

A FleetScheduler can't be deleted while it places replicas, because deleting
its bindings would stop them without draining. To retire one, set a
`namespaceSelector` that no namespace matches:

{{< manifests "concepts/fleet-scheduler-retired.yaml" >}}

Its replicas drain, then lose their bindings and stop. Once the last has, the
scheduler can be deleted. Crossplane replays a delete the scheduler refused
meanwhile, so you can issue it first and let the drain finish.
