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

"""Deploy a model on a single InferenceCluster.

This function reads the replica's ModelReplicaBinding, which says where the
FleetScheduler placed it, and composes nothing while it has none. Once
placed, it reads the referenced InferenceCluster via required resources, then
composes the cluster-level serving resources for each of the replica's worker
engines. An engine's member roles select its backend: a Standalone member composes
to a Deployment (native), a Leader plus Worker to the cluster's chosen multi-node
backend - a LeaderWorkerSet (llm-d) or a PodCliqueSet (Grove), per the
InferenceCluster's stack. One HTTPRoute, InferencePool and endpoint picker
front all of a replica's engines.

Each member's template is a curated subset of PodTemplateSpec. The container
named "engine" is the inference engine; its image, command, and args are passed
through verbatim to the composed workload - Modelplane injects no engine flags.
"""

from collections.abc import Mapping
from typing import assert_never

import grpc
import pydantic
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.fleetscheduler import v1alpha1 as fsv1alpha1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from function import observation, placed, routing
from function.backends import base, grove, llmd, native

# Condition types and reasons for the ModelReplica XR.
CONDITION_TYPE_MODEL_ACCEPTED = "ModelAccepted"
CONDITION_TYPE_MODEL_SERVING = "ModelServing"
CONDITION_TYPE_MODEL_READY = "ModelReady"

CONDITION_REASON_WAITING_FOR_CLUSTER = "WaitingForCluster"
CONDITION_REASON_WAITING_FOR_MODEL = "WaitingForModel"
CONDITION_REASON_DEPLOYING = "Deploying"
CONDITION_REASON_ACCEPTED = "Accepted"
CONDITION_REASON_SERVING = "Serving"
CONDITION_REASON_DEGRADED = "Degraded"
CONDITION_REASON_WAITING_FOR_ROUTING = "WaitingForRouting"
CONDITION_REASON_ROLLING_OUT = "RollingOut"
CONDITION_REASON_ALL_COPIES_READY = "AllCopiesReady"
CONDITION_REASON_MODEL_STARTING = "ModelStarting"

# The replica's Scheduled condition. While the replica waits its reason is the
# one its FleetScheduler gives. Once placed it's Scheduled, Preempting, or the
# reason its binding drains. Pending means the replica has no binding and its
# FleetScheduler doesn't say why: it hasn't listed the replica yet, or it has
# placed the replica and the binding hasn't arrived.
CONDITION_TYPE_SCHEDULED = "Scheduled"
CONDITION_REASON_SCHEDULED = "Scheduled"
CONDITION_REASON_PREEMPTING = "Preempting"
CONDITION_REASON_NO_FLEET_SCHEDULER = "NoFleetScheduler"
CONDITION_REASON_PENDING = "Pending"

# Backend registry: an engine's member roles select which one composes its
# workload.
_BACKENDS = {
    base.NATIVE: native.NativeBackend,
    base.LLMD: llmd.LLMDBackend,
    base.GROVE: grove.GroveBackend,
}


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
        compose(req, rsp)
        return rsp


def compose(req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse) -> None:
    """Compose the replica's workload on the cluster its binding places it on, or nothing while it waits."""
    xr = v1alpha1.ModelReplica(**resource.struct_to_dict(req.observed.composite.resource))
    meta = xr.metadata
    if meta is None or meta.name is None or meta.namespace is None:
        raise ValueError("a ModelReplica's name and namespace are unexpectedly absent")
    # Required by name, in the replica's own namespace: Crossplane doesn't
    # default the namespace of a requirement to the XR's.
    response.require_resources(
        rsp,
        name="binding",
        api_version="modelplane.ai/v1alpha1",
        kind="ModelReplicaBinding",
        match_name=meta.name,
        namespace=meta.namespace,
    )
    got = request.get_required_resource(req, "binding")
    if got is None:
        report_unbound(req, rsp, meta.namespace, meta.name)
        return
    binding = mrbv1alpha1.ModelReplicaBinding.model_validate(got)
    response.set_conditions(rsp, scheduled(binding))
    try:
        replica = placed.resolve(xr, binding)
    except placed.MismatchError as e:
        # A fatal result leaves the replica's existing resources as they are,
        # while the FleetScheduler places the replica as it is now. Crossplane
        # marks every condition a fatal result doesn't return Unknown, so the
        # replica returns the ones it has, which still describe the resources.
        held = {
            CONDITION_TYPE_MODEL_ACCEPTED,
            CONDITION_TYPE_MODEL_SERVING,
            CONDITION_TYPE_MODEL_READY,
            observation.CONDITION_TYPE,
        }
        for c in (xr.status.conditions if xr.status else None) or []:
            if c.type in held:
                response.set_conditions(
                    rsp, resource.Condition(typ=c.type, status=c.status, reason=c.reason, message=c.message)
                )
        response.fatal(rsp, f"Waiting for the FleetScheduler to place the replica as it is now: {e}")
        return
    Composer(req, rsp, replica, binding).compose()


