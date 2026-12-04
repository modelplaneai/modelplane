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

"""Tests for the compose-fleet-scheduler function.

These cover what the function adds around the plan, which test_scheduling
covers: reading its inputs, keeping its bindings while they're incomplete,
composing bindings and ClusterUsages, its status, and its TTL. Every case runs
at 09:05.
"""

import asyncio
import dataclasses
import datetime
import json

import pytest
from crossplane.function import resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from function import fn
from google.protobuf import duration_pb2 as durationpb
from google.protobuf import json_format, message
from google.protobuf import struct_pb2 as structpb
from models.ai.modelplane.fleetscheduler import v1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class Case:
    """A test case for compose-fleet-scheduler."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    want: fnv1.RunFunctionResponse


def _xr(*, spec: v1alpha1.Spec, status: v1alpha1.Status | None) -> fnv1.Resource:
    """The FleetScheduler default, with the defaults the XRD applies."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            v1alpha1.FleetScheduler(metadata=metav1.ObjectMeta(name="default"), spec=spec, status=status).model_dump(
                exclude_none=True, mode="json", by_alias=True
            )
        ),
    )


def _cluster(*, name: str, labels: dict[str, str]) -> fnv1.Resource:
    """A Ready InferenceCluster with one pool, gpu, of one node with four L4s, that the agent doesn't report on."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "InferenceCluster",
                "metadata": {"name": name, "labels": labels},
                "spec": {"cluster": {"source": "Existing", "existing": {"secretRef": {"name": "k"}}}},
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True",
                            "reason": "Available",
                            "lastTransitionTime": "2026-12-02T08:00:00Z",
                        }
                    ],
                    "gateway": {"address": "10.0.0.1", "hostname": f"{name}.clusters.example.com"},
                    "providerConfigRef": {"name": name},
                    "schedulablePools": [
                        {
                            "name": "gpu",
                            "nodes": 1,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                }
                            ],
                        }
                    ],
                },
            }
        ),
    )


def _replica(*, name: str, namespace: str, priority_class: str | None) -> fnv1.Resource:
    """A ModelReplica of my-model at index 0, created at 09:00, whose one engine asks for one GPU."""
    spec: dict = {
        "engines": [
            {
                "name": "main",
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
                        "template": {"spec": {"containers": [{"name": "engine", "image": "vllm/vllm-openai"}]}},
                    }
                ],
            }
        ]
    }
    if priority_class is not None:
        spec["priorityClassName"] = priority_class
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplica",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "labels": {"modelplane.ai/deployment": "my-model", "modelplane.ai/replica-index": "0"},
                    "creationTimestamp": "2026-12-02T09:00:00Z",
                },
                "spec": spec,
            }
        ),
    )


def _namespace(*, name: str, labels: dict[str, str]) -> fnv1.Resource:
    """A Namespace."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name, "labels": labels}}
        ),
    )


def _priority_class(*, name: str, value: int) -> fnv1.Resource:
    """A ModelPriorityClass."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelPriorityClass",
                "metadata": {"name": name},
                "spec": {"value": value},
            }
        ),
    )


def _observed_binding(*, name: str, namespace: str, placement: dict) -> fnv1.Resource:
    """A binding of my-model's replica at index 0 that places it, as the API server returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "uid": "8d4c7a52-0b8f-4d1b-9a43-6b2f0f3f9d11",
                    "resourceVersion": "4242",
                    "labels": {
                        "modelplane.ai/deployment": "my-model",
                        "modelplane.ai/replica-index": "0",
                        "modelplane.ai/fleet-scheduler": "default",
                        "modelplane.ai/cluster": placement["clusterName"],
                    },
                },
                "spec": {"placement": placement},
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True",
                            "reason": "Available",
                            "lastTransitionTime": "2026-12-02T09:00:01Z",
                        }
                    ]
                },
            }
        ),
    )


