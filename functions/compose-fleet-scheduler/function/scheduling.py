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
composed last pass, the clusters its status says replicas avoid, and the value
of every ModelPriorityClass. The plan is a pure function of what it's given,
including the time. It decides each replica's binding, if it has one, and its
entry in the scheduler's status.unsettled, if its placement isn't settled. See
design/fleet-scheduling.md.

A ModelReplica carries everything the plan needs to place it: its priority
class, the clusters it may run on, its tolerations, and each member's
nodeSelector. Its binding says where it runs, and records the plan's decisions
about the placement: the victims it preempts and the room it holds while its
pods wait to bind, or why and until when it drains. The binding's UID
identifies the placement, and its creationTimestamp dates it.

Crossplane applies a pass's bindings one at a time, in no set order, and may
stop partway, and it reads them back from a cache that can lag the last pass's
writes. So each pass derives every decision again from what it reads, and
every remembered value but one from facts that don't change, such as when a
binding was created. The exception is the end of a ClusterUnsuitable or
NotSelected drain, the drain period after the pass that first decided on it,
which only the binding records. A pass that reads a binding as it was before
the last pass wrote it decides the same, except that it can extend such a
drain by a pass, and any subset of a pass's writes leaves a state the next
pass reads correctly. The scheduler's status only explains, and hints at the
clusters replicas avoid, so losing it costs at most a retry.

The plan takes replicas highest priority first, then oldest first, then by
namespace and name. A replica with no creation time comes after every other
replica of its priority. The plan first decides what each placed replica does,
in that order:

1. It goes back to waiting at once when its cluster no longer exists.
2. It goes back to waiting, and avoids that cluster for another timeout, when
   the cluster agent reports its pods haven't all bound within the
   scheduler's placement timeout of its binding's creation and the replica
   doesn't report serving. It isn't serving, so it doesn't drain. A replica
   that reports serving stays, but from then on the plan takes it as the agent
   reports it, keeping no room for its pods that haven't bound, and it stops
   preempting. A preemptor can't bind until its victims have drained, so its
   timeout starts when their drain ends.
3. It drains, then goes back to waiting, when its cluster no longer suits it:
   the cluster no longer matches its selector, the scheduler's selector or its
   need for cache storage, carries a NoExecute taint it doesn't tolerate, or
   has no pool that satisfies one of its members. When the pools its binding
   pins it to no longer satisfy it but others of the cluster's pools could, as
   when its template changes, it's placed again at once without draining, and
   keeps its binding if placed on the same cluster.
4. It drains, then loses its binding, when the scheduler no longer selects its
   namespace.
5. It drains, then goes back to waiting, while a preemptor's binding names it
   as a victim and that preemptor still waits for its pods to bind.
6. Otherwise it stays where it is. A preemptor whose pods have all bound,
   that serves past its timeout, or that's being deleted, stops preempting,
   and its victims keep any placements they still have.

A draining replica keeps its binding until the drain ends, while its
deployment withdraws its endpoint. A preempted replica's drain ends the drain
period after its preemptor's binding was created, and any other drain the
drain period after the pass that first decided on it. A replica that loses its
binding waits for at least one pass, because a new placement is a new binding,
which Crossplane can only create once the old one is gone. While that binding
is being deleted, a replica that would fit waits with the reason Unbinding,
keeping the room it would take, and one that wouldn't waits for the reason it
doesn't. Once the binding has taken longer to go than a placement has to bind,
the replica waits, Unbinding, and keeps no room.

The plan then places each waiting replica in turn, against a ledger of each
pool's free capacity (see capacity). The ledger starts from what each cluster
publishes, less the pods of the replicas the plan keeps that the published
capacity doesn't account for yet, and the room their holds keep. A replica goes
to the Ready cluster it fits that hosts the fewest of its deployment's
replicas, then the first by name. When it fits nowhere, it may preempt strictly
lower-priority replicas on one cluster (see _Pass.preempt), unless its class's
preemptionPolicy is Never. When it can't, it waits, and so do the rest of its
deployment's waiting replicas, which ask for the same thing. A replica being
deleted isn't placed, and one that would wait loses its binding instead.

Preemption takes two passes. The pass that preempts creates the preemptor's
binding, naming its victims' bindings, and leaves the victims' bindings alone.
The next pass drains each victim a preemptor's binding names. So a victim
drains only once its preemptor's binding exists.

