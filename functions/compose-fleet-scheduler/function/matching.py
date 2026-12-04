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

"""Match a ModelReplica's engines to the pools of an InferenceCluster.

A replica is a set of engines placed together on one cluster. Every member of
an engine is placed on one pool that satisfies every member's nodeSelector. A
gang's members talk over their pool's fabric, and pool identity is the finest
grain the plan can reason about, so an engine is never split across pools,
where a collective could be scattered across fabrics and silently hang. A
member with no nodeSelector claims no devices, and rides along on its engine's
pool.

compile_engines reduces a replica's engines to what matching needs, and the
functions here place them against a ledger of a cluster's free capacity (see
capacity) or check where they already run. The plan predicts and each
cluster's scheduler decides. It can't know which node each pod will bind to, so
it guesses, and a wrong guess leaves pods Pending until the placement times out
and the replica moves on.
"""

import dataclasses
import functools
import json
from typing import Literal

from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1

from function import capacity, cel, metadata

Role = Literal["Standalone", "Leader", "Worker"]

_ROLE_STANDALONE: Role = "Standalone"
_ROLE_WORKER: Role = "Worker"

_EFFECT_NO_SCHEDULE = "NoSchedule"
_EFFECT_NO_EXECUTE = "NoExecute"

# The pools of one cluster's capacity, by name.
Pools = dict[str, capacity.Pool]

# A request, member and engine as they decide where a replica can run: the
# request's name, count and CEL selectors, the member's role, pods and
# requests, and the engine's name, copies and members.
_RequestKey = tuple[str, int, tuple[str, ...]]
_MemberKey = tuple[Role, int, tuple[_RequestKey, ...]]
Signature = tuple[tuple[str, int, tuple[_MemberKey, ...]], ...]


@dataclasses.dataclass(frozen=True)
class Request:
    """A member's device request, resolved against a pool's devices."""

    name: str
    device_class_name: str
    # How many devices each of the member's pods claims.
    count: int


@dataclasses.dataclass
class Member:
    """Where one member of an engine runs, and what each of its pods claims."""

    role: Role
    pool: str
    pods: int
    # Empty for a member that claims nothing.
    requests: list[Request]


@dataclasses.dataclass
class Engine:
    """Where one of a replica's engines runs: one pool for all of its members."""

    name: str
    copies: int
    members: list[Member]


@dataclasses.dataclass
class CompiledRequest:
    """One nodeSelector device request, whose CEL selectors compile."""

    name: str
    count: int
    cel_selectors: list[str]


@dataclasses.dataclass
class CompiledMember:
    """A member reduced to what matching needs.

    pods is the member's pod count in one copy of its engine, each of which
    claims the devices the member resolves. requests is empty when the member
    carries no nodeSelector, and so matches every pool.
    """

    role: Role
    pods: int
    requests: list[CompiledRequest]
    # What the member resolves on each pool, by cluster and pool name, as the
    # plan matches it. Replicas with the same engines share their compiled
    # members, so it's matched once a plan.
    matched: dict[tuple[str, str], list[Request] | None] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class CompiledEngine:
    """An engine reduced to what matching needs."""

    name: str
    copies: int
    members: list[CompiledMember]


@functools.lru_cache(maxsize=1024)
def _program(expr: str) -> cel.Program:
    """expr compiled. A long-running function plans every pass, and the fleet's replicas share few selectors."""
    return cel.Program(expr)


@functools.lru_cache(maxsize=16384)
def _satisfies(expr: str, device: str) -> bool:
    """Whether a device, as JSON, satisfies a selector. Memoized like _program."""
    return _program(expr).matches(json.loads(device))


def _member_pods(member: mrv1alpha1.Member) -> int:
    """Pods a single member contributes: a Worker's node span, else 1.

    compose-model-replica counts a replica's pods the same way to tell when
    they all exist, which is when the ledger stops charging them, so the two
    must agree.
    """
    if (member.role or _ROLE_STANDALONE) == _ROLE_WORKER and member.worker:
        return int(member.worker.nodes)
    return 1


