# Scheduling a fleet with more work than GPUs

**Status:** Draft
**Date:** December 2026
**Author:** Nic Cope

I propose a FleetScheduler, which places every ModelReplica in the fleet in one
order by priority, and preempts less important replicas to make room for more
important ones. It builds on [design.md](./design.md) and
[scheduling by free GPUs](./free-gpu-scheduling.md), and supersedes parts of
both, which note where.

## Summary

A platform team creates a FleetScheduler and a few ModelPriorityClasses, and
an ML team says how important a model is in its ModelDeployment:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
metadata:
  name: qwen3-8b
  namespace: ml-team
spec:
  replicas: 3
  template:
    spec:
      # Place these replicas ahead of less important ones, preempting them if
      # need be.
      priorityClassName: production
      engines:
      - name: qwen3-8b
        members:
        - role: Standalone
          nodeSelector:
            devices:
            - name: gpu
              count: 1
              selectors:
              - cel: |
                  device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("20Gi")) >= 0
          template:
            spec:
              containers:
              - name: engine
                image: vllm/vllm-openai:v0.23.0
                args:
                - --model=Qwen/Qwen3-8B
```

Take `eks-us-east`, a cluster with one g6.12xlarge node and its four L4 GPUs.
`qwen3-8b` runs two replicas there at `production` priority, and a research
team's `qwen3-8b-eval` runs two at `dev` priority, so the cluster is full. When
`qwen3-8b` scales to three, the FleetScheduler drains the newer evaluation
replica and gives its GPU to the third production replica. The evaluation
replica then waits, and its status says why.

The design maps onto Kubernetes scheduling. ModelPriorityClass parallels
PriorityClass, FleetScheduler parallels kube-scheduler, a ModelReplicaBinding
parallels the binding that sets a pod's `nodeName`, and a waiting replica
parallels a Pending pod. Unlike Kubernetes, a deployment can change priority
without restarting a pod, and preemption drains traffic first.

## Background

Today each ModelDeployment places its own replicas when it reconciles, against
the free GPUs each cluster's agent reports. In the example, nothing preempts
the evaluation replicas. The third production replica waits until a GPU frees
up, and whichever deployment reconciles first then takes it.

Concurrent reconciles make this worse. Crossplane runs up to 100 at once, each
reading capacity a few seconds old, so under pressure two deployments place
onto the same free GPUs. The cluster binds some pods of each and leaves the
rest Pending. I call such a replica partly bound. Its bound pods use GPUs it
can't serve with, and it keeps its cluster even if its other pods never bind.

I [simulated][sim] a fleet of six clusters and 1,536 GPUs for three days, with
demand peaking at 1.5 times its GPUs and clusters spreading pods across nodes,
as kube-scheduler does by default. Each figure is the mean of ten seeds:

| Placement | Serving GPU-Hours | Partly Bound GPU-Hours | Production p99 Wait |
|---|---|---|---|
| Each deployment places its own replicas | 98,201 | 998 | 11.9 hours |
| A FleetScheduler | 99,987 | 20 | 1.5 minutes |

Clusters that pack pods onto as few nodes as possible show the same picture.

## Goals

When a fleet has more work than GPUs, it should still use its GPUs well and
run the most important work. This design's goals are:

- GPUs stay busy while work waits, and waiting work holds none.
- Important work goes first, taking GPUs from less important work when it
  must.
- Running work stops only for more important work or a lost cluster, and
  drains first.
- Work doesn't wait forever on capacity that never arrives.
- Anyone can see why a replica waits.

Namespace caps and post-training are out of scope, and Future improvements
sketches each.

## Proposal

I propose three new resources, and changes to ModelReplica and ModelDeployment.
A fleet needs a FleetScheduler. Until a platform team creates one, nothing
places replicas, and every replica waits with the reason `NoFleetScheduler`.

### API design

```mermaid
flowchart TD
    subgraph platform["Platform team creates"]
        MPC["ModelPriorityClass"]
        FS["FleetScheduler"]
        IC["InferenceCluster"]
    end

    subgraph ml["ML team creates"]
        MD["ModelDeployment"]
    end

    subgraph composed["Modelplane composes"]
        MR["ModelReplica"]
        MRB["ModelReplicaBinding"]
    end

    MD --> MR
    FS --> MRB
    MD -. "priority" .-> MPC
    FS -. "reads" .-> MR
    FS -. "reads" .-> IC
    FS -. "reads" .-> MPC
    MRB -. "places" .-> MR
    MR -. "workload" .-> IC
