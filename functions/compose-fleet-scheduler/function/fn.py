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
InferenceClusters it selects, and records each placement in a
ModelReplicaBinding named after the replica, along with the preemption or drain
the scheduler decided on for it. Its status lists the replicas whose
placements aren't settled, and why. Each pass plans every replica it selects
(see scheduling), starting from the bindings it composed. It also composes a
ClusterUsage for each ModelPriorityClass a placed replica's pods take, so the
class can't be deleted while a cluster needs it.
"""

import datetime
import json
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
_REQUIRED_BINDINGS = "bindings"

# compose-model-deployment labels each ModelReplica with its deployment, and
# its binding carries the label so the deployment can select its replicas'
# bindings.
_LABEL_DEPLOYMENT = "modelplane.ai/deployment"
# The FleetScheduler that composed a binding, and the cluster it places its
# replica on.
_LABEL_FLEET_SCHEDULER = "modelplane.ai/fleet-scheduler"
_LABEL_CLUSTER = "modelplane.ai/cluster"

# How often Crossplane runs the function when no deadline is sooner, and the
# soonest it asks to be run again. A TTL of zero would ask for no requeue.
_DEFAULT_TTL = response.DEFAULT_TTL
_MIN_TTL = datetime.timedelta(seconds=1)

# The longest the function waits to run again while any replica waits. A
# waiting replica is placed when room appears, which the function learns of
# from watch events: a cluster publishing its capacity, or a replica's pods
# binding. Crossplane's watch circuit breaker drops a composite resource's
# watch events for minutes once a burst of them, as in a rollout, exhausts its
# budget, but it never drops a requeue after a response's TTL. The function
# plans a few hundred replicas in a fraction of a second, but Crossplane then
# applies every binding, one at a time, which takes seconds, so a much shorter
# TTL would keep the scheduler permanently busy.
_WAITING_TTL = datetime.timedelta(seconds=10)

# The most bytes status.unsettled may take in the stored FleetScheduler, as
# size counts them. etcd rejects an object of more than 1.5 MiB, and most of
# the rest of a FleetScheduler is the reference Crossplane records to each
# binding it composes. No entry takes less than 266 bytes, so this admits at
# most 1,971 entries, fewer than the XRD's maxItems.
_MAX_UNSETTLED_BYTES = 512 * 1024


def _max_items(model: type[pydantic.BaseModel], field: str) -> int:
    """The maxItems the XRD gives a list field, as its generated model has it.

    The schema of an optional field puts it in one arm of an anyOf.
    """
    schema = model.model_json_schema()["properties"][field]
    return next(s["maxItems"] for s in [schema, *schema.get("anyOf", [])] if "maxItems" in s)


# What a binding's preemption can record, as its XRD bounds it.
LIMITS = scheduling.Limits(
    victims=_max_items(mrbv1alpha1.Preemption, "victims"), hold_nodes=_max_items(mrbv1alpha1.Hold, "nodes")
)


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
        """Plan the replicas the scheduler selects, and compose a binding for each one placed.

        Crossplane deletes any composed resource a function stops returning,
        which would stop the replica it binds. So until every input has
        arrived the function returns the bindings and status it observed,
        unchanged.
        """
        required = {
            _REQUIRED_CLUSTERS: ("modelplane.ai/v1alpha1", "InferenceCluster"),
            _REQUIRED_REPLICAS: ("modelplane.ai/v1alpha1", "ModelReplica"),
            _REQUIRED_PRIORITY_CLASSES: ("modelplane.ai/v1alpha1", "ModelPriorityClass"),
            _REQUIRED_NAMESPACES: ("v1", "Namespace"),
        }
        for name, (api_version, kind) in required.items():
            response.require_resources(self.rsp, name=name, api_version=api_version, kind=kind)
        # Crossplane forgets a binding as soon as it deletes it, though the
        # binding takes a while to go. The plan needs to know it's still there.
        response.require_resources(
            self.rsp,
            name=_REQUIRED_BINDINGS,
            api_version="modelplane.ai/v1alpha1",
            kind="ModelReplicaBinding",
            match_labels={_LABEL_FLEET_SCHEDULER: metadata.name(self.xr.metadata)},
        )
        if any(name not in self.req.required_resources for name in [*required, _REQUIRED_BINDINGS]):
            self.keep_observed()
            return

        clusters = [
            icv1alpha1.InferenceCluster.model_validate(d)
            for d in request.get_required_resources(self.req, _REQUIRED_CLUSTERS)
        ]
        replicas = [
            mrv1alpha1.ModelReplica.model_validate(d)
            for d in request.get_required_resources(self.req, _REQUIRED_REPLICAS)
        ]
        classes = [
            mpcv1alpha1.ModelPriorityClass.model_validate(d)
            for d in request.get_required_resources(self.req, _REQUIRED_PRIORITY_CLASSES)
        ]
        observed = [
            d
            for d in (resource.struct_to_dict(o.resource) for o in self.req.observed.resources.values())
            if d.get("kind") == "ModelReplicaBinding"
        ]
        # A binding being deleted only makes its replica wait, so the plan
        # reads nothing else of it, and the function doesn't compose it.
        deleting = {
            (metadata.namespace(m), metadata.name(m)): m.deletionTimestamp.root
            for d in observed + request.get_required_resources(self.req, _REQUIRED_BINDINGS)
            if (m := metav1.ObjectMeta.model_validate(d["metadata"])).deletionTimestamp is not None
        }
        bindings = [
            mrbv1alpha1.ModelReplicaBinding.model_validate(d)
            for d in observed
            if (d["metadata"]["namespace"], d["metadata"]["name"]) not in deleting
        ]
        namespaces = [
            metav1.ObjectMeta.model_validate(n.get("metadata", {}))
            for n in request.get_required_resources(self.req, _REQUIRED_NAMESPACES)
        ]

        unsettled = (self.xr.status.unsettled if self.xr.status else None) or []
        decisions = scheduling.plan(
            clusters,
            replicas,
            scheduling.Composed(
                bindings=bindings,
                deleting=deleting,
                avoid={(e.namespace, e.name): e.avoidCluster for e in unsettled if e.avoidCluster is not None},
            ),
            {metadata.name(c.metadata): c.spec for c in classes},
            self.policy(namespaces),
            self.now,
        )
        self.compose_bindings(decisions, replicas)
        self.compose_usages(decisions)
        self.write_status(decisions)
        self.request_requeue(decisions)
        self.rsp.desired.composite.ready = fnv1.READY_TRUE

    def policy(self, namespaces: list[metav1.ObjectMeta]) -> scheduling.Policy:
        """What the FleetScheduler's spec asks of the plan, given every namespace."""
        spec = self.xr.spec
        placement = _defaulted(spec.placement, "placement")
        drain = _defaulted(spec.drain, "drain")
        selector = _defaulted(spec.namespaceSelector, "namespaceSelector").matchLabels or {}
        return scheduling.Policy(
            cluster_labels=dict(_defaulted(spec.clusterSelector, "clusterSelector").matchLabels or {}),
            namespaces={metadata.name(n) for n in namespaces if metadata.matches(selector, n)},
            timeout=datetime.timedelta(seconds=_defaulted(placement.timeoutSeconds, "placement.timeoutSeconds")),
            drain=datetime.timedelta(seconds=_defaulted(drain.periodSeconds, "drain.periodSeconds")),
            limits=LIMITS,
        )

    def keep_observed(self) -> None:
        """Return every observed composed resource, and the scheduler's status, as they are."""
        if self.xr.status is not None:
            self.update_status(v1alpha1.Status(replicas=self.xr.status.replicas, unsettled=self.xr.status.unsettled))
        for key, observed in self.req.observed.resources.items():
            d = resource.struct_to_dict(observed.resource)
            meta = d.get("metadata", {})
            kept = {k: meta[k] for k in ("name", "namespace", "labels") if k in meta}
            self.compose_ready(
                key, {"apiVersion": d["apiVersion"], "kind": d["kind"], "metadata": kept, "spec": d.get("spec", {})}
            )

    def compose_ready(self, key: str, source: dict | pydantic.BaseModel) -> None:
        """Compose a resource that's ready as soon as it exists."""
        resource.update(self.rsp.desired.resources[key], source)
        self.rsp.desired.resources[key].ready = fnv1.READY_TRUE

    def compose_bindings(self, decisions: list[scheduling.Decision], replicas: list[mrv1alpha1.ModelReplica]) -> None:
        """Compose a ModelReplicaBinding for each decision that places a replica, labelled with its deployment."""
        deployment_of: dict[tuple[str, str], str] = {}
        for r in replicas:
            labels = (r.metadata.labels if r.metadata else None) or {}
            if _LABEL_DEPLOYMENT in labels:
                deployment_of[(metadata.namespace(r.metadata), metadata.name(r.metadata))] = labels[_LABEL_DEPLOYMENT]
        for d in decisions:
            if d.binding is None:
                continue
            binding_labels = {
                _LABEL_FLEET_SCHEDULER: metadata.name(self.xr.metadata),
                _LABEL_CLUSTER: d.binding.clusterName,
            }
            if (deployment := deployment_of.get((d.namespace, d.name))) is not None:
                binding_labels[_LABEL_DEPLOYMENT] = deployment
            binding = mrbv1alpha1.ModelReplicaBinding(
                metadata=metav1.ObjectMeta(name=d.name, namespace=d.namespace, labels=binding_labels),
                spec=d.binding,
            )
            self.compose_ready(binding_key(d.namespace, d.name), _dump(binding))

    def compose_usages(self, decisions: list[scheduling.Decision]) -> None:
        """Compose a ClusterUsage for each ModelPriorityClass a placement's pods take, blocking its deletion."""
        used = {d.binding.priorityClassName for d in decisions if d.binding is not None}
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
            self.compose_ready(f"usage-modelpriorityclass-{name}", usage)

    def write_status(self, decisions: list[scheduling.Decision]) -> None:
        """Record the replicas whose placements aren't settled, and count those placed, waiting and draining."""
        entries = [d.unsettled for d in decisions if d.unsettled is not None]
        waiting = {(d.namespace, d.name) for d in decisions if d.binding is None}
        self.update_status(
            v1alpha1.Status(
                replicas=v1alpha1.Replicas(
                    placed=sum(1 for d in decisions if d.binding is not None),
                    waiting=len(waiting),
                    draining=sum(1 for d in decisions if d.binding is not None and d.binding.drain is not None),
                ),
                unsettled=trim(entries, waiting, _MAX_UNSETTLED_BYTES) or None,
            )
        )

    def update_status(self, status: v1alpha1.Status) -> None:
        """Write the scheduler's status."""
        resource.update_status(self.rsp.desired.composite, _dump(status))

    def request_requeue(self, decisions: list[scheduling.Decision]) -> None:
        """Ask Crossplane to run the function again by the earliest deadline, and soon while any replica waits.

        With realtime compositions Crossplane requeues the scheduler when its
        response's TTL expires, up to a tenth early or late, so the plan sets
        the TTL again rather than assuming a deadline passed.
        """
        ttl = _DEFAULT_TTL
        deadlines = [d.deadline for d in decisions if d.deadline is not None]
        if deadlines:
            ttl = min(ttl, min(deadlines) - self.now)
        if any(d.binding is None for d in decisions):
            ttl = min(ttl, _WAITING_TTL)
        self.rsp.meta.ttl.FromTimedelta(max(_MIN_TTL, ttl))


