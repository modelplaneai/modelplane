# Copyright 2026 The Modelplane Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plan where the ModelReplicas a FleetScheduler selects run.

A FleetScheduler's function plans every replica it selects in one pass, from
the InferenceClusters it selects, the replicas, the ModelReplicaBindings it
composed last pass and the value of every ModelPriorityClass. The plan is a
pure function of what it's given, including the time. It decides a binding for
each replica: a placement on a cluster, or why the replica waits. See
design/fleet-scheduling.md.

A ModelReplica carries everything the plan needs to place it: its priority
class, the clusters it may run on, its tolerations, and each member's
nodeSelector. Its binding says where it runs.

The plan takes replicas highest priority first, then oldest first, then by
namespace and name. A replica with no creation time comes after every other
replica of its priority. The plan first decides what each placed replica does,
in that order:

1. It goes back to waiting at once when its cluster no longer exists.
2. It goes back to waiting when the cluster agent reports its pods haven't all
   bound within the scheduler's placement timeout. It isn't serving, so it
   doesn't drain. A replica that preempted others can't bind until they've
   drained, so its timeout starts when their drain ends.
3. It drains, then goes back to waiting, when its cluster no longer suits it:
   the cluster no longer matches its selector, the scheduler's selector or its
   need for cache storage, carries a NoExecute taint it doesn't tolerate, or
   has no pool that satisfies one of its members. When the pools its binding
   pins it to no longer satisfy it but others of the cluster's pools could, as
   when its template changes, it's placed again at once without draining, and
   keeps its placement if placed on the same cluster.
4. It drains, then loses its binding, when the scheduler no longer selects its
   namespace.
5. It keeps draining while the replica that preempted it still waits for its
   pods to bind, then goes back to waiting.
6. Otherwise it stays where it is.

A draining replica keeps its placement for the scheduler's drain period, while
its deployment withdraws its endpoint. A replica that leaves its cluster isn't
placed there again in the same pass.

The plan then places each waiting replica in turn, against a ledger of each
pool's free capacity (see capacity). The ledger starts from what each cluster
publishes, less the pods of the replicas the plan keeps that the published
capacity doesn't account for yet, and the room their holds keep. A replica goes
to the Ready cluster it fits that hosts the fewest of its deployment's
replicas, then the first by name. When it fits nowhere, it may preempt strictly
lower-priority replicas on one cluster (see _Pass.preempt), unless its class's
preemptionPolicy is Never. When it can't, it waits, and so do the rest of its
deployment's waiting replicas, which ask for the same thing. A replica being
deleted isn't placed, and loses its binding.

A replica is a set of engines placed together on one cluster, each on one pool
(see matching). The plan predicts and each cluster's scheduler decides. It
can't know which node each pod will bind to, so it guesses, and a wrong guess
leaves pods Pending until the placement times out and the replica moves on.
"""

import dataclasses
import datetime
import itertools

from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelpriorityclass import v1alpha1 as mpcv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1

from function import capacity, matching, metadata

# The most nodes a hold can name in one pool, which is the maxItems of a
# binding's spec.placement.holds[].nodes. A preemption that needs more can't be
# recorded.
_MAX_HOLD_NODES = 512

# Written by compose-model-deployment on every ModelReplica it composes.
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"

_PREEMPTION_POLICY_NEVER = "Never"

# The condition compose-model-replica sets True once every one of a replica's
# pods has bound, where the cluster agent reports on them.
_CONDITION_MODEL_PODS_SCHEDULED = "ModelPodsScheduled"

# Later than any creation time, for a replica whose creation time is unknown.
_UNKNOWN_CREATION = datetime.datetime.max.replace(tzinfo=datetime.UTC)


@dataclasses.dataclass
class Policy:
    """What the FleetScheduler asks of the plan."""

    # The labels a cluster must have for the plan to place replicas on it.
    cluster_labels: dict[str, str]
    # The namespaces whose replicas the plan places.
    namespaces: set[str]
    # How long a placed replica's pods have to all bind.
    timeout: datetime.timedelta
    # How long a replica drains before it leaves its cluster.
    drain: datetime.timedelta


@dataclasses.dataclass
class Invalid:
    """The inputs that don't match their schemas, which the plan can't read."""

    # The names of InferenceClusters.
    clusters: set[str]
    # The names of ModelPriorityClasses.
    classes: set[str]
    # The namespaces and names of ModelReplicas.
    replicas: set[tuple[str, str]]
    # The namespaces and names of the replicas whose bindings don't.
    bindings: set[tuple[str, str]]


@dataclasses.dataclass
class Decision:
    """What the plan decides for one replica."""

    namespace: str
    name: str
    # The spec of the replica's ModelReplicaBinding.
    binding: mrbv1alpha1.Spec
    # When the plan must next run for this replica, even if nothing else
    # changes: when its drain ends, or when its placement times out if its pods
    # still haven't all bound. None if never.
    deadline: datetime.datetime | None


# Everything that decides which clusters could run a replica: its engines, its
# cluster selector, its tolerations and whether it needs cache storage.
_Constraints = tuple[matching.Signature, tuple[tuple[str, str], ...], tuple[str, ...], bool]


@dataclasses.dataclass
class _Replica:
    """A replica as the plan sees it."""

    model: mrv1alpha1.ModelReplica
    namespace: str
    name: str
    # The namespace and name of the replica's deployment.
    deployment: tuple[str, str]
    priority: int
    # Whether its class lets it preempt lower-priority replicas.
    preempts: bool
    # Why it can't be placed whatever room there is, or None if it can be.
    unplaceable: mrbv1alpha1.Waiting | None
    # None when one of its selectors doesn't compile, so it can run nowhere.
    engines: list[matching.CompiledEngine] | None
    constraints: _Constraints
    # Whether the scheduler selects the replica's namespace.
    selected: bool
    # Its binding's placement, as the last pass left it, or None.
    placement: mrbv1alpha1.Placement | None


@dataclasses.dataclass
class _Kept:
    """A placed replica the plan keeps on its cluster, for now."""

    replica: _Replica
    cluster: str
    scheduled: datetime.datetime
    priority_class_name: str | None
    engines: list[matching.Engine]
    # When its placement's timeout starts, if it preempted.
    timeout_start: datetime.datetime | None
    # The room it keeps on its victims' nodes until its pods have all bound.
    holds: list[mrbv1alpha1.Hold] | None
    drain: mrbv1alpha1.Drain | None
    deadline: datetime.datetime | None

    def decision(self) -> Decision:
        """The plan's decision for the replica: its placement."""
        return Decision(
            namespace=self.replica.namespace,
            name=self.replica.name,
            binding=mrbv1alpha1.Spec(
                placement=mrbv1alpha1.Placement(
                    clusterName=self.cluster,
                    scheduledTime=self.scheduled,
                    priorityClassName=self.priority_class_name,
                    engines=[
                        mrbv1alpha1.Engine(
                            name=e.name,
                            members=[
                                mrbv1alpha1.Member(
                                    role=m.role,
                                    nodePoolName=m.pool,
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name=d.name, deviceClassName=d.device_class_name)
                                        for d in m.requests
                                    ]
                                    or None,
                                )
                                for m in e.members
                            ],
                        )
                        for e in self.engines
                    ],
                    timeoutStartTime=self.timeout_start,
                    holds=self.holds,
                    drain=self.drain,
                )
            ),
            deadline=self.deadline,
        )