A replica is a set of engines placed together on one cluster, each on one pool
(see matching). The plan predicts and each cluster's scheduler decides. It
can't know which node each pod will bind to, so it guesses, and a wrong guess
leaves pods Pending until the placement times out and the replica moves on.
"""

import dataclasses
import datetime
import itertools
import typing

from models.ai.modelplane.fleetscheduler import v1alpha1 as fsv1alpha1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelpriorityclass import v1alpha1 as mpcv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1

from function import capacity, matching, metadata

# Written by compose-model-deployment on every ModelReplica it composes.
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"

_PREEMPTION_POLICY_NEVER = "Never"

# The condition compose-model-replica sets True once every one of a replica's
# pods has bound, where the cluster agent reports on them.
_CONDITION_MODEL_PODS_SCHEDULED = "ModelPodsScheduled"
# The condition compose-model-replica sets True while a replica serves, which
# needs one ready copy of each of its engines, not every pod.
_CONDITION_MODEL_SERVING = "ModelServing"

# Later than any creation time, for a replica whose creation time is unknown.
_UNKNOWN_CREATION = datetime.datetime.max.replace(tzinfo=datetime.UTC)

# A replica's namespace and name.
_Key = tuple[str, str]

# Why a placed replica drains, as its binding records it.
_DrainReason = typing.Literal["Preempted", "ClusterUnsuitable", "NotSelected"]

# Why a replica's placement isn't settled, as an entry in status.unsettled
# gives it.
_Reason = typing.Literal[
    "NoMatchingCluster",
    "InsufficientCapacity",
    "Queued",
    "PriorityClassNotFound",
    "ReplicaInvalid",
    "Unbinding",
    "Preempting",
    "Preempted",
    "ClusterUnsuitable",
    "NotSelected",
]


@dataclasses.dataclass
class Limits:
    """How much a binding's preemption can record."""

    # Its victims, and the nodes of one pool its room is on.
    victims: int
    hold_nodes: int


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
    # How much a binding's preemption can record.
    limits: Limits


@dataclasses.dataclass
class Composed:
    """What the scheduler composed and recorded as of its last pass."""

    # Its bindings, other than those being deleted.
    bindings: list[mrbv1alpha1.ModelReplicaBinding]
    # When each binding being deleted began being deleted, by its replica's
    # namespace and name. The plan reads nothing else of them.
    deleting: dict[_Key, datetime.datetime]
    # The cluster its status says each replica avoids, and until when, by the
    # replica's namespace and name.
    avoid: dict[_Key, fsv1alpha1.AvoidCluster]


@dataclasses.dataclass
class Decision:
    """What the plan decides for one replica."""

    namespace: str
    name: str
    # The spec of the replica's ModelReplicaBinding, or None if it has none.
    binding: mrbv1alpha1.Spec | None
    # The replica's entry in the scheduler's status.unsettled, or None if its
    # placement is settled.
    unsettled: fsv1alpha1.UnsettledItem | None
    # When the plan must next run for this replica, even if nothing else
    # changes, or None if never. It may have passed, when the next pass must
    # follow up on this one's decision.
    deadline: datetime.datetime | None


@dataclasses.dataclass
class _Binding:
    """A binding the scheduler composed, as the plan reads it."""

    spec: mrbv1alpha1.Spec
    # Identifies the placement.
    uid: str
    # When the placement was made.
    created: datetime.datetime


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
    unplaceable: _Reason | None
    # None when one of its selectors doesn't compile, so it can run nowhere.
    engines: list[matching.CompiledEngine] | None
    # Whether the scheduler selects the replica's namespace.
    selected: bool
    # Its binding, as the last pass left it, or None.
    binding: _Binding | None
    # When its binding began being deleted, or now if its binding predates
    # it, so is going but isn't being deleted yet. None if neither. Until
    # that binding's gone the replica can't have another.
    unbinding: datetime.datetime | None
    # The cluster it isn't placed on, and until when, because a placement
    # there timed out, or None.
    avoid: fsv1alpha1.AvoidCluster | None


