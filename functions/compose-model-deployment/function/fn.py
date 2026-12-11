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

This function discovers InferenceClusters, matches the deployment's
engines against available capacity, creates a ModelReplica per
selected cluster, and creates one ModelEndpoint per replica for
ModelService to route to.
"""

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
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from function import cel, name, native_interface, scheduling

# Condition types and reasons for the ModelDeployment XR.
CONDITION_TYPE_REPLICAS_SCHEDULED = "ReplicasScheduled"
CONDITION_TYPE_REPLICAS_SERVING = "ReplicasServing"
CONDITION_TYPE_REPLICAS_READY = "ReplicasReady"
# ModelCacheResolved reports whether the referenced ModelCache could be read.
# It's independent of ReplicasScheduled: a deployment can hold retained replicas
# (scheduled) while its cache is momentarily unresolved (not resolved).
CONDITION_TYPE_MODEL_CACHE_RESOLVED = "ModelCacheResolved"

CONDITION_REASON_NO_CLUSTERS = "NoClusters"
CONDITION_REASON_CACHE_RESOLVED = "ModelCacheResolved"
CONDITION_REASON_CACHE_UNRESOLVED = "ModelCacheUnresolved"
CONDITION_REASON_CACHE_NOT_FOUND = "ModelCacheNotFound"
CONDITION_REASON_INSUFFICIENT_CAPACITY = "InsufficientCapacity"
CONDITION_REASON_NO_CACHE_STORAGE = "NoCacheStorage"
CONDITION_REASON_INVALID_NODE_SELECTOR = "InvalidNodeSelector"
CONDITION_REASON_INVALID_TEMPLATE = "InvalidTemplate"
CONDITION_REASON_REPLICAS_CREATED = "ReplicasCreated"
CONDITION_REASON_SCHEDULING = "Scheduling"
CONDITION_REASON_NO_REPLICAS_SCHEDULED = "NoReplicasScheduled"
CONDITION_REASON_ALL_REPLICAS_READY = "AllReplicasReady"
CONDITION_REASON_SERVING = "Serving"
CONDITION_REASON_DEGRADED = "Degraded"
CONDITION_REASON_WAITING_FOR_GATEWAY = "WaitingForGateway"
CONDITION_REASON_MODEL_STARTING = "ModelStarting"
CONDITION_REASON_NO_REPLICAS_DESIRED = "NoReplicasDesired"

# Label keys stamped on the ModelReplicas and ModelEndpoints this function
# composes, identifying the deployment and cluster they belong to.
_LABEL_CLUSTER = "modelplane.ai/cluster"
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"
# Per-cluster-local index distinguishing co-located replicas of one deployment.
# Read back by the scheduler to reconstruct a replica's (cluster, index)
# identity from observed state. Not an ordering - just a collision breaker.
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


def _inference_cluster(
    ic: icv1alpha1.InferenceCluster,
) -> icv1alpha1.InferenceCluster:
    """Return a copy with status fields defaulted."""
    ic = ic.model_copy(deep=True)
    ic.status = ic.status or icv1alpha1.Status()
    ic.status.providerConfigRef = ic.status.providerConfigRef or icv1alpha1.ProviderConfigRef()
    ic.status.gateway = ic.status.gateway or icv1alpha1.Gateway()
    ic.status.schedulablePools = ic.status.schedulablePools or []
    return ic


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

        # Required resources — set by resolve_inputs.
        self.clusters = []
        self.all_replicas = []

        # Whether the scheduler may place NEW replicas this reconcile. Cleared
        # when a referenced ModelCache can't be resolved: we keep retained
        # replicas but don't spread new ones onto clusters that might be outside
        # the (then-unknown) cache footprint. Set by resolve_inputs.
        self.fill = True
        self.template_error: str | None = None
        self.accepted_specs: dict[str, mrv1alpha1.SpecModel1] = {}

    def compose(self) -> None:
        # 0 desired parks the deployment: compose no replicas or endpoints so
        # Crossplane prunes the existing ones. Handled before resolve_inputs
        # because a parked deployment needs no clusters - going through the
        # normal path would misreport it as NoClusters or InsufficientCapacity.
        if int(self.xr.spec.replicas) == 0:
            self.report_scaled_to_zero()
            return
        if not self.resolve_inputs():
            return
        try:
            matched = self.schedule()
        except cel.CELCompileError as e:
            # A malformed nodeSelector CEL selector is a user error. Surface it
            # and stop - we can't schedule without valid selectors.
            response.set_conditions(
                self.rsp,
                resource.Condition(
                    typ=CONDITION_TYPE_REPLICAS_SCHEDULED,
                    status="False",
                    reason=CONDITION_REASON_INVALID_NODE_SELECTOR,
                    message=f"Invalid nodeSelector CEL expression: {e}",
                ),
            )
            response.warning(self.rsp, f"Invalid nodeSelector CEL expression: {e}")
            self.rsp.desired.composite.ready = fnv1.READY_FALSE
            return
        self.compose_replicas(matched)
        self.compose_endpoints(matched)
        self.write_status(matched)
        self.derive_conditions(matched)

    def resolve_inputs(self) -> bool:
        """Declare and fetch required resources. Returns False if critical
        inputs are missing."""
        # Candidate clusters are those matching the deployment's own
        # clusterSelector, narrowed further to where the referenced ModelCache
        # stages its weights. Both selectors are matchLabels (AND semantics), so
        # the candidate set is their intersection, further narrowed below to the
        # clusters with cache storage. Constraining placement to the cache's
        # footprint keeps a replica from landing on a cluster the cache never
        # staged to, where its PVC wouldn't exist and the pod would be stuck on a
        # volume mount (#186).
        cache_resolved = False
        clusters_match_labels = None
        if self.xr.spec.template.spec.clusterSelector and self.xr.spec.template.spec.clusterSelector.matchLabels:
            clusters_match_labels = dict(self.xr.spec.template.spec.clusterSelector.matchLabels)

        if self.xr.spec.template.spec.modelCacheRef:
            resolution, cache_match_labels = self.resolve_cache_footprint(self.xr.spec.template.spec.modelCacheRef)
            if resolution is Resolution.PRESENT:
                cache_resolved = True
                # The cache resolved, so its footprint is known; merge its labels
                # so new replicas land only where it stages. Empty labels (the
                # cache stages everywhere) add no constraint.
                if cache_match_labels:
                    clusters_match_labels = {**(clusters_match_labels or {}), **cache_match_labels}
            else:
                # A referenced cache we couldn't read leaves the footprint
                # unknown. Keep retained replicas where they are (retain ignores
                # fill) but don't place new ones onto clusters the cache might
                # not stage to; we'd risk pinning a replica outside the footprint
                # that retain then holds. resolve_cache_footprint surfaced why;
                # placement resumes once the cache resolves.
                self.fill = False

        # require_resources with no match field matches every resource of the
        # kind, so an unset selector leaves all clusters as candidates.
        response.require_resources(
            self.rsp,
            name="clusters",
            api_version="modelplane.ai/v1alpha1",
            kind="InferenceCluster",
            match_labels=clusters_match_labels,
        )
        # Match all ModelReplicas (across all deployments) so the scheduler can
        # account for capacity already consumed by other deployments.
        response.require_resources(
            self.rsp,
            name="all-replicas",
            api_version="modelplane.ai/v1alpha1",
            kind="ModelReplica",
        )

        cluster_dicts = request.get_required_resources(self.req, "clusters")
        replica_dicts = request.get_required_resources(self.req, "all-replicas")

        if not cluster_dicts:
            response.set_conditions(
                self.rsp,
                resource.Condition(
                    typ=CONDITION_TYPE_REPLICAS_SCHEDULED,
                    status="False",
                    reason=CONDITION_REASON_NO_CLUSTERS,
                ),
            )
            response.warning(self.rsp, "No InferenceClusters found")
            # Nothing is composed with no cluster to schedule onto, and an XR
            # with no composed resources would otherwise be trivially ready.
            self.rsp.desired.composite.ready = fnv1.READY_FALSE
            return False

        self.clusters = [_inference_cluster(icv1alpha1.InferenceCluster.model_validate(c)) for c in cluster_dicts]
        self.all_replicas = [mrv1alpha1.ModelReplica.model_validate(r) for r in replica_dicts]

        # compose-model-cache stages a cache only onto the clusters its selector
        # matches that report cache storage in status.cache, since the cache's
        # PVC needs an RWX StorageClass. A cluster without one isn't a candidate,
        # so a replica already on one is re-placed, as it is when the cache's
        # selector stops matching its cluster.
        if cache_resolved:
            self.clusters = [
                c for c in self.clusters if c.status and c.status.cache and c.status.cache.storageClassName
            ]

        return True

    def resolve_cache_footprint(self, ref: v1alpha1.ModelCacheRef) -> tuple[Resolution, dict[str, str] | None]:
        """Resolve the cluster footprint of the ModelCache named by ref.

        Returns a (Resolution, matchLabels) pair:

        * PRESENT - the referenced cache was read. matchLabels is its
          clusterSelector labels, possibly empty (the cache stages everywhere).
          New replicas may be placed.
        * UNRESOLVED / ABSENT - the cache couldn't be read, either because
          Crossplane hasn't fetched it yet (UNRESOLVED) or because it doesn't
          exist (ABSENT). matchLabels is None and the footprint is unknown, so
          the caller holds off placing new replicas.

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

    def retain_accepted(self) -> list[scheduling.Candidate]:
        """Hold valid children only when no selected stack accepts the new template."""
        template = self.xr.spec.template.spec.model_dump(exclude_none=True)
        stacks = {c.spec.stack or "Standard" for c in self.clusters}
        if any(native_interface.compatible(template, stack) for stack in stacks):
            return []

        # A missing requested stack is a placement failure, not an invalid edit.
        router = (template.get("serving") or {}).get("router")
        requested = {"Dynamo": {"Dynamo"}, "EndpointPicker": {"Standard"}}.get(router, stacks)
        errors = [
            f"{stack}: {error}"
            for stack in sorted(stacks & requested)
            if (error := native_interface.validation_error(template, stack))
        ]
        if not errors:
            return []

        replicas = {}
        for key, observed in self.req.observed.resources.items():
            raw = resource.struct_to_dict(observed.resource)
            if raw.get("kind") != "ModelReplica":
                continue
            replica = mrv1alpha1.ModelReplica.model_validate(raw)
            candidate = scheduling.Candidate(name=replica.spec.clusterName, index=scheduling._replica_index(replica))
            if (
                key == name.replica_key(candidate)
                and _namespace(replica.metadata) == _namespace(self.xr.metadata)
                and _name(replica.metadata) == name.replica(_name(self.xr.metadata), candidate)
            ):
                replicas[key] = replica
        retained = scheduling.retain_accepted(self.xr, self.clusters, list(replicas.values()))
        if retained:
            self.template_error = "Invalid template; keeping accepted replicas. " + "; ".join(errors)
            self.accepted_specs = {name.replica_key(c): replicas[name.replica_key(c)].spec for c in retained}
            response.warning(self.rsp, self.template_error)
        return retained

    def schedule(self) -> list[scheduling.Candidate]:
        """Match the deployment's engines against available clusters."""
        if retained := self.retain_accepted():
            return retained
        matched = scheduling.schedule(self.xr, self.clusters, self.all_replicas, fill=self.fill)

        # Transition: emit which clusters were matched (first time only). A
        # cluster can host several replicas, so report it once.
        if not matched:
            return matched
        prev_replica_count = sum(1 for c in matched if name.replica_key(c) in self.req.observed.resources)
        if prev_replica_count == 0:
            matched_names = sorted({c.name for c in matched})
            response.normal(
                self.rsp,
                f"Scheduled {len(matched)} replicas across {len(matched_names)} clusters: {', '.join(matched_names)}",
            )

        return matched

    def _child_labels(self, cluster_info: scheduling.Candidate) -> dict[str, str]:
        """Labels for a composed ModelReplica or ModelEndpoint.

        The user's template labels first, then the cluster's placement labels,
        then the labels Modelplane manages, so a managed key always wins over a
        colliding one (the XRD also rejects template labels under the
        modelplane.ai/ prefix, and placement labels likewise).

        The cluster's placement labels are what let a ModelService select
        endpoints by where they are: the fact is declared once on the
        InferenceCluster and inherited by everything composed there. A cluster's
        labels beat the deployment's own template labels on a collision, because
        the cluster is the authority on where it is.
        """
        metadata = self.xr.spec.template.metadata
        labels = dict((metadata.labels if metadata else None) or {})
        labels.update(cluster_info.placement_labels)
        labels[_LABEL_DEPLOYMENT] = _name(self.xr.metadata)
        labels[_LABEL_CLUSTER] = cluster_info.name
        labels[_LABEL_INDEX] = str(cluster_info.index)
        return labels

    def compose_replicas(self, matched: list[scheduling.Candidate]) -> None:
        """Compose a ModelReplica per matched cluster.

        Each replica mirrors the deployment's engines with the scheduler's
        per-engine placement resolved onto them, and is pinned to a specific
        cluster via spec.clusterName. Once composed, the pin is stable - the
        scheduler retains the assignment across reconciles. See
        scheduling.schedule for the retain-then-place logic.
        """
        # Index the deployment's engines by name so each placement (keyed by
        # engine name) can be joined with its template and member shape.
        engines_by_name = {e.name: e for e in self.xr.spec.template.spec.engines}

        for cluster_info in matched:
            replica_key = name.replica_key(cluster_info)

            replica = mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name=name.replica(_name(self.xr.metadata), cluster_info),
                    namespace=_namespace(self.xr.metadata),
                    labels=self._child_labels(cluster_info),
                ),
                spec=self.accepted_specs.get(replica_key)
                or mrv1alpha1.SpecModel1(
                    clusterName=cluster_info.name,
                    engines=[self._replica_engine(engines_by_name[ep.name], ep) for ep in cluster_info.engines],
                ),
            )
            if replica_key in self.accepted_specs:
                resource.update(self.rsp.desired.resources[replica_key], replica)
                continue
            if self.xr.spec.template.spec.modelCacheRef:
                replica.spec.modelCacheRef = mrv1alpha1.ModelCacheRef(
                    name=self.xr.spec.template.spec.modelCacheRef.name
                )
            # The replica backend reads serving to pick unified vs. disaggregated
            # routing; copy it down unchanged.
            if self.xr.spec.template.spec.serving:
                replica.spec.serving = mrv1alpha1.Serving.model_validate(
                    self.xr.spec.template.spec.serving.model_dump(exclude_unset=True)
                )
            resource.update(self.rsp.desired.resources[replica_key], replica)

    def _replica_engine(self, engine: v1alpha1.Engine, placement: scheduling.EnginePlacement) -> mrv1alpha1.Engine:
        """Build a ModelReplica engine from a deployment engine + placement.

        The engine keeps its name, copies, phase, and member templates verbatim;
        the scheduler supplies each member's pool (nodePoolName) and resolved
        claim: DRA device requests. A member that claims nothing - no
        nodeSelector, or only synthetic devices matched - carries only its pool
        pin; the scheduler guarantees at least one member of every engine
        carries requests.
        """
        served = served_model_name(_namespace(self.xr.metadata), _name(self.xr.metadata))
        members = []
        for member, mp in zip(engine.members, placement.members, strict=True):
            template = mrv1alpha1.Template.model_validate(member.template.model_dump(exclude_unset=True))
            _inject_served_model_name(template, served)
            replica_member = mrv1alpha1.Member(
                role=member.role,
                nodePoolName=mp.pool,
                template=template,
            )
            # A claimless member omits deviceRequests rather than carrying an
            # empty list; setting [] would serialize a literal empty array into
            # the composed manifest.
            if mp.device_requests:
                replica_member.deviceRequests = [
                    mrv1alpha1.DeviceRequest(
                        name=r.name,
                        deviceClassName=r.device_class_name,
                        count=r.count,
                        selectors=[mrv1alpha1.Selector(cel=c) for c in r.cel_selectors],
                    )
                    for r in mp.device_requests
                ]
            # Only a Worker carries the worker block, and only when the user
            # set one. Setting worker=None explicitly would serialize a literal
            # null into the composed manifest rather than omitting the field.
            if member.worker is not None:
                replica_member.worker = mrv1alpha1.Worker(nodes=member.worker.nodes)
            members.append(replica_member)
        replica_engine = mrv1alpha1.Engine(
            name=engine.name,
            copies=engine.copies,
            members=members,
        )
        # phase is only set under PrefillDecode serving; omit it otherwise so it
        # doesn't serialize a null into the composed ModelReplica.
        if engine.phase is not None:
            replica_engine.phase = engine.phase
        return replica_engine

    def compose_endpoints(self, matched: list[scheduling.Candidate]) -> None:
        """Compose one ModelEndpoint per matched replica.

        Endpoints carry the deployment name as a label so a ModelService can
        select them. Each describes its replica the way an external provider
        would be described by hand: an origin, the path its API is served under,
        and the name the backend knows the model by.

        The origin is the cluster gateway's hostname, never its address. Envoy
        AI Gateway applies per-backend model rewriting, credentials and priority
        failover only when every backend in a route is addressed by hostname;
        given an address it keeps passing traffic and silently stops applying
        them. The path is per-replica, matching the HTTPRoute
        compose-model-replica composes on the cluster gateway, so co-located
        replicas don't collide.

        Every replica of a deployment serves under the deployment's own name, so
        a ModelService fanning over them can rewrite one model name for the
        whole set rather than one per replica.

        A replica whose cluster has no hostname gets no endpoint, and so does
        one whose ModelReplica isn't serving. A replica is serving once at least
        one copy of each of its engines is ready and its endpoint picker and the
        routing in front of them are in place. Composing it any earlier routes
        traffic at pods still pulling images or loading weights, returning 503s
        during deployment and scale-up (#102). The endpoint appears on the
        reconcile that first observes the replica serving, and is withdrawn
        again if it stops, pulling a dead backend out of rotation. It isn't
        withdrawn when one of several copies fails: the endpoint picker routes
        only to ready pods, so the other copies keep serving.
        """
        for cluster_info in matched:
            if not cluster_info.gateway_hostname:
                continue

            replica_observed = self.req.observed.resources.get(name.replica_key(cluster_info))
            if resource.get_condition(replica_observed, _REPLICA_SERVING).status != "True":
                continue

            # The replica name (== the ModelReplica and the backend's workload
            # resources) is the per-placement routing key. Must match the name
            # composed in compose_replicas so routing lands on this replica.
            replica_name = name.replica(_name(self.xr.metadata), cluster_info)
            namespace = _namespace(self.xr.metadata)
            endpoint_key = name.endpoint_key(cluster_info)

            resource.update(
                self.rsp.desired.resources[endpoint_key],
                mev1alpha1.ModelEndpoint(
                    metadata=metav1.ObjectMeta(
                        name=replica_name,
                        namespace=namespace,
                        labels=self._child_labels(cluster_info),
                    ),
                    spec=mev1alpha1.Spec(
                        origin=f"{_GATEWAY_SCHEME}://{cluster_info.gateway_hostname}",
                        api=mev1alpha1.Api(
                            schema="OpenAI",
                            prefix=f"/{namespace}/{replica_name}/v1",
                        ),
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
            v1alpha1.Status(replicas=v1alpha1.Replicas(total=0, ready=0)),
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

    def write_status(self, matched: list[scheduling.Candidate]) -> None:
        """Write deployment status: replica counts."""
        replicas_ready = sum(
            1
            for c in matched
            if resource.get_condition(self.req.observed.resources.get(name.replica_key(c)), "Ready").status == "True"
        )

        status = v1alpha1.Status(
            replicas=v1alpha1.Replicas(total=len(matched), ready=replicas_ready),
        )
        resource.update_status(self.rsp.desired.composite, status)

    def derive_conditions(self, matched: list[scheduling.Candidate]) -> None:
        """Derive ReplicasScheduled, ReplicasServing and ReplicasReady, and the
        deployment's Ready from them. Per-resource readiness is marked here too.

        ReplicasScheduled and ReplicasReady count against spec.replicas, so a
        deployment that could place only some of its replicas isn't Ready.
        ReplicasServing is True while any replica is serving and routed, so a
        degraded deployment still reports that it serves. Ready mirrors
        ReplicasReady, and also needs the referenced ModelCache resolved: a
        deployment that can't place a replacement replica isn't fully ready.
        """
        scheduled = self.derive_replicas_scheduled(matched)
        self.derive_replicas_serving(matched)
        all_ready = self.derive_replicas_ready(matched)
        self.mark_endpoint_readiness(matched)

        # When ready this is left unset, so Crossplane still holds the XR
        # unready until every composed replica and endpoint is.
        if not (scheduled and all_ready and self.fill):
            self.rsp.desired.composite.ready = fnv1.READY_FALSE

    def derive_replicas_scheduled(self, matched: list[scheduling.Candidate]) -> bool:
        """ReplicasScheduled: every desired replica placed and created."""
        desired = int(self.xr.spec.replicas)
        created = sum(1 for c in matched if name.replica_key(c) in self.req.observed.resources)
        scheduled = created >= desired

        cache_ref = self.xr.spec.template.spec.modelCacheRef
        if self.template_error:
            scheduled = False
            reason = CONDITION_REASON_INVALID_TEMPLATE
            msg = self.template_error
        elif not matched and cache_ref and not self.clusters:
            # Some cluster matched, or resolve_inputs would have stopped, so only
            # the cache storage filter can have emptied the candidates.
            reason = CONDITION_REASON_NO_CACHE_STORAGE
            msg = f"0 of {desired} replicas scheduled: no candidate cluster has storage for ModelCache {cache_ref.name}"
        elif len(matched) < desired and not self.fill and cache_ref:
            reason = CONDITION_REASON_CACHE_UNRESOLVED
            msg = f"{len(matched)} of {desired} replicas scheduled: placement waits for ModelCache {cache_ref.name}"
        elif not matched:
            reason = CONDITION_REASON_INSUFFICIENT_CAPACITY
            msg = f"0 of {desired} replicas scheduled (checked {len(self.clusters)} clusters)"
        elif len(matched) < desired:
            reason = CONDITION_REASON_INSUFFICIENT_CAPACITY
            msg = f"Scheduled {len(matched)} of {desired} replicas (checked {len(self.clusters)} clusters)"
        elif scheduled:
            reason = CONDITION_REASON_REPLICAS_CREATED
            msg = f"Scheduled {len(matched)} of {desired} replicas"
        else:
            reason = CONDITION_REASON_SCHEDULING
            msg = f"Created {created} of {desired} replicas"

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

    def derive_replicas_serving(self, matched: list[scheduling.Candidate]) -> None:
        """ReplicasServing: at least one replica is serving and routed."""
        desired = int(self.xr.spec.replicas)
        routed = sum(1 for c in matched if self._routed(c))

        if routed:
            reason = CONDITION_REASON_SERVING
        elif any(self._replica_condition(c, _REPLICA_SERVING) for c in matched):
            # A serving replica gets no endpoint while its cluster's gateway
            # has no hostname.
            reason = CONDITION_REASON_WAITING_FOR_GATEWAY
        elif matched:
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

    def derive_replicas_ready(self, matched: list[scheduling.Candidate]) -> bool:
        """ReplicasReady: every desired replica is at full capacity and routed."""
        desired = int(self.xr.spec.replicas)
        replicas_ready = 0
        for c in matched:
            if not self._replica_condition(c, "Ready"):
                continue
            self.rsp.desired.resources[name.replica_key(c)].ready = fnv1.READY_TRUE
            if self._routed(c):
                replicas_ready += 1

        all_ready = replicas_ready >= desired
        # A replica that serves without being Ready has lost copies, or has
        # copies it hasn't brought up.
        degraded = any(
            self._replica_condition(c, _REPLICA_SERVING) and not self._replica_condition(c, "Ready") for c in matched
        )

        unrouted = any(self._replica_condition(c, _REPLICA_SERVING) and not self._routed(c) for c in matched)
        msg = f"{replicas_ready} of {desired} replicas ready"
        if self.template_error:
            all_ready = False
            reason = CONDITION_REASON_INVALID_TEMPLATE
            msg = self.template_error
        elif not matched:
            reason = CONDITION_REASON_NO_REPLICAS_SCHEDULED
        elif all_ready:
            reason = CONDITION_REASON_ALL_REPLICAS_READY
        elif degraded:
            reason = CONDITION_REASON_DEGRADED
        elif unrouted:
            reason = CONDITION_REASON_WAITING_FOR_GATEWAY
        elif replicas_ready == len(matched):
            # Every placed replica is ready; the rest couldn't be placed.
            reason = CONDITION_REASON_SCHEDULING
        else:
            reason = CONDITION_REASON_MODEL_STARTING

        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_REPLICAS_READY,
                status="True" if all_ready else "False",
                reason=reason,
                message=msg,
            ),
        )
        return all_ready

    def _replica_condition(self, candidate: scheduling.Candidate, typ: str) -> bool:
        """Whether the replica placed on candidate has condition typ True."""
        observed = self.req.observed.resources.get(name.replica_key(candidate))
        return resource.get_condition(observed, typ).status == "True"

    def _routed(self, candidate: scheduling.Candidate) -> bool:
        """Whether this reconcile composed the replica's ModelEndpoint."""
        return name.endpoint_key(candidate) in self.rsp.desired.resources

    def mark_endpoint_readiness(self, matched: list[scheduling.Candidate]) -> None:
        """Mark each composed ModelEndpoint Ready when observed Ready."""
        for c in matched:
            endpoint_key = name.endpoint_key(c)
            if endpoint_key not in self.rsp.desired.resources:
                continue
            if resource.get_condition(self.req.observed.resources.get(endpoint_key), "Ready").status == "True":
                self.rsp.desired.resources[endpoint_key].ready = fnv1.READY_TRUE