# A replica waiting to be placed, and the cluster it's leaving, if it is.
_Waiting = tuple[_Replica, str | None]

# A replica's namespace and name.
_Key = tuple[str, str]


def plan(
    clusters: list[icv1alpha1.InferenceCluster],
    replicas: list[mrv1alpha1.ModelReplica],
    bindings: list[mrbv1alpha1.ModelReplicaBinding],
    classes: dict[str, mpcv1alpha1.Spec],
    invalid: Invalid,
    policy: Policy,
    now: datetime.datetime,
) -> list[Decision]:
    """Plan where the replicas a scheduler selects run, as of now.

    clusters is every cluster, and replicas every replica, whether or not the
    scheduler selects it. bindings are the bindings the scheduler composed.
    classes are the ModelPriorityClasses, by name. invalid names the inputs
    that don't match their schemas, which aren't among the others.

    Returns a Decision, in plan order, for every replica that keeps a binding:
    every replica in a namespace the scheduler selects, and every other one
    that's draining. A binding whose replica gets no Decision goes, except
    that a replica whose binding is invalid gets no Decision, and keeps it.

    The plan can't tell what a placed replica it can't read needs, so it
    leaves it as its binding places it, frozen with the reason why: one that's
    invalid, has a nodeSelector that doesn't compile, names an invalid class or
    is placed on an invalid cluster. The plan doesn't charge it, or preempt it,
    and the replicas it preempted keep draining. A waiting replica
    that's invalid, or names an invalid class, waits saying so.
    """
    clusters = sorted(clusters, key=lambda c: metadata.name(c.metadata))
    selected = [c for c in clusters if metadata.matches(policy.cluster_labels, c.metadata)]
    placements = {(metadata.namespace(b.metadata), metadata.name(b.metadata)): b.spec.placement for b in bindings}
    compiled: dict[matching.Signature, list[matching.CompiledEngine] | None] = {}
    rs = sorted(
        (
            _replica(r, placements.get(key), classes, invalid.classes, policy, compiled)
            for r in replicas
            if (key := (metadata.namespace(r.metadata), metadata.name(r.metadata))) not in invalid.bindings
            and (key[0] in policy.namespaces or key in placements)
        ),
        key=_order,
    )

    frozen: dict[_Key, Decision] = {}
    for r in rs:
        p = r.placement
        if p is None:
            continue
        if r.engines is None:
            why = mrbv1alpha1.Frozen(reason="ReplicaInvalid")
        elif r.model.spec.priorityClassName in invalid.classes:
            why = mrbv1alpha1.Frozen(reason="PriorityClassInvalid")
        elif p.clusterName in invalid.clusters:
            why = mrbv1alpha1.Frozen(reason="ClusterInvalid")
        else:
            continue
        frozen[(r.namespace, r.name)] = _frozen(r.namespace, r.name, p, why)
    for ns, name in sorted(invalid.replicas - invalid.bindings):
        p = placements.get((ns, name))
        if p is not None:
            frozen[(ns, name)] = _frozen(ns, name, p, mrbv1alpha1.Frozen(reason="ReplicaInvalid"))
        elif ns in policy.namespaces:
            frozen[(ns, name)] = Decision(
                namespace=ns,
                name=name,
                binding=mrbv1alpha1.Spec(waiting=mrbv1alpha1.Waiting(reason="ReplicaInvalid")),
                deadline=None,
            )
    # A frozen placement may be a preemptor whose pods haven't bound.
    held = {(key, d.binding.placement.clusterName) for key, d in frozen.items() if d.binding.placement}

    kept, queue = _keep(
        [r for r in rs if (r.namespace, r.name) not in frozen],
        {metadata.name(c.metadata): c for c in clusters},
        {metadata.name(c.metadata) for c in selected},
        held,
        policy,
        now,
    )
    p = _Pass(selected, kept, policy, now)
    decisions = {(r.namespace, r.name): p.place(r, leaving) for r, leaving in queue}
    decisions.update({(k.replica.namespace, k.replica.name): k.decision() for k in kept})
    decisions.update(frozen)
    order = [(r.namespace, r.name) for r in rs] + sorted(invalid.replicas - invalid.bindings)
    return [decisions[key] for key in order if key in decisions]