@dataclasses.dataclass
class _Kept:
    """A placed replica the plan keeps on its cluster, for now."""

    replica: _Replica
    cluster: str
    # The UID of its binding, or None for a placement this pass makes.
    uid: str | None
    # When it was placed.
    created: datetime.datetime
    priority_class_name: str | None
    engines: list[matching.Engine]
    # The victims it preempts and the room it keeps on their nodes, while its
    # pods wait to bind, or None.
    preemption: mrbv1alpha1.Preemption | None
    # Why and until when it drains, or None.
    drain: mrbv1alpha1.Drain | None
    # Whether a preemption this pass took it as a victim. Its binding stays as
    # it is until the next pass drains it.
    taken: bool
    # Whether it serves short of pods the plan no longer waits for: it reports
    # serving, but its pods hadn't all bound by its placement timeout. The
    # plan takes it as the agent reports it, as it does one whose pods have
    # all bound.
    serving_short: bool
    deadline: datetime.datetime | None

    def leaving(self) -> bool:
        """Whether the replica is leaving its cluster, so its room is going."""
        return self.drain is not None or self.taken

    def entry(self) -> fsv1alpha1.UnsettledItem | None:
        """The replica's entry in status.unsettled, or None if it's settled."""
        if self.drain is not None:
            reason: _Reason = self.drain.reason
        elif self.preemption is not None:
            reason = "Preempting"
        else:
            return None
        return fsv1alpha1.UnsettledItem(namespace=self.replica.namespace, name=self.replica.name, reason=reason)

    def decision(self) -> Decision:
        """The plan's decision for the replica: its placement, and why it's unsettled if it is."""
        return Decision(
            namespace=self.replica.namespace,
            name=self.replica.name,
            binding=mrbv1alpha1.Spec(
                clusterName=self.cluster,
                priorityClassName=self.priority_class_name,
                engines=[
                    mrbv1alpha1.Engine(
                        name=e.name,
                        nodePoolName=e.pool,
                        members=[
                            mrbv1alpha1.Member(
                                role=m.role,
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
                preemption=self.preemption,
                drain=self.drain,
            ),
            unsettled=self.entry(),
            deadline=self.deadline,
        )


# A replica waiting to be placed, and the cluster it's leaving, if it is.
_Waiting = tuple[_Replica, str | None]


def plan(
    clusters: list[icv1alpha1.InferenceCluster],
    replicas: list[mrv1alpha1.ModelReplica],
    composed: Composed,
    classes: dict[str, mpcv1alpha1.Spec],
    policy: Policy,
    now: datetime.datetime,
) -> list[Decision]:
    """Plan where the replicas a scheduler selects run, as of now.

    clusters is every cluster, and replicas every replica, whether or not the
    scheduler selects it. composed is what the scheduler composed and recorded
    last pass. A replica whose binding is being deleted waits until it's gone.
    classes are the ModelPriorityClasses, by name.

    Returns a Decision, in plan order, for every replica that keeps a binding
    or waits: every replica in a namespace the scheduler selects, and every
    other one that's draining. A binding whose replica gets no Decision, or a
    Decision with no binding, goes.
    """
    selected = [c for c in clusters if metadata.matches(policy.cluster_labels, c.metadata)]
    placed = {(metadata.namespace(b.metadata), metadata.name(b.metadata)): _binding(b) for b in composed.bindings}
    avoid = {key: a for key, a in composed.avoid.items() if now < a.until}
    rs = sorted(
        (
            _replica(
                r,
                placed.get(key),
                unbinding=composed.deleting.get(key),
                avoid=avoid.get(key),
                classes=classes,
                policy=policy,
                now=now,
            )
            for r in replicas
            if (key := (metadata.namespace(r.metadata), metadata.name(r.metadata)))[0] in policy.namespaces
            or key in placed
        ),
        key=_order,
    )

    kept, queue = _keep(
        rs,
        {metadata.name(c.metadata): c for c in clusters},
        {metadata.name(c.metadata) for c in selected},
        policy,
        now,
    )
    p = _Pass(selected, kept, policy, now)
    decisions = {(r.namespace, r.name): p.place(r, leaving) for r, leaving in queue}
    decisions.update({(k.replica.namespace, k.replica.name): k.decision() for k in kept})
    return [decisions[key] for r in rs if (key := (r.namespace, r.name)) in decisions]


def _waiting(
    namespace: str,
    name: str,
    reason: _Reason,
    *,
    avoid: fsv1alpha1.AvoidCluster | None,
    deadline: datetime.datetime | None,
) -> Decision:
    """A decision that a replica waits, why, and the cluster it avoids, if it avoids one."""
    return Decision(
        namespace=namespace,
        name=name,
        binding=None,
        unsettled=fsv1alpha1.UnsettledItem(namespace=namespace, name=name, reason=reason, avoidCluster=avoid),
        deadline=deadline,
    )


def _keep(
    rs: list[_Replica],
    clusters: dict[str, icv1alpha1.InferenceCluster],
    selected: set[str],
    policy: Policy,
    now: datetime.datetime,
) -> tuple[list[_Kept], list[_Waiting]]:
    """Decide what each placed replica does: which the plan keeps, and which go back to waiting.

    selected names the clusters the scheduler selects. Returns the replicas it
    keeps, and every replica that waits, each in plan order, with the cluster
    it's leaving if it's leaving one. A replica in a namespace the scheduler
    doesn't select never waits: it loses its binding instead, as does a
    replica being deleted.

    A drain that's over ends only once the pass reads it from the binding, so
    a binding records its drain for at least a pass before it goes, even when
    the drain is first recorded after it was due to end.
    """
    kept: dict[_Key, _Kept] = {}
    leaving: dict[_Key, str | None] = {}
    for r in rs:
        key = (r.namespace, r.name)
        b = r.binding
        cluster = clusters.get(b.spec.clusterName) if b is not None else None
        if b is None or cluster is None:
            leaving[key] = None
            continue
        # A preemptor's pods can't bind until its victims drain, so its
        # timeout starts then. Starting it at the placement would let a
        # timeout shorter than the drain return it to waiting, release the
        # victims, and preempt them again the next pass, forever.
        timeout_start = b.created + policy.drain if b.spec.preemption is not None else b.created
        timeout = _timeout_deadline(
            r, cluster, {e.nodePoolName for e in b.spec.engines}, b.uid, timeout_start, policy.timeout
        )
        timed_out = timeout is not None and now >= timeout
        # The timeout is for a placement that never got going, so a replica
        # that serves stays, though some of its pods haven't bound, as when one
        # of an engine's copies loses its node.
        serving_short = timed_out and _serving(r, b.uid)
        if timed_out and not serving_short:
            leaving[key] = b.spec.clusterName
            r.avoid = fsv1alpha1.AvoidCluster(name=b.spec.clusterName, until=now + policy.timeout)
            continue

        suits = b.spec.clusterName in selected and matching.suits(r.model.spec, cluster)
        engines = _pinned_engines(r, b, cluster) if suits else None
        if r.selected and suits and engines is None and matching.could_host(r.engines, cluster):
            if b.spec.drain is None:
                # Its template changed, or its pool went, but another of the
                # cluster's pools could run it. Its pods are restarting
                # anyway, so it doesn't drain, and keeps its binding if placed
                # here again.
                leaving[key] = None
                continue
            # A preempted replica finishes draining where its binding pins it,
            # since it's leaving anyway. Placed again on another pool, it
            # would stop draining while its preemptor still names it.
            engines = matching.placed_engines(r.model.spec, b.spec)
        reason: _DrainReason | None = None
        if not r.selected:
            reason = "NotSelected"
        elif engines is None:
            reason = "ClusterUnsuitable"
        drain = None
        if reason is not None:
            # The drain ends the drain period after the pass that first decided
            # on it, which the binding records while it drains for the reason.
            observed = b.spec.drain
            until = observed.until if observed is not None and observed.reason == reason else now + policy.drain
            drain = mrbv1alpha1.Drain(reason=reason, until=until)
        kept[key] = _Kept(
            replica=r,
            cluster=b.spec.clusterName,
            uid=b.uid,
            created=b.created,
            priority_class_name=b.spec.priorityClassName,
            engines=engines if engines is not None else matching.placed_engines(r.model.spec, b.spec),
            preemption=(
                b.spec.preemption
                if drain is None and not _bound(r, b.uid) and not serving_short and not _deleting(r)
                else None
            ),
            drain=drain,
            taken=False,
            serving_short=serving_short,
            deadline=None if serving_short else timeout,
        )

    # A victim drains until the drain period after the earliest preemptor that
    # still names it was placed, whatever its binding records, since a stale
    # read can return a drain an earlier preemption left. One no preemptor
    # names any more stops draining and keeps its placement.
    named = _named(kept)
    # The replicas whose bindings already record a drain, so whose endpoints
    # are withdrawn.
    withdrawn = {(r.namespace, r.name) for r in rs if r.binding is not None and r.binding.spec.drain is not None}
    for key, k in list(kept.items()):
        preempted = named.get(k.uid) if k.uid is not None else None
        if k.drain is None and preempted is not None:
            k.drain = mrbv1alpha1.Drain(reason="Preempted", until=preempted + policy.drain)
            k.preemption = None
        if k.drain is None:
            continue
        if key in withdrawn and now >= k.drain.until:
            del kept[key]
            leaving[key] = k.cluster
            continue
        k.deadline = min(k.drain.until, k.deadline) if k.deadline is not None else k.drain.until

    queue = [
        (r, leaving[(r.namespace, r.name)])
        for r in rs
        if r.selected and (r.namespace, r.name) in leaving and not _deleting(r)
    ]
    return [kept[(r.namespace, r.name)] for r in rs if (r.namespace, r.name) in kept], queue


def _pinned_engines(r: _Replica, b: _Binding, cluster: icv1alpha1.InferenceCluster) -> list[matching.Engine] | None:
    """A placed replica's engines on the pools its binding pins them to, or None if those pools no longer suit it.

    A pool that's gone suits nothing. The plan can't tell whether a
    nodeSelector that doesn't compile still suits the pools that remain, so a
    replica with one stays as its binding places it while they exist.
    """
    if r.engines is None:
        pools = {p.name for p in matching.schedulable_pools(cluster)}
        if any(e.nodePoolName not in pools for e in b.spec.engines):
            return None
        return matching.placed_engines(r.model.spec, b.spec)
    return matching.retained_engines(r.engines, b.spec, cluster)


def _named(kept: dict[_Key, _Kept]) -> dict[str, datetime.datetime]:
    """The bindings a preemptor names as victims, by UID, with when the earliest of those preemptors was placed.

    A kept replica preempts while its binding records a preemption, until its
    pods have all bound, it leaves its cluster or it's being deleted, or until
    a preemptor names it in turn.
    """
    # The preemptors that name each binding, by its UID, as the kept replica's
    # namespace and name, and when it was placed.
    namers: dict[str, list[tuple[_Key, datetime.datetime]]] = {}
    for key, k in kept.items():
        for v in k.preemption.victims if k.preemption is not None else []:
            namers.setdefault(v.bindingUID, []).append((key, k.created))

    # Whether each kept preemptor still preempts, once decided.
    preempting: dict[_Key, bool] = {}

    def earliest_preemptor(uid: str | None) -> datetime.datetime | None:
        """When the earliest preemptor that still names the binding with uid was placed, or None."""
        return min((created for p, created in namers.get(uid or "", []) if still_preempts(p)), default=None)

    def still_preempts(p: _Key) -> bool:
        """Whether the kept preemptor p still preempts: whether no preemptor that still preempts names it."""
        if p not in preempting:
            # A victim is placed before its preemptor, so a chain of
            # preemptors can't name one another in a cycle. If one did, this
            # breaks it.
            preempting[p] = False
            preempting[p] = earliest_preemptor(kept[p].uid) is None
        return preempting[p]

    return {uid: t for uid in namers if (t := earliest_preemptor(uid)) is not None}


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
        # name, which doesn't change during the pass (see on_nodes_of).
        self.on_nodes = {(k.replica.namespace, k.replica.name): self.on_nodes_of(k) for k in kept}
        # The kept replicas each preemptor's binding names as its victims, by
        # the preemptor's namespace and name.
        by_uid = {k.uid: k for k in kept if k.uid is not None}
        self.victims_of: dict[_Key, list[_Kept]] = {
            (k.replica.namespace, k.replica.name): [
                v for victim in k.preemption.victims if (v := by_uid.get(victim.bindingUID)) is not None
            ]
            for k in kept
            if k.preemption is not None
        }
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
            if not k.leaving():
                key = (k.replica.deployment, k.cluster)
                self.load[key] = self.load.get(key, 0) + 1
        # Why each deployment's replicas wait, once one of them can't be placed.
        self.hopeless: dict[tuple[str, str], _Reason] = {}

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
            for p in _reports(k.replica, k.uid):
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
        for p in _reports(k.replica, k.uid):
            pool = self.published.get((k.cluster, p.name))
            if pool is not None and _settled(k, pool):
                out.extend((p.name, n.name, n.devices) for n in p.nodes or [])
        return out

    def charge(self, k: _Kept) -> list[tuple[str, capacity.Move]]:
        """Charge a kept replica's pods and holds to the ledger, and return the moves charging them made.

        A pool the agent reports on counts the devices of bound pods as taken,
        so it's charged only a replica's pods that its histogram doesn't account
        for yet (see _settled). A replica serving short of pods is charged
        nothing on a pool that accounts for what it holds there, which keeps no
        room for its pods there that haven't bound. Pods are charged one copy of
        each engine at a time, smallest engine first, on the pool they're pinned
        to. Pods that don't fit charge nothing: they're Pending.

        A preemptor's pods that don't fit are waiting for its victims to go, so
        its holds keep room for them on the nodes they name, less what the
        victims and its own pods have there already, which the histogram
        counts. Its pods that fit elsewhere will bind there instead.
        """
        pools = self.pools[k.cluster]
        pods: list[tuple[str, capacity.Claim]] = []
        for engine in sorted(k.engines, key=matching.largest_claim):
            published = self.published.get((k.cluster, engine.pool))
            if published is None or _settled(k, published):
                continue
            claims = [matching.claim(m.requests) for m in engine.members for _ in range(m.pods)]
            for _ in range(engine.copies):
                pods.extend((engine.pool, c) for c in sorted(claims, key=lambda c: sum(c.values())))

        moves: list[tuple[str, capacity.Move]] = []
        pending: list[tuple[str, capacity.Claim]] = []
        for pool_name, claim in pods:
            placed = pools[pool_name].place([claim])
            if placed is None:
                pending.append((pool_name, claim))
            moves.extend((pool_name, m) for m in placed or [])
        holds = (k.preemption.holds if k.preemption is not None else None) or []
        for (pool_name, node), devices in _held_for(pending, holds).items():
            there = self.held_already(k, pool_name, node)
            need = {c: d - there.get(c, 0) for c, d in devices.items() if d > there.get(c, 0)}
            if need and (m := pools[pool_name].hold(node, need)) is not None:
                moves.append((pool_name, m))
        return moves

    def held_already(self, k: _Kept, pool: str, node: str) -> capacity.Claim:
        """The devices on a node a preemptor's victims and its own pods have, which its hold needn't keep."""
        there: capacity.Claim = {}
        reported = [(p.name, n.name, n.devices) for p in _reports(k.replica, k.uid) for n in p.nodes or []]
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

        A replica isn't placed on a cluster it's leaving, or one it avoids. One
        that still has a binding, or whose binding is being deleted, doesn't
        preempt, since a preemptor needs a binding of its own. Once any other
        replica can't be placed, the rest of its deployment's replicas wait for
        the same reason: they ask for the same thing, and nothing later in the
        pass gives them more room.

        A replica whose binding has taken longer to delete than a placement
        has to bind keeps no room, since the binding may be stuck.
        """
        if r.unplaceable is not None:
            return self.waiting(r, r.unplaceable)
        if r.unbinding is not None and self.now >= r.unbinding + self.policy.timeout:
            return self.waiting(r, "Unbinding")
        if r.deployment in self.hopeless:
            return self.waiting(r, self.hopeless[r.deployment])
        eligible = [c for c in self.clusters if matching.could_run(r.model.spec, r.engines, c)]
        if not eligible:
            self.hopeless[r.deployment] = "NoMatchingCluster"
            return self.waiting(r, "NoMatchingCluster")
        avoid = {leaving, r.avoid.name if r.avoid is not None else None}
        candidates = [c for c in eligible if metadata.name(c.metadata) not in avoid]

        unbound = r.binding is None and r.unbinding is None
        decision = self.fit(r, candidates) or (self.preempt(r, candidates) if r.preempts and unbound else None)
        if decision is not None:
            return decision

        queued = any(matching.place_engines(c, _engines(r), self.base[metadata.name(c.metadata)]) for c in candidates)
        reason: _Reason = "Queued" if queued else "InsufficientCapacity"
        # The rest of a leaving replica's deployment could go where it's
        # leaving, or where this one avoids, and could preempt.
        if unbound and r.avoid is None:
            self.hopeless[r.deployment] = reason
        return self.waiting(r, reason)

    def waiting(self, r: _Replica, reason: _Reason) -> Decision:
        """A decision that a replica waits, and why.

        The pass must run again when the replica may use the cluster it
        avoids, and when it gives up the room its binding being deleted keeps.
        """
        deadlines = [r.avoid.until] if r.avoid is not None else []
        if r.unbinding is not None and self.now < r.unbinding + self.policy.timeout:
            deadlines.append(r.unbinding + self.policy.timeout)
        return _waiting(r.namespace, r.name, reason, avoid=r.avoid, deadline=min(deadlines, default=None))

    def fit(self, r: _Replica, clusters: list[icv1alpha1.InferenceCluster]) -> Decision | None:
        """Place a replica where it fits, on the cluster with fewest of its deployment's replicas, then by name.

        A replica that still has a binding tries its binding's cluster first,
        where it keeps the binding. A placement on another cluster is a new
        binding, which Crossplane can't create until the old one is gone, so
        the replica waits, Unbinding, keeping the room it takes from the
        replicas after it. A replica whose binding is being deleted waits the
        same way.
        """

        def rank(c: icv1alpha1.InferenceCluster) -> tuple[bool, int, str]:
            name = metadata.name(c.metadata)
            moves = r.binding is not None and r.binding.spec.clusterName != name
            return moves, self.load.get((r.deployment, name), 0), name

        for c in sorted(clusters, key=rank):
            name = metadata.name(c.metadata)
            placed = matching.place_engines(c, _engines(r), self.pools[name])
            if placed is None:
                continue
            engines, self.pools[name] = placed
            k = self.new_kept(r, c, engines, preemption=None)
            if r.unbinding is not None or (r.binding is not None and r.binding.spec.clusterName != name):
                return self.waiting(r, "Unbinding")
            return k.decision()
        return None

    def preempt(self, r: _Replica, clusters: list[icv1alpha1.InferenceCluster]) -> Decision | None:
        """Place a replica by preempting strictly lower-priority replicas on one cluster.

        Among clusters it prefers the one whose victims have the lowest
        priority, then the fewest victims, then the cluster name. The replica's
        binding names its victims, which drain from the next pass, and the
        room it needs on their nodes, which it holds until its pods have all
        bound: the devices it takes on nodes the ledger knows by name. It
        needs no hold elsewhere, because where the ledger doesn't know a
        victim's nodes it charges the victim's pods after the replica's.

        A preemption that needs more victims or hold nodes than a binding can
        record isn't made, and the replica tries the next cluster.
        """
        options = [
            (c, vs)
            for c in clusters
            if (vs := self.victims_on(r, c)) is not None and len(vs) <= self.policy.limits.victims
        ]

        def rank(option: tuple[icv1alpha1.InferenceCluster, list[_Kept]]) -> tuple[int, int, str]:
            c, vs = option
            return max(v.replica.priority for v in vs), len(vs), metadata.name(c.metadata)

        for c, vs in sorted(options, key=rank):
            k = self.record(r, c, vs)
            if k is not None:
                return k.decision()
        return None

    def record(self, r: _Replica, c: icv1alpha1.InferenceCluster, vs: list[_Kept]) -> _Kept | None:
        """Preempt vs on cluster c to place r, if its binding can record the room it holds, and return r as kept."""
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
            if len(nodes) > self.policy.limits.hold_nodes:
                return None
            if nodes:
                holds.append(mrbv1alpha1.Hold(pool=pool, nodes=nodes))

        for v in vs:
            v.taken = True
            self.load[(v.replica.deployment, name)] -= 1
        self.victims_of[(r.namespace, r.name)] = list(vs)
        preemption = mrbv1alpha1.Preemption(
            victims=[
                mrbv1alpha1.Victim(namespace=v.replica.namespace, name=v.replica.name, bindingUID=_uid(v))
                for v in sorted(vs, key=lambda v: (v.replica.namespace, v.replica.name))
            ],
            holds=holds or None,
        )
        k = self.new_kept(r, c, engines, preemption=preemption)
        # The victims' devices stay charged to them while they drain, so the
        # preemptor's pods are charged only what room it takes while they do.
        self.charge(k)
        return k

    def new_kept(
        self,
        r: _Replica,
        cluster: icv1alpha1.InferenceCluster,
        engines: list[matching.Engine],
        *,
        preemption: mrbv1alpha1.Preemption | None,
    ) -> _Kept:
        """A replica just placed on a cluster, counted toward its deployment's spread.

        A replica placed again on the cluster its binding names, on other
        pools, keeps its binding, and with it the placement's time and priority
        class, so its objects there are updated rather than replaced. The next
        pass drains the victims a preemptor's binding names, so it should run
        as soon as it can.
        """
        name = metadata.name(cluster.metadata)
        self.load[(r.deployment, name)] = self.load.get((r.deployment, name), 0) + 1
        uid, created, priority_class_name = None, self.now, r.model.spec.priorityClassName
        if r.binding is not None and r.binding.spec.clusterName == name:
            uid, created, priority_class_name = r.binding.uid, r.binding.created, r.binding.spec.priorityClassName
        if preemption is not None:
            deadline = self.now
        else:
            deadline = _timeout_deadline(r, cluster, {e.pool for e in engines}, uid, created, self.policy.timeout)
        return _Kept(
            replica=r,
            cluster=name,
            uid=uid,
            created=created,
            priority_class_name=priority_class_name,
            engines=engines,
            preemption=preemption,
            drain=None,
            taken=False,
            serving_short=False,
            deadline=deadline,
        )

    def victims_on(self, r: _Replica, cluster: icv1alpha1.InferenceCluster) -> list[_Kept] | None:
        """The lower-priority replicas a replica would preempt to fit on a cluster.

        It takes candidates lowest priority first, then most recently placed,
        until the replica fits. It then spares any it can and still fit, most
        valuable first. A replica that's already leaving isn't a candidate,
        nor is one that frees nothing on a pool the replica could use.
        """
        name = metadata.name(cluster.metadata)
        usable = matching.usable_pools(_engines(r), cluster)
        candidates = [
            k
            for k in itertools.takewhile(lambda k: k.replica.priority < r.priority, self.kept.get(name, []))
            if not k.leaving() and self.frees(k) & usable
        ]

        def fits(vs: list[_Kept]) -> bool:
            return matching.place_engines(cluster, _engines(r), self.credit(name, vs)) is not None

        # Rule out at once a cluster the replica wouldn't fit even with every
        # candidate freed.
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
        has on nodes the ledger knows by name (see on_nodes_of).
        """
        trial = {p: pool.copy() for p, pool in self.pools[cluster].items()}
        # Latest charged first, so each move is undone from where it left its
        # node.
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
    room = {(h.pool, n.name): dict(n.devices) for h in holds for n in h.nodes}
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


def _uid(k: _Kept) -> str:
    """The UID of a kept replica's binding.

    Only a placement this pass makes has none, and a pass never preempts one,
    but the type can't say so.
    """
    if k.uid is None:
        raise ValueError(f"ModelReplica {k.replica.namespace}/{k.replica.name} has no binding to preempt")
    return k.uid


def _preemption_order(k: _Kept) -> tuple[int, float, str, str]:
    """Where a kept replica comes among preemption's candidates: lowest priority, then most recently placed."""
    return (k.replica.priority, -k.created.timestamp(), k.replica.namespace, k.replica.name)


def _binding(b: mrbv1alpha1.ModelReplicaBinding) -> _Binding:
    """The plan's view of a binding, which the API server always gives a UID and creation time."""
    if b.metadata is None or b.metadata.uid is None or b.metadata.creationTimestamp is None:
        raise ValueError(f"ModelReplicaBinding {metadata.name(b.metadata)} has no UID or creationTimestamp")
    return _Binding(spec=b.spec, uid=b.metadata.uid, created=b.metadata.creationTimestamp.root)


def _replica(
    r: mrv1alpha1.ModelReplica,
    binding: _Binding | None,
    *,
    unbinding: datetime.datetime | None,
    avoid: fsv1alpha1.AvoidCluster | None,
    classes: dict[str, mpcv1alpha1.Spec],
    policy: Policy,
    now: datetime.datetime,
) -> _Replica:
    """The plan's view of a replica, placed where its binding says.

    A binding can't predate the replica it places, so one created before the
    replica placed an earlier replica of the same name, as when a deployment
    scales down and back up before a pass sees the old replica go. That
    binding goes, as one whose replica is gone does, and the replica waits for
    it to go, as for a binding being deleted.

    Its priority is the value of its class. A placed replica whose class
    doesn't exist keeps the value of the class its binding records. A replica
    with no class has priority 0, and may preempt.
    """
    labels = (r.metadata.labels if r.metadata else None) or {}
    created = r.metadata.creationTimestamp if r.metadata else None
    if binding is not None and created is not None and binding.created < created.root:
        binding, unbinding = None, now
    engines = matching.compile_engines(r.spec.engines)
    wanted = r.spec.priorityClassName
    recorded = binding.spec.priorityClassName if binding else None
    cls = classes.get(wanted) if wanted is not None else None
    if wanted is None:
        priority = 0
    elif cls is not None:
        priority = cls.value
    else:
        priority = classes[recorded].value if recorded in classes else 0
    unplaceable: _Reason | None = None
    if engines is None:
        unplaceable = "ReplicaInvalid"
    elif wanted is not None and cls is None:
        unplaceable = "PriorityClassNotFound"
    return _Replica(
        model=r,
        namespace=metadata.namespace(r.metadata),
        name=metadata.name(r.metadata),
        deployment=(metadata.namespace(r.metadata), labels.get(_LABEL_DEPLOYMENT, "")),
        priority=priority,
        preempts=cls is None or cls.preemptionPolicy != _PREEMPTION_POLICY_NEVER,
        unplaceable=unplaceable,
        engines=engines,
        selected=metadata.namespace(r.metadata) in policy.namespaces,
        binding=binding,
        unbinding=unbinding,
        avoid=avoid,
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


def _status(r: _Replica, uid: str | None) -> mrv1alpha1.Status | None:
    """A replica's status, if it's about the placement whose binding has uid.

    A replica relays its binding's UID into its status with what the cluster
    agent reports, so a report about an earlier placement says so. A placement
    this pass makes has no UID yet, and no report.
    """
    s = r.model.status
    if uid is None or s is None or s.bindingUID != uid:
        return None
    return s


def _reports(r: _Replica, uid: str | None) -> list[mrv1alpha1.Pool]:
    """The pools the cluster agent reports the placement whose binding has uid has devices on."""
    s = _status(r, uid)
    return (s.pools if s else None) or []


def _condition(r: _Replica, uid: str | None, typ: str) -> mrv1alpha1.Condition | None:
    """The condition of type typ of the placement whose binding has uid."""
    s = _status(r, uid)
    return next((c for c in (s.conditions if s else None) or [] if c.type == typ), None)


def _bound(r: _Replica, uid: str | None) -> bool:
    """Whether the cluster agent reports that every one of the replica's pods has bound."""
    c = _condition(r, uid, _CONDITION_MODEL_PODS_SCHEDULED)
    return c is not None and c.status == "True"


def _serving(r: _Replica, uid: str | None) -> bool:
    """Whether the replica reports serving the placement whose binding has uid."""
    c = _condition(r, uid, _CONDITION_MODEL_SERVING)
    return c is not None and c.status == "True"


def _timeout_deadline(
    r: _Replica,
    cluster: icv1alpha1.InferenceCluster,
    pools: set[str],
    uid: str | None,
    start: datetime.datetime,
    timeout: datetime.timedelta,
) -> datetime.datetime | None:
    """When a replica placed on pools times out unless its pods have all bound, or None.

    A replica that times out goes back to waiting, unless it reports serving,
    when it stays and the plan stops waiting for the pods of it that haven't
    bound (see _keep). The timeout acts only on what the cluster agent
    reports, so a replica on pools it doesn't report on never times out. The
    clock runs from start while the replica reports no ModelPodsScheduled
    condition for the placement. While that condition is False it runs from
    the later of start and the condition's last change, so it restarts when a
    pod loses its node. Otherwise it doesn't run. An Unknown condition says
    the replica can't tell whether its pods have bound, as before the agent
    reports on them or when the agent's report can't be read, or when
    Crossplane marks every condition a function didn't return Unknown after a
    fatal error.
    """
    if not any(p.name in pools and p.observedNodes is not None for p in matching.schedulable_pools(cluster)):
        return None
    c = _condition(r, uid, _CONDITION_MODEL_PODS_SCHEDULED)
    if c is None:
        return start + timeout
    if c.status != "False":
        return None
    return max(start, c.lastTransitionTime) + timeout


def _deleting(r: _Replica) -> bool:
    """Whether a replica is being deleted, so isn't worth placing or preempting for."""
    return r.model.metadata is not None and r.model.metadata.deletionTimestamp is not None


def _settled(k: _Kept, pool: icv1alpha1.SchedulablePool) -> bool:
    """Whether a pool's histogram accounts for the devices a kept replica's pods hold on it.

    The cluster agent records when it first saw each claim allocated. It
    observes a pool from a view of the cluster that includes every claim it saw
    allocated no later than the time it publishes for the pool. So once all of a
    replica's pods have bound, the pool's histogram accounts for their devices
    if the replica's time for the pool is no later than the pool's. Once a
    replica serves short of pods, the plan stops waiting for those that haven't
    bound, and the same test says the histogram accounts for those that have. A
    replica with no time for the pool hasn't been seen holding devices on it,
    and a pool the agent doesn't report on has no time.
    """
    published = pool.lastAllocationTime
    if published is None or not (_bound(k.replica, k.uid) or k.serving_short):
        return False
    return any(p.name == pool.name and p.lastAllocationTime <= published for p in _reports(k.replica, k.uid))