```

| Resource | Scope | Created by | Purpose |
|----------|-------|------------|---------|
| `ModelPriorityClass` | Cluster | Platform team | How important a deployment's replicas are |
| `FleetScheduler` | Cluster | Platform team | Places replicas onto clusters in one order |
| `ModelReplicaBinding` | Namespace | Modelplane (composed by a FleetScheduler) | Where one placed replica runs |

A FleetScheduler's composition function makes every placement decision, and I
call each run of it a pass. Crossplane never runs two at once for one
FleetScheduler, and each pass starts from the bindings it composed. But
Crossplane may write only some of a pass's bindings. A pass may also read a
binding as it was before the last pass wrote it. So the scheduler records each
decision in the binding it's about, and derives it only from facts that don't
change, such as when a binding was created. A pass that repeats a decision then
repeats it exactly.

#### ModelPriorityClass

A named priority that deployments opt into:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelPriorityClass
metadata:
  name: production
spec:
  value: 1000
  preemptionPolicy: PreemptLowerPriority  # The default. Or Never.
  description: Customer-facing models.
---
apiVersion: modelplane.ai/v1alpha1
kind: ModelPriorityClass
metadata:
  name: dev
spec:
  value: 100
  description: Experiments and evaluations.
```

- `value`: higher is more important. Like a PriorityClass's, it's at most one
  billion and immutable.
- `preemptionPolicy`: `PreemptLowerPriority` lets the class's replicas preempt
  lower-priority ones. With `Never`, as in a PriorityClass, they queue ahead of
  them but never preempt, which suits batch work.
- `description`: when to use the class.

Without a class, a deployment's replicas have priority 0. Switching classes
reorders the fleet at once, but each placement fixes the class its pods take,
so no pods restart. Any namespace can use any class unless a
ValidatingAdmissionPolicy reserves it, and nobody can delete a class a placed
replica uses.

Each cluster gets a matching Kubernetes PriorityClass per class, plus one
valued 0, all with `preemptionPolicy: Never`. When GPUs free up, the cluster
binds the more important replica's pods first but never preempts, and on Dynamo
clusters Modelplane turns off KAI's preempt, reclaim and consolidation actions
too. Preemption is the FleetScheduler's decision.

#### FleetScheduler

Places the ModelReplicas of the namespaces it selects onto the
InferenceClusters it selects, in one order:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: FleetScheduler
metadata:
  name: default
spec:
  clusterSelector: {}    # InferenceCluster labels. Empty selects every cluster.
  namespaceSelector: {}  # Namespace labels. Empty selects every namespace.
  placement:
    timeoutSeconds: 900
  drain:
    periodSeconds: 60
status:
  replicas:
    placed: 212          # Including those draining.
    waiting: 9
    draining: 0
  waiting:
  - namespace: research
    name: qwen3-8b-eval-1
    reason: InsufficientCapacity
  # Eight more waiting replicas and conditions omitted for brevity.
