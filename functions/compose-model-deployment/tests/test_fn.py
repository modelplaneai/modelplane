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

"""Tests for the compose-model-deployment function.

A replica that exists was created at 09:00 and, if it's placed, placed on
cluster-a at 09:00, with its replica last reporting at 09:01.
"""

import asyncio
import dataclasses
import json
from typing import Any, Literal

import pytest
from crossplane.function import resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from function import fn
from google.protobuf import duration_pb2 as durationpb
from google.protobuf import json_format, message
from google.protobuf import struct_pb2 as structpb
from models.ai.modelplane.modeldeployment import v1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class ComposeCase:
    """A test case for RunFunction."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    want: fnv1.RunFunctionResponse


@dataclasses.dataclass
class ResolveRequiredCase:
    """A test case for fn.resolve_required."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    # resolve_required's name parameter, renamed so it doesn't collide with
    # the case's own name.
    requirement: str
    want: tuple[fn.Resolution, dict | None]


@dataclasses.dataclass
class InjectNameCase:
    """A test case for fn._inject_served_model_name."""

    name: str
    reason: str
    template: mrv1alpha1.Template
    served: str
    want: mrv1alpha1.Template


@dataclasses.dataclass
class ServedModelNameCase:
    """A test case for fn.served_model_name."""

    name: str
    reason: str
    namespace: str
    deployment: str
    want: str


def _model_deployment(
    *,
    replicas: int,
    priority_class_name: str | None,
    tolerations: list[dict[str, str]] | None,
    template_labels: dict[str, str] | None,
    cluster_selector: v1alpha1.ClusterSelector | None,
    model_cache: str | None,
    serving_mode: Literal["Unified", "PrefillDecode"] | None,
    endpoint_picker: dict[str, Any] | None,
    sidecar: dict[str, Any] | None,
    engines: list[dict[str, Any]],
    selector_cel: str,
    args: list[str] | None,
) -> fnv1.Resource:
    """The observed ModelDeployment my-model, each of its engines running one Standalone GPU member.

    A sidecar, when given, runs beside the engine container in every member. An
    endpoint picker, when given, comes with router: EndpointPicker. Each member
    requests a GPU whose device matches selector_cel.
    """
    member = v1alpha1.Member(
        role="Standalone",
        nodeSelector=v1alpha1.NodeSelector(
            devices=[
                v1alpha1.Device(
                    name="gpu",
                    count=1,
                    selectors=[v1alpha1.Selector(cel=selector_cel)],
                ),
            ],
        ),
        template=v1alpha1.Template(
            spec=v1alpha1.Spec(
                containers=[
                    v1alpha1.Container(name="engine", image="vllm/vllm-openai:latest", args=args),
                    *([v1alpha1.Container.model_validate(sidecar)] if sidecar is not None else []),
                ],
            ),
        ),
    )
    xr = v1alpha1.ModelDeployment(
        metadata=metav1.ObjectMeta(name="my-model", namespace="ml-team"),
        spec=v1alpha1.SpecModel2(
            replicas=replicas,
            template=v1alpha1.TemplateModel1(
                metadata=v1alpha1.Metadata(labels=template_labels) if template_labels is not None else None,
                spec=v1alpha1.SpecModel1(
                    priorityClassName=priority_class_name,
                    clusterSelector=cluster_selector,
                    tolerations=[v1alpha1.Toleration.model_validate(t) for t in tolerations]
                    if tolerations is not None
                    else None,
                    modelCacheRef=v1alpha1.ModelCacheRef(name=model_cache) if model_cache is not None else None,
                    serving=v1alpha1.Serving(
                        mode=serving_mode,
                        router="EndpointPicker" if endpoint_picker is not None else None,
                        endpointPicker=v1alpha1.EndpointPicker.model_validate(endpoint_picker)
                        if endpoint_picker is not None
                        else None,
                    )
                    if serving_mode is not None
                    else None,
                    engines=[v1alpha1.Engine(**engine, members=[member]) for engine in engines],
                ),
            ),
        ),
    )
    return fnv1.Resource(resource=resource.dict_to_struct(xr.model_dump(exclude_none=True, mode="json", by_alias=True)))


def _desired_model_deployment(
    *, total_replicas: int, ready_replicas: int, waiting_replicas: int, ready: fnv1.Ready
) -> fnv1.Resource:
    """The desired ModelDeployment, with how many replicas it has, how many are ready, and how many wait."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {"status": {"replicas": {"total": total_replicas, "ready": ready_replicas, "waiting": waiting_replicas}}}
        ),
        ready=ready,
    )


def _cluster(*, name: str, gateway_hostname: str | None, placement_labels: dict[str, str] | None) -> fnv1.Resource:
    """A required InferenceCluster, whose gateway has a hostname unless it's None."""
    spec: dict[str, Any] = {
        "cluster": {"source": "Existing", "existing": {"secretRef": {"name": "k", "key": "kubeconfig"}}},
        "stack": "Standard",
    }
    if placement_labels is not None:
        spec["placement"] = {"metadata": {"labels": placement_labels}}
    status: dict[str, Any] = {"providerConfigRef": {"name": name}}
    if gateway_hostname is not None:
        status["gateway"] = {"address": "10.0.0.1", "hostname": gateway_hostname}
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "InferenceCluster",
                "metadata": {"name": name},
                "spec": spec,
                "status": status,
            }
        )
    )


