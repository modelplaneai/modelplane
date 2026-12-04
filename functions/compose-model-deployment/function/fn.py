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

"""Fan out a ModelDeployment to ModelReplicas and ModelEndpoints.

This function creates and deletes the deployment's ModelReplicas, and creates
one ModelEndpoint per serving replica for ModelService to route to. It places
nothing: the FleetScheduler records where each replica runs, or why it waits, in
a ModelReplicaBinding named for the replica. The function requires its
replicas' bindings to report status, to choose which replicas a scale-down
drops, and to withdraw a replica's endpoint while its binding has a drain. See
design/fleet-scheduling.md.
"""

import dataclasses
import datetime
import enum

import grpc
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelcache import v1alpha1 as mcv1alpha1
from models.ai.modelplane.modeldeployment import v1alpha1
from models.ai.modelplane.modelendpoint import v1alpha1 as mev1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from function import name

# Condition types and reasons for the ModelDeployment XR.
CONDITION_TYPE_REPLICAS_SCHEDULED = "ReplicasScheduled"
CONDITION_TYPE_REPLICAS_SERVING = "ReplicasServing"
CONDITION_TYPE_REPLICAS_READY = "ReplicasReady"
# ModelCacheResolved reports whether the referenced ModelCache could be read.
# It's independent of ReplicasScheduled: a deployment can hold placed replicas
# while its cache is momentarily unresolved.
CONDITION_TYPE_MODEL_CACHE_RESOLVED = "ModelCacheResolved"

CONDITION_REASON_CACHE_RESOLVED = "ModelCacheResolved"
CONDITION_REASON_CACHE_UNRESOLVED = "ModelCacheUnresolved"
CONDITION_REASON_CACHE_NOT_FOUND = "ModelCacheNotFound"
CONDITION_REASON_ALL_REPLICAS_SCHEDULED = "AllReplicasScheduled"
CONDITION_REASON_PLACEMENT_FROZEN = "PlacementFrozen"
CONDITION_REASON_NO_FLEET_SCHEDULER = "NoFleetScheduler"
CONDITION_REASON_WAITING_FOR_CLUSTER = "WaitingForCluster"
CONDITION_REASON_NO_REPLICAS_SCHEDULED = "NoReplicasScheduled"
CONDITION_REASON_ALL_REPLICAS_READY = "AllReplicasReady"
CONDITION_REASON_SERVING = "Serving"
CONDITION_REASON_DEGRADED = "Degraded"
CONDITION_REASON_WAITING_FOR_GATEWAY = "WaitingForGateway"
CONDITION_REASON_DRAINING = "Draining"
CONDITION_REASON_MODEL_STARTING = "ModelStarting"
CONDITION_REASON_NO_REPLICAS_DESIRED = "NoReplicasDesired"

# Label keys stamped on the ModelReplicas and ModelEndpoints this function
# composes. The cluster label is only on an endpoint, and comes and goes with
# its replica's placement. The index is unique within the deployment, and is
# how this function tells its replicas apart.
_LABEL_CLUSTER = "modelplane.ai/cluster"
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"
_LABEL_INDEX = "modelplane.ai/replica-index"

# The ModelReplica condition that's True while a replica can take traffic.
_REPLICA_SERVING = "ModelServing"

# The hop from an InferenceGateway to a cluster gateway crosses whatever network
# separates two clusters, so TLS is originated to it and the cluster gateway
# requires a client certificate in return. Neither is configurable: a composed
# endpoint is always https, and a cluster gateway always refuses a request that
# arrives without an InferenceGateway's certificate.
_GATEWAY_SCHEME = "https"

# Injected into every engine container so an engine can be started under the
# name Modelplane routes to. Reference it in the engine's args:
#
#   args:
#   - --model=Qwen/Qwen3-8B
#   - --served-model-name=$(MODELPLANE_SERVED_MODEL_NAME)
#
# An engine only answers to the name it was started with, and a caller names a
# ModelService rather than a deployment, so something has to reconcile the two.
SERVED_MODEL_NAME_ENV = "MODELPLANE_SERVED_MODEL_NAME"