def _frozen(namespace: str, name: str, placement: mrbv1alpha1.Placement, why: mrbv1alpha1.Frozen) -> Decision:
    """A decision that a replica the plan can't read stays as its binding places it, saying why."""
    return Decision(
        namespace=namespace,
        name=name,
        binding=mrbv1alpha1.Spec(placement=placement.model_copy(update={"frozen": why})),
        deadline=None,
    )


def _keep(
    rs: list[_Replica],
    clusters: dict[str, icv1alpha1.InferenceCluster],
    selected: set[str],
    held: set[tuple[_Key, str]],
    policy: Policy,
    now: datetime.datetime,
) -> tuple[list[_Kept], list[_Waiting]]:
    """Decide what each placed replica does: which the plan keeps, and which go back to waiting.

    selected names the clusters the scheduler selects. held names the replicas
    the plan leaves where they are, as (namespace and name, cluster). Returns
    the replicas it keeps, and every replica that waits, each in plan order,
    with the cluster it's leaving if it's leaving one. A replica in a namespace
    the scheduler doesn't select never waits: it loses its binding instead, as
    does a replica being deleted.
    """
    kept: dict[_Key, _Kept] = {}
    leaving: dict[_Key, str | None] = {}
    for r in rs:
        key = (r.namespace, r.name)
        p = r.placement
        if p is None:
            leaving[key] = None
            continue
        cluster = clusters.get(p.clusterName)
        if cluster is None:
            leaving[key] = None
            continue
        pools = {m.nodePoolName for e in p.engines for m in e.members}
        timeout = _timeout_deadline(r, cluster, pools, p.scheduledTime, p.timeoutStartTime, policy.timeout)
        if timeout is not None and now >= timeout:
            leaving[key] = p.clusterName
            continue

        suits = p.clusterName in selected and matching.suits(r.model.spec, cluster)
        engines = matching.retained_engines(r.engines, p, cluster) if suits else None
        if r.selected and suits and engines is None and matching.could_host(r.engines, cluster):
            # Its template changed, or its pool went, but another of the
            # cluster's pools could run it. Its pods are restarting anyway, so
            # it doesn't drain, and keeps its placement if placed here again.
            leaving[key] = None
            continue
        drain = _drain(r, p, engines, now)
        kept[key] = _Kept(
            replica=r,
            cluster=p.clusterName,
            scheduled=p.scheduledTime,
            priority_class_name=p.priorityClassName,
            engines=engines if engines is not None else matching.placed_engines(r.model.spec, p),
            timeout_start=p.timeoutStartTime,
            holds=p.holds if drain is None and p.holds and not _bound(r, p.scheduledTime) else None,
            drain=drain,
            deadline=drain.startTime + policy.drain if drain else timeout,
        )

    # A preempted replica keeps draining while the replica that preempted it is
    # still on its cluster, waiting for its pods to bind. Otherwise it's no
    # longer in the way, and keeps its placement.
    preemptors = held | {
        (key, k.cluster) for key, k in kept.items() if k.drain is None and not _bound(k.replica, k.scheduled)
    }
    for key, k in list(kept.items()):
        if k.drain is None:
            continue
        if k.drain.reason == "Preempted" and (_preemptor(k.drain), k.cluster) not in preemptors:
            k.drain = None
            k.deadline = _timeout_deadline(
                k.replica,
                clusters[k.cluster],
                matching.pools_of(k.engines),
                k.scheduled,
                k.timeout_start,
                policy.timeout,
            )
            continue
        if now >= k.drain.startTime + policy.drain:
            del kept[key]
            leaving[key] = k.cluster

    queue = [
        (r, leaving[(r.namespace, r.name)])
        for r in rs
        if r.selected and (r.namespace, r.name) in leaving and not _deleting(r)
    ]
    return [kept[(r.namespace, r.name)] for r in rs if (r.namespace, r.name) in kept], queue