def _cache(*, cluster_selector: dict | None) -> fnv1.Resource:
    """The ModelCache qwen, which a deployment references by modelCacheRef."""
    spec: dict[str, Any] = {
        "source": "HuggingFace",
        "huggingFace": {"repo": "Qwen/Qwen2.5-7B", "sizeGiB": 20},
    }
    if cluster_selector is not None:
        spec["clusterSelector"] = cluster_selector
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelCache",
                "metadata": {"name": "qwen", "namespace": "ml-team"},
                "spec": spec,
            }
        )
    )


def _binding(*, name: str, cluster: str, uid: str, created: str, drain: dict | None) -> fnv1.Resource:
    """The required ModelReplicaBinding of one of my-model's replicas, which placed it on cluster at created.

    The placement is identified by uid. drain is set while the replica drains.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {
                    "name": name,
                    "namespace": "ml-team",
                    "uid": uid,
                    "creationTimestamp": created,
                    "labels": {
                        "modelplane.ai/cluster": cluster,
                        "modelplane.ai/deployment": "my-model",
                        "modelplane.ai/fleet-scheduler": "default",
                    },
                },
                "spec": {
                    "clusterName": cluster,
                    **({"drain": drain} if drain is not None else {}),
                    "engines": [
                        {
                            "name": "main",
                            "nodePoolName": "frontier",
                            "members": [
                                {
                                    "role": "Standalone",
                                    "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                }
                            ],
                        }
                    ],
                },
            }
        )
    )


def _bindings_selector() -> fnv1.ResourceSelector:
    """The requirement for the bindings of my-model's replicas."""
    return fnv1.ResourceSelector(
        api_version="modelplane.ai/v1alpha1",
        kind="ModelReplicaBinding",
        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/deployment": "my-model"}),
        namespace="ml-team",
    )


def _cluster_selector() -> fnv1.ResourceSelector:
    """The requirement for the InferenceCluster cluster-a."""
    return fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster", match_name="cluster-a")


def _cache_selector() -> fnv1.ResourceSelector:
    """The requirement for the ModelCache qwen."""
    return fnv1.ResourceSelector(
        api_version="modelplane.ai/v1alpha1", kind="ModelCache", match_name="qwen", namespace="ml-team"
    )


def _observed_replica(
    *,
    name: str,
    index: int,
    created: str,
    cluster_selector: dict[str, str] | None,
    binding_uid: str | None,
    remote_name: str | None,
    scheduled: dict[str, str] | None,
    ready: bool,
    serving: bool,
) -> fnv1.Resource:
    """A ModelReplica of my-model, created at created.

    ready and serving are its Ready and ModelServing conditions. If binding_uid
    isn't None, its function reported them about the placement on cluster-a
    that the binding with that UID made, for which it named its objects
    remote_name. If scheduled isn't None, it's the status and reason of the
    replica's Scheduled condition.
    """
    spec: dict[str, Any] = {
        "engines": [
            {
                "name": "main",
                "copies": 1,
                "members": [
                    {
                        "role": "Standalone",
                        "nodeSelector": {
                            "devices": [
                                {
                                    "name": "gpu",
                                    "count": 1,
                                    "selectors": [{"cel": 'device.driver == "gpu.nvidia.com"'}],
                                }
                            ]
                        },
                        "template": {"spec": {"containers": [{"name": "engine", "image": "vllm/vllm-openai:latest"}]}},
                    }
                ],
            }
        ],
    }
    if cluster_selector is not None:
        spec["clusterSelector"] = {"matchLabels": cluster_selector}
    replica: dict[str, Any] = {
        "apiVersion": "modelplane.ai/v1alpha1",
        "kind": "ModelReplica",
        "metadata": {
            "name": name,
            "namespace": "ml-team",
            "creationTimestamp": created,
            "labels": {"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": str(index)},
        },
        "spec": spec,
    }
    conditions: list[dict[str, str]] = [
        {
            "type": "Ready",
            "status": "True" if ready else "False",
            "reason": "Available" if ready else "Creating",
            "lastTransitionTime": "2026-12-02T09:01:00Z",
        },
        {
            "type": "ModelServing",
            "status": "True" if serving else "False",
            "reason": "Serving" if serving else "ModelStarting",
            "lastTransitionTime": "2026-12-02T09:01:00Z",
        },
    ]
    if scheduled is not None:
        conditions.append({"type": "Scheduled", **scheduled, "lastTransitionTime": "2026-12-02T09:01:00Z"})
    status: dict[str, Any] = {"conditions": conditions}
    if binding_uid is not None:
        status |= {"clusterName": "cluster-a", "bindingUID": binding_uid, "remoteName": remote_name}
    replica["status"] = status
    return fnv1.Resource(resource=resource.dict_to_struct(replica))