def signature(engines: list[mrv1alpha1.Engine]) -> Signature:
    """What about a replica's engines decides where it can run, as a key."""
    return tuple(
        (
            e.name,
            int(e.copies or 1),
            tuple(
                (
                    m.role or _ROLE_STANDALONE,
                    _member_pods(m),
                    tuple(
                        (d.name, int(d.count or 1), tuple(sel.cel for sel in d.selectors if sel.cel))
                        for d in (m.nodeSelector.devices if m.nodeSelector else [])
                    ),
                )
                for m in e.members
            ),
        )
        for e in engines
    )


def compile_engines(engines: list[mrv1alpha1.Engine]) -> list[CompiledEngine] | None:
    """Compile every member's nodeSelector, or None if a selector doesn't compile."""
    out = []
    for engine in engines:
        members = []
        for member in engine.members:
            requests = []
            for d in member.nodeSelector.devices if member.nodeSelector else []:
                selectors = [s.cel for s in d.selectors if s.cel]
                try:
                    for s in selectors:
                        _program(s)
                except cel.CELCompileError:
                    return None
                requests.append(CompiledRequest(name=d.name, count=int(d.count or 1), cel_selectors=selectors))
            members.append(
                CompiledMember(role=member.role or _ROLE_STANDALONE, pods=_member_pods(member), requests=requests)
            )
        out.append(CompiledEngine(name=engine.name, copies=int(engine.copies or 1), members=members))
    return out


def pools_of(engines: list[Engine]) -> set[str]:
    """The pools a replica's engines run on."""
    return {m.pool for e in engines for m in e.members}


def schedulable_pools(cluster: icv1alpha1.InferenceCluster) -> list[icv1alpha1.SchedulablePool]:
    """The cluster's published schedulable pools, empty if it has none yet."""
    if not cluster.status:
        return []
    return cluster.status.schedulablePools or []


def claim(requests: list[Request]) -> capacity.Claim:
    """The devices each of a member's pods claims, given the requests it resolved.

    A member that resolves no claim: DRA device claims nothing, and takes no
    capacity. Its pods still use CPU and memory on whatever node of its gang's
    pool the cluster's scheduler packs them onto, which the plan doesn't model.
    """
    claimed: capacity.Claim = {}
    for r in requests:
        claimed[r.device_class_name] = claimed.get(r.device_class_name, 0) + r.count
    return claimed


def largest_claim(engine: Engine) -> int:
    """How many devices the largest of an engine's pods claims."""
    return max((sum(claim(m.requests).values()) for m in engine.members), default=0)


def _ready(cluster: icv1alpha1.InferenceCluster) -> bool:
    """Check that the cluster is Ready and its gateway is addressable by name.

    A cluster without a Ready=True condition hasn't finished provisioning or has
    become unavailable. A cluster whose gateway has no hostname can't receive
    routed traffic: an InferenceGateway addresses a cluster by name, because
    Envoy AI Gateway only applies per-backend model rewriting, credentials and
    priority failover when every backend in a route is a hostname.

    The cluster decides when to publish that hostname, and withholds it until
    traffic to it is mutually authenticated as well as addressable, so this is
    also what keeps work off a cluster whose gateway isn't serving. See
    compose-inference-cluster's write_status for the conditions.
    """
    if not cluster.status or not cluster.status.gateway or not cluster.status.gateway.hostname:
        return False
    return any(c.type == "Ready" and c.status == "True" for c in cluster.status.conditions or [])


def _selects(spec: mrv1alpha1.SpecModel1, cluster: icv1alpha1.InferenceCluster) -> bool:
    """Whether the replica's clusterSelector matches the cluster, and the cluster has cache storage it needs.

    compose-model-cache stages a cache only onto clusters with an RWX
    StorageClass, which they report in status.cache, so a replica that
    references a cache can only run on one.
    """
    selector = spec.clusterSelector
    if selector and not metadata.matches(selector.matchLabels or {}, cluster.metadata):
        return False
    if spec.modelCacheRef is None:
        return True
    return bool(cluster.status and cluster.status.cache and cluster.status.cache.storageClassName)


def _tolerates(toleration: mrv1alpha1.Toleration, taint: icv1alpha1.Taint) -> bool:
    """Whether a toleration matches a taint, following Kubernetes semantics.

    An empty toleration effect matches any effect; otherwise the effects must be
    equal. Operator Exists matches any taint with the key (an empty key matches
    every taint); Equal (the default) matches on key and value.
    """
    if toleration.effect and toleration.effect != taint.effect:
        return False
    if (toleration.operator or "Equal") == "Exists":
        return not toleration.key or toleration.key == taint.key
    return toleration.key == taint.key and (toleration.value or "") == (taint.value or "")


def _repels(spec: mrv1alpha1.SpecModel1, cluster: icv1alpha1.InferenceCluster, effects: tuple[str, ...]) -> bool:
    """Whether the cluster carries a taint with one of effects that none of the replica's tolerations match.

    NoSchedule and NoExecute both keep a replica from being placed on a
    cluster. Only NoExecute moves a replica already there.
    """
    tolerations = spec.tolerations or []
    return any(
        taint.effect in effects and not any(_tolerates(t, taint) for t in tolerations)
        for taint in cluster.spec.taints or []
    )


def suits(spec: mrv1alpha1.SpecModel1, cluster: icv1alpha1.InferenceCluster) -> bool:
    """Whether a placed replica may stay on its cluster, whatever its pools.

    It may while the cluster matches its selector and its need for cache
    storage, and carries no NoExecute taint it doesn't tolerate.
    """
    return _selects(spec, cluster) and not _repels(spec, cluster, (_EFFECT_NO_EXECUTE,))


def _match_member(cluster: str, pool: icv1alpha1.SchedulablePool, member: CompiledMember) -> list[Request] | None:
    """Match a member's requests against one of a cluster's pools, once a plan.

    Returns the requests it claims through DRA when the pool satisfies every
    request, or None when the member fails any request. The requests describe
    what ONE of the member's pods needs from its node. A member with no
    requests matches every pool, resolving nothing. The resolved list may also
    be empty when every matched device is claim: Synthetic (matched for fleet
    scheduling but never claimed); _place_engine rejects an engine NONE of
    whose members resolve a claimable device, since its pods would have no
    ResourceClaim to bind devices through.
    """
    key = (cluster, pool.name)
    if key not in member.matched:
        member.matched[key] = _resolve(pool, member)
    return member.matched[key]


def _resolve(pool: icv1alpha1.SchedulablePool, member: CompiledMember) -> list[Request] | None:
    """A member's requests resolved against a pool's devices, or None if the pool fails one.

    Assignment is greedy in request order: each request takes the first device
    that satisfies it and has count left, with no backtracking. Greedy is exact
    when requests don't overlap on a device (the practical shape: one GPU
    request, maybe a NIC request); when they do overlap it can only
    false-reject, never overcommit, so it fails safe.
    """
    devices = pool.devices or []
    # by_alias keeps the DRA wire names (bool/int, not the generated bool_/int_
    # Python attribute names) so the CEL activation sees device.attributes the
    # way DRA selectors expect.
    raw = [d.model_dump_json(by_alias=True, exclude_none=True) for d in devices]
    remaining = [capacity.published_count(d.count) for d in devices]
    resolved: list[Request] = []
    for req in member.requests:
        match = None
        for i, device in enumerate(devices):
            if remaining[i] < req.count or not all(_satisfies(s, raw[i]) for s in req.cel_selectors):
                continue
            match = device
            remaining[i] -= req.count
            break
        if match is None:
            return None
        if capacity.claimable(match):
            resolved.append(Request(name=req.name, device_class_name=match.deviceClassName or "", count=req.count))
    return resolved