def _drain(
    r: _Replica, p: mrbv1alpha1.Placement, engines: list[matching.Engine] | None, now: datetime.datetime
) -> mrbv1alpha1.Drain | None:
    """Why a placed replica is leaving its cluster, or None if it isn't.

    engines are its engines re-resolved where its placement pins them, or None
    if its cluster no longer suits it. A replica already draining keeps the
    time it began, whatever the reason it drains now.
    """
    start = p.drain.startTime if p.drain else now
    if not r.selected:
        return mrbv1alpha1.Drain(reason="NotSelected", startTime=start)
    if engines is None:
        return mrbv1alpha1.Drain(reason="ClusterUnsuitable", startTime=start)
    if p.drain is not None and p.drain.reason == "Preempted":
        return mrbv1alpha1.Drain(reason="Preempted", startTime=start, preemptorRef=p.drain.preemptorRef)
    return None


def _preemptor(drain: mrbv1alpha1.Drain) -> _Key:
    """The namespace and name of the replica a preempted replica drains for."""
    # The XRD requires a Preempted drain to name its preemptor.
    if drain.preemptorRef is None:
        raise ValueError("a Preempted drain has no preemptorRef")
    return drain.preemptorRef.namespace, drain.preemptorRef.name


class _Pass:
    """One pass placing waiting replicas, against the room the replicas the plan keeps leave."""

    def __init__(
        self,
        clusters: list[icv1alpha1.InferenceCluster],
        kept: list[_Kept],
        policy: Policy,
        now: datetime.datetime,
    ) -> None:
        self.clusters = clusters
        self.policy = policy
        self.now = now
        self.published = {
            (metadata.name(c.metadata), p.name): p for c in clusters for p in matching.schedulable_pools(c)
        }
        self.pools = {
            metadata.name(c.metadata): {p.name: capacity.available(p) for p in matching.schedulable_pools(c)}
            for c in clusters
        }
        self.name_nodes(kept)
        # What preempting each kept replica frees on nodes the ledger knows by
        # name, which doesn't change during the pass (see on_nodes).
        self.on_nodes = {(k.replica.namespace, k.replica.name): self.on_nodes_of(k) for k in kept}
        # The preempted replicas draining for each preemptor, by its namespace
        # and name.
        self.victims_of: dict[_Key, list[_Kept]] = {}
        for k in kept:
            if k.drain is not None and k.drain.reason == "Preempted":
                self.victims_of.setdefault(_preemptor(k.drain), []).append(k)
        # The moves charging each kept replica made in the ledger, by the
        # replica's namespace and name, as (pool, move). Charged in plan order.
        self.charges = {(k.replica.namespace, k.replica.name): self.charge(k) for k in kept if k.cluster in self.pools}
        # The replicas kept on each cluster, in the order preemption takes
        # them: lowest priority first, then most recently placed.
        self.kept: dict[str, list[_Kept]] = {}
        for k in sorted(kept, key=_preemption_order):
            self.kept.setdefault(k.cluster, []).append(k)
        # The room clusters have before this pass places anything, to tell a
        # replica that's queued behind others from one there's no room for.
        self.base = {c: {p: pool.copy() for p, pool in ps.items()} for c, ps in self.pools.items()}
        # How many of each deployment's replicas are on each cluster, for
        # spread. A draining replica is leaving.
        self.load: dict[tuple[tuple[str, str], str], int] = {}
        for k in kept:
            if k.drain is None:
                key = (k.replica.deployment, k.cluster)
                self.load[key] = self.load.get(key, 0) + 1
        # Why each deployment's replicas wait, once one of them can't be placed.
        self.hopeless: dict[tuple[str, str], mrbv1alpha1.Waiting] = {}
        # Whether replicas with some constraints could run on a cluster, by
        # constraints and cluster name.
        self.eligible: dict[tuple[_Constraints, str], bool] = {}

    def frees(self, k: _Kept) -> set[str]:
        """Every pool preempting a kept replica frees anything on."""
        key = (k.replica.namespace, k.replica.name)
        return {pool for pool, _ in self.charges.get(key, [])} | {pool for pool, _, _ in self.on_nodes[key]}

    def name_nodes(self, kept: list[_Kept]) -> None:
        """Know each node kept replicas report devices on by name, where its pool's histogram has it.

        A node's free devices are its pool's devices per node, less what kept
        replicas report using there. Where the histogram has no node with those
        free, as for a cordoned node, the ledger doesn't know it, and
        preempting a replica there frees nothing.
        """
        usage: dict[tuple[str, str], dict[str, capacity.Claim]] = {}
        for k in kept:
            if k.cluster not in self.pools:
                continue
            for p in _reports(k.replica, k.scheduled):
                nodes = usage.setdefault((k.cluster, p.name), {})
                for n in p.nodes or []:
                    used = nodes.setdefault(n.name, {})
                    for c, count in n.devices.items():
                        used[c] = used.get(c, 0) + count
        for (cluster, pool_name), nodes in sorted(usage.items()):
            published = self.published.get((cluster, pool_name))
            if published is None or self.pools[cluster][pool_name].whole_node:
                continue
            full = capacity.node_devices(published)
            for node, used in sorted(nodes.items()):
                free = capacity.key({c: n - used.get(c, 0) for c, n in full.items()})
                self.pools[cluster][pool_name].name_node(node, free)

    def on_nodes_of(self, k: _Kept) -> list[tuple[str, str, capacity.Claim]]:
        """The devices a kept replica has on each node, as (pool, node, devices), where its histogram counts them."""
        out = []
        for p in _reports(k.replica, k.scheduled):
            pool = self.published.get((k.cluster, p.name))
            if pool is not None and _settled(k, pool):
                out.extend((p.name, n.name, n.devices) for n in p.nodes or [])
        return out

    def charge(self, k: _Kept) -> list[tuple[str, capacity.Move]]:
        """Charge a kept replica's pods and holds to the ledger, and return the moves charging them made.

        A pool the agent reports on counts the devices of bound pods as taken,
        so it's charged only a replica's pods that its histogram doesn't account
        for yet (see _settled). Pods are charged one copy of each engine at a
        time, smallest engine first, on the pool they're pinned to. Pods that
        don't fit charge nothing: they're Pending.

        A preemptor's pods that don't fit are waiting for its victims to go, so
        its holds keep room for them on the nodes they name, less what the
        victims and its own pods have there already, which the histogram
        counts. Its pods that fit elsewhere will bind there instead.
        """
        pools = self.pools[k.cluster]
        pods: list[tuple[str, capacity.Claim]] = []
        for engine in sorted(k.engines, key=matching.largest_claim):
            by_pool: dict[str, list[capacity.Claim]] = {}
            for m in engine.members:
                by_pool.setdefault(m.pool, []).extend([matching.claim(m.requests)] * m.pods)
            for pool_name, claims in by_pool.items():
                published = self.published.get((k.cluster, pool_name))
                if published is None or _settled(k, published):
                    continue
                for _ in range(engine.copies):
                    pods.extend((pool_name, c) for c in sorted(claims, key=lambda c: sum(c.values())))

        moves: list[tuple[str, capacity.Move]] = []
        pending: list[tuple[str, capacity.Claim]] = []
        for pool_name, claim in pods:
            placed = pools[pool_name].place([claim])
            if placed is None:
                pending.append((pool_name, claim))
            moves.extend((pool_name, m) for m in placed or [])
        for (pool_name, node), devices in _held_for(pending, k.holds or []).items():
            there = self.held_already(k, pool_name, node)
            need = {c: d - there.get(c, 0) for c, d in devices.items() if d > there.get(c, 0)}
            if need and (m := pools[pool_name].hold(node, need)) is not None:
                moves.append((pool_name, m))
        return moves

    def held_already(self, k: _Kept, pool: str, node: str) -> capacity.Claim:
        """The devices on a node a preemptor's victims and its own pods have, which its hold needn't keep."""
        there: capacity.Claim = {}
        reported = [(p.name, n.name, n.devices) for p in _reports(k.replica, k.scheduled) for n in p.nodes or []]
        victims = [
            self.on_nodes[(v.replica.namespace, v.replica.name)]
            for v in self.victims_of.get((k.replica.namespace, k.replica.name), [])
        ]
        for p, n, devices in itertools.chain(reported, *victims):
            if (p, n) != (pool, node):
                continue
            for c, count in devices.items():
                there[c] = there.get(c, 0) + count
        return there

    def place(self, r: _Replica, leaving: str | None) -> Decision:
        """Place a waiting replica, by preempting if it must, or decide why it waits.

        A replica leaving a cluster isn't placed there again. Once a replica
        can't be placed, the rest of its deployment's replicas wait for the
        same reason: they ask for the same thing, and nothing later in the pass
        gives them more room.
        """
        if r.unplaceable is not None:
            return _waiting(r, r.unplaceable)
        if r.deployment in self.hopeless:
            return _waiting(r, self.hopeless[r.deployment])
        eligible = [c for c in self.clusters if self.could_run(r, c)]
        if not eligible:
            self.hopeless[r.deployment] = mrbv1alpha1.Waiting(reason="NoMatchingCluster")
            return _waiting(r, self.hopeless[r.deployment])
        candidates = [c for c in eligible if metadata.name(c.metadata) != leaving]

        decision = self.fit(r, candidates) or (self.preempt(r, candidates) if r.preempts else None)
        if decision is not None:
            return decision

        queued = any(matching.place_engines(c, _engines(r), self.base[metadata.name(c.metadata)]) for c in candidates)
        waiting = mrbv1alpha1.Waiting(reason="Queued" if queued else "InsufficientCapacity")
        # The rest of a leaving replica's deployment could go where it's leaving.
        if leaving is None:
            self.hopeless[r.deployment] = waiting
        return _waiting(r, waiting)

    def could_run(self, r: _Replica, cluster: icv1alpha1.InferenceCluster) -> bool:
        """Whether a replica could run on a cluster, once a pass for replicas with the same constraints."""
        key = (r.constraints, metadata.name(cluster.metadata))
        if key not in self.eligible:
            self.eligible[key] = matching.could_run(r.model.spec, r.engines, cluster)
        return self.eligible[key]

    def fit(self, r: _Replica, clusters: list[icv1alpha1.InferenceCluster]) -> Decision | None:
        """Place a replica where it fits, on the cluster with fewest of its deployment's replicas, then by name."""
        by_load = sorted(
            clusters,
            key=lambda c: (self.load.get((r.deployment, metadata.name(c.metadata)), 0), metadata.name(c.metadata)),
        )
        for c in by_load:
            placed = matching.place_engines(c, _engines(r), self.pools[metadata.name(c.metadata)])
            if placed is None:
                continue
            engines, self.pools[metadata.name(c.metadata)] = placed
            return self.new_kept(r, c, engines, holds=None, timeout_start=None).decision()
        return None

    def preempt(self, r: _Replica, clusters: list[icv1alpha1.InferenceCluster]) -> Decision | None:
        """Place a replica by preempting strictly lower-priority replicas on one cluster.

        Among clusters it prefers the one whose victims have the lowest
        priority, then the fewest victims, then the cluster name. The victims
        drain, and the replica holds the room it needs on their nodes until its
        pods have all bound: the devices it takes on nodes the ledger knows by
        name. It needs no hold elsewhere, because where the ledger doesn't know
        a victim's nodes it charges the victim's pods after the replica's.
        """
        options = [(c, vs) for c in clusters if (vs := self.victims_on(r, c)) is not None]
        if not options:
            return None

        def rank(option: tuple[icv1alpha1.InferenceCluster, list[_Kept]]) -> tuple[int, int, str]:
            c, vs = option
            return max(v.replica.priority for v in vs), len(vs), metadata.name(c.metadata)

        c, vs = min(options, key=rank)
        name = metadata.name(c.metadata)

        credited = self.credit(name, vs)
        placed = matching.place_engines(c, _engines(r), credited)
        if placed is None:
            return None
        engines, after = placed
        holds = []
        for pool, room in sorted(credited.items()):
            nodes = []
            for node, free in sorted(room.named.items()):
                taken = {cls: n - dict(after[pool].named[node]).get(cls, 0) for cls, n in free}
                if any(taken.values()):
                    nodes.append(mrbv1alpha1.Node(name=node, devices={cls: n for cls, n in taken.items() if n}))
            if len(nodes) > _MAX_HOLD_NODES:
                return None
            if nodes:
                holds.append(mrbv1alpha1.Hold(nodePoolName=pool, nodes=nodes))

        for v in vs:
            v.drain = mrbv1alpha1.Drain(
                reason="Preempted",
                startTime=self.now,
                preemptorRef=mrbv1alpha1.PreemptorRef(namespace=r.namespace, name=r.name),
            )
            v.holds = None
            v.deadline = self.now + self.policy.drain
            self.load[(v.replica.deployment, name)] -= 1
        self.victims_of.setdefault((r.namespace, r.name), []).extend(vs)
        # Its pods can't bind until the victims finish draining, so its timeout
        # starts then. Starting it at the placement would let a timeout shorter
        # than the drain return it to waiting, release the victims, and
        # preempt them again the next pass, forever.
        k = self.new_kept(r, c, engines, holds=holds or None, timeout_start=self.now + self.policy.drain)
        # The victims' devices stay charged to them while they drain, so the
        # preemptor's pods are charged only what room it takes while they do.
        self.charge(k)
        return k.decision()

    def new_kept(
        self,
        r: _Replica,
        cluster: icv1alpha1.InferenceCluster,
        engines: list[matching.Engine],
        holds: list[mrbv1alpha1.Hold] | None,
        timeout_start: datetime.datetime | None,
    ) -> _Kept:
        """A replica just placed on a cluster, counted toward its deployment's spread.

        A replica placed again on the cluster it's on, on other pools, keeps
        its placement's time and priority class, so its objects there are
        updated rather than replaced.
        """
        name = metadata.name(cluster.metadata)
        self.load[(r.deployment, name)] = self.load.get((r.deployment, name), 0) + 1
        scheduled, priority_class_name = self.now, r.model.spec.priorityClassName
        if r.placement is not None and r.placement.clusterName == name and holds is None:
            scheduled, priority_class_name = r.placement.scheduledTime, r.placement.priorityClassName
        return _Kept(
            replica=r,
            cluster=name,
            scheduled=scheduled,
            priority_class_name=priority_class_name,
            engines=engines,
            timeout_start=timeout_start,
            holds=holds,
            drain=None,
            deadline=_timeout_deadline(
                r, cluster, matching.pools_of(engines), scheduled, timeout_start, self.policy.timeout
            ),
        )

    def victims_on(self, r: _Replica, cluster: icv1alpha1.InferenceCluster) -> list[_Kept] | None:
        """The lower-priority replicas a replica would preempt to fit on a cluster.

        It takes candidates lowest priority first, then most recently placed,
        until the replica fits. It then spares any it can and still fit, most
        valuable first. Draining replicas aren't candidates, nor are those that
        free nothing on a pool the replica could use.
        """
        name = metadata.name(cluster.metadata)
        usable = matching.usable_pools(_engines(r), cluster)
        lower = itertools.takewhile(lambda k: k.replica.priority < r.priority, self.kept.get(name, []))
        candidates = [k for k in lower if k.drain is None and self.frees(k) & usable]

        def fits(vs: list[_Kept]) -> bool:
            return matching.place_engines(cluster, _engines(r), self.credit(name, vs)) is not None

        # Rule out at once a cluster the replica wouldn't fit even with every candidate freed.
        if not candidates or not fits(candidates):
            return None
        chosen: list[_Kept] = []
        for k in candidates:
            chosen.append(k)
            if fits(chosen):
                break
        for k in reversed(list(chosen)):
            rest = [v for v in chosen if v is not k]
            if rest and fits(rest):
                chosen = rest
        return chosen

    def credit(self, cluster: str, victims: list[_Kept]) -> matching.Pools:
        """A copy of a cluster's capacity, as the pass has it, with the victims' devices freed.

        Undoes what the ledger charged each victim, and frees what each victim
        has on nodes the ledger knows by name (see on_nodes).
        """
        trial = {p: pool.copy() for p, pool in self.pools[cluster].items()}
        # Latest charged first, so each move is undone from where it left its node.
        for v in sorted(victims, key=lambda v: _order(v.replica), reverse=True):
            for pool_name, move in reversed(self.charges.get((v.replica.namespace, v.replica.name), [])):
                trial[pool_name].undo([move])
        for v in victims:
            for pool_name, node, devices in self.on_nodes[(v.replica.namespace, v.replica.name)]:
                trial[pool_name].release(node, devices)
        return trial


