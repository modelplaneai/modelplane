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

"""Compose a FleetScheduler.

A FleetScheduler places the ModelReplicas of the namespaces it selects onto the
InferenceClusters it selects, and records each decision in a
ModelReplicaBinding named after the replica. Each pass plans every replica it
selects (see scheduling), starting from the bindings it composed last pass. It
also composes a ClusterUsage for each ModelPriorityClass a placed replica's
pods take, so the class can't be deleted while a cluster needs it, and one of
the scheduler itself while it places any replica.
"""

import datetime
import typing
from collections.abc import Callable

import grpc
import pydantic
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.fleetscheduler import v1alpha1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelpriorityclass import v1alpha1 as mpcv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.crossplane.protection.clusterusage import v1beta1 as cuv1beta1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from function import metadata, scheduling

# The names this function requires each kind of input under.
_REQUIRED_CLUSTERS = "clusters"
_REQUIRED_REPLICAS = "replicas"
_REQUIRED_PRIORITY_CLASSES = "priority-classes"
_REQUIRED_NAMESPACES = "namespaces"

# compose-model-deployment labels each ModelReplica with these, and its binding
# carries them so the deployment can select its replicas' bindings.
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"
_LABEL_INDEX = "modelplane.ai/replica-index"
# The FleetScheduler that composed a binding, and the cluster it places its
# replica on, if it does.
_LABEL_FLEET_SCHEDULER = "modelplane.ai/fleet-scheduler"
_LABEL_CLUSTER = "modelplane.ai/cluster"

# How often Crossplane runs the function when no deadline is sooner, and the
# soonest it asks to be run again. A TTL of zero would ask for no requeue.
_DEFAULT_TTL = response.DEFAULT_TTL
_MIN_TTL = datetime.timedelta(seconds=1)

# The longest the function waits to run again while any replica waits, holds
# room or drains. Crossplane rate limits the watch events that run a composite
# resource, and during a rollout drops a FleetScheduler's. It never drops a
# requeue after a response's TTL. A pass takes seconds at a few hundred
# replicas, so a shorter TTL would keep the function permanently busy, and
# cluster state reaches the fleet seconds late anyway.
_BUSY_TTL = datetime.timedelta(seconds=10)

# The composed resource name of the ClusterUsage that blocks the scheduler's
# deletion while it places replicas.
_DELETION_GUARD = "usage-fleetscheduler"

_Model = typing.TypeVar("_Model", bound=pydantic.BaseModel)


def now() -> datetime.datetime:
    """The time, to the second.

    Kubernetes records a condition's lastTransitionTime to the second, and the
    plan compares those with the times this function writes.
    """
    return datetime.datetime.now(tz=datetime.UTC).replace(microsecond=0)


def binding_key(namespace: str, name: str) -> str:
    """The composed resource name of the binding of the replica namespace/name.

    A namespace can't contain a dot, so no two replicas share a key.
    """
    return f"binding-{namespace}.{name}"


def usage_key(priority_class: str) -> str:
    """The composed resource name of the ClusterUsage of a ModelPriorityClass."""
    return f"usage-modelpriorityclass-{priority_class}"


class FunctionRunner(grpcv1.FunctionRunnerServiceServicer):
    """A FunctionRunner handles gRPC RunFunctionRequests."""

    def __init__(self, clock: Callable[[], datetime.datetime] = now) -> None:
        """Create a new FunctionRunner that tells the time with clock."""
        self.log = logging.get_logger()
        self.clock = clock

    async def RunFunction(
        self, req: fnv1.RunFunctionRequest, _: grpc.aio.ServicerContext | None
    ) -> fnv1.RunFunctionResponse:  # ty: ignore[invalid-method-override]  # the generated grpc servicer base is untyped
        """Run the function."""
        log = self.log.bind(tag=req.meta.tag)
        log.info("Running function")

        rsp = response.to(req)
        Composer(req, rsp, self.clock()).compose()
        return rsp