def report_unbound(req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse, namespace: str, name: str) -> None:
    """Report a replica with no binding, which waits, and compose nothing.

    The replica has no binding to say which FleetScheduler selects it, so it
    requires its namespace and every scheduler, and looks for its entry in the
    status of each that selects the namespace. A placed replica doesn't, so a
    scheduler's status changing only reconciles the replicas waiting on it.
    """
    response.require_resources(rsp, name="namespace", api_version="v1", kind="Namespace", match_name=namespace)
    response.require_resources(rsp, name="schedulers", api_version="modelplane.ai/v1alpha1", kind="FleetScheduler")
    got = request.get_required_resource(req, "namespace")
    labels = metav1.ObjectMeta.model_validate(got["metadata"]).labels if got is not None else None
    schedulers = [
        fsv1alpha1.FleetScheduler.model_validate(d) for d in request.get_required_resources(req, "schedulers")
    ]
    response.set_conditions(rsp, unbound_scheduled(namespace, name, labels or {}, schedulers))
    report_waiting(rsp)


def scheduled(binding: mrbv1alpha1.ModelReplicaBinding) -> resource.Condition:
    """The Scheduled condition of a placed replica, from what its binding's spec records.

    The FleetScheduler can't write the replica's status, which belongs to this
    function, so its decisions reach the replica through the binding. The
    replica is scheduled whether it preempts, drains or neither, and the
    reason says which.
    """
    spec = binding.spec
    if spec.preemption is not None:
        return resource.Condition(
            typ=CONDITION_TYPE_SCHEDULED,
            status="True",
            reason=CONDITION_REASON_PREEMPTING,
            message="Waiting for less important replicas to stop and free its room",
        )
    if spec.drain is None:
        return resource.Condition(typ=CONDITION_TYPE_SCHEDULED, status="True", reason=CONDITION_REASON_SCHEDULED)
    reason = spec.drain.reason
    match reason:
        case "Preempted":
            why = "a more important replica needs its room"
        case "ClusterUnsuitable":
            why = "the cluster no longer suits the replica"
        case "NotSelected":
            why = "the replica's namespace no longer matches its FleetScheduler's namespaceSelector"
        case _:
            assert_never(reason)
    # The FleetScheduler writes times in UTC.
    until = spec.drain.until.strftime("%Y-%m-%dT%H:%M:%SZ")
    return resource.Condition(
        typ=CONDITION_TYPE_SCHEDULED,
        status="True",
        reason=reason,
        message=f"Leaving {spec.clusterName} at {until}: {why}",
    )


def selects(scheduler: fsv1alpha1.FleetScheduler, labels: dict[str, str]) -> bool:
    """Whether scheduler's namespaceSelector selects a namespace with labels.

    An empty selector selects every namespace, and otherwise a namespace needs
    every one of its matchLabels. compose-fleet-scheduler matches a
    namespaceSelector's matchLabels the same way, with no code shared between
    the two, so a change to either must be made to both.
    """
    selector = scheduler.spec.namespaceSelector
    if selector is None:
        raise ValueError("spec.namespaceSelector is unexpectedly absent")
    return all(labels.get(k) == v for k, v in (selector.matchLabels or {}).items())


def unbound_scheduled(
    namespace: str, name: str, labels: dict[str, str], schedulers: list[fsv1alpha1.FleetScheduler]
) -> resource.Condition:
    """The Scheduled condition of a replica with no binding, from the schedulers that select its namespace.

    A scheduler that's being deleted doesn't count, because Crossplane stops
    running it and its status goes stale. One that selects the namespace but
    doesn't list the replica hasn't reported on it yet, because the replica is
    new or the scheduler trimmed its list, and one that lists it with a reason
    for a placed replica has placed it, and its binding hasn't arrived yet. The
    replica is Pending in both cases.
    """
    selecting = [
        s for s in schedulers if (s.metadata is None or s.metadata.deletionTimestamp is None) and selects(s, labels)
    ]
    if not selecting:
        return resource.Condition(
            typ=CONDITION_TYPE_SCHEDULED,
            status="False",
            reason=CONDITION_REASON_NO_FLEET_SCHEDULER,
            message="No FleetScheduler selects this replica's namespace",
        )
    entries = [
        u
        for s in selecting
        for u in (s.status.unsettled if s.status else None) or []
        if (u.namespace, u.name) == (namespace, name)
    ]
    if not entries:
        return resource.Condition(
            typ=CONDITION_TYPE_SCHEDULED,
            status="Unknown",
            reason=CONDITION_REASON_PENDING,
            message="Its FleetScheduler hasn't reported on this replica yet",
        )
    for e in entries:
        message = _waiting_message(e)
        if message is not None:
            return resource.Condition(typ=CONDITION_TYPE_SCHEDULED, status="False", reason=e.reason, message=message)
    return resource.Condition(
        typ=CONDITION_TYPE_SCHEDULED,
        status="Unknown",
        reason=CONDITION_REASON_PENDING,
        message="Its FleetScheduler has placed this replica, and its binding hasn't arrived yet",
    )


def _waiting_message(entry: fsv1alpha1.UnsettledItem) -> str | None:
    """What a FleetScheduler's entry for a waiting replica means for it, or None if the entry is for a placed one."""
    reason = entry.reason
    match reason:
        case "NoMatchingCluster":
            message = (
                "No Ready cluster could run this replica, even an empty one, "
                "given its selector, tolerations, devices and cache"
            )
        case "InsufficientCapacity":
            message = (
                "No cluster has room, and preempting less important replicas wouldn't make enough, "
                "or its class never preempts"
            )
        case "Queued":
            message = "Would fit the room clusters have, but replicas ahead of it in the order take that room first"
        case "PriorityClassNotFound":
            message = "Names a ModelPriorityClass that doesn't exist"
        case "ReplicaInvalid":
            message = "Has a nodeSelector that doesn't compile"
        case "Unbinding":
            message = "Waits for its previous binding to be deleted, since it can have only one"
        case "Preempting" | "Preempted" | "ClusterUnsuitable" | "NotSelected":
            return None
        case _:
            assert_never(reason)
    if entry.avoidCluster is not None:
        # The FleetScheduler writes times in UTC.
        until = entry.avoidCluster.until.strftime("%Y-%m-%dT%H:%M:%SZ")
        message += f". Its pods didn't all bind on {entry.avoidCluster.name} in time, so it avoids it until {until}"
    return message


def _name(meta: metav1.ObjectMeta | None) -> str:
    """The object's name, always set on resources read from the API server."""
    if meta is None or meta.name is None:
        raise ValueError("metadata.name is unexpectedly absent")
    return meta.name


def _under(resources: Mapping[str, fnv1.Resource], prefix: str) -> dict[str, fnv1.Resource]:
    """The composed resources keyed under prefix, under their keys without it."""
    return {k.removeprefix(prefix): v for k, v in resources.items() if k.startswith(prefix)}


def _waiting_conditions() -> list[resource.Condition]:
    """The conditions of a replica with nothing serving it yet: not accepted, serving or ready."""
    return [
        resource.Condition(
            typ=CONDITION_TYPE_MODEL_ACCEPTED, status="False", reason=CONDITION_REASON_WAITING_FOR_CLUSTER
        ),
        resource.Condition(typ=CONDITION_TYPE_MODEL_SERVING, status="False", reason=CONDITION_REASON_WAITING_FOR_MODEL),
        resource.Condition(typ=CONDITION_TYPE_MODEL_READY, status="False", reason=CONDITION_REASON_WAITING_FOR_MODEL),
    ]


def report_waiting(rsp: fnv1.RunFunctionResponse) -> None:
    """Report a replica with no placement, for which nothing is composed anywhere.

    Its pods are gone, or soon will be, so ModelPodsScheduled is False too,
    rather than left as the last cluster's agent reported it.
    """
    response.set_conditions(
        rsp,
        *_waiting_conditions(),
        resource.Condition(typ=observation.CONDITION_TYPE, status="False", reason=CONDITION_REASON_WAITING_FOR_CLUSTER),
    )
    # An XR with no composed resources would otherwise be trivially ready.
    rsp.desired.composite.ready = fnv1.READY_FALSE