def _inject_served_model_name(template: mrv1alpha1.Template, served: str) -> None:
    """Put SERVED_MODEL_NAME_ENV ahead of the engine container's own env entries.

    Ahead, because env expansion is left to right, so an arg or a later env
    entry referencing $(MODELPLANE_SERVED_MODEL_NAME) only resolves if this
    comes first. A user entry of the same name is dropped rather than
    duplicated: the whole point is that Modelplane decides this value, and
    honouring an override would let the engine answer to a name nothing routes
    to. Only the engine answers to the name, so a sidecar beside it doesn't get
    it.
    """
    for container in template.spec.containers:
        if container.name != "engine":
            continue
        existing = [e for e in container.env or [] if e.name != SERVED_MODEL_NAME_ENV]
        container.env = [mrv1alpha1.EnvItem(name=SERVED_MODEL_NAME_ENV, value=served), *existing]


def served_model_name(namespace: str, deployment: str) -> str:
    """The name every replica of a deployment serves under.

    Namespaced, so two deployments in different namespaces can't collide on a
    shared engine name, and so a ModelService can rewrite one model name for a
    whole deployment rather than one per replica.
    """
    return f"{namespace}/{deployment}"


def _name(meta: metav1.ObjectMeta | None) -> str:
    """The object's name, always set on resources read from the API server."""
    if meta is None or meta.name is None:
        raise ValueError("metadata.name is unexpectedly absent")
    return meta.name


def _namespace(meta: metav1.ObjectMeta | None) -> str:
    """The object's namespace, always set on namespaced resources read from the API server."""
    if meta is None or meta.namespace is None:
        raise ValueError("metadata.namespace is unexpectedly absent")
    return meta.namespace


def _placement_labels(cluster: icv1alpha1.InferenceCluster) -> dict[str, str]:
    """The cluster's placement labels, or {} when it declares none."""
    placement = cluster.spec.placement
    if not placement or not placement.metadata or not placement.metadata.labels:
        return {}
    return dict(placement.metadata.labels)


# TODO(https://github.com/crossplane/function-sdk-python/issues/217): Replace
# Resolution and resolve_required with the SDK helper once it lands upstream.
class Resolution(enum.Enum):
    """The state of a required resource the function asked Crossplane to fetch.

    request.get_required_resource returns None both before Crossplane has
    resolved a requirement and after it resolved one to nothing; only the
    requirement key's presence in the request tells them apart (see the
    crossplane.function.request docstring). This makes that distinction
    explicit so callers can treat "not fetched yet" (transient, self-clearing)
    differently from "fetched, doesn't exist" (a deleted resource or a typo).
    """

    UNRESOLVED = "unresolved"  # Crossplane hasn't fetched the requirement yet.
    ABSENT = "absent"  # Resolved, but no resource matched.
    PRESENT = "present"  # Resolved and found.


def resolve_required(req: fnv1.RunFunctionRequest, name: str) -> tuple[Resolution, dict | None]:
    """Classify a required resource into a Resolution and its value.

    Returns (PRESENT, resource) when one was found, (ABSENT, None) when the
    requirement resolved but matched nothing, and (UNRESOLVED, None) when
    Crossplane hasn't fetched it yet. The caller declares the requirement with
    response.require_resources; this only reads the result back.
    """
    if name not in req.required_resources:
        return Resolution.UNRESOLVED, None
    got = request.get_required_resource(req, name)
    return (Resolution.PRESENT, got) if got is not None else (Resolution.ABSENT, None)


@dataclasses.dataclass
class Replica:
    """One of the deployment's replicas, and where its binding says it runs."""

    index: int
    # As observed, or None for a replica this reconcile creates.
    observed: mrv1alpha1.ModelReplica | None
    # None if no FleetScheduler has bound the replica.
    binding: mrbv1alpha1.ModelReplicaBinding | None

    @property
    def placement(self) -> mrbv1alpha1.Placement | None:
        """Where the replica runs, or None while it waits."""
        return self.binding.spec.placement if self.binding else None

    @property
    def created(self) -> datetime.datetime:
        """When the API server created the replica, which it has if it was observed."""
        meta = self.observed.metadata if self.observed else None
        if meta is None or meta.creationTimestamp is None:
            raise ValueError("metadata.creationTimestamp is unexpectedly absent")
        return meta.creationTimestamp.root

    @property
    def remote_name(self) -> str:
        """The name the replica's function gave its objects on its cluster, which is in the path of its endpoint.

        The replica reports it with the serving condition that makes the
        deployment compose an endpoint, so it's always there by then.
        """
        if self.observed is None or self.observed.status is None or self.observed.status.remoteName is None:
            raise ValueError("status.remoteName is unexpectedly absent")
        return self.observed.status.remoteName

    @property
    def draining(self) -> bool:
        """Whether the replica is leaving the cluster it runs on."""
        return self.placement is not None and self.placement.drain is not None

    @property
    def waiting_reason(self) -> str:
        """Why the replica has no placement, as its binding says or NoFleetScheduler without one."""
        if self.binding is None:
            return CONDITION_REASON_NO_FLEET_SCHEDULER
        # The XRD requires a binding to have either a placement or a reason the
        # replica waits.
        if self.binding.spec.waiting is None:
            raise ValueError("the binding has neither a placement nor a reason the replica waits")
        return self.binding.spec.waiting.reason