def _binding(*, name: str, namespace: str, cluster: str | None, spec: dict) -> fnv1.Resource:
    """A binding the scheduler composes for my-model's replica at index 0, labelled with its cluster if placed."""
    labels = {
        "modelplane.ai/deployment": "my-model",
        "modelplane.ai/replica-index": "0",
        "modelplane.ai/fleet-scheduler": "default",
    }
    if cluster is not None:
        labels["modelplane.ai/cluster"] = cluster
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {"name": name, "namespace": namespace, "labels": labels},
                "spec": spec,
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _usage(*, priority_class: str) -> fnv1.Resource:
    """The ClusterUsage the scheduler composes of a ModelPriorityClass."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "ClusterUsage",
                "spec": {
                    "of": {
                        "apiVersion": "modelplane.ai/v1alpha1",
                        "kind": "ModelPriorityClass",
                        "resourceRef": {"name": priority_class},
                    },
                    "reason": "FleetScheduler default places replicas whose pods take this class.",
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _deletion_guard() -> fnv1.Resource:
    """The ClusterUsage that blocks deleting the scheduler default while it places replicas."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "ClusterUsage",
                "spec": {
                    "of": {
                        "apiVersion": "modelplane.ai/v1alpha1",
                        "kind": "FleetScheduler",
                        "resourceRef": {"name": "default"},
                    },
                    "reason": "FleetScheduler default places replicas. To drain them before deleting it, "
                    "set a namespaceSelector that matches no namespace.",
                    "replayDeletion": True,
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _status(*, placed: int, waiting: int, draining: int) -> fnv1.Resource:
    """The scheduler's desired status, and its readiness."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {"status": {"replicas": {"placed": placed, "waiting": waiting, "draining": draining}}}
        ),
        ready=fnv1.READY_TRUE,
    )


def _to_dict(msg: message.Message) -> dict:
    """msg as a dict with sorted keys, so pytest's diff of two lines them up."""
    return json.loads(json_format.MessageToJson(msg, sort_keys=True))


COMPOSE_CASES = [
    # Crossplane runs a function once before it has fetched what the function
    # requires. Crossplane would delete any binding the function didn't return.
    Case(
        name="RequirementsPending",
        reason="Until Crossplane has fetched what the scheduler requires, it returns every binding and usage it observed unchanged.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(spec=v1alpha1.Spec(), status=None),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0",
                        namespace="ml-team",
                        placement={
                            "clusterName": "cluster-a",
                            "scheduledTime": "2026-12-02T09:00:00Z",
                            "priorityClassName": "production",
                            "engines": [
                                {
                                    "name": "main",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "nodePoolName": "gpu",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
                        },
                    ),
                    "usage-modelpriorityclass-production": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "protection.crossplane.io/v1beta1",
                                "kind": "ClusterUsage",
                                "metadata": {"name": "default-x7k2p", "uid": "1b2c3d4e"},
                                "spec": {
                                    "of": {
                                        "apiVersion": "modelplane.ai/v1alpha1",
                                        "kind": "ModelPriorityClass",
                                        "resourceRef": {"name": "production"},
                                    },
                                    "reason": "FleetScheduler default places replicas whose pods take this class.",
                                },
                            }
                        ),
                    ),
                },
            ),
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:00:00Z",
                                "priorityClassName": "production",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                    "usage-modelpriorityclass-production": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "protection.crossplane.io/v1beta1",
                                "kind": "ClusterUsage",
                                "metadata": {"name": "default-x7k2p"},
                                "spec": {
                                    "of": {
                                        "apiVersion": "modelplane.ai/v1alpha1",
                                        "kind": "ModelPriorityClass",
                                        "resourceRef": {"name": "production"},
                                    },
                                    "reason": "FleetScheduler default places replicas whose pods take this class.",
                                },
                            }
                        ),
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    # my-model-0 and cluster-b have no spec.cluster or engines, and broken has
    # no value, which their XRDs require.
    Case(
        name="InvalidInputsSkipped",
        reason="The scheduler warns about each input that doesn't match its schema and plans the rest: a placed invalid replica keeps its binding, a replica naming an invalid class waits saying so, and an invalid cluster takes no replica.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(spec=v1alpha1.Spec(), status=None),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0",
                        namespace="ml-team",
                        placement={
                            "clusterName": "cluster-a",
                            "scheduledTime": "2026-12-02T09:00:00Z",
                            "engines": [
                                {
                                    "name": "main",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "nodePoolName": "gpu",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
                        },
                    ),
                },
            ),
            required_resources={
                "clusters": fnv1.Resources(
                    items=[
                        _cluster(name="cluster-a", labels={}),
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "InferenceCluster",
                                    "metadata": {"name": "cluster-b"},
                                    "spec": {},
                                }
                            )
                        ),
                    ]
                ),
                "replicas": fnv1.Resources(
                    items=[
                        fnv1.Resource(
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
                                    "spec": {},
                                }
                            )
                        ),
                        _replica(name="other-0", namespace="ml-team", priority_class="broken"),
                        _replica(name="my-model-1", namespace="ml-team", priority_class=None),
                    ]
                ),
                "priority-classes": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelPriorityClass",
                                    "metadata": {"name": "broken"},
                                    "spec": {},
                                }
                            )
                        )
                    ]
                ),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=10)),
            desired=fnv1.State(
                composite=_status(placed=2, waiting=1, draining=0),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:00:00Z",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                                "frozen": {"reason": "ReplicaInvalid"},
                            }
                        },
                    ),
                    "binding-ml-team.my-model-1": _binding(
                        name="my-model-1",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:05:00Z",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                    "binding-ml-team.other-0": _binding(
                        name="other-0",
                        namespace="ml-team",
                        cluster=None,
                        spec={"waiting": {"reason": "PriorityClassInvalid"}},
                    ),
                    "usage-fleetscheduler": _deletion_guard(),
                },
            ),
            context=structpb.Struct(),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Skipping InferenceCluster cluster-b, which doesn't match its schema: "
                    "1 validation error for InferenceCluster",
                ),
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Skipping ModelReplica ml-team/my-model-0, which doesn't match its schema: "
                    "1 validation error for ModelReplica",
                ),
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Skipping ModelPriorityClass broken, which doesn't match its schema: "
                    "1 validation error for ModelPriorityClass",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    # The observed binding has no scheduledTime or engines, which the XRD
    # requires of a placement.
    Case(
        name="InvalidBindingKept",
        reason="The scheduler warns about a binding that doesn't match its schema, returns it as it observed it, doesn't plan its replica, and guards its own deletion in case the binding places it.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(spec=v1alpha1.Spec(), status=None),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0", namespace="ml-team", placement={"clusterName": "cluster-a"}
                    ),
                },
            ),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_status(placed=0, waiting=0, draining=0),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={"placement": {"clusterName": "cluster-a"}},
                    ),
                    "usage-fleetscheduler": _deletion_guard(),
                },
            ),
            context=structpb.Struct(),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Skipping ModelReplicaBinding ml-team/my-model-0, which doesn't match its schema: "
                    "2 validation errors for ModelReplicaBinding",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    Case(
        name="ReplicaPlaced",
        reason="A replica is bound to the cluster with room, a ClusterUsage protects its class and another the scheduler, and with nothing waiting the TTL is the default.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class="production")]
                ),
                "priority-classes": fnv1.Resources(items=[_priority_class(name="production", value=1000)]),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_status(placed=1, waiting=0, draining=0),
                resources={
                    "usage-fleetscheduler": _deletion_guard(),
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:05:00Z",
                                "priorityClassName": "production",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                    "usage-modelpriorityclass-production": _usage(priority_class="production"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    Case(
        name="ReplicaWaits",
        reason="A replica no cluster could run is bound waiting, with no ClusterUsage of its class or of the scheduler, and the scheduler runs again within ten seconds while it waits.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
            required_resources={
                "clusters": fnv1.Resources(),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class="production")]
                ),
                "priority-classes": fnv1.Resources(items=[_priority_class(name="production", value=1000)]),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=10)),
            desired=fnv1.State(
                composite=_status(placed=0, waiting=1, draining=0),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster=None,
                        spec={"waiting": {"reason": "NoMatchingCluster"}},
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    Case(
        name="SelectorsApplied",
        reason="The scheduler binds only replicas in the namespaces its namespaceSelector matches, and only onto the clusters its clusterSelector matches.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    spec=v1alpha1.Spec(
                        clusterSelector=v1alpha1.ClusterSelector(matchLabels={"region": "us"}),
                        namespaceSelector=v1alpha1.NamespaceSelector(matchLabels={"team": "ml"}),
                    ),
                    status=None,
                )
            ),
            required_resources={
                "clusters": fnv1.Resources(
                    items=[
                        _cluster(name="cluster-a", labels={"region": "eu"}),
                        _cluster(name="cluster-b", labels={"region": "us"}),
                    ]
                ),
                "replicas": fnv1.Resources(
                    items=[
                        _replica(name="my-model-0", namespace="ml-team", priority_class=None),
                        _replica(name="my-model-0", namespace="research", priority_class=None),
                    ]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(
                    items=[
                        _namespace(name="ml-team", labels={"team": "ml"}),
                        _namespace(name="research", labels={"team": "research"}),
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_status(placed=1, waiting=0, draining=0),
                resources={
                    "usage-fleetscheduler": _deletion_guard(),
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-b",
                        spec={
                            "placement": {
                                "clusterName": "cluster-b",
                                "scheduledTime": "2026-12-02T09:05:00Z",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    # cluster-a's labels no longer match the scheduler's clusterSelector, so
    # the replica on it drains, for the scheduler's five-second drain period.
    Case(
        name="DrainDeadline",
        reason="A replica that drains sooner than ten seconds from now sets the TTL to when its drain ends.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    spec=v1alpha1.Spec(
                        clusterSelector=v1alpha1.ClusterSelector(matchLabels={"region": "us"}),
                        drain=v1alpha1.Drain(periodSeconds=5),
                    ),
                    status=None,
                ),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0",
                        namespace="ml-team",
                        placement={
                            "clusterName": "cluster-a",
                            "scheduledTime": "2026-12-02T09:00:00Z",
                            "engines": [
                                {
                                    "name": "main",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "nodePoolName": "gpu",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
                            "drain": {"reason": "ClusterUnsuitable", "startTime": "2026-12-02T09:04:58Z"},
                        },
                    ),
                },
            ),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={"region": "eu"})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=3)),
            desired=fnv1.State(
                composite=_status(placed=1, waiting=0, draining=1),
                resources={
                    "usage-fleetscheduler": _deletion_guard(),
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:00:00Z",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                                "drain": {"reason": "ClusterUnsuitable", "startTime": "2026-12-02T09:04:58Z"},
                            }
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
    # cluster-a's labels no longer match the scheduler's clusterSelector, so
    # the replica on it drains, for the scheduler's minute-long drain period, which ends half a second from now.
    Case(
        name="DrainDeadlineFloor",
        reason="A drain that ends in under a second still asks for a TTL of one second, since a TTL of zero asks for no requeue.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    spec=v1alpha1.Spec(
                        clusterSelector=v1alpha1.ClusterSelector(matchLabels={"region": "us"}),
                        drain=v1alpha1.Drain(periodSeconds=60),
                    ),
                    status=None,
                ),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0",
                        namespace="ml-team",
                        placement={
                            "clusterName": "cluster-a",
                            "scheduledTime": "2026-12-02T09:00:00Z",
                            "engines": [
                                {
                                    "name": "main",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "nodePoolName": "gpu",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
                            "drain": {"reason": "ClusterUnsuitable", "startTime": "2026-12-02T09:04:00.500000Z"},
                        },
                    ),
                },
            ),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={"region": "eu"})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=1)),
            desired=fnv1.State(
                composite=_status(placed=1, waiting=0, draining=1),
                resources={
                    "usage-fleetscheduler": _deletion_guard(),
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        cluster="cluster-a",
                        spec={
                            "placement": {
                                "clusterName": "cluster-a",
                                "scheduledTime": "2026-12-02T09:00:00Z",
                                "engines": [
                                    {
                                        "name": "main",
                                        "members": [
                                            {
                                                "role": "Standalone",
                                                "nodePoolName": "gpu",
                                                "deviceRequests": [
                                                    {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                ],
                                            }
                                        ],
                                    }
                                ],
                                "drain": {"reason": "ClusterUnsuitable", "startTime": "2026-12-02T09:04:00.500000Z"},
                            }
                        },
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "clusters": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceCluster"),
                    "replicas": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelReplica"),
                    "priority-classes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="ModelPriorityClass"
                    ),
                    "namespaces": fnv1.ResourceSelector(api_version="v1", kind="Namespace"),
                }
            ),
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: Case) -> None:
    """RunFunction binds the replicas the scheduler selects."""
    runner = fn.FunctionRunner(clock=lambda: datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC))
    got = asyncio.run(runner.RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason
