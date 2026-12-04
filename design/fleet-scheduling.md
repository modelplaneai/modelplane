# Scheduling a fleet with more work than GPUs

**Status:** Draft
**Date:** December 2026
**Author:** Nic Cope

I propose a FleetScheduler, a composite resource whose function places every
ModelReplica in one fleet-wide order by priority, preempting lower-priority
work to make room. It records each decision in a ModelReplicaBinding. This
builds on the base design in [design.md](./design.md) and on
[scheduling by free GPUs](./free-gpu-scheduling.md), and supersedes parts of
both. In design.md, the ModelDeployment function no longer places replicas, a
ModelReplica no longer has a `spec.clusterName` pinned at creation, and a
deployment's `status.replicas.total` counts waiting replicas too. Deployments
no longer place onto the same pool at once, so they can't overcommit it as
free-GPU scheduling describes.

## Background

This design assumes GPUs are scarce and expensive enough that a fleet has more
work than GPUs most of the time.

Each ModelDeployment places its own replicas when it reconciles, against the
free GPUs each cluster's agent reports. Crossplane runs up to 100 of those
reconciles at once, each reading capacity that's a few seconds old. Under
pressure they place onto the same free GPUs. Replicas end up partly bound,
using GPUs they can't serve with, and stay on the cluster they were first
given even if their pods never bind there. Waiting work runs in whatever order
reconciles happen to run, and production work can't take GPUs from dev work.

To size this I [simulated][sim] a fleet of six clusters and 1,536 GPUs for
three days at 1.5× peak demand. Figures are the mean of ten seeds on the
baseline scenario unless they say otherwise. Clusters bind pods by
kube-scheduler's spreading or packing policy and never preempt, and cluster
state reaches the fleet 15 seconds late. Driving the real scheduling function,
partly bound replicas wasted about 1,000 GPU-hours. The fleet served about 2%
fewer GPU-hours than under the design below, and placed production replicas
about 12 hours late at p99.

## Goals

This design keeps GPUs busy while work waits, and waiting work doesn't claim
GPUs. It places important work first, taking GPUs from less important work to
do so. It disrupts running work only to make room for more important work or
because it lost its capacity, and drains a replica's traffic before stopping
it. Work doesn't wait forever on capacity that never arrives, and anyone can
see why a replica waits.

It doesn't cap a namespace's GPUs, share GPUs between teams, or run
post-training. Future improvements describe how the API could grow to each.

## Proposal

A platform team creates a FleetScheduler. Its function requires the
InferenceClusters and ModelReplicas it selects, and composes a
ModelReplicaBinding for each replica that either places it on a cluster or says
why it waits. ModelDeployments create replicas unplaced, and each replica
composes onto the cluster its binding chooses. Crossplane never reconciles a
composite resource concurrently, so the FleetScheduler is the only writer of
placements, and each pass starts from the bindings the last pass composed.

Each pass keeps the placements it has and places waiting replicas by priority,
preempting lower-priority replicas when one fits nowhere. In the simulation
this served within 0.2% of a scheduler whose clusters confirm every placement,
and placed production work within three minutes at p99.

### ModelPriorityClass

A platform team says what matters with a cluster-scoped ModelPriorityClass:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelPriorityClass
metadata:
  name: production
spec:
  value: 1000
  preemptionPolicy: PreemptLowerPriority  # Or Never.
  description: Customer-facing models.
```

A higher `value` is more important. Like a Kubernetes PriorityClass's, it's a
32-bit integer no greater than one billion. Unlike one, it's mutable. The
FleetScheduler reads values when it plans. A new value reorders the fleet on
the next pass without touching a deployment or restarting a pod. With a
`preemptionPolicy` of `Never`, as in a PriorityClass, the class's replicas
queue ahead of lower-priority replicas but never preempt them, which suits batch
work. A ModelDeployment sets `spec.template.spec.priorityClassName`, and
without it its replicas have priority 0. A deployment in any namespace can use
any class. A platform team can reserve one with a ValidatingAdmissionPolicy on
ModelDeployments that checks the namespace's labels.

Each InferenceCluster's serving stack creates a Kubernetes PriorityClass named
`modelplane-<name>` for every ModelPriorityClass, with its value and
`preemptionPolicy: Never`, plus `modelplane`, valued 0, for replicas with no
class. kube-scheduler takes pending pods in priority order, so when GPUs free
up a cluster binds the more important replica's pods first, but never preempts
to do so. Modelplane turns off KAI's evicting actions where KAI schedules gangs
for the same reason. Preemption is the fleet's decision.

A PriorityClass's value is immutable, and provider-kubernetes can't replace an
object to change one. So the serving stack keys each PriorityClass's Object by
class name and value. A new value deletes the old Object and creates a new one,
and the cluster rejects a pod created in the seconds between. Existing pods
keep the old value. PriorityClasses don't gate the serving stack's readiness,
so a class change never takes a cluster out of the plan.

A cluster rejects a pod whose PriorityClass it lacks. So for each class a
placed replica uses, the FleetScheduler composes a Crossplane ClusterUsage,
which blocks deleting the class. The usage gives a reason rather than a using
resource, so Crossplane releases it when the scheduler stops composing it.

### FleetScheduler

A FleetScheduler is cluster-scoped, and a fleet normally has one:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: FleetScheduler
metadata:
  name: default
spec:
  clusterSelector: {}    # InferenceCluster labels. Empty selects every cluster.
  namespaceSelector: {}  # Namespace labels. Empty selects every namespace.
  placement:
    timeoutSeconds: 900  # 60 to 7200.
  drain:
    periodSeconds: 60    # 0 to 3600.
status:
  replicas:
    placed: 212          # Including those draining.
    waiting: 9
    draining: 1
  # Conditions omitted for brevity.
```

`placement.timeoutSeconds` is how long a placed replica's pods have to all
bind. It trades how long a collided replica waits against moving one whose node
is still coming. The default of 15 minutes leaves a pool time to add a node,
which took 8 in the simulation. A replica that preempts can't bind until its
victims drain. Its clock starts when their drain ends, and the timeout
should outlast their pods' termination grace period. `drain.periodSeconds` is
how long routing gets to stop sending a replica requests before it stops. A
withdrawn endpoint takes seconds to leave the gateway's routes, and the default
of 60 leaves a margin.

A resource has one controlling composite resource, so when several
FleetSchedulers select the same replica, one of them fails to bind it.
Schedulers that select the same clusters for different replicas race for
capacity, which platform teams shouldn't configure.

Deleting a FleetScheduler would delete its bindings and stop every replica it
placed without draining, and Crossplane doesn't run a function for a composite
resource it's deleting. So while any binding has a placement, the scheduler
composes a ClusterUsage of itself, as an InferenceCluster does while replicas
use it. To retire one, a platform team sets a `namespaceSelector` that matches
no namespace. Its replicas drain and lose their bindings, the usage goes, and
Crossplane retries the refused delete.

### ModelReplicaBinding

The FleetScheduler composes one ModelReplicaBinding per replica it selects,
named for the replica and in its namespace. It's a namespaced composite
resource whose function only marks it ready. The scheduler writes its spec,
because a function can't write the status of a resource another composes. A
binding exists while its replica waits, as Kueue's Workload exists before
admission, so the scheduler has somewhere to say why.

Take a cluster, `eks-us-east`, with one g6.12xlarge node and its four L4s.
`qwen3-8b`, at priority 1000, runs two replicas there, and a research team's
`qwen3-8b-eval`, at 100, runs two more. When `qwen3-8b` scales to three, its
third replica preempts the newer evaluation replica:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: ModelReplicaBinding
metadata:
  name: qwen3-8b-0533c
  namespace: ml-team
  labels:
    modelplane.ai/cluster: eks-us-east
    modelplane.ai/deployment: qwen3-8b
    modelplane.ai/replica-index: "2"
    modelplane.ai/fleet-scheduler: default