class Composer:
    """Composes a placed ModelReplica's resources on its cluster.

    Every composed resource is keyed by the placement it's for, as
    <remote name>/<key>. The remote name hashes the binding's UID, and placing
    the replica on another cluster, or back on one it left, is a new binding.
    Crossplane deletes a composed resource the function no longer returns, so
    everything the last placement composed is deleted, even if the function
    never ran while the replica waited between them. Under keys without the
    placement, each Object would instead be updated to name the new cluster's
    ProviderConfig or a new resource, and provider-kubernetes, which reads and
    deletes only the resource its manifest names on the cluster its
    ProviderConfig names, would leave the old one running, holding devices.
    Everything else reads and writes the resources through self.observed and
    self.desired, under their keys without the prefix.
    """

    def __init__(
        self,
        req: fnv1.RunFunctionRequest,
        rsp: fnv1.RunFunctionResponse,
        replica: placed.ModelReplica,
        binding: mrbv1alpha1.ModelReplicaBinding,
    ) -> None:
        self.req = req
        self.rsp = rsp
        self.replica = replica
        self.cluster = binding.spec.clusterName
        self.ic = None
        self.prefix = f"{_name(replica.metadata)}/"
        self.observed = _under(req.observed.resources, self.prefix)
        self.status = v1alpha1.Status(
            clusterName=self.cluster,
            bindingUID=placed.binding_uid(binding),
            remoteName=_name(replica.metadata),
        )

    def desired(self, key: str) -> fnv1.Resource:
        """The desired composed resource under key, on the replica's cluster."""
        return self.rsp.desired.resources[self.prefix + key]

    def desired_keys(self) -> set[str]:
        """The keys of the desired composed resources, without the prefix."""
        return set(_under(self.rsp.desired.resources, self.prefix))

    def compose(self) -> None:
        """Compose the replica's workload on its cluster, and report its status and conditions."""
        if self.resolve_inputs():
            self.compose_model_serving()
            self.derive_conditions()
        self.reset_pods_scheduled()
        self.report_unsynced()
        # The SDK dumps a model in Python mode, leaving the times datetimes a
        # protobuf Struct can't hold.
        resource.update_status(
            self.rsp.desired.composite,
            self.status.model_dump(mode="json", exclude_unset=True, by_alias=True, warnings=False),
        )

    def reset_pods_scheduled(self) -> None:
        """Report a new binding's pods as unobserved, unless something already reported them.

        ModelPodsScheduled describes the pods of one placement, and persists in
        the replica's conditions. A function run that composes no observation,
        because the cluster is unresolved or the agent doesn't report on the
        new pools, would otherwise leave the last placement's condition under
        the new binding's UID, and compose-fleet-scheduler reads a True as the
        new pods having bound.
        """
        observed = self.replica.status.bindingUID if self.replica.status else None
        if observed == self.status.bindingUID or any(c.type == observation.CONDITION_TYPE for c in self.rsp.conditions):
            return
        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=observation.CONDITION_TYPE, status="Unknown", reason=observation.REASON_WAITING_FOR_OBSERVATION
            ),
        )

    def report_unsynced(self) -> None:
        """Warn about each composed resource that can't be applied to the cluster.

        provider-kubernetes reports a remote resource it can't create or
        update, for example one whose immutable fields changed or that a
        webhook rejects, as its Object's Synced condition. Crossplane sets the
        XR's Synced from whether it could apply the Object itself, so without
        this the replica would show nothing wrong while the cluster runs a
        stale resource.
        """
        for key, observed in sorted(self.observed.items()):
            synced = resource.get_condition(observed, "Synced")
            if synced.status == "False":
                response.warning(self.rsp, f"Can't apply {key} to {self.cluster}: {synced.message}")

    def resolve_inputs(self) -> bool:
        """Declare and fetch the referenced InferenceCluster."""
        response.require_resources(
            self.rsp,
            name="cluster",
            api_version="modelplane.ai/v1alpha1",
            kind="InferenceCluster",
            match_name=self.cluster,
        )

        ic_dict = request.get_required_resource(self.req, "cluster")
        if ic_dict is None:
            response.set_conditions(self.rsp, *_waiting_conditions())
            response.normal(self.rsp, "Waiting for cluster to be resolved")
            # Nothing is composed while waiting, and an XR with no composed
            # resources would otherwise be trivially ready.
            self.rsp.desired.composite.ready = fnv1.READY_FALSE
            return False

        self.ic = icv1alpha1.InferenceCluster.model_validate(ic_dict)

        if not (self.ic.status and self.ic.status.providerConfigRef and self.ic.status.providerConfigRef.name):
            response.set_conditions(self.rsp, *_waiting_conditions())
            response.normal(self.rsp, "Waiting for cluster providerConfigRef")
            self.rsp.desired.composite.ready = fnv1.READY_FALSE
            return False

        return True

    def compose_model_serving(self) -> None:
        """Compose each engine's workload, then the replica's routing surface.

        Every engine composes to a Deployment, LeaderWorkerSet, or PodCliqueSet (with its
        members' ResourceClaimTemplates) via the backend its roles select; the
        backends build no routing. routing.apply then fronts the engines with an
        InferencePool and endpoint picker, whose scoring serving.mode selects.
        Everything lands in the namespace mirroring the replica's own. A
        PrefillDecode replica that lacks its routing gets a fatal result and
        composes nothing.
        """
        # resolve_inputs runs first and returns False unless the cluster's
        # status.providerConfigRef.name is set, so it's present here.
        assert self.ic and self.ic.status and self.ic.status.providerConfigRef and self.ic.status.providerConfigRef.name
        pc = self.ic.status.providerConfigRef.name
        # The XRD defaults stack, so it's always set; a gang engine composes to
        # its value (Standard or Dynamo). Coalesce for the type checker, which
        # sees the field as optional.
        stack = self.ic.spec.stack or "Standard"
        if routing.prefill_decode_routing_missing(self.replica):
            # Stop rather than compose a router the engines can't use. A fatal
            # result leaves the replica's existing resources as they are, so an
            # existing pair keeps serving until its ModelDeployment writes its
            # routing.
            response.fatal(
                self.rsp,
                "PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker",
            )
            return
        if invalid := base.invalid_cpu_claim(self.replica):
            # Stop rather than compose a CPU claim that can't be sized. Fatal
            # for the same reason as above: existing resources hold.
            response.fatal(self.rsp, invalid)
            return
        if routing.decode_without_sidecar(self.replica):
            response.warning(
                self.rsp,
                "The Decode engine's serving pod has no container beside the engine. llm-d's picker sends "
                "prefill through a sidecar in the decode pod, so without one every request skips prefill.",
            )
        label = base.serving_label(self.replica)
        composed: dict[str, k8sobjv1alpha1.Object] = {}
        for engine in self.replica.spec.engines:
            backend = _BACKENDS[base.select_backend(engine, stack)]()
            composed.update(backend.build(self.replica, engine, pc, label, stack))
        composed = routing.apply(composed, self.replica, pc, stack)
        for key, obj in composed.items():
            resource.update(self.desired(key), obj)
        # First-time transition: emit a normal event while no engine's workload
        # is observed under its key. That's the first reconcile, and the first
        # after a one-engine replica's kind changes, which moves the key.
        if not any(k in self.observed for k in base.workload_keys(self.replica, stack)):
            image = base.engine_container(self.replica.spec.engines[0].members[0]).image
            response.normal(self.rsp, f"Composing {image} on {self.cluster}")

        # The observation is first composed once the agent reports on one of
        # the replica's pools, and kept after. It's optional - the FleetScheduler
        # counts a replica it can't see scheduled against the cluster's
        # capacity - so it's marked ready unconditionally rather than holding
        # the replica up.
        if observation.KEY not in self.observed and not observation.agent_reports(self.ic, self.replica):
            return
        obs = observation.compose(self.replica, pc)
        if obs is not None:
            resource.update(self.desired(observation.KEY), obs)
            self.desired(observation.KEY).ready = fnv1.READY_TRUE

    def derive_conditions(self) -> None:
        """Derive ModelAccepted, ModelServing and ModelReady.

        Each implies the one before it, so the first False one says what the
        replica is waiting on. ModelAccepted is True once every engine's
        workload exists on the cluster. ModelServing is True once at least one
        copy of every engine is ready and the routing in front of them is in
        place, so the replica can take traffic. ModelReady is True once every
        copy is ready, so the replica is at full capacity; the replica's Ready
        mirrors it. Where the cluster agent observes the replica, it also
        relays whether the replica's pods have scheduled, and the pools their
        devices are on.
        """
        engines = self.replica.spec.engines
        observed = self.observed
        desired = self.desired_keys()

        def ready(key: str) -> bool:
            return resource.get_condition(observed.get(key), "Ready").status == "True"

        # The PrefillDecode routing and CPU claim checks stop composing with a
        # fatal result, which leaves nothing desired. Crossplane keeps the
        # existing resources then, and marks every condition the result
        # doesn't return Unknown, so judge the replica on what it observes.
        present = desired or set(observed)
        # The observation is composed partway through a serving replica's
        # life, and isn't what serves it, so it's left out.
        keys = present - {observation.KEY}
        # resolve_inputs ran first, so the cluster is resolved.
        assert self.ic
        stack = self.ic.spec.stack or "Standard"
        workloads = set(base.workload_keys(self.replica, stack)) | {base.scaling_group_key(e) for e in engines}
        # The endpoint picker and the routing in front of it. The engines'
        # claim templates are left out: a changed claim composes a new
        # template under a new key, and a serving replica keeps serving while
        # it's created. A missing template only stops new pods scheduling,
        # which ready_copies already counts.
        others_ready = all(ready(k) for k in keys - workloads if not base.is_claim_key(k))

        copies = {e.name: int(e.copies or 1) for e in engines}
        ready_copies = {
            e.name: min(_BACKENDS[base.select_backend(e, stack)]().ready_copies(e, observed), copies[e.name])
            for e in engines
        }

        accepted = all(self._workload_accepted(k) for k in base.workload_keys(self.replica, stack))
        copy_each = all(ready_copies[name] > 0 for name in copies)
        serving = accepted and others_ready and copy_each
        full = serving and all(ready(k) for k in keys)

        if serving and sum(ready_copies.values()) < sum(copies.values()):
            waiting = CONDITION_REASON_DEGRADED
        elif serving:
            # Each copy counts as ready but a workload doesn't yet, as while a
            # rolling update replaces copies that still serve.
            waiting = CONDITION_REASON_ROLLING_OUT
        elif accepted and copy_each:
            waiting = CONDITION_REASON_WAITING_FOR_ROUTING
        elif accepted:
            waiting = CONDITION_REASON_MODEL_STARTING
        else:
            waiting = CONDITION_REASON_WAITING_FOR_MODEL
        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_MODEL_ACCEPTED,
                status="True" if accepted else "False",
                reason=CONDITION_REASON_ACCEPTED if accepted else CONDITION_REASON_DEPLOYING,
            ),
            resource.Condition(
                typ=CONDITION_TYPE_MODEL_SERVING,
                status="True" if serving else "False",
                reason=CONDITION_REASON_SERVING if serving else waiting,
            ),
            resource.Condition(
                typ=CONDITION_TYPE_MODEL_READY,
                status="True" if full else "False",
                reason=CONDITION_REASON_ALL_COPIES_READY if full else waiting,
                message=f"{sum(ready_copies.values())} of {sum(copies.values())} engine copies ready",
            ),
        )

        if observation.KEY in present:
            # A status that doesn't match the agent's schema, which an agent
            # other than the version Modelplane installs could report, is no
            # observation. Raising would fail the whole replica.
            try:
                status = observation.status(observed.get(observation.KEY))
            except pydantic.ValidationError as err:
                response.warning(
                    self.rsp,
                    f"Ignoring the cluster agent's observation of this replica: it does not match the agent's "
                    f"schema ({err.error_count()} problems).",
                )
                status = None
            response.set_conditions(self.rsp, observation.pods_scheduled(self.replica, status))
            if pools := observation.pools(status):
                self.status.pools = pools

        # Per-resource readiness. Crossplane gates the XR's Ready on every
        # composed resource being ready, but doesn't read a composed resource's
        # own Ready condition, so the function relays it. Each Object's
        # readiness policy decides that condition: a workload once every copy is
        # ready, the endpoint picker once its CEL query sees it available,
        # anything else once applied. Envoy AI Gateway fails closed without a
        # picker, whatever the pool's failureMode says, so the replica can't
        # serve until its picker is available.
        for key in desired:
            if ready(key):
                self.desired(key).ready = fnv1.READY_TRUE

    def _workload_accepted(self, key: str) -> bool:
        """Whether a workload Object has been created on the remote cluster.

        True once provider-kubernetes populates the Object's
        atProvider.manifest, which it does after observing the remote resource
        at least once.
        """
        observed = self.observed.get(key)
        if not observed:
            return False
        obj = k8sobjv1alpha1.Object.model_validate(resource.struct_to_dict(observed.resource))
        return bool(obj.status and obj.status.atProvider and obj.status.atProvider.manifest)