class FunctionRunner(grpcv1.FunctionRunnerServiceServicer):
    """A FunctionRunner handles gRPC RunFunctionRequests."""

    def __init__(self) -> None:
        """Create a new FunctionRunner."""
        self.log = logging.get_logger()

    async def RunFunction(
        self, req: fnv1.RunFunctionRequest, _: grpc.aio.ServicerContext | None
    ) -> fnv1.RunFunctionResponse:  # ty: ignore[invalid-method-override]  # the generated grpc servicer base is untyped
        """Run the function."""
        log = self.log.bind(tag=req.meta.tag)
        log.info("Running function")

        rsp = response.to(req)
        c = Composer(req, rsp)
        c.compose()
        return rsp


class Composer:
    def __init__(self, req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse) -> None:
        self.req = req
        self.rsp = rsp
        self.xr = v1alpha1.ModelDeployment(**resource.struct_to_dict(req.observed.composite.resource))

        # Required resources, set by resolve_inputs: the bindings of the
        # deployment's replicas by replica name, and the clusters they place
        # replicas onto by name. Also the deployment's own replicas by index,
        # from its observed resources.
        self.bindings: dict[str, mrbv1alpha1.ModelReplicaBinding] = {}
        self.clusters: dict[str, icv1alpha1.InferenceCluster] = {}
        self.observed: dict[int, mrv1alpha1.ModelReplica] = {}

        # The clusters a replica may run on, from the template's clusterSelector
        # narrowed by the ModelCache's. None while the cache can't be resolved,
        # when each replica keeps the selector it has. Set by resolve_inputs.
        self.cluster_match_labels: dict[str, str] | None = {}

    @property
    def can_create(self) -> bool:
        """Whether the deployment may create replicas this reconcile.

        Not while the ModelCache it references can't be resolved, when it keeps
        the replicas it has but creates none whose cluster selector it doesn't
        know.
        """
        return self.cluster_match_labels is not None

    def compose(self) -> None:
        """Compose the deployment's replicas and endpoints, and report their status."""
        # 0 desired parks the deployment: compose no replicas or endpoints so
        # Crossplane prunes the existing ones.
        if int(self.xr.spec.replicas) == 0:
            self.report_scaled_to_zero()
            return
        self.resolve_inputs()
        replicas = self.replicas()
        self.compose_replicas(replicas)
        self.compose_endpoints(replicas)
        self.write_status(replicas)
        self.derive_conditions(replicas)

    def resolve_inputs(self) -> None:
        """Declare and fetch required resources: the replicas' bindings, the clusters they place onto, and the cache."""
        template = self.xr.spec.template.spec
        # A replica may run only where the deployment's clusterSelector matches,
        # narrowed to where the referenced ModelCache stages its weights, so it
        # doesn't land on a cluster the cache never staged to, where its PVC
        # wouldn't exist (#186). Both selectors are matchLabels (AND semantics),
        # so the replica carries their union.
        labels = dict(template.clusterSelector.matchLabels or {}) if template.clusterSelector else {}
        if template.modelCacheRef:
            resolution, cache_labels = self.resolve_cache_footprint(template.modelCacheRef)
            # An unresolved cache leaves the footprint unknown, so replicas keep
            # the selector they have, and none is created. resolve_cache_footprint
            # surfaced why; creation resumes once the cache resolves.
            labels = {**labels, **(cache_labels or {})} if resolution is Resolution.PRESENT else None
        self.cluster_match_labels = labels

        for key, observed in self.req.observed.resources.items():
            d = resource.struct_to_dict(observed.resource)
            if d.get("kind") != "ModelReplica":
                continue
            r = mrv1alpha1.ModelReplica.model_validate(d)
            index = int(((r.metadata.labels if r.metadata else None) or {})[_LABEL_INDEX])
            if key == name.replica_key(index):
                self.observed[index] = r

        response.require_resources(
            self.rsp,
            name="bindings",
            api_version="modelplane.ai/v1alpha1",
            kind="ModelReplicaBinding",
            match_labels={_LABEL_DEPLOYMENT: _name(self.xr.metadata)},
            namespace=_namespace(self.xr.metadata),
        )
        for d in request.get_required_resources(self.req, "bindings"):
            b = mrbv1alpha1.ModelReplicaBinding.model_validate(d)
            self.bindings[_name(b.metadata)] = b

        # Only the clusters the bindings place replicas onto, so a change to
        # any other cluster doesn't reconcile the deployment.
        for b in self.bindings.values():
            if b.spec.placement is None:
                continue
            cluster = b.spec.placement.clusterName
            response.require_resources(
                self.rsp,
                name=f"cluster-{cluster}",
                api_version="modelplane.ai/v1alpha1",
                kind="InferenceCluster",
                match_name=cluster,
            )
            if (d := request.get_required_resource(self.req, f"cluster-{cluster}")) is not None:
                self.clusters[cluster] = icv1alpha1.InferenceCluster.model_validate(d)

    def resolve_cache_footprint(self, ref: v1alpha1.ModelCacheRef) -> tuple[Resolution, dict[str, str] | None]:
        """Resolve the cluster footprint of the ModelCache named by ref.

        Returns a (Resolution, matchLabels) pair:

        * PRESENT - the referenced cache was read. matchLabels is its
          clusterSelector labels, possibly empty (the cache stages everywhere).
        * UNRESOLVED / ABSENT - the cache couldn't be read, either because
          Crossplane hasn't fetched it yet (UNRESOLVED) or because it doesn't
          exist (ABSENT). matchLabels is None and the footprint is unknown.

        Requires the cache by name in the deployment's own namespace, since
        modelCacheRef points at a cache there, and sets the ModelCacheResolved
        condition describing the outcome.
        """
        response.require_resources(
            self.rsp,
            name="cache",
            api_version="modelplane.ai/v1alpha1",
            kind="ModelCache",
            match_name=ref.name,
            namespace=_namespace(self.xr.metadata),
        )

        resolution, cache_dict = resolve_required(self.req, "cache")
        if resolution is Resolution.UNRESOLVED:
            # Transient: Crossplane will re-call once it fetches the cache. A
            # condition records the wait; no event, since it self-clears and one
            # every reconcile would just be noise.
            response.set_conditions(
                self.rsp,
                resource.Condition(
                    typ=CONDITION_TYPE_MODEL_CACHE_RESOLVED,
                    status="False",
                    reason=CONDITION_REASON_CACHE_UNRESOLVED,
                    message=f"Waiting for ModelCache {ref.name}",
                ),
            )
            return resolution, None

        if resolution is Resolution.ABSENT:
            # The cache doesn't exist - a deleted cache, or a typo in the ref.
            # User-actionable and persistent, so warn as well as condition.
            response.set_conditions(
                self.rsp,
                resource.Condition(
                    typ=CONDITION_TYPE_MODEL_CACHE_RESOLVED,
                    status="False",
                    reason=CONDITION_REASON_CACHE_NOT_FOUND,
                    message=f"ModelCache {ref.name} not found; holding replica placement",
                ),
            )
            response.warning(self.rsp, f"ModelCache {ref.name} not found; holding replica placement")
            return resolution, None

        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_MODEL_CACHE_RESOLVED,
                status="True",
                reason=CONDITION_REASON_CACHE_RESOLVED,
            ),
        )

        cache = mcv1alpha1.ModelCache.model_validate(cache_dict)
        if cache.spec.clusterSelector and cache.spec.clusterSelector.matchLabels:
            return resolution, dict(cache.spec.clusterSelector.matchLabels)

        # A cache with no selector stages to every cluster, so it adds no
        # constraint beyond the deployment's own selector.
        return resolution, {}

    def replicas(self) -> list[Replica]:
        """The deployment's replicas, those it keeps and those it creates, by index.

        A replica it creates takes the lowest index it isn't using.
        """
        kept = self.scale_down([self.replica(i, r) for i, r in self.observed.items()])
        indices = {r.index for r in kept}
        i = 0
        while self.can_create and len(indices) < int(self.xr.spec.replicas):
            if i not in indices:
                kept.append(self.replica(i, None))
                indices.add(i)
            i += 1
        return sorted(kept, key=lambda r: r.index)

    def replica(self, index: int, observed: mrv1alpha1.ModelReplica | None) -> Replica:
        """The deployment's replica at index, with the binding named for it."""
        return Replica(
            index=index,
            observed=observed,
            binding=self.bindings.get(name.replica(_name(self.xr.metadata), index)),
        )

    def scale_down(self, replicas: list[Replica]) -> list[Replica]:
        """The replicas the deployment keeps once it drops any over spec.replicas.

        It drops waiting replicas first, newest first. Then it drops replicas
        that aren't serving yet, then serving replicas, most recently placed
        first in each. Among replicas placed or created at once, the last by
        index goes first.
        """

        def drop_first(r: Replica) -> tuple[int, float]:
            if r.placement is None:
                return (0, -r.created.timestamp())
            return (2 if self._condition(r, _REPLICA_SERVING) else 1, -r.placement.scheduledTime.timestamp())

        # Sorting is stable, so sorting by index first breaks ties by index.
        by_index = sorted(replicas, key=lambda r: r.index, reverse=True)
        drop = {r.index for r in sorted(by_index, key=drop_first)[: max(len(replicas) - int(self.xr.spec.replicas), 0)]}
        return [r for r in replicas if r.index not in drop]

    def replica_spec(self, observed: mrv1alpha1.ModelReplica | None) -> mrv1alpha1.SpecModel1:
        """A replica's spec from the deployment's template.

        A replica carries what the FleetScheduler needs to place it: its
        priority class, the clusters it may run on, its tolerations and each
        member's nodeSelector. It keeps the selector it has while the
        ModelCache the selector derives from can't be resolved.
        """
        template = self.xr.spec.template.spec
        spec = mrv1alpha1.SpecModel1(engines=[self._replica_engine(e) for e in template.engines])
        if template.priorityClassName:
            spec.priorityClassName = template.priorityClassName
        if self.cluster_match_labels:
            spec.clusterSelector = mrv1alpha1.ClusterSelector(matchLabels=self.cluster_match_labels)
        elif self.cluster_match_labels is None and observed is not None and observed.spec.clusterSelector:
            spec.clusterSelector = observed.spec.clusterSelector
        if template.tolerations:
            spec.tolerations = [
                mrv1alpha1.Toleration.model_validate(t.model_dump(exclude_unset=True)) for t in template.tolerations
            ]
        if template.modelCacheRef:
            spec.modelCacheRef = mrv1alpha1.ModelCacheRef(name=template.modelCacheRef.name)
        # The replica backend reads serving to pick unified vs. disaggregated
        # routing; copy it down unchanged.
        if template.serving:
            spec.serving = mrv1alpha1.Serving.model_validate(template.serving.model_dump(exclude_unset=True))
        return spec

    def _labels(self, index: int, cluster: icv1alpha1.InferenceCluster | None) -> dict[str, str]:
        """Labels for a composed ModelReplica or ModelEndpoint.

        The user's template labels first, then the cluster's placement labels,
        then the labels Modelplane manages, so a managed key always wins over a
        colliding one (the XRD also rejects template labels under the
        modelplane.ai/ prefix, and placement labels likewise).

        The cluster's placement labels are what let a ModelService select
        endpoints by where they are: the fact is declared once on the
        InferenceCluster and inherited by what's composed there. A cluster's
        labels beat the deployment's own template labels on a collision, because
        the cluster is the authority on where it is. A ModelReplica is on no
        cluster as far as this function says, so it passes none.
        """
        metadata = self.xr.spec.template.metadata
        labels = dict((metadata.labels if metadata else None) or {})
        if cluster is not None:
            labels.update(_placement_labels(cluster))
            labels[_LABEL_CLUSTER] = _name(cluster.metadata)
        labels[_LABEL_DEPLOYMENT] = _name(self.xr.metadata)
        labels[_LABEL_INDEX] = str(index)
        return labels

    def compose_replicas(self, replicas: list[Replica]) -> None:
        """Compose each of the deployment's replicas as the template describes it.

        Each is composed unplaced. Where it runs is its binding's to say.
        """
        for r in replicas:
            replica = mrv1alpha1.ModelReplica(
                apiVersion="modelplane.ai/v1alpha1",
                kind="ModelReplica",
                metadata=metav1.ObjectMeta(
                    name=name.replica(_name(self.xr.metadata), r.index),
                    namespace=_namespace(self.xr.metadata),
                    labels=self._labels(r.index, None),
                ),
                spec=self.replica_spec(r.observed),
            )
            resource.update(
                self.rsp.desired.resources[name.replica_key(r.index)],
                replica.model_dump(exclude_unset=True, exclude_none=True, by_alias=True, warnings=False),
            )

    def _replica_engine(self, engine: v1alpha1.Engine) -> mrv1alpha1.Engine:
        """Build a ModelReplica engine from a deployment engine, without a placement.

        The engine keeps its name, copies, phase, and each member's role,
        nodeSelector, worker and template, with the served model name injected
        into the template.
        """
        served = served_model_name(_namespace(self.xr.metadata), _name(self.xr.metadata))
        members = []
        for member in engine.members:
            template = mrv1alpha1.Template.model_validate(member.template.model_dump(exclude_unset=True))
            _inject_served_model_name(template, served)
            replica_member = mrv1alpha1.Member(role=member.role, template=template)
            if member.nodeSelector is not None:
                replica_member.nodeSelector = mrv1alpha1.NodeSelector.model_validate(
                    member.nodeSelector.model_dump(exclude_unset=True)
                )
            # Only a Worker carries the worker block, and only when the user
            # set one.
            if member.worker is not None:
                replica_member.worker = mrv1alpha1.Worker(nodes=member.worker.nodes)
            members.append(replica_member)
        replica_engine = mrv1alpha1.Engine(name=engine.name, copies=engine.copies, members=members)
        # phase is only set under PrefillDecode serving.
        if engine.phase is not None:
            replica_engine.phase = engine.phase
        return replica_engine

    def compose_endpoints(self, replicas: list[Replica]) -> None:
        """Compose one ModelEndpoint per serving replica.

        Endpoints carry the deployment name as a label so a ModelService can
        select them. Each describes its replica the way an external provider
        would be described by hand: an origin, the path its API is served under,
        and the name the backend knows the model by.

        The origin is the cluster gateway's hostname, never its address. Envoy
        AI Gateway applies per-backend model rewriting, credentials and priority
        failover only when every backend in a route is addressed by hostname;
        given an address it keeps passing traffic and silently stops applying
        them. The path is the replica's remoteName, which changes with each
        placement, so co-located replicas don't collide, and neither does a
        replica with the terminating route of its last placement.

        Every replica of a deployment serves under the deployment's own name, so
        a ModelService fanning over them can rewrite one model name for the
        whole set rather than one per replica.

        A replica gets no endpoint while it waits, while its cluster has no
        hostname, while it isn't serving on its current cluster, or while it
        drains, so routing stops sending it requests before its pods go.
        Composing it any earlier routes traffic at pods still pulling images or
        loading weights, returning 503s during deployment and scale-up (#102).
        The endpoint appears on the reconcile that first observes the replica
        serving, and is withdrawn again if it stops, pulling a dead backend out
        of rotation. It isn't withdrawn when one of several copies fails: the
        endpoint picker routes only to ready pods, so the other copies keep
        serving.
        """
        for r in replicas:
            placement = r.placement
            if placement is None or r.draining:
                continue
            cluster = self.clusters.get(placement.clusterName)
            if cluster is None or not (cluster.status and cluster.status.gateway and cluster.status.gateway.hostname):
                continue
            if not self._condition(r, _REPLICA_SERVING):
                continue

            namespace = _namespace(self.xr.metadata)
            resource.update(
                self.rsp.desired.resources[name.endpoint_key(r.index)],
                mev1alpha1.ModelEndpoint(
                    metadata=metav1.ObjectMeta(
                        name=name.replica(_name(self.xr.metadata), r.index),
                        namespace=namespace,
                        labels=self._labels(r.index, cluster),
                    ),
                    spec=mev1alpha1.Spec(
                        origin=f"{_GATEWAY_SCHEME}://{cluster.status.gateway.hostname}",
                        api=mev1alpha1.Api(schema="OpenAI", prefix=f"/{namespace}/{r.remote_name}/v1"),
                        model=served_model_name(namespace, _name(self.xr.metadata)),
                    ),
                ),
            )

    def report_scaled_to_zero(self) -> None:
        """Report a deployment deliberately parked at zero replicas.

        Every condition reads True: at zero desired there is nothing left to
        schedule or to wait on, the same way a Kubernetes Deployment at zero
        replicas reports Available. The NoReplicasDesired reason is what separates
        a parked deployment from one that wants replicas and can't place them.
        """
        # Transition event while composed resources still exist; once they're
        # pruned the observed set is empty and the event stops.
        if self.req.observed.resources:
            response.normal(self.rsp, "Scaled to zero: removing all replicas")

        resource.update_status(
            self.rsp.desired.composite,
            v1alpha1.Status(replicas=v1alpha1.Replicas(total=0, ready=0, waiting=0)),
        )
        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_SCHEDULED,
                status="True",
                reason=CONDITION_REASON_NO_REPLICAS_DESIRED,
                message="0 replicas desired",
            ),
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_SERVING,
                status="True",
                reason=CONDITION_REASON_NO_REPLICAS_DESIRED,
                message="0 replicas desired",
            ),
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_READY,
                status="True",
                reason=CONDITION_REASON_NO_REPLICAS_DESIRED,
                message="0 replicas desired",
            ),
        )
        # An XR with no composed resources is trivially ready; make the parked
        # state explicit rather than leaning on that default.
        self.rsp.desired.composite.ready = fnv1.READY_TRUE

    def write_status(self, replicas: list[Replica]) -> None:
        """Write the deployment's replica counts: every replica, those ready, and those waiting."""
        status = v1alpha1.Status(
            replicas=v1alpha1.Replicas(
                total=len(replicas),
                ready=sum(1 for r in replicas if self._condition(r, "Ready")),
                waiting=sum(1 for r in replicas if r.placement is None),
            ),
        )
        resource.update_status(self.rsp.desired.composite, status)

    def derive_conditions(self, replicas: list[Replica]) -> None:
        """Derive ReplicasScheduled, ReplicasServing and ReplicasReady, and the
        deployment's Ready from them. Per-resource readiness is marked here too.

        ReplicasScheduled and ReplicasReady count against spec.replicas, so a
        deployment that could place only some of its replicas isn't Ready.
        ReplicasServing is True while any replica is serving and routed, so a
        degraded deployment still reports that it serves. Ready mirrors
        ReplicasReady, and also needs the referenced ModelCache resolved: a
        deployment that can't create a replacement replica isn't fully ready.
        """
        scheduled = self.derive_replicas_scheduled(replicas)
        self.derive_replicas_serving(replicas)
        all_ready = self.derive_replicas_ready(replicas)
        self.mark_endpoint_readiness(replicas)

        # When ready this is left unset, so Crossplane still holds the XR
        # unready until every composed replica and endpoint is.
        if not (scheduled and all_ready and self.can_create):
            self.rsp.desired.composite.ready = fnv1.READY_FALSE

    def derive_replicas_scheduled(self, replicas: list[Replica]) -> bool:
        """ReplicasScheduled: every desired replica has a placement.

        While any waits, it's False with the reason its binding gives for the
        oldest of them, or NoFleetScheduler if it has none. Otherwise it's True,
        with the reason PlacementFrozen while the FleetScheduler leaves any of
        them where it is because it can't read what its placement depends on.
        """
        desired = int(self.xr.spec.replicas)
        placed = sum(1 for r in replicas if r.placement is not None)
        # A replica this reconcile creates has no creation time, and is the
        # newest.
        waiting = sorted(
            (r for r in replicas if r.placement is None),
            key=lambda r: (r.observed is None, r.created.timestamp() if r.observed else 0, r.index),
        )
        frozen = sum(1 for r in replicas if r.placement is not None and r.placement.frozen is not None)
        scheduled = placed >= desired

        cache_ref = self.xr.spec.template.spec.modelCacheRef
        if len(replicas) < desired and cache_ref and not self.can_create:
            reason = CONDITION_REASON_CACHE_UNRESOLVED
            msg = f"{placed} of {desired} replicas scheduled: placement waits for ModelCache {cache_ref.name}"
        elif waiting:
            reason = waiting[0].waiting_reason
            msg = f"{placed} of {desired} replicas scheduled"
        elif frozen:
            reason = CONDITION_REASON_PLACEMENT_FROZEN
            msg = (
                f"{placed} of {desired} replicas scheduled, but {frozen} can't be rescheduled: "
                "see each replica's Scheduled condition"
            )
        else:
            reason = CONDITION_REASON_ALL_REPLICAS_SCHEDULED
            msg = f"{placed} of {desired} replicas scheduled"

        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_SCHEDULED,
                status="True" if scheduled else "False",
                reason=reason,
                message=msg,
            ),
        )
        return scheduled

    def derive_replicas_serving(self, replicas: list[Replica]) -> None:
        """ReplicasServing: at least one replica is serving and routed."""
        desired = int(self.xr.spec.replicas)
        placed = [r for r in replicas if r.placement is not None]
        routed = sum(1 for r in placed if self._routed(r))

        serving = [r for r in placed if self._condition(r, _REPLICA_SERVING)]
        if routed:
            reason = CONDITION_REASON_SERVING
        elif any(r.draining for r in serving):
            # A serving replica's endpoint is withdrawn while it drains.
            reason = CONDITION_REASON_DRAINING
        elif serving:
            # A serving replica gets no endpoint while its cluster's gateway
            # has no hostname.
            reason = CONDITION_REASON_WAITING_FOR_GATEWAY
        elif placed:
            reason = CONDITION_REASON_MODEL_STARTING
        else:
            reason = CONDITION_REASON_NO_REPLICAS_SCHEDULED

        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_SERVING,
                status="True" if routed else "False",
                reason=reason,
                message=f"{routed} of {desired} replicas serving",
            ),
        )

    def derive_replicas_ready(self, replicas: list[Replica]) -> bool:
        """ReplicasReady: every desired replica is at full capacity and routed."""
        desired = int(self.xr.spec.replicas)
        placed = [r for r in replicas if r.placement is not None]
        replicas_ready = 0
        for r in placed:
            if not self._condition(r, "Ready"):
                continue
            self.rsp.desired.resources[name.replica_key(r.index)].ready = fnv1.READY_TRUE
            if self._routed(r):
                replicas_ready += 1

        all_ready = replicas_ready >= desired
        # A replica that serves without being Ready has lost copies, or has
        # copies it hasn't brought up.
        degraded = any(self._condition(r, _REPLICA_SERVING) and not self._condition(r, "Ready") for r in placed)
        unrouted = [r for r in placed if self._condition(r, _REPLICA_SERVING) and not self._routed(r)]
        if not placed:
            reason = CONDITION_REASON_NO_REPLICAS_SCHEDULED
        elif all_ready:
            reason = CONDITION_REASON_ALL_REPLICAS_READY
        elif degraded:
            reason = CONDITION_REASON_DEGRADED
        elif any(r.draining for r in unrouted):
            reason = CONDITION_REASON_DRAINING
        elif unrouted:
            reason = CONDITION_REASON_WAITING_FOR_GATEWAY
        elif replicas_ready == len(placed):
            # Every placed replica is ready; the rest wait for a cluster.
            reason = CONDITION_REASON_WAITING_FOR_CLUSTER
        else:
            reason = CONDITION_REASON_MODEL_STARTING

        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_READY,
                status="True" if all_ready else "False",
                reason=reason,
                message=f"{replicas_ready} of {desired} replicas ready",
            ),
        )
        return all_ready

    def _condition(self, r: Replica, typ: str) -> bool:
        """Whether the replica's condition typ is True about its current placement.

        A replica's conditions persist when its binding places it elsewhere,
        until its own function reconciles it there. The function writes
        status.scheduledTime with the conditions, so while it doesn't match the
        binding's, the conditions are about a placement the replica has left.
        """
        placement = r.placement
        if r.observed is None or r.observed.status is None or placement is None:
            return False
        if r.observed.status.scheduledTime != placement.scheduledTime:
            return False
        c = next((c for c in r.observed.status.conditions or [] if c.type == typ), None)
        return c is not None and c.status == "True"

    def _routed(self, r: Replica) -> bool:
        """Whether this reconcile composed the replica's ModelEndpoint."""
        return name.endpoint_key(r.index) in self.rsp.desired.resources

    def mark_endpoint_readiness(self, replicas: list[Replica]) -> None:
        """Mark each composed ModelEndpoint Ready when observed Ready."""
        for r in replicas:
            key = name.endpoint_key(r.index)
            if key not in self.rsp.desired.resources:
                continue
            if resource.get_condition(self.req.observed.resources.get(key), "Ready").status == "True":
                self.rsp.desired.resources[key].ready = fnv1.READY_TRUE