spec:
  placement:
    clusterName: eks-us-east
    scheduledTime: "2026-12-02T10:04:12Z"
    # The class the replica's pods take, fixed for this placement.
    priorityClassName: production
    engines:
    - name: qwen3-8b
      members:
      - role: Standalone
        nodePoolName: gpu-l4x4-a
        # Requests that claim through DRA. Count and selectors stay on the
        # replica's nodeSelector.
        deviceRequests:
        - name: gpu
          deviceClassName: gpu.nvidia.com
    # When the victims finish draining, and its placement timeout starts.
    timeoutStartTime: "2026-12-02T10:05:12Z"
    # Room on the victims' nodes, kept for this replica until its pods bind.
    holds:
    - nodePoolName: gpu-l4x4-a
      nodes:
      - name: ip-10-0-41-7.ec2.internal
        devices:
          gpu.nvidia.com: 1
```

The victim keeps its placement while it drains, with a `drain` whose
`preemptorRef` names the preemptor, which may be in another namespace. It then
waits, with only a `waiting.reason`. The XRD requires exactly one of `waiting`
and `placement`, and a placement needs an entry for every engine and member of
the replica. `holds` and `drain` are never set together. `waiting.reason` is
`NoMatchingCluster`, `InsufficientCapacity`, `Queued`, `PriorityClassNotFound`,
`PriorityClassInvalid` or `ReplicaInvalid`. `drain.reason` is `Preempted`,
`ClusterUnsuitable` or `NotSelected`. A placement the scheduler can't
reconsider carries a `frozen.reason` of `ReplicaInvalid`, `PriorityClassInvalid`
or `ClusterInvalid`. Because the placement fixes the replica's
`priorityClassName`, a deployment that switches classes reorders the fleet at
once but restarts no pods.

Only schedulers write bindings. A replica's function composes whatever its
binding places, so a binding written by anyone else would take GPUs no
scheduler accounts for. Platform teams grant ML teams read-only access to
bindings, as to ModelReplicas.

### Who writes what

The FleetScheduler makes every placement decision, and every other function
acts on its bindings:

| Function | Requires | Writes |
|---|---|---|
| compose-fleet-scheduler | Every InferenceCluster, ModelReplica, ModelPriorityClass and Namespace | ModelReplicaBindings, ClusterUsages of classes and of itself, its own status |
| compose-model-deployment | Its replicas' bindings, and the clusters they place onto | ModelReplicas, ModelEndpoints, its own status |
| compose-model-replica | Its binding, and the cluster it names | The replica's workload on its cluster, its own status |
| compose-inference-cluster | The bindings labelled with its name | A deletion guard while they exist, and their namespaces on its cluster |
| compose-model-replica-binding | Nothing | Its own readiness |
| compose-serving-stack | Every ModelPriorityClass | A PriorityClass for each, on its cluster |

A ModelReplica has what the plan needs to place it: a `priorityClassName`,
tolerations, each member's unresolved `nodeSelector`, and a `clusterSelector`
merged from the deployment's and the cache's. Placements live only in
bindings. Replica names come from the deployment and an index, and survive
waiting and moving. Scaling down, a deployment removes waiting replicas first,
then those not serving yet, then the most recently placed. It withdraws a
replica's ModelEndpoint while the replica's binding has a `drain`.

The replica's function composes onto its binding's cluster, and composes
nothing while the replica waits. It derives the name of what it composes from a
hash of the binding's `scheduledTime`, so a replica placed back on a cluster
it just left never collides with its own old objects. A replica that stays put
keeps that name, but Kubernetes rejects any change to a ResourceClaimTemplate's
spec, so each member's template also takes a hash of its spec into its name. A
change to the member's devices, such as an edited selector, composes a new
template and rolls the member's pods onto it. It reports that
`remoteName`, the cluster and the `scheduledTime` in its status, beside the
nodes the cluster agent reports its devices on. The deployment routes the
replica's ModelEndpoint to the reported name. The scheduler and the deployment
read a replica's conditions, `pools` and `remoteName` only while its
`scheduledTime` matches the binding's, ignoring reports about an earlier
placement.

### Placing replicas

Each pass sorts its inputs. It first keeps every placed replica where it is,
charging its pods and holds against each pool's free capacity. A placed
replica leaves its cluster when:

- The cluster no longer exists. It waits again at once.
- The cluster no longer suits it. It stopped matching the replica's or the
  scheduler's selector, gained a NoExecute taint the replica doesn't tolerate,
  or has no pool that satisfies a member, and the replica drains with reason
  `ClusterUnsuitable` before it waits.
- Its namespace leaves the scheduler's `namespaceSelector`. It drains with
  reason `NotSelected`, then loses its binding.
- Its pods haven't all bound in time, as described under correction.

A replica whose class doesn't exist isn't placed, but one already placed keeps
its placement. Kubernetes deleting a waiting replica costs it its binding.

When an input doesn't match its schema, perhaps after an upgrade, the pass warns
and skips it, and only what depends on it changes. A placed replica that the
pass can't read keeps its binding as it is, uncharged and unpreempted. So does
one whose nodeSelector doesn't compile, one with an invalid class, and one on an
invalid cluster. Its placement is marked `frozen` with the reason, so its
replica and deployment can say why it won't move, until a pass can read it
again. A waiting replica waits with reason `ReplicaInvalid` or
`PriorityClassInvalid`, and an invalid cluster takes no new replicas.

The pass then places waiting replicas one at a time, highest priority first,
then oldest, then by namespace and name. It fits each replica's pods against
each pool's histogram of nodes by free devices, guessing each pod binds to the
node with the most of its devices free, as
[scheduling by free GPUs](./free-gpu-scheduling.md) describes. It matches nodes
on the DeviceClasses the pool's InferenceClass declares, and ignores others the
agent reports, such as NICs. Among the clusters a replica fits, it picks the one
hosting the fewest of its deployment's replicas, then the first by name.

A pool's room to grow counts only while the agent doesn't report its scale-up
blocked. The agent reports it blocked while the cluster autoscaler says it
won't add a node for a pending pod, then for 10 minutes after it last said so,
unless the autoscaler scales the pool up meanwhile. The hold outlasts the
replica whose pods found the stockout. The next replica then preempts rather
than waits on nodes that never arrive. It's twice the autoscaler's default
5-minute backoff after a failed scale-up. A shorter hold lets the scheduler
place onto a pool the autoscaler won't grow yet, and a longer one keeps a
recovered pool empty. The agent reads only cluster-autoscaler events, so a pool
another autoscaler grows, such as Karpenter, never reports blocked.

### Preemption and draining

When a waiting replica fits nowhere, and its class's `preemptionPolicy` isn't
`Never`, the pass looks for strictly lower-priority placed replicas on one
cluster whose GPUs would make room. It takes them lowest priority first, then
most recently placed, then spares any it can. Among clusters it prefers the
lowest-priority victims, then the fewest. A draining replica isn't a candidate.

The pass places the preemptor at once, with a hold for the devices it needs on
each victim's node. Every pass charges the hold until the preemptor's pods have
all bound, so no other replica takes that room. The victims drain while the
preemptor's pods wait, Pending. When the victims' pods go, the preemptor's are
the highest-priority pending pods on the cluster, and bind to the freed GPUs
first. The preemptor's placement timeout starts when the drain ends, recorded
as `timeoutStartTime`. A timeout that started at the placement and was shorter
than the drain would return the preemptor to waiting and release its victims,
and the next pass would preempt them again.

A replica leaving a cluster that still exists always drains, whether
preempted or displaced. Its deployment withdraws its endpoint as soon as the
binding has a `drain`. After `drain.periodSeconds` the scheduler returns it to
waiting, and its function deletes what it composed on the cluster. If the
preemptor's pods all bind, or it leaves the cluster, before its victims finish
draining, they keep their placements and their endpoints return.

### Correction

The cluster's scheduler can bind pods differently than the plan predicted, and
a pool may fail to grow. A placed replica whose pods haven't all bound within
`placement.timeoutSeconds` goes back to waiting, keeping its place in the
order. It isn't serving, so it doesn't drain. The clock starts at its
placement, at its `timeoutStartTime` if it preempted, or when its pods last
lost a node, whichever is latest. In the simulation this corrected 0.3% of
placements at 1× peak demand and 2.1% at 2×. At 1.5× the cold starts cost
about 22 GPU-hours over three days, against about 630 for preemption.

### Seeing what's waiting

A ModelReplica's `Scheduled` condition reports its binding. It's False with the
binding's waiting reason, or with `NoFleetScheduler` when no FleetScheduler
selects the replica's namespace. Otherwise it's True, with `PlacementFrozen`
while the placement is frozen, `Preempting` while it has holds, `Draining`
while it has a drain, and `Scheduled` otherwise. A ModelDeployment's
`ReplicasScheduled` condition is True once every replica has a placement, with
`PlacementFrozen` while any is frozen, and otherwise False with its oldest
waiting replica's reason. A replica also warns about each object it composes
that provider-kubernetes can't apply to its cluster, since Crossplane's
`Synced` on the replica covers only applying the Object. `status.replicas` gains `waiting`, and `total` counts every
replica, waiting or not, as a Deployment's `status.replicas` counts Pending
pods.

### Costs and limits

A benchmark of the whole function took 0.14 seconds to plan and write 430
replicas on one core, and 0.27 seconds with many preemptions. Crossplane
applies every composed resource on every pass, one at a time, so at a few
hundred replicas a pass takes seconds.

Crossplane rate limits the watch events that reconcile each composite resource
to about one a second after a burst of 100. During a rollout a FleetScheduler
exceeds that, and reports `WatchCircuitOpen` while Crossplane drops its watch
events. Requeues after a function's response TTL aren't dropped, so while any
replica waits, holds room or drains, the function returns a TTL of at most 10
seconds. A pass takes seconds, so a shorter TTL would keep the scheduler
permanently busy, and cluster state already reaches the fleet seconds late.
Raising that lag from 5 to 120 seconds in the simulation left production
placement unchanged. With nothing waiting, Crossplane still admits a watch
event every 30 seconds.

Crossplane deletes any composed resource a function stops returning, which
stops the bound replica. So until every input it requires has arrived, the
function returns the bindings it observed, unchanged. Afterwards it returns a
binding for every replica it selects, which Crossplane applies every 10 seconds
while something waits.

Crossplane reads at most 4 MiB back from a function. At a few kB a binding,
one FleetScheduler can bind over a thousand replicas. Each replica is a whole
inference stack, so I expect fleets of hundreds.

The plan relies on Modelplane having exclusive use of the clusters' GPUs, as
the base design assumes. A device another workload uses makes a preemption look
like it frees more than it does, and correction moves the preemptor.

## Future improvements

I expect each of these to add to the API without breaking it:

- **Namespace caps.** The scheduler reads a cap resource. A capped replica
  waits with a new reason, and one over a lowered cap drains with one.
- **Team shares.** Shares and borrowing change the pass order. Reclaiming
  borrowed GPUs needs a new preemption rule and drain reason, because it takes
  from work of equal or higher priority that's over its share. Post-training
  needs shares most, because strict priority starves it while demand exceeds
  supply.
- **Who may use a priority class.** A ModelPriorityClass gains a selector of
  namespaces allowed to use it, in place of an admission policy.
- **Post-training.** A finite, preemptible job is another kind with a
  ModelReplica's scheduling fields and its own binding kind. `preemptorRef`
  would need a kind, and compose-inference-cluster would guard a cluster by
  the new bindings too.
- **Fractional GPUs.** Histograms, pod placements and holds count consumable
  capacity such as memory alongside whole devices.
- **Topology below the pool.** InferenceClusters publish histograms per rack or
  NVLink domain, and a placement records the domain.
- **Each cluster's node choice.** Clusters publish whether they spread or pack.
  The plan then stops predicting spreading on a cluster that packs.
- **Draining on scale-down.** A deployment could drain the replicas it removes.

## Alternatives considered

### Each deployment places its own replicas

This is simple, and no deployment reads another's state, but concurrent
reconciles decide alone. In the simulation, with 10 reconcile workers partly
bound replicas still wasted 260 to 330 GPU-hours. With one worker they wasted
none, but 2,900 to 4,200 more GPU-hours sat idle where a waiting replica would
fit. A gang scheduler on each cluster stops partial binding, but replicas wait
pinned to full clusters, serving 1,275 to 2,741 fewer GPU-hours.

### Each deployment plans the whole fleet

Every ModelDeployment's function could compute one deterministic plan for the
whole fleet and write only its own replicas, with no new kind. In the
simulation it matched a dedicated scheduler. But it costs one plan per
deployment per change, and a benchmark of the whole function took 0.9 seconds
for 1,720 replicas. Plans that disagree preempt 90 to 100 more replicas a day,
unless a victim steps aside only for a hold another deployment recorded. That
needs every plan to charge every deployment's holds alike.

### A scheduling controller

The scheduler could be a controller beside Crossplane, writing bindings through
the API server. It would avoid the costs of the function runtime: Crossplane
applies every binding each pass where a controller would write only changes,
and it limits what a function returns to 4 MiB. It lost because Modelplane's
control plane is composition functions only, and a controller would be the
first component that isn't one.

### Placements in the scheduler's status

The FleetScheduler could write every placement into its own status, for
replicas to read. The status would grow with the fleet, against the 1.5 MiB
limit on one object, and every pass's status write would reconcile every
replica.

### The scheduler composes ModelReplicas

The FleetScheduler could compose replicas with their placements. A resource
has one controller, so the scheduler would take over each deployment's
fan-out, and every template edit would become a scheduler pass. At 9 to 12 kB
a replica, one 4 MiB response would fit only 350 to 470.

### Kueue, MultiKueue or KAI as the fleet layer

Kueue and KAI order and preempt work within one cluster. Kueue's quotas and fair
sharing are what namespace caps need, but they don't order work across a
fleet, and Kueue's DRA admission blocks pools that scale from zero until a
[fix][kueue-fix] merges. MultiKueue spans clusters, but dispatches one job
object per workload to whichever cluster admits it first. A replica is several
workloads plus routing.

### Clusters confirm each placement

The cluster agent could check a placement against live nodes and reserve them
before the fleet commits it, as [scheduling by free
GPUs](./free-gpu-scheduling.md) suggested if mispredictions became common. In
the simulation it served at most 0.5% more GPU-hours across scenarios, and
withdrew as many placements as correction moved when an autoscaler couldn't add
nodes. It also has the agent do kube-scheduler's job.

### Claim before committing

Each placement could wait a settle period before its pods exist, so colliding
decisions resolve first. One writer's decisions don't collide. Even with
concurrent planners in the simulation, the delay idled more GPUs than the
collisions it prevented.

### Protect a class with a Usage per deployment

Each ModelDeployment could compose a namespaced Usage of its class. Crossplane
matches a namespaced Usage to a cluster-scoped resource only when the Usage
sets an explicitly empty namespace. A Usage would also block deleting a class
that only waiting replicas name, which no pod needs.

### Keep each cluster's first priority value

The serving stack could leave each cluster's PriorityClass at its first value,
and never reject a pod. Clusters would then bind pending pods in an order the
fleet abandoned. That slows a preemptor on the clusters it preempts on.

[sim]: https://github.com/negz/modelplane/tree/ff892703e21ecfe015206bc8b0598433199d6b49/hack/fleetsim
[kueue-fix]: https://github.com/kubernetes-sigs/kueue/pull/18533