```

- `placement.timeoutSeconds`: how long a placed replica's pods get to bind
  before it waits again, from 60 to 7200. The default of 15 minutes leaves an
  autoscaled pool time to add a node, and a shorter one moves a mispredicted
  replica sooner.
- `drain.periodSeconds`: how long routing gets to stop sending a replica
  requests before it stops, from 0 to 3600. The default of 60 outlasts the
  seconds a withdrawn endpoint takes to leave the gateway's routes.

`waiting` lists, in the pass's order, every selected replica that waits, and
why. It lives in the scheduler's status, the only status a function can write.
Each pass rebuilds it from the replicas and their bindings, except for
`avoidCluster`, the cluster a replica avoids after its placement there timed
out (see [Correction](#correction)), which carries over. A replica waits for one
of these reasons:

- `NoMatchingCluster`: no Ready cluster could run it, even an empty one.
- `InsufficientCapacity`: no cluster has room, and preemption can't help.
- `Queued`: it would fit, but replicas ahead of it take the room.
- `PriorityClassNotFound`: its class doesn't exist.
- `ReplicaInvalid`: a nodeSelector doesn't compile.
- `Unbinding`: its previous binding is still being deleted.

I expect most fleets to have one FleetScheduler, but it isn't a singleton.
Several can split a fleet if their clusters and namespaces don't overlap.
Otherwise they race for the same GPUs, and a replica that two select gets a
binding from only one.

A replica that an edited selector stops covering drains, as when a label
changes. Deleting a FleetScheduler deletes its bindings, so every replica it
placed stops at once, without draining, and waits for another scheduler. I'd
rather it drained them, but Crossplane doesn't run a composite resource's
function while deleting it, so the scheduler never sees its own deletion.

#### ModelReplicaBinding

Where one placed replica runs. The FleetScheduler composes one for each replica
it places, with the replica's name and namespace. It's a resource of its own
because the scheduler can't write a replica the deployment's function composes,
and composing whole replicas would make its response too big (see
[One object per replica](#one-object-per-replica)).

This binding places the third `qwen3-8b` replica in the example:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelReplicaBinding
metadata:
  name: qwen3-8b-2
  namespace: ml-team
  # The UID identifies this placement, and the timestamp says when it was made.
  uid: 7c9e2f04-6b1d-4c8a-9e3f-2a5d8b0c1e47
  creationTimestamp: "2026-12-02T10:04:12Z"
  labels:
    modelplane.ai/cluster: eks-us-east
    modelplane.ai/deployment: qwen3-8b
    modelplane.ai/fleet-scheduler: default
spec:
  # Immutable. Placing the replica on another cluster is a new binding.
  clusterName: eks-us-east
  # The class the replica's pods take, fixed for this placement.
  priorityClassName: production
  engines:
  - name: qwen3-8b
    nodePoolName: gpu-l4x4-a
    members:
    - role: Standalone
      # Requests that claim through DRA. Count and selectors stay on the
      # replica's nodeSelector.
      deviceRequests:
      - name: gpu
        deviceClassName: gpu.nvidia.com
```

A binding also records what the scheduler decided about the placement, as
[Preemption](#preemption) shows:

- `preemption`: the replicas it preempts, by their bindings' UIDs, and the room
  it keeps on their nodes until its pods bind.
- `drain`: why its replica is leaving the cluster, and when the drain ends.

The replica's deployment withdraws its endpoint while its binding has `drain`.

#### ModelReplica and ModelDeployment

A ModelReplica's spec has no cluster, only what a pass needs to place it: a
`priorityClassName`, tolerations, each member's `nodeSelector`, and a
`clusterSelector` merged from the deployment's and its ModelCache's. The
replica's function composes onto the cluster its binding names, or nothing
while it has none. Its name comes from the deployment and an index, so waiting
and moving don't change it. Once placed, its status reports its binding's UID,
so readers know which placement the rest describes.

A waiting replica's `Scheduled` condition comes from its `waiting` entry. A
placed replica's comes from its binding's spec:

| Replica | Replica's `Scheduled` Condition |
|---|---|
| Waiting | False, with the waiting reason |
| Placed, binding has `preemption` | True, `Preempting` |
| Placed, binding has `drain` | True, with the drain's reason |
| Placed, binding has neither | True, `Scheduled` |
| No binding or waiting reason yet, and a scheduler selects it | Unknown, `Pending` |
| No scheduler selects it | False, `NoFleetScheduler` |

`Pending` means the replica has no binding and the scheduler hasn't said why.
The replica is new, or the scheduler trimmed it from a full list, or placed it
and its binding is yet to arrive.

The research team can see why its replica waits:

```console
$ kubectl get modelreplicas -n research
NAME              CLUSTER       CLASS   SCHEDULED              SERVING   SYNCED   READY   COMPOSITION                   AGE
qwen3-8b-eval-0   eks-us-east   dev     Scheduled              True      True     True    modelreplicas.modelplane.ai   38m
qwen3-8b-eval-1                 dev     InsufficientCapacity   False     True     False   modelreplicas.modelplane.ai   38m
```

Its `Scheduled` condition explains:

```yaml
status:
  conditions:
  - type: Scheduled
    status: "False"
    reason: InsufficientCapacity
    message: >-
      No cluster has room, and preempting less important replicas wouldn't
      make enough, or its class never preempts
  # Other conditions omitted for brevity.
```

The deployment's `status.replicas.total` counts every replica, waiting or not,
as a Deployment's `status.replicas` counts Pending pods. Its
`ReplicasScheduled` condition gives its oldest waiting replica's reason:

```yaml
status:
  replicas:
    total: 2
    ready: 1
    waiting: 1
  conditions:
  - type: ReplicasScheduled
    status: "False"
    reason: InsufficientCapacity
    message: 1 of 2 replicas scheduled
  # Other conditions omitted for brevity.
```

Once every replica has a placement, `ReplicasScheduled` is True.

### How a FleetScheduler places replicas

When an ML team creates or scales a ModelDeployment:

1. The deployment's function composes a ModelReplica for each replica, with
   no cluster. Scaling down, it removes waiting replicas first, then draining
   ones, then those not yet serving, then the most recently placed.
2. A FleetScheduler pass composes a binding for each replica it places, and
   records in its status why the rest wait.
3. Each replica's function composes its workload onto the cluster its binding
   names.
4. The deployment's function routes a ModelEndpoint to each serving replica,
   and withdraws it while the replica's binding drains.
5. The cluster's scheduler binds the replica's pods to nodes, and the cluster
   agent reports what bound where for the next pass.

#### Keeping placements

Each pass first keeps placed replicas where they are, charging their pods and
preemptors' holds against each pool's free GPUs. A replica leaves its cluster
when:

- The cluster no longer exists. The replica waits again at once.
- A selector, a NoExecute taint or a missing pool rules the cluster out. The
  replica drains with reason `ClusterUnsuitable`, then waits.
- Its namespace leaves the scheduler's `namespaceSelector`. The replica drains
  with reason `NotSelected`, then waits with reason `NoFleetScheduler`.
- Its pods haven't all bound in time, as [Correction](#correction) describes.

If its class goes missing or its nodeSelector stops compiling, a placed replica
keeps its placement. But a pass stops at any object that fails its schema.

#### Placing waiting replicas

The pass then places waiting replicas one at a time, highest priority first,
then oldest. It fits each against each pool's count of nodes by free devices,
as [scheduling by free GPUs](./free-gpu-scheduling.md) describes, and picks the
cluster hosting the fewest of the deployment's replicas.

A pool's room to grow counts unless the agent reports its scale-up blocked, as
when the cloud runs out of its instance type. So after one replica finds a pool
can't grow, the next preempts instead of waiting on it. The agent reports the
block for 10 minutes after the cluster autoscaler last refused, twice the
autoscaler's default backoff. It reads only cluster-autoscaler events, so a
pool that Karpenter grows never reports blocked.

#### Preemption

When a waiting replica fits nowhere, and its class may preempt, the pass looks
for strictly lower-priority replicas on one cluster whose GPUs would make room.
I call them its victims. It picks the lowest priority first, then the most
recently placed, and prefers the cluster with the lowest-priority, then
fewest, victims. A replica that's already draining isn't a candidate.

Crossplane may write some of a pass's bindings and not others. So preemption
takes two passes. The first writes the preemptor's binding, and the next drains
the victims it names. In the example, the newer evaluation replica is the only victim
`qwen3-8b`'s third replica needs:

1. The pass creates the third replica's binding on `eks-us-east`. Its
   `preemption` names the victim's binding, and holds the victim's GPU so no
   other replica can take it. The pass leaves the victim's binding alone, and
   asks Crossplane to run the next pass at once.
2. The next pass drains the victim, until `drain.periodSeconds` after the
   preemptor binding's `creationTimestamp`, and the research team's deployment
   withdraws its ModelEndpoint.
3. The third replica's pods start Pending.
4. When the drain ends, the pass deletes the victim's binding. Its workload
   stops, and it waits.
5. The third replica's pods are now the cluster's highest-priority pending
   pods, so they bind to the freed GPU. The pass then removes `preemption`.

After step 2, the two bindings read:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelReplicaBinding
metadata:
  name: qwen3-8b-2
  namespace: ml-team
  uid: 7c9e2f04-6b1d-4c8a-9e3f-2a5d8b0c1e47
  creationTimestamp: "2026-12-02T10:04:12Z"
spec:
  clusterName: eks-us-east
  priorityClassName: production
  engines: [...]  # As in ModelReplicaBinding above.
  # Present until this replica's pods bind.
  preemption:
    victims:
    - namespace: research
      name: qwen3-8b-eval-1
      bindingUID: 3f1a6c2e-0d4b-4e7a-9b8c-5e2f1a7d9c03
    # Room on the victim's node, kept for this replica.
    holds:
    - pool: gpu-l4x4-a
      nodes:
      - name: ip-10-0-41-7.ec2.internal
        devices:
          gpu.nvidia.com: 1
---
apiVersion: modelplane.ai/v1alpha1
kind: ModelReplicaBinding
metadata:
  name: qwen3-8b-eval-1
  namespace: research
  uid: 3f1a6c2e-0d4b-4e7a-9b8c-5e2f1a7d9c03
spec:
  clusterName: eks-us-east
  priorityClassName: dev
  engines: [...]
  # Preempted, ClusterUnsuitable or NotSelected.
  drain:
    reason: Preempted
    until: "2026-12-02T10:05:12Z"
```

The preemptor's placement timeout starts when the drain ends, so it should
outlast the victims' termination grace period. Starting it earlier could
release the victims, only for the next pass to preempt them again. If the
preemptor's pods bind elsewhere, or it leaves or is deleted, before the drain
ends, its victims keep their placements.

#### Correction

The cluster's scheduler can bind pods differently than the pass predicted, and
a pool may fail to grow. A placed replica that isn't serving, and whose pods
haven't all bound within `placement.timeoutSeconds`, goes back to waiting
without draining, keeping its place in the order. It avoids that cluster for
another timeout, which its `waiting` entry records. Had the third `qwen3-8b`
replica's pods not bound by 10:20:12, a timeout after its victim's drain ended,
it would read:

```yaml
  - namespace: ml-team
    name: qwen3-8b-2
    reason: InsufficientCapacity
    avoidCluster:
      name: eks-us-east
      until: "2026-12-02T10:35:12Z"
```

The clock restarts when one of its pods loses a node, and runs only while the
replica reports that its pods haven't all bound, not while it can't tell, as
before the cluster agent reports on them. A replica that's serving when it runs
out stays where it is, but the pass stops keeping room for its pods that haven't
bound.
In the simulation correction moved 0.3% to 2.1% of placements, rising with
demand, and cost a few percent of the GPU-hours preemption did.

### Costs and limits

A benchmark of the whole function took 0.14 seconds to plan and write 430
replicas on one core. Crossplane then applies every binding, one at a time,
which takes seconds. I measured that the bindings of about 6,600 single-engine
replicas fit in the 4 MiB a function may return, and of about 4,150 to 4,400 if
each splits prefill and decode or preempts. I expect fleets of hundreds of
replicas.

A stale read repeats the last pass's decision, except that it can extend a
`ClusterUnsuitable` or `NotSelected` drain by a pass, since such a drain ends
the drain period after the pass that first records it.

`waiting` holds at most 512 KiB counting the managedFields that record it,
which is at most 2,001 entries. I estimate that's about 1,800 entries, and that
it keeps the FleetScheduler within etcd's 1.5 MiB object limit alongside
references to 6,600 bindings with short names. Trimming drops the last entries,
whose replicas then read `Pending`. A status write that fails loses only
explanations and the clusters replicas avoid, which costs at most another
placement timeout.

A FleetScheduler asks Crossplane to run it again at its next deadline, such as
the end of a drain or a placement timeout, and every 10 seconds while any
replica waits. During a burst of changes, such as a rollout, Crossplane drops
its watch events and reports `WatchCircuitOpen`, but it never drops these
requeues.

Like design.md, this design assumes Modelplane has the clusters' GPUs to
itself. Otherwise a preemption can free less than planned, and correction then
moves the preemptor.

A pass doesn't model everything that can stop a pod binding, such as a memory
request bigger than any node. A replica whose pods can never bind times out on
one cluster after another, and avoids only the last. If it must preempt to fit,
it preempts again on each attempt.

## Future improvements

I expect each of these to add to the API without breaking it:

- **Namespace caps.** The scheduler reads a cap resource, with new waiting and
  drain reasons.
- **Who may use a priority class.** A ModelPriorityClass gains a namespace
  selector, in place of an admission policy.
- **Post-training.** A finite, preemptible job is another kind with its own
  binding kind, and a preemptor's `victims` gain a kind.
- **Fractional GPUs.** Placements and holds count capacity such as memory
  alongside whole devices.
- **Topology below the pool.** Clusters publish node counts per rack or NVLink
  domain, and a placement records the domain.
- **Each cluster's node choice.** Clusters publish whether they spread or pack,
  and a pass predicts which node each pod takes from that.
- **Draining on scale-down.** A deployment drains the replicas it removes.
- **Retiring a scheduler gracefully.** A FleetScheduler gains a mode that
  drains its replicas before it's deleted.

These are options the API keeps open, not a plan to build all of them.

## Alternatives considered

I simulated two of these alongside a FleetScheduler, in the fleet the
background describes. Each figure is the mean of ten seeds over three days:

| Placement | Serving GPU-Hours | Preemptions per Day |
|---|---|---|
| A FleetScheduler | 99,987 | 345 |
| Each deployment plans the fleet | 99,801 | 460 |
| Each deployment plans the fleet, preempting only for recorded holds | 99,992 | 359 |
| Clusters confirm each placement | 100,127 | 295 |

The serving differences are within the noise between seeds. The preemption
differences aren't.

### Each deployment places its own replicas

This is today's design, and it's simple: no deployment reads another's state.
But concurrent reconciles decide alone, as the background shows. With one
reconcile worker nothing is partly bound, but reconciles queue, and thousands
of GPU-hours sit free where a waiting replica would fit. A gang scheduler on
each cluster stops partial binding, but replicas stay pinned to full clusters
while others have room.

### A scheduling controller

The FleetScheduler could be a controller beside Crossplane. A controller
writes only the bindings that change, and has no 4 MiB limit. I'd still prefer
a function, because Modelplane's control plane is composition functions only,
and a controller would be the first component that isn't one. It would also
change how Modelplane installs. A Crossplane Configuration can't install a
controller, so Modelplane would become a Configuration plus a Helm chart for
the controller and its RBAC, unless Crossplane learns to install generic
controllers.

### Kueue

The FleetScheduler could place only the replicas [Kueue][kueue] admits, and
leave ordering, preemption, caps and shares to it. Kueue queues jobs in front
of a cluster's scheduler, starting each once its queue has quota. It preempts
lower-priority jobs to free quota, and lets teams borrow each other's unused
quota. But Kueue learns where capacity is only from its own cluster's nodes. On
Modelplane's control plane, with a job for each replica, it would see quota but
no GPUs. To make room for a replica that fits only on cluster A, it could
preempt one on cluster B. That leaves only its quotas and borrowing. For those,
Modelplane would have to run Kueue plus a controller to report each replica's
state back to it. I'd rather build caps into the FleetScheduler, which knows
where every replica's GPUs are.

### MultiKueue

[MultiKueue][multikueue] runs Kueue on every cluster, where it can see nodes,
and on the control plane to dispatch jobs to them. It offers each job to several
clusters and runs it on the first to admit it, so nothing spreads a deployment's
replicas. If a job fits only by preempting, the first cluster to ask preempts
for it, not the one with the least important victims. Its preemptions delete
pods without draining them. MultiKueue delivers each job by copying it from the
control plane to the cluster it picks. It can't copy Grove's PodCliqueSet, and
could send a replica's engines to different clusters when each is a separate
object. If the FleetScheduler chose the cluster instead, MultiKueue would mostly
confirm placements, as in
[Clusters confirm each placement](#clusters-confirm-each-placement).

### Each deployment plans the fleet

Every ModelDeployment's function could compute the same deterministic plan for
the whole fleet and write only its own replicas, with no new kind. Reconciles
see the fleet at different moments, though, so their plans can disagree. Each
deployment must record its preemptions as holds on its own replicas. Every plan
must then honour every deployment's holds, with rules for when one is stale.
In the simulation that matched a FleetScheduler, but it's a lot of shared
state for many writers to keep consistent.

It also repeats the work: any change to a replica or cluster reconciles every
deployment, and each one computes the whole fleet's plan. In the simulation, by
about 1,600 replicas that kept all 100 of Crossplane's reconcile workers busy,
and any more would leave placement behind. One writer plans once per change.

### One object per replica

A ModelReplica could include its own placement, like a pod's `spec.nodeName`.
But a function can only write resources it composes, and the deployment and
the scheduler can't both compose a replica. If the FleetScheduler composed
replicas, every pass would do each deployment's fan-out and re-apply every
whole replica, not just a small binding. Its response, which Crossplane reads
up to 4 MiB, would also cap a scheduler at several hundred replicas. If
deployments placed their own replicas, that's the previous alternative.

### Clusters confirm each placement

The cluster agent could check a placement against live nodes and reserve them
before the FleetScheduler commits it, as
[scheduling by free GPUs](./free-gpu-scheduling.md) suggests. In the simulation
it served at most 0.5% more GPU-hours in any scenario, and when an autoscaler
couldn't add nodes it withdrew as many placements as correction moved, or more.
It would also have the agent do kube-scheduler's job.

[sim]: https://github.com/negz/modelplane/tree/ff892703e21ecfe015206bc8b0598433199d6b49/hack/fleetsim
[kueue]: https://kueue.sigs.k8s.io
[multikueue]: https://kueue.sigs.k8s.io/docs/concepts/multikueue/