def _observed_endpoint() -> fnv1.Resource:
    """The ModelEndpoint my-model has for its replica on cluster-a, as observed."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelEndpoint",
                "metadata": {"name": "my-model-0", "namespace": "ml-team"},
            }
        )
    )


def _composed_replica(
    *,
    name: str,
    priority_class_name: str | None,
    cluster_selector: dict[str, str] | None,
    tolerations: list[dict[str, str]] | None,
    labels: dict[str, str],
    model_cache: str | None,
    serving_mode: str | None,
    endpoint_picker: dict[str, Any] | None,
    sidecar: dict[str, Any] | None,
    engines: list[dict[str, str]],
    args: list[str] | None,
    ready: fnv1.Ready,
) -> fnv1.Resource:
    """A composed ModelReplica of my-model, each of its engines running one Standalone GPU member."""
    container: dict[str, Any] = {"name": "engine", "image": "vllm/vllm-openai:latest"}
    if args is not None:
        container["args"] = args
    # Every container carries MODELPLANE_SERVED_MODEL_NAME, ahead of any env the
    # user wrote, so an arg can reference it. It's how an engine comes up under
    # the name Modelplane routes to, instead of Modelplane having to be told
    # what it was started with.
    container["env"] = [{"name": "MODELPLANE_SERVED_MODEL_NAME", "value": "ml-team/my-model"}]
    member = {
        # No worker block: it's only set on Worker members, and the XRD
        # deliberately has no schema default (defaults apply before CEL
        # validation, which forbids worker on a Standalone).
        "role": "Standalone",
        "nodeSelector": {
            "devices": [{"name": "gpu", "count": 1, "selectors": [{"cel": 'device.driver == "gpu.nvidia.com"'}]}]
        },
        # A sidecar passes through as written: only the engine gets the
        # served model name.
        "template": {"spec": {"containers": [container, *([sidecar] if sidecar is not None else [])]}},
    }
    spec: dict[str, Any] = {}
    if priority_class_name is not None:
        spec["priorityClassName"] = priority_class_name
    if cluster_selector is not None:
        spec["clusterSelector"] = {"matchLabels": cluster_selector}
    if tolerations is not None:
        spec["tolerations"] = tolerations
    if model_cache is not None:
        spec["modelCacheRef"] = {"name": model_cache}
    if serving_mode is not None:
        serving: dict[str, Any] = {"mode": serving_mode, "port": 8000}
        if endpoint_picker is not None:
            serving["router"] = "EndpointPicker"
            serving["endpointPicker"] = endpoint_picker
        spec["serving"] = serving
    spec["engines"] = [{**engine, "copies": 1, "members": [member]} for engine in engines]
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplica",
                "metadata": {"name": name, "namespace": "ml-team", "labels": labels},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _composed_endpoint(*, name: str, remote_name: str, labels: dict[str, str]) -> fnv1.Resource:
    """The ModelEndpoint for one of my-model's replicas on cluster-a, as composed.

    Its path is for remote_name, which the replica reports it names its objects
    on the cluster, and the path its HTTPRoute matches.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelEndpoint",
                "metadata": {"name": name, "namespace": "ml-team", "labels": labels},
                "spec": {
                    "origin": "https://cluster.clusters.example.com",
                    "api": {"schema": "OpenAI", "prefix": f"/ml-team/{remote_name}/v1"},
                    "model": "ml-team/my-model",
                },
            }
        )
    )


def _to_dict(msg: message.Message) -> dict:
    """msg as a dict with sorted keys, so pytest's diff of two lines them up."""
    return json.loads(json_format.MessageToJson(msg, sort_keys=True))