def _held_for(
    pods: list[tuple[str, capacity.Claim]], holds: list[mrbv1alpha1.Hold]
) -> dict[tuple[str, str], capacity.Claim]:
    """The devices holds keep for pods, as (pool, claim), by the pool and node they keep them on.

    Each pod, largest first, takes room from the first node by name in its pool
    with room for all of its claim.
    """
    room = {(h.nodePoolName, n.name): dict(n.devices) for h in holds for n in h.nodes}
    held: dict[tuple[str, str], capacity.Claim] = {}
    for pool, claim in sorted(pods, key=lambda p: -sum(p[1].values())):
        node = next(
            (k for k in sorted(room) if k[0] == pool and all(room[k].get(c, 0) >= n for c, n in claim.items())), None
        )
        if node is None:
            continue
        kept = held.setdefault(node, {})
        for c, n in claim.items():
            room[node][c] -= n
            kept[c] = kept.get(c, 0) + n
    return held


def _preemption_order(k: _Kept) -> tuple[int, float, str, str]:
    """Where a kept replica comes among preemption's candidates: lowest priority, then most recently placed."""
    return (k.replica.priority, -k.scheduled.timestamp(), k.replica.namespace, k.replica.name)


def _waiting(r: _Replica, waiting: mrbv1alpha1.Waiting) -> Decision:
    """A decision that a replica waits, and why."""
    return Decision(namespace=r.namespace, name=r.name, binding=mrbv1alpha1.Spec(waiting=waiting), deadline=None)