def usable_pools(engines: list[CompiledEngine], cluster: icv1alpha1.InferenceCluster) -> set[str]:
    """The cluster's pools that every member of one of the engines matches, whatever room they have."""
    name = metadata.name(cluster.metadata)
    return {
        p.name
        for p in schedulable_pools(cluster)
        if any(all(_match_member(name, p, m) is not None for m in e.members) for e in engines)
    }


def retained_engines(
    engines: list[CompiledEngine] | None, placement: mrbv1alpha1.Placement, cluster: icv1alpha1.InferenceCluster
) -> list[Engine] | None:
    """A placed replica's engines re-resolved on the pools its binding pins them to, or None if they no longer suit.

    Modelplane follows Kubernetes here. A change to a member's nodeSelector is
    like a change to a Deployment's Pod template, so a replica whose pinned
    pool no longer satisfies it is placed again. A pool's own device
    attributes drifting under a still-matching replica leaves it where it is,
    as node-label drift doesn't evict a bound Pod. A degraded cluster, not
    Ready or without a gateway hostname, keeps its replicas: outages surface
    through conditions, not re-placement.

    Each member is matched against the pool its binding pins it to. Returns
    None when the engines don't compile, a member has no pool, its pool is gone
    or no longer satisfies its nodeSelector, or no member of an engine resolves
    a claimable device.
    """
    if engines is None:
        return None
    name = metadata.name(cluster.metadata)
    by_name = {p.name: p for p in schedulable_pools(cluster)}
    pinned = {(e.name, m.role): m.nodePoolName for e in placement.engines for m in e.members}
    retained = []
    for engine in engines:
        members = []
        for m in engine.members:
            pool = by_name.get(pinned.get((engine.name, m.role), ""))
            if pool is None:
                return None
            resolved = _match_member(name, pool, m)
            if resolved is None:
                return None
            members.append(Member(role=m.role, pool=pool.name, pods=m.pods, requests=resolved))
        if not any(m.requests for m in members):
            return None
        retained.append(Engine(name=engine.name, copies=engine.copies, members=members))
    return retained


def placed_engines(spec: mrv1alpha1.SpecModel1, placement: mrbv1alpha1.Placement) -> list[Engine]:
    """A placed replica's engines as its binding places them, for one leaving a cluster that no longer suits it.

    Each request claims as many devices as the replica's nodeSelector asks for
    under its name, or one if it no longer asks.
    """
    engines = {e.name: e for e in spec.engines}
    out = []
    for e in placement.engines:
        engine = engines.get(e.name)
        members = {m.role or _ROLE_STANDALONE: m for m in engine.members} if engine else {}
        placed = []
        for m in e.members:
            member = members.get(m.role)
            counts = (
                {d.name: int(d.count or 1) for d in member.nodeSelector.devices}
                if member and member.nodeSelector
                else {}
            )
            placed.append(
                Member(
                    role=m.role,
                    pool=m.nodePoolName,
                    pods=_member_pods(member) if member else 1,
                    requests=[
                        Request(name=d.name, device_class_name=d.deviceClassName, count=counts.get(d.name, 1))
                        for d in m.deviceRequests or []
                    ],
                )
            )
        out.append(Engine(name=e.name, copies=int(engine.copies or 1) if engine else 1, members=placed))
    return out


def could_run(
    spec: mrv1alpha1.SpecModel1, engines: list[CompiledEngine] | None, cluster: icv1alpha1.InferenceCluster
) -> bool:
    """Whether a replica could be placed on the cluster if it were empty.

    The cluster must be Ready and match the replica's selector, its need for
    cache storage and its tolerations, and an empty cluster must have room for
    every one of its engines.
    """
    if not _ready(cluster) or not _selects(spec, cluster):
        return False
    if _repels(spec, cluster, (_EFFECT_NO_SCHEDULE, _EFFECT_NO_EXECUTE)):
        return False
    return could_host(engines, cluster)