class Composer:
    """Composes one FleetScheduler's bindings and usages, and reports its status."""

    def __init__(self, req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse, now: datetime.datetime) -> None:
        """Create a Composer for one run of the function, at now."""
        self.req = req
        self.rsp = rsp
        self.now = now
        self.xr = v1alpha1.FleetScheduler.model_validate(resource.struct_to_dict(req.observed.composite.resource))

    def compose(self) -> None:
        """Plan the replicas the scheduler selects, and compose a binding for each.

        Crossplane deletes any composed resource a function stops returning,
        which would stop the replica it binds. So until every input has arrived
        the function returns what it observed, unchanged. An input that doesn't
        match its schema is skipped with a warning, and the plan leaves what it
        affects as it is (see scheduling.plan).
        """
        required = {
            _REQUIRED_CLUSTERS: ("modelplane.ai/v1alpha1", "InferenceCluster"),
            _REQUIRED_REPLICAS: ("modelplane.ai/v1alpha1", "ModelReplica"),
            _REQUIRED_PRIORITY_CLASSES: ("modelplane.ai/v1alpha1", "ModelPriorityClass"),
            _REQUIRED_NAMESPACES: ("v1", "Namespace"),
        }
        for name, (api_version, kind) in required.items():
            response.require_resources(self.rsp, name=name, api_version=api_version, kind=kind)
        if any(name not in self.req.required_resources for name in required):
            self.keep_observed()
            return

        clusters, bad_clusters = self.parse(
            icv1alpha1.InferenceCluster, request.get_required_resources(self.req, _REQUIRED_CLUSTERS)
        )
        replicas, bad_replicas = self.parse(
            mrv1alpha1.ModelReplica, request.get_required_resources(self.req, _REQUIRED_REPLICAS)
        )
        classes, bad_classes = self.parse(
            mpcv1alpha1.ModelPriorityClass, request.get_required_resources(self.req, _REQUIRED_PRIORITY_CLASSES)
        )
        bindings, bad_bindings = self.parse(
            mrbv1alpha1.ModelReplicaBinding,
            [
                d
                for d in (resource.struct_to_dict(o.resource) for o in self.req.observed.resources.values())
                if d.get("kind") == "ModelReplicaBinding"
            ],
        )
        namespaces = [
            metav1.ObjectMeta.model_validate(n.get("metadata", {}))
            for n in request.get_required_resources(self.req, _REQUIRED_NAMESPACES)
        ]
        invalid = scheduling.Invalid(
            clusters={metadata.name(m) for m in bad_clusters},
            classes={metadata.name(m) for m in bad_classes},
            replicas={(metadata.namespace(m), metadata.name(m)) for m in bad_replicas},
            bindings={(metadata.namespace(m), metadata.name(m)) for m in bad_bindings},
        )

        decisions = scheduling.plan(
            clusters,
            replicas,
            bindings,
            {metadata.name(c.metadata): c.spec for c in classes},
            invalid,
            self.policy(namespaces),
            self.now,
        )
        self.compose_bindings(decisions, [r.metadata or metav1.ObjectMeta() for r in replicas] + bad_replicas)
        for ns, name in sorted(invalid.bindings):
            self.keep(binding_key(ns, name))
        self.compose_usages(decisions)
        self.compose_deletion_guard(decisions, invalid.bindings)
        self.write_status(decisions)
        self.request_requeue(decisions)
        self.rsp.desired.composite.ready = fnv1.READY_TRUE

    def policy(self, namespaces: list[metav1.ObjectMeta]) -> scheduling.Policy:
        """What the FleetScheduler's spec asks of the plan, given every namespace."""
        spec = self.xr.spec
        selector = spec.namespaceSelector
        return scheduling.Policy(
            cluster_labels=dict(spec.clusterSelector.matchLabels or {}) if spec.clusterSelector else {},
            namespaces={
                metadata.name(n) for n in namespaces if not selector or metadata.matches(selector.matchLabels or {}, n)
            },
            timeout=_seconds(spec.placement.timeoutSeconds if spec.placement else None, "placement.timeoutSeconds"),
            drain=_seconds(spec.drain.periodSeconds if spec.drain else None, "drain.periodSeconds"),
        )

    def parse(self, model: type[_Model], items: list[dict]) -> tuple[list[_Model], list[metav1.ObjectMeta]]:
        """Parse each of items as model, and warn about each that doesn't match it.

        Returns the items that match, and the metadata of those that don't.
        """
        parsed: list[_Model] = []
        skipped: list[metav1.ObjectMeta] = []
        for d in items:
            try:
                parsed.append(model.model_validate(d))
            except pydantic.ValidationError as err:
                meta = metav1.ObjectMeta.model_validate(d.get("metadata", {}))
                skipped.append(meta)
                name = f"{meta.namespace}/{metadata.name(meta)}" if meta.namespace else metadata.name(meta)
                # The first line of a ValidationError counts its errors and
                # names the model, such as "1 validation error for
                # ModelReplica".
                response.warning(
                    self.rsp,
                    f"Skipping {d.get('kind')} {name}, which doesn't match its schema: {str(err).splitlines()[0]}",
                )
        return parsed, skipped

    def keep_observed(self) -> None:
        """Return every observed composed resource, and the scheduler's status, as they are."""
        if self.xr.status is not None and self.xr.status.replicas is not None:
            resource.update_status(self.rsp.desired.composite, v1alpha1.Status(replicas=self.xr.status.replicas))
        for key in self.req.observed.resources:
            self.keep(key)

    def keep(self, key: str) -> None:
        """Return an observed composed resource as it is."""
        d = resource.struct_to_dict(self.req.observed.resources[key].resource)
        meta = d.get("metadata", {})
        kept = {k: meta[k] for k in ("name", "namespace", "labels") if k in meta}
        self.compose_ready(
            key, {"apiVersion": d["apiVersion"], "kind": d["kind"], "metadata": kept, "spec": d.get("spec", {})}
        )

    def compose_ready(self, key: str, source: dict | pydantic.BaseModel) -> None:
        """Compose a resource that's ready as soon as it exists."""
        resource.update(self.rsp.desired.resources[key], source)
        self.rsp.desired.resources[key].ready = fnv1.READY_TRUE

    def compose_bindings(self, decisions: list[scheduling.Decision], replicas: list[metav1.ObjectMeta]) -> None:
        """Compose a ModelReplicaBinding for each decision, named and labelled like its replica.

        replicas is the metadata of every replica, whether or not it's valid.
        """
        labels_of = {(metadata.namespace(m), metadata.name(m)): m.labels or {} for m in replicas}
        for d in decisions:
            labels = labels_of[(d.namespace, d.name)]
            binding_labels = {k: labels[k] for k in (_LABEL_DEPLOYMENT, _LABEL_INDEX) if k in labels}
            binding_labels[_LABEL_FLEET_SCHEDULER] = metadata.name(self.xr.metadata)
            if d.binding.placement is not None:
                binding_labels[_LABEL_CLUSTER] = d.binding.placement.clusterName
            binding = mrbv1alpha1.ModelReplicaBinding(
                metadata=metav1.ObjectMeta(name=d.name, namespace=d.namespace, labels=binding_labels),
                spec=d.binding,
            )
            key = binding_key(d.namespace, d.name)
            # The SDK dumps a model in Python mode, leaving times datetimes a
            # protobuf Struct can't hold.
            self.compose_ready(key, binding.model_dump(mode="json", exclude_none=True, by_alias=True, warnings=False))

    def compose_usages(self, decisions: list[scheduling.Decision]) -> None:
        """Compose a ClusterUsage for each ModelPriorityClass a placement's pods take, blocking its deletion."""
        used = {d.binding.placement.priorityClassName for d in decisions if d.binding.placement is not None}
        for name in sorted(c for c in used if c is not None):
            usage = cuv1beta1.ClusterUsage(
                spec=cuv1beta1.Spec(
                    of=cuv1beta1.Of(
                        apiVersion="modelplane.ai/v1alpha1",
                        kind="ModelPriorityClass",
                        resourceRef=cuv1beta1.ResourceRef(name=name),
                    ),
                    reason=(
                        f"FleetScheduler {metadata.name(self.xr.metadata)} places replicas whose pods take this class."
                    ),
                ),
            )
            self.compose_ready(usage_key(name), usage)

    def compose_deletion_guard(self, decisions: list[scheduling.Decision], invalid: set[tuple[str, str]]) -> None:
        """Block deleting the scheduler while it places replicas.

        Crossplane deletes a deleted scheduler's bindings without running its
        function, which would stop every replica it places without draining
        it. A ClusterUsage with a reason and no `by` blocks the delete until the
        function stops composing it, once nothing is placed, and replayDeletion
        then re-issues the delete. invalid names the bindings that don't match
        their schema, any of which might place a replica.
        """
        if not invalid and not any(d.binding.placement is not None for d in decisions):
            return
        name = metadata.name(self.xr.metadata)
        usage = cuv1beta1.ClusterUsage(
            spec=cuv1beta1.Spec(
                of=cuv1beta1.Of(
                    apiVersion="modelplane.ai/v1alpha1",
                    kind="FleetScheduler",
                    resourceRef=cuv1beta1.ResourceRef(name=name),
                ),
                reason=(
                    f"FleetScheduler {name} places replicas. To drain them before deleting it, "
                    "set a namespaceSelector that matches no namespace."
                ),
                replayDeletion=True,
            ),
        )
        self.compose_ready(_DELETION_GUARD, usage)

    def write_status(self, decisions: list[scheduling.Decision]) -> None:
        """Count the replicas the scheduler selects that are placed, waiting and draining."""
        placements = [d.binding.placement for d in decisions if d.binding.placement is not None]
        resource.update_status(
            self.rsp.desired.composite,
            v1alpha1.Status(
                replicas=v1alpha1.Replicas(
                    placed=len(placements),
                    waiting=len(decisions) - len(placements),
                    draining=sum(1 for p in placements if p.drain is not None),
                ),
            ),
        )

    def request_requeue(self, decisions: list[scheduling.Decision]) -> None:
        """Ask Crossplane to run the function again by the earliest deadline, and soon while anything's in motion.

        With realtime compositions Crossplane requeues the scheduler when its
        response's TTL expires, up to a tenth early or late, so the plan sets
        the TTL again rather than assuming a deadline passed.
        """
        ttl = _DEFAULT_TTL
        deadlines = [d.deadline for d in decisions if d.deadline is not None]
        if deadlines:
            ttl = min(ttl, min(deadlines) - self.now)
        placements = [d.binding.placement for d in decisions if d.binding.placement is not None]
        if len(placements) < len(decisions) or any(p.holds or p.drain for p in placements):
            ttl = min(ttl, _BUSY_TTL)
        self.rsp.meta.ttl.FromTimedelta(max(_MIN_TTL, ttl))


def _seconds(value: int | None, field: str) -> datetime.timedelta:
    """A duration in seconds from the scheduler's spec, where the XRD defaults it."""
    if value is None:
        raise ValueError(f"spec.{field} is unexpectedly absent")
    return datetime.timedelta(seconds=value)