COMPOSE_CASES = [
    ComposeCase(
        name="FirstReconcile",
        reason=(
            "A deployment with no replicas creates them unplaced, and reports each waiting until a FleetScheduler "
            "binds it."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="PlacementInputs",
        reason=(
            "A replica carries what the FleetScheduler needs to place it: its deployment's priority class, "
            "tolerations and cluster selector."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name="production",
                    tolerations=[
                        {"key": "gpu-capacity", "operator": "Equal", "value": "reserved", "effect": "NoSchedule"}
                    ],
                    template_labels=None,
                    cluster_selector=v1alpha1.ClusterSelector(matchLabels={"tier": "gpu"}),
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name="production",
                        cluster_selector={"tier": "gpu"},
                        tolerations=[
                            {"key": "gpu-capacity", "operator": "Equal", "value": "reserved", "effect": "NoSchedule"}
                        ],
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="Waiting",
        reason=(
            "A replica with no binding is counted waiting, and the deployment reports the reason in its Scheduled "
            "condition."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "InsufficientCapacity"},
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InsufficientCapacity",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="OldestWaitingReason",
        reason=(
            "While replicas wait, the deployment reports the reason of the one created first, not the first by index."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=3,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T09:02:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=False,
                        serving=False,
                    ),
                    "replica-2": _observed_replica(
                        name="my-model-2",
                        index=2,
                        created="2026-12-02T09:01:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "PriorityClassNotFound"},
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=3, ready_replicas=1, waiting_replicas=2, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                    "replica-1": _composed_replica(
                        name="my-model-1",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "1"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "replica-2": _composed_replica(
                        name="my-model-2",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "2"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="PriorityClassNotFound",
                    message="1 of 3 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 3 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForCluster",
                    message="1 of 3 replicas ready",
                ),
            ],
        ),
    ),
    # Routing must not advertise a backend whose pods are still warming up
    # (#102).
    ComposeCase(
        name="Placed",
        reason=("A replica its binding places composes without an endpoint, because it isn't observed serving yet."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="LostBinding",
        reason=(
            "A replica that reported about a binding its FleetScheduler has since deleted is counted waiting, and its "
            "stale Scheduled condition gives no reason."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={"bindings": fnv1.Resources()},
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(resources={"bindings": _bindings_selector()}),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ReplicaReady",
        reason=(
            "A replica observed serving and Ready keeps its endpoint, at a path for its placement, and the "
            "deployment reports all replicas ready."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # A replica can stop serving after once serving, say in a crash-loop.
    # Deleting its endpoint stops traffic routing to the dead backend (#102).
    ComposeCase(
        name="ReplicaNotServing",
        reason=(
            "A replica observed not serving loses its endpoint, which is left out of desired so Crossplane deletes it."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "endpoint-0": _observed_endpoint(),
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ReplicaDegraded",
        reason=(
            "A replica that serves without being Ready keeps its endpoint, and the deployment reports itself degraded."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=False,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Degraded",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="NoGatewayHostname",
        reason=(
            "A serving replica on a cluster whose gateway has no hostname gets no endpoint, and the deployment "
            "waits for the gateway."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[_cluster(name="cluster-a", gateway_hostname=None, placement_labels=None)]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForGateway",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForGateway",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ClusterNotFound",
        reason=(
            "A serving replica whose cluster can't be read gets no endpoint, and the deployment waits for the gateway."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForGateway",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForGateway",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="StaleReport",
        reason=(
            "A replica whose status is about an earlier binding than its current one isn't counted serving or ready, "
            "so it gets no endpoint."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="97243be4-9173-4a29-8601-8da697e4dc24",
                            created="2026-12-02T09:30:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="Draining",
        reason=(
            "A serving replica whose binding drains keeps its replica but loses its endpoint, so routing stops "
            "before its pods do."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "endpoint-0": _observed_endpoint(),
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain={"reason": "Preempted", "until": "2026-12-02T09:06:00Z"},
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # The observed, Ready replica lets the endpoint compose this reconcile.
    ComposeCase(
        name="TemplateLabels",
        reason=(
            "A deployment's template labels land on its replica and its endpoint, alongside the labels Modelplane "
            "manages."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels={"tier": "prod", "team": "search"},
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={
                            "tier": "prod",
                            "team": "search",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/replica-index": "0",
                        },
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "tier": "prod",
                            "team": "search",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ManagedLabelWins",
        reason=("A template label with the same key as a managed label is overridden by the managed one."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels={"modelplane.ai/deployment": "wrong", "tier": "prod"},
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={
                            "tier": "prod",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/replica-index": "0",
                        },
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "tier": "prod",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="PlacementLabels",
        reason=("A cluster's placement labels land on the endpoints composed for it, which a ModelService selects by."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a",
                            gateway_hostname="cluster.clusters.example.com",
                            placement_labels={"example.org/region": "eu"},
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "example.org/region": "eu",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="PlacementLabelWins",
        reason=("A cluster's placement label overrides a template label of the same key on the endpoint."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels={"example.org/region": "wrong"},
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a",
                            gateway_hostname="cluster.clusters.example.com",
                            placement_labels={"example.org/region": "eu"},
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={
                            "example.org/region": "wrong",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/replica-index": "0",
                        },
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "example.org/region": "eu",
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # compose-model-replica reads serving and each engine's phase to pick
    # disaggregated routing, which role-labels the phase engines. The picker
    # and the sidecar are the user's, so they reach the replica as written.
    ComposeCase(
        name="PrefillDecode",
        reason=(
            "A PrefillDecode deployment copies its serving mode, default port, endpoint picker, each engine's phase, "
            "and the containers beside its engines onto the replica."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode="PrefillDecode",
                    endpoint_picker={
                        "template": {
                            "spec": {
                                "containers": [
                                    {
                                        "name": "epp",
                                        "image": "ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                        "args": ["--pool-name=$(MODELPLANE_POOL_NAME)"],
                                    }
                                ]
                            }
                        },
                        "config": {"kind": "EndpointPickerConfig", "plugins": [{"type": "always-disagg-pd-decider"}]},
                    },
                    sidecar={
                        "name": "sidecar",
                        "image": "ghcr.io/llm-d/llm-d-router-disagg-sidecar:v1.1.0",
                        "args": ["--kv-connector=nixlv2"],
                        "ports": [{"containerPort": 8000}],
                    },
                    engines=[{"name": "prefill", "phase": "Prefill"}, {"name": "decode", "phase": "Decode"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode="PrefillDecode",
                        endpoint_picker={
                            "template": {
                                "spec": {
                                    "containers": [
                                        {
                                            "name": "epp",
                                            "image": "ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                            "args": ["--pool-name=$(MODELPLANE_POOL_NAME)"],
                                        }
                                    ]
                                }
                            },
                            "config": {
                                "kind": "EndpointPickerConfig",
                                "plugins": [{"type": "always-disagg-pd-decider"}],
                            },
                        },
                        sidecar={
                            "name": "sidecar",
                            "image": "ghcr.io/llm-d/llm-d-router-disagg-sidecar:v1.1.0",
                            "args": ["--kv-connector=nixlv2"],
                            "ports": [{"containerPort": 8000}],
                        },
                        engines=[{"name": "prefill", "phase": "Prefill"}, {"name": "decode", "phase": "Decode"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownWaitingFirst",
        reason=(
            "Scaling down drops a waiting replica before any placed one, so no replica that's running goes while "
            "another waits."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=2,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T09:01:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=False,
                        serving=False,
                    ),
                    "replica-2": _observed_replica(
                        name="my-model-2",
                        index=2,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                        remote_name="my-model-2-797d0",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-2",
                            cluster="cluster-a",
                            uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=2, ready_replicas=2, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                    "replica-2": _composed_replica(
                        name="my-model-2",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "2"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-2": _composed_endpoint(
                        name="my-model-2",
                        remote_name="my-model-2-797d0",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "2",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="2 of 2 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="2 of 2 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="2 of 2 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownNewestWaiting",
        reason=(
            "Scaling down drops the newest of its waiting replicas, whatever its index, so the one that has "
            "waited longest keeps its place."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:01:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=False,
                        serving=False,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(items=[]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-1": _composed_replica(
                        name="my-model-1",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "1"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Queued",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownNotServing",
        reason=(
            "Scaling down drops a placed replica that isn't serving yet before a serving one, however long ago it "
            "was placed."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T08:00:00Z",
                        cluster_selector=None,
                        binding_uid="4456c186-be08-4415-893e-5ad8ecda5813",
                        remote_name="my-model-1-86e19",
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-1",
                            cluster="cluster-a",
                            uid="4456c186-be08-4415-893e-5ad8ecda5813",
                            created="2026-12-02T08:00:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownLatestPlaced",
        reason=(
            "Scaling down drops the serving replica whose binding is newest, though its replica is the older, because "
            "it has done the least work."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T08:30:00Z",
                        cluster_selector=None,
                        binding_uid="2937862a-b3fd-4419-8a9f-e1bffa0fc477",
                        remote_name="my-model-1-e0101",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-1",
                            cluster="cluster-a",
                            uid="2937862a-b3fd-4419-8a9f-e1bffa0fc477",
                            created="2026-12-02T09:30:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_UNSPECIFIED
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownDraining",
        reason=(
            "Scaling down drops a draining replica before any that's staying placed, even one that isn't serving "
            "yet, because it's leaving its cluster."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=2,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="4456c186-be08-4415-893e-5ad8ecda5813",
                        remote_name="my-model-1-86e19",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-2": _observed_replica(
                        name="my-model-2",
                        index=2,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                        remote_name="my-model-2-797d0",
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-1",
                            cluster="cluster-a",
                            uid="4456c186-be08-4415-893e-5ad8ecda5813",
                            created="2026-12-02T09:00:00Z",
                            drain={"reason": "Preempted", "until": "2026-12-02T09:06:00Z"},
                        ),
                        _binding(
                            name="my-model-2",
                            cluster="cluster-a",
                            uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                            created="2026-12-02T09:01:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=2, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                    "replica-2": _composed_replica(
                        name="my-model-2",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "2"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="2 of 2 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 2 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="1 of 2 replicas ready",
                ),
            ],
        ),
    ),
    # A waiting replica runs nothing, while the FleetScheduler can call a drain
    # off and leave a draining one where it is.
    ComposeCase(
        name="ScaleDownKeepsDraining",
        reason="Scaling down drops a waiting replica before a draining one, whose pods still run.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid=None,
                        remote_name=None,
                        scheduled={"status": "False", "reason": "Queued"},
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain={"reason": "Preempted", "until": "2026-12-02T09:06:00Z"},
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownNewestDraining",
        reason=(
            "Scaling down drops the draining replica whose binding is newest, though its replica is the older and "
            "has the lower index."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T08:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T08:30:00Z",
                        cluster_selector=None,
                        binding_uid="4456c186-be08-4415-893e-5ad8ecda5813",
                        remote_name="my-model-1-86e19",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:30:00Z",
                            drain={"reason": "Preempted", "until": "2026-12-02T09:36:00Z"},
                        ),
                        _binding(
                            name="my-model-1",
                            cluster="cluster-a",
                            uid="4456c186-be08-4415-893e-5ad8ecda5813",
                            created="2026-12-02T09:00:00Z",
                            drain={"reason": "Preempted", "until": "2026-12-02T09:36:00Z"},
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-1": _composed_replica(
                        name="my-model-1",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "1"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Draining",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ScaleDownNewestStarting",
        reason=(
            "Scaling down drops the not yet serving replica whose binding is newest, though its replica is the older "
            "and has the lower index."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T08:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                    "replica-1": _observed_replica(
                        name="my-model-1",
                        index=1,
                        created="2026-12-02T08:30:00Z",
                        cluster_selector=None,
                        binding_uid="4456c186-be08-4415-893e-5ad8ecda5813",
                        remote_name="my-model-1-86e19",
                        scheduled=None,
                        ready=False,
                        serving=False,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:30:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-1",
                            cluster="cluster-a",
                            uid="4456c186-be08-4415-893e-5ad8ecda5813",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-1": _composed_replica(
                        name="my-model-1",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "1"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="LowestFreeIndex",
        reason=(
            "Scaling up creates a replica at the lowest index the deployment isn't using, which is free when a "
            "middle replica was dropped."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=3,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "replica-2": _observed_replica(
                        name="my-model-2",
                        index=2,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                        remote_name="my-model-2-797d0",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                        _binding(
                            name="my-model-2",
                            cluster="cluster-a",
                            uid="003078db-99a2-4e6e-8a51-53a61f8d3c81",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        ),
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=3, ready_replicas=2, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                    "replica-1": _composed_replica(
                        name="my-model-1",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "1"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "replica-2": _composed_replica(
                        name="my-model-2",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "2"},
                        model_cache=None,
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-2": _composed_endpoint(
                        name="my-model-2",
                        remote_name="my-model-2-797d0",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "2",
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="2 of 3 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="2 of 3 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForCluster",
                    message="2 of 3 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ZeroReplicas",
        reason=(
            "A deployment of zero replicas declares no requirements, composes nothing, and reports NoReplicasDesired."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=0,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=0, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_TRUE
                ),
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
            ],
        ),
    ),
    # The scale-down is announced while the replica and endpoint still exist.
    ComposeCase(
        name="ScaleToZero",
        reason=("Scaling a running deployment to zero prunes its replica and endpoint, and announces the scale-down."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=0,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache=None,
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector=None,
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                    "endpoint-0": _observed_endpoint(),
                },
            ),
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=0, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_TRUE
                ),
            ),
            results=[
                fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Scaled to zero: removing all replicas"),
            ],
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="NoReplicasDesired",
                    message="0 replicas desired",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ModelCacheRef",
        reason=(
            "A deployment's modelCacheRef is copied onto its replica, and ModelCacheResolved reports the cache "
            "resolved."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache="qwen",
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
                "cache": fnv1.Resources(items=[_cache(cluster_selector=None)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector=None,
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache="qwen",
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cache": _cache_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ModelCacheResolved",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="ModelCacheResolved",
                ),
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # The cache stages only onto the clusters its selector matches, so a
    # replica must never land where the cache isn't.
    ComposeCase(
        name="CacheClusterSelector",
        reason=("A replica's cluster selector is its deployment's narrowed to the clusters its ModelCache stages to."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=v1alpha1.ClusterSelector(matchLabels={"tier": "gpu"}),
                    model_cache="qwen",
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
                "cache": fnv1.Resources(items=[_cache(cluster_selector={"matchLabels": {"region": "us-east"}})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector={"tier": "gpu", "region": "us-east"},
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache="qwen",
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cache": _cache_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ModelCacheResolved",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="ModelCacheResolved",
                ),
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="CacheUnresolved",
        reason=(
            "Until Crossplane fetches the referenced cache no replica is created, and ModelCacheResolved reports "
            "ModelCacheUnresolved."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache="qwen",
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=0, ready_replicas=0, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cache": _cache_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ModelCacheResolved",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelCacheUnresolved",
                    message="Waiting for ModelCache qwen",
                ),
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelCacheUnresolved",
                    message="0 of 1 replicas scheduled: replica creation waits for ModelCache qwen",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # The "cache" requirement resolves but matches nothing. The cache only
    # matters when loading weights, which already happened, so its
    # disappearance must not tear the deployment down: a replica keeps the
    # cluster selector it has, though the deployment may not create new ones.
    ComposeCase(
        name="CacheDeleted",
        reason=(
            "When the referenced cache is deleted the running replica keeps its endpoint and cluster selector, "
            "ModelCacheResolved reports ModelCacheNotFound, and the deployment isn't Ready because it can't "
            "create a replacement."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_deployment(
                    replicas=1,
                    priority_class_name=None,
                    tolerations=None,
                    template_labels=None,
                    cluster_selector=None,
                    model_cache="qwen",
                    serving_mode=None,
                    endpoint_picker=None,
                    sidecar=None,
                    engines=[{"name": "main"}],
                    selector_cel='device.driver == "gpu.nvidia.com"',
                    args=["--model=Qwen/Qwen3-0.6B"],
                ),
                resources={
                    "replica-0": _observed_replica(
                        name="my-model-0",
                        index=0,
                        created="2026-12-02T09:00:00Z",
                        cluster_selector={"region": "us-east"},
                        binding_uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                        remote_name="my-model-0-e0b47",
                        scheduled=None,
                        ready=True,
                        serving=True,
                    ),
                },
            ),
            required_resources={
                "bindings": fnv1.Resources(
                    items=[
                        _binding(
                            name="my-model-0",
                            cluster="cluster-a",
                            uid="96065e0d-8fd5-4960-8d6f-e55337a9b40b",
                            created="2026-12-02T09:00:00Z",
                            drain=None,
                        )
                    ]
                ),
                "cluster-cluster-a": fnv1.Resources(
                    items=[
                        _cluster(
                            name="cluster-a", gateway_hostname="cluster.clusters.example.com", placement_labels=None
                        )
                    ]
                ),
                "cache": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=1, waiting_replicas=0, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": _composed_replica(
                        name="my-model-0",
                        priority_class_name=None,
                        cluster_selector={"region": "us-east"},
                        tolerations=None,
                        labels={"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                        model_cache="qwen",
                        serving_mode=None,
                        endpoint_picker=None,
                        sidecar=None,
                        engines=[{"name": "main"}],
                        args=["--model=Qwen/Qwen3-0.6B"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "endpoint-0": _composed_endpoint(
                        name="my-model-0",
                        remote_name="my-model-0-e0b47",
                        labels={
                            "modelplane.ai/deployment": "my-model",
                            "modelplane.ai/cluster": "cluster-a",
                            "modelplane.ai/replica-index": "0",
                        },
                    ),
                },
            ),
            results=[
                fnv1.Result(severity=fnv1.SEVERITY_WARNING, message="ModelCache qwen not found; creating no replicas"),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                    "cluster-cluster-a": _cluster_selector(),
                    "cache": _cache_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ModelCacheResolved",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelCacheNotFound",
                    message="ModelCache qwen not found; creating no replicas",
                ),
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasScheduled",
                    message="1 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Serving",
                    message="1 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllReplicasReady",
                    message="1 of 1 replicas ready",
                ),
            ],
        ),
    ),
    # The XR and replica are written inline because only this case sets
    # volumes, init containers and probes on the member template.
    ComposeCase(
        name="MemberTemplateFields",
        reason=(
            "A member template's volumes, init containers and probes pass through to the replica as written, "
            "beside the served model name Modelplane adds."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=fnv1.Resource(
                    resource=resource.dict_to_struct(
                        v1alpha1.ModelDeployment(
                            metadata=metav1.ObjectMeta(name="my-model", namespace="ml-team"),
                            spec=v1alpha1.SpecModel2(
                                replicas=1,
                                template=v1alpha1.TemplateModel1(
                                    spec=v1alpha1.SpecModel1(
                                        engines=[
                                            v1alpha1.Engine(
                                                name="main",
                                                members=[
                                                    v1alpha1.Member(
                                                        role="Standalone",
                                                        nodeSelector=v1alpha1.NodeSelector(
                                                            devices=[
                                                                v1alpha1.Device(
                                                                    name="gpu",
                                                                    count=1,
                                                                    selectors=[
                                                                        v1alpha1.Selector(
                                                                            cel='device.driver == "gpu.nvidia.com"'
                                                                        )
                                                                    ],
                                                                ),
                                                            ],
                                                        ),
                                                        template=v1alpha1.Template(
                                                            spec=v1alpha1.Spec(
                                                                volumes=[
                                                                    v1alpha1.Volume(
                                                                        name="scratch", emptyDir={"sizeLimit": "1Gi"}
                                                                    )
                                                                ],
                                                                initContainers=[
                                                                    v1alpha1.InitContainer(
                                                                        name="stage",
                                                                        image="example.com/stage:1",
                                                                        volumeMounts=[
                                                                            v1alpha1.VolumeMount(
                                                                                name="model-cache",
                                                                                mountPath="/mnt/models",
                                                                            )
                                                                        ],
                                                                    ),
                                                                ],
                                                                containers=[
                                                                    v1alpha1.Container(
                                                                        name="engine",
                                                                        image="example.com/engine:1",
                                                                        volumeMounts=[
                                                                            v1alpha1.VolumeMount(
                                                                                name="scratch", mountPath="/scratch"
                                                                            )
                                                                        ],
                                                                        readinessProbe=v1alpha1.ReadinessProbe(
                                                                            httpGet=v1alpha1.HttpGet(
                                                                                path="/ready", port="http"
                                                                            )
                                                                        ),
                                                                        livenessProbe=v1alpha1.LivenessProbe(
                                                                            httpGet=v1alpha1.HttpGet(
                                                                                path="/live", port="http"
                                                                            )
                                                                        ),
                                                                        startupProbe=v1alpha1.StartupProbe(
                                                                            tcpSocket=v1alpha1.TcpSocket(port="http")
                                                                        ),
                                                                    ),
                                                                ],
                                                            ),
                                                        ),
                                                    ),
                                                ],
                                            ),
                                        ],
                                    ),
                                ),
                            ),
                        ).model_dump(exclude_none=True, mode="json", by_alias=True)
                    )
                ),
            ),
            required_resources={
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_model_deployment(
                    total_replicas=1, ready_replicas=0, waiting_replicas=1, ready=fnv1.READY_FALSE
                ),
                resources={
                    "replica-0": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "modelplane.ai/v1alpha1",
                                "kind": "ModelReplica",
                                "metadata": {
                                    "name": "my-model-0",
                                    "namespace": "ml-team",
                                    "labels": {
                                        "modelplane.ai/deployment": "my-model",
                                        "modelplane.ai/replica-index": "0",
                                    },
                                },
                                "spec": {
                                    "engines": [
                                        {
                                            "name": "main",
                                            "copies": 1,
                                            "members": [
                                                {
                                                    "role": "Standalone",
                                                    "nodeSelector": {
                                                        "devices": [
                                                            {
                                                                "name": "gpu",
                                                                "count": 1,
                                                                "selectors": [
                                                                    {"cel": 'device.driver == "gpu.nvidia.com"'}
                                                                ],
                                                            }
                                                        ]
                                                    },
                                                    "template": {
                                                        "spec": {
                                                            "volumes": [
                                                                {"name": "scratch", "emptyDir": {"sizeLimit": "1Gi"}}
                                                            ],
                                                            "initContainers": [
                                                                {
                                                                    "name": "stage",
                                                                    "image": "example.com/stage:1",
                                                                    "volumeMounts": [
                                                                        {
                                                                            "name": "model-cache",
                                                                            "mountPath": "/mnt/models",
                                                                        }
                                                                    ],
                                                                },
                                                            ],
                                                            "containers": [
                                                                {
                                                                    "name": "engine",
                                                                    "image": "example.com/engine:1",
                                                                    "env": [
                                                                        {
                                                                            "name": "MODELPLANE_SERVED_MODEL_NAME",
                                                                            "value": "ml-team/my-model",
                                                                        }
                                                                    ],
                                                                    "volumeMounts": [
                                                                        {"name": "scratch", "mountPath": "/scratch"}
                                                                    ],
                                                                    "readinessProbe": {
                                                                        "httpGet": {"path": "/ready", "port": "http"}
                                                                    },
                                                                    "livenessProbe": {
                                                                        "httpGet": {"path": "/live", "port": "http"}
                                                                    },
                                                                    "startupProbe": {"tcpSocket": {"port": "http"}},
                                                                },
                                                            ],
                                                        },
                                                    },
                                                }
                                            ],
                                        }
                                    ],
                                },
                            }
                        ),
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "bindings": _bindings_selector(),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="ReplicasScheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="0 of 1 replicas scheduled",
                ),
                fnv1.Condition(
                    type="ReplicasServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas serving",
                ),
                fnv1.Condition(
                    type="ReplicasReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="NoReplicasScheduled",
                    message="0 of 1 replicas ready",
                ),
            ],
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: ComposeCase) -> None:
    """RunFunction fans a deployment out to replicas and endpoints, and reports what its replicas' bindings say."""
    got = asyncio.run(fn.FunctionRunner().RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason


RESOLVE_REQUIRED_CASES = [
    ResolveRequiredCase(
        name="Present",
        reason="A requirement that resolved and matched a resource is PRESENT, with that resource.",
        req=fnv1.RunFunctionRequest(
            required_resources={
                "cache": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelCache",
                                    "metadata": {"name": "qwen"},
                                }
                            )
                        )
                    ]
                ),
            },
        ),
        requirement="cache",
        want=(
            fn.Resolution.PRESENT,
            {"apiVersion": "modelplane.ai/v1alpha1", "kind": "ModelCache", "metadata": {"name": "qwen"}},
        ),
    ),
    # The SDK returns None for this and for a requirement Crossplane hasn't
    # fetched alike. Only the requirement's key tells them apart.
    ResolveRequiredCase(
        name="Absent",
        reason="A requirement that resolved but matched nothing is ABSENT.",
        req=fnv1.RunFunctionRequest(required_resources={"cache": fnv1.Resources()}),
        requirement="cache",
        want=(fn.Resolution.ABSENT, None),
    ),
    ResolveRequiredCase(
        name="Unresolved",
        reason="A requirement Crossplane hasn't fetched is UNRESOLVED.",
        req=fnv1.RunFunctionRequest(),
        requirement="cache",
        want=(fn.Resolution.UNRESOLVED, None),
    ),
]


@pytest.mark.parametrize("case", RESOLVE_REQUIRED_CASES, ids=lambda case: case.name)
def test_resolve_required(case: ResolveRequiredCase) -> None:
    """resolve_required tells a found, a missing, and an unfetched requirement apart."""
    assert fn.resolve_required(case.req, case.requirement) == case.want, case.reason


INJECT_NAME_CASES = [
    # Env expansion is left to right, so an arg or a later entry
    # referencing $(MODELPLANE_SERVED_MODEL_NAME) only resolves if it's
    # first.
    InjectNameCase(
        name="UserEnv",
        reason="The served model name goes ahead of the env the user wrote.",
        template=mrv1alpha1.Template(
            spec=mrv1alpha1.Spec(
                containers=[
                    mrv1alpha1.Container(
                        name="engine",
                        image="vllm/vllm-openai:latest",
                        env=[mrv1alpha1.EnvItem(name="HF_TOKEN", value="x")],
                    )
                ]
            )
        ),
        served="ml-team/kimi-k2",
        want=mrv1alpha1.Template(
            spec=mrv1alpha1.Spec(
                containers=[
                    mrv1alpha1.Container(
                        name="engine",
                        image="vllm/vllm-openai:latest",
                        env=[
                            mrv1alpha1.EnvItem(name="MODELPLANE_SERVED_MODEL_NAME", value="ml-team/kimi-k2"),
                            mrv1alpha1.EnvItem(name="HF_TOKEN", value="x"),
                        ],
                    )
                ]
            )
        ),
    ),
    # Modelplane decides this value. Honouring an override would let the
    # engine answer to a name nothing routes to, which surfaces as a 404
    # from the engine rather than anything visible in status.
    InjectNameCase(
        name="UserOverride",
        reason="A MODELPLANE_SERVED_MODEL_NAME the user wrote is replaced by the served model name.",
        template=mrv1alpha1.Template(
            spec=mrv1alpha1.Spec(
                containers=[
                    mrv1alpha1.Container(
                        name="engine",
                        image="vllm/vllm-openai:latest",
                        env=[mrv1alpha1.EnvItem(name="MODELPLANE_SERVED_MODEL_NAME", value="mine")],
                    )
                ]
            )
        ),
        served="ml-team/kimi-k2",
        want=mrv1alpha1.Template(
            spec=mrv1alpha1.Spec(
                containers=[
                    mrv1alpha1.Container(
                        name="engine",
                        image="vllm/vllm-openai:latest",
                        env=[mrv1alpha1.EnvItem(name="MODELPLANE_SERVED_MODEL_NAME", value="ml-team/kimi-k2")],
                    )
                ]
            )
        ),
    ),
]


@pytest.mark.parametrize("case", INJECT_NAME_CASES, ids=lambda case: case.name)
def test_inject_name(case: InjectNameCase) -> None:
    """_inject_served_model_name puts the served model name first in each container's env."""
    got = case.template.model_copy(deep=True)  # noqa: MPT401  # _inject_served_model_name edits it in place.
    fn._inject_served_model_name(got, case.served)
    assert got.model_dump() == case.want.model_dump(), case.reason


SERVED_MODEL_NAME_CASES = [
    # So two deployments in different namespaces can't collide, and a
    # ModelService can rewrite one name for a whole deployment.
    ServedModelNameCase(
        name="Namespaced",
        reason="A deployment's served model name is its namespace and name, joined by a slash.",
        namespace="ml-team",
        deployment="kimi-k2",
        want="ml-team/kimi-k2",
    ),
]


@pytest.mark.parametrize("case", SERVED_MODEL_NAME_CASES, ids=lambda case: case.name)
def test_served_model_name(case: ServedModelNameCase) -> None:
    """served_model_name prefixes the deployment's name with its namespace."""
    assert fn.served_model_name(case.namespace, case.deployment) == case.want, case.reason