def could_host(engines: list[CompiledEngine] | None, cluster: icv1alpha1.InferenceCluster) -> bool:
    """Whether the cluster's pools could run every one of a replica's engines if they were empty."""
    if engines is None:
        return False
    empty = {p.name: capacity.empty(p) for p in schedulable_pools(cluster)}
    return place_engines(cluster, engines, empty) is not None


def place_engines(
    cluster: icv1alpha1.InferenceCluster, engines: list[CompiledEngine], free: Pools
) -> tuple[list[Engine], Pools] | None:
    """Assign every member of one replica's engines to a pool on this cluster.

    Members are placed against a trial copy of the cluster's capacity, so two
    members of one replica don't double-book a pool. Returns one Engine per
    engine, in the replica's engine order, and the trial capacity with the
    replica's pods placed, or None when any engine has no pool with room.

    Engines are placed smallest pod first, each taking the first pool with
    room, so small pods take the emptiest nodes, as Pool.place explains. Like
    device matching, this is greedy without backtracking, so when an earlier
    engine's selector overlaps a pool a later engine also needs it can fail to
    place both where another assignment would have. A search wouldn't help
    much, because the cluster's scheduler doesn't search either: it binds one
    pod at a time.
    """
    trial = {name: pool.copy() for name, pool in free.items()}
    placed: dict[str, Engine] = {}
    for engine in sorted(engines, key=_largest_pod):
        members = _place_engine(cluster, engine, trial)
        if members is None:
            return None
        placed[engine.name] = Engine(name=engine.name, copies=engine.copies, members=members)
    return [placed[e.name] for e in engines], trial


def _largest_pod(engine: CompiledEngine) -> int:
    """How many devices the largest of an engine's pods requests, on any pool."""
    return max((sum(r.count for r in m.requests) for m in engine.members), default=0)


def _place_engine(cluster: icv1alpha1.InferenceCluster, engine: CompiledEngine, trial: Pools) -> list[Member] | None:
    """Place a whole engine on a single pool of this cluster, or reject it.

    A pool hosts the engine when every member matches it, no member that could
    claim a real device elsewhere is stranded on a synthetic-only match, at
    least one member resolves a claim: DRA device, and the pool has room for
    every one of the engine's pods. A member with no nodeSelector claims
    nothing, matches every pool, and rides along on the engine's pool, because
    a coordinator on another pool could be in a different zone or fabric from
    the workers it coordinates. Returns one Member per member, or None when no
    single pool can host the engine.

    Places pods on trial as it goes; on failure the caller discards the whole
    trial, so partial placement doesn't leak.
    """
    pools = schedulable_pools(cluster)
    # Whether each member's requests resolve a claimable device on any pool of
    # this cluster, ignoring capacity, so a placement doesn't strand a member
    # that could claim on a pool where it resolves only synthetic devices.
    name = metadata.name(cluster.metadata)
    claims_somewhere = [any(_match_member(name, pool, member) for pool in pools) for member in engine.members]
    if not any(claims_somewhere):
        return None
    for pool in pools:
        members = _match_members(name, pool, engine, claims_somewhere)
        if members is None:
            continue
        room = trial[pool.name].copy()
        pods = [claim(m.requests) for m in members for _ in range(m.pods)]
        if all(room.place(pods) is not None for _ in range(engine.copies)):
            trial[pool.name] = room
            return members
    return None


def _match_members(
    cluster: str, pool: icv1alpha1.SchedulablePool, engine: CompiledEngine, claims_somewhere: list[bool]
) -> list[Member] | None:
    """Match every member of an engine against one pool.

    Returns one Member per member when the pool satisfies every member's
    requests without stranding a member that could claim elsewhere claimless,
    or None.
    """
    members: list[Member] = []
    for member, can_claim in zip(engine.members, claims_somewhere, strict=True):
        resolved = _match_member(cluster, pool, member)
        if resolved is None or (can_claim and not resolved):
            return None
        members.append(Member(role=member.role, pool=pool.name, pods=member.pods, requests=resolved))
    return members