def trim(
    entries: list[v1alpha1.UnsettledItem], waiting: set[tuple[str, str]], room: int
) -> list[v1alpha1.UnsettledItem]:
    """entries, in order, less those that don't fit in room bytes as size counts them.

    waiting names the replicas that wait. A waiting replica reads why it waits
    from its entry, while a placed replica's binding records why its placement
    isn't settled. So waiting replicas' entries take the room first, then placed
    replicas', each in order, until one doesn't fit. A placed replica's entry
    is kept only if every waiting replica's was.
    """
    waiting_first = [e for e in entries if (e.namespace, e.name) in waiting] + [
        e for e in entries if (e.namespace, e.name) not in waiting
    ]
    keep: set[tuple[str, str]] = set()
    for e in waiting_first:
        if size(e) > room:
            break
        room -= size(e)
        keep.add((e.namespace, e.name))
    return [e for e in entries if (e.namespace, e.name) in keep]


def size(entry: v1alpha1.UnsettledItem) -> int:
    """How many bytes an entry takes in the stored FleetScheduler, at most.

    That's the entry as compact JSON, and twice the fields server-side apply
    records owning it in managedFields: once for the apply that writes the
    status, and once more for an update that writes it, as Crossplane's
    status update does when the status changed.
    """
    value = entry.model_dump(mode="json", exclude_none=True, by_alias=True)
    # The XRD keys status.unsettled's entries by namespace and name.
    key = _json({"namespace": entry.namespace, "name": entry.name})
    owned = {"f:unsettled": {f"k:{key}": {".": {}, **_fields(value)}}}
    return len(_json(value)) + 2 * len(_json(owned))


def _fields(value: dict) -> dict:
    """The fieldsV1 server-side apply records for owning every field of an object."""
    out: dict = {}
    for k, v in value.items():
        out[f"f:{k}"] = {".": {}, **_fields(v)} if isinstance(v, dict) else {}
    return out


def _json(value: dict) -> str:
    """value as compact JSON, with sorted keys as the API server writes them."""
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _dump(model: pydantic.BaseModel) -> dict:
    """A model as a dict a protobuf Struct can hold.

    The SDK dumps a model in Python mode, leaving times datetimes a Struct
    can't hold.
    """
    return model.model_dump(mode="json", exclude_none=True, by_alias=True, warnings=False)


def _defaulted[T](value: T | None, field: str) -> T:
    """A field of the scheduler's spec the XRD defaults, so never absent."""
    if value is None:
        raise ValueError(f"spec.{field} is unexpectedly absent")
    return value