def _replica(
    r: mrv1alpha1.ModelReplica,
    placement: mrbv1alpha1.Placement | None,
    classes: dict[str, mpcv1alpha1.Spec],
    invalid_classes: set[str],
    policy: Policy,
    compiled: dict[matching.Signature, list[matching.CompiledEngine] | None],
) -> _Replica:
    """The plan's view of a replica, placed where its binding says.

    Its priority is the value of its class. A placed replica whose class
    doesn't exist keeps the value of the class its placement records. A
    replica with no class has priority 0, and may preempt. Replicas whose
    engines are the same share the engines compiled, as the replicas of one
    deployment do.
    """
    labels = (r.metadata.labels if r.metadata else None) or {}
    signature = matching.signature(r.spec.engines)
    if signature not in compiled:
        compiled[signature] = matching.compile_engines(r.spec.engines)
    selector = r.spec.clusterSelector.matchLabels if r.spec.clusterSelector else None
    tolerations = tuple(t.model_dump_json() for t in r.spec.tolerations or [])
    wanted = r.spec.priorityClassName
    recorded = placement.priorityClassName if placement else None
    cls = classes.get(wanted) if wanted is not None else None
    if wanted is None:
        priority = 0
    elif cls is not None:
        priority = cls.value
    else:
        priority = classes[recorded].value if recorded in classes else 0
    unplaceable = None
    if compiled[signature] is None:
        unplaceable = mrbv1alpha1.Waiting(reason="ReplicaInvalid")
    elif wanted in invalid_classes:
        unplaceable = mrbv1alpha1.Waiting(reason="PriorityClassInvalid")
    elif wanted is not None and cls is None:
        unplaceable = mrbv1alpha1.Waiting(reason="PriorityClassNotFound")
    return _Replica(
        model=r,
        namespace=metadata.namespace(r.metadata),
        name=metadata.name(r.metadata),
        deployment=(metadata.namespace(r.metadata), labels.get(_LABEL_DEPLOYMENT, "")),
        priority=priority,
        preempts=cls is None or cls.preemptionPolicy != _PREEMPTION_POLICY_NEVER,
        unplaceable=unplaceable,
        engines=compiled[signature],
        constraints=(signature, tuple(sorted((selector or {}).items())), tolerations, r.spec.modelCacheRef is not None),
        selected=metadata.namespace(r.metadata) in policy.namespaces,
        placement=placement,
    )


def _order(r: _Replica) -> tuple[int, datetime.datetime, str, str]:
    """Where a replica comes in the plan: highest priority, then oldest, then by namespace and name."""
    created = r.model.metadata.creationTimestamp if r.model.metadata else None
    return (-r.priority, created.root if created is not None else _UNKNOWN_CREATION, r.namespace, r.name)


def _engines(r: _Replica) -> list[matching.CompiledEngine]:
    """A replica's compiled engines. Only a replica that could run somewhere is placed."""
    if r.engines is None:
        raise ValueError(f"ModelReplica {r.namespace}/{r.name} has a selector that doesn't compile")
    return r.engines


def _status(r: _Replica, scheduled: datetime.datetime) -> mrv1alpha1.Status | None:
    """A replica's status, if it's about the replica's placement at scheduled.

    A replica relays the time it was placed into its status with what the
    cluster agent reports, so a report about an earlier placement says so.
    """
    s = r.model.status
    if s is None or s.scheduledTime != scheduled:
        return None
    return s


def _reports(r: _Replica, scheduled: datetime.datetime) -> list[mrv1alpha1.Pool]:
    """The pools the cluster agent reports a replica placed at scheduled has devices on."""
    s = _status(r, scheduled)
    return (s.pools if s else None) or []


def _pods_scheduled(r: _Replica, scheduled: datetime.datetime) -> mrv1alpha1.Condition | None:
    """The ModelPodsScheduled condition of a replica placed at scheduled."""
    s = _status(r, scheduled)
    return next((c for c in (s.conditions if s else None) or [] if c.type == _CONDITION_MODEL_PODS_SCHEDULED), None)


def _bound(r: _Replica, scheduled: datetime.datetime) -> bool:
    """Whether the cluster agent reports that every one of the replica's pods has bound."""
    c = _pods_scheduled(r, scheduled)
    return c is not None and c.status == "True"


def _timeout_deadline(
    r: _Replica,
    cluster: icv1alpha1.InferenceCluster,
    pools: set[str],
    scheduled: datetime.datetime,
    timeout_start: datetime.datetime | None,
    timeout: datetime.timedelta,
) -> datetime.datetime | None:
    """When a replica placed on pools at scheduled goes back to waiting unless its pods have all bound, or None.

    It acts only on what the cluster agent reports, so a replica on pools it
    doesn't report on stays where it is. The clock starts at the latest of the
    placement, its timeout_start if it preempted, and the last change to the
    replica's ModelPodsScheduled condition, so it restarts when a pod loses
    its node.
    """
    if not any(p.name in pools and p.observedNodes is not None for p in matching.schedulable_pools(cluster)):
        return None
    if _bound(r, scheduled):
        return None
    c = _pods_scheduled(r, scheduled)
    starts = [scheduled]
    if timeout_start is not None:
        starts.append(timeout_start)
    if c is not None:
        starts.append(c.lastTransitionTime)
    return max(starts) + timeout


def _deleting(r: _Replica) -> bool:
    """Whether a replica is being deleted, so isn't worth placing."""
    return r.model.metadata is not None and r.model.metadata.deletionTimestamp is not None


def _settled(k: _Kept, pool: icv1alpha1.SchedulablePool) -> bool:
    """Whether a pool's histogram accounts for the devices a kept replica's pods hold on it.

    The cluster agent records when it first saw each claim allocated. It
    observes a pool from a view of the cluster that includes every claim it saw
    allocated no later than the time it publishes for the pool. So once all of a
    replica's pods have bound, the pool's histogram accounts for their devices
    if the replica's time for the pool is no later than the pool's. A replica
    with no time for the pool hasn't been seen holding devices on it, and a
    pool the agent doesn't report on has no time.
    """
    published = pool.lastAllocationTime
    if published is None or not _bound(k.replica, k.scheduled):
        return False
    return any(p.name == pool.name and p.lastAllocationTime <= published for p in _reports(k.replica, k.scheduled))
