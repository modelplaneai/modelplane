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
covers: reading its inputs and the status it wrote last pass, keeping its
bindings and status while its inputs are incomplete, composing bindings and
ClusterUsages, its status, and its TTL. Every case runs at 09:05.
"""

import asyncio
import dataclasses
import datetime
import json

import pydantic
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


def _observed_binding(*, name: str, namespace: str, created: str, spec: dict) -> fnv1.Resource:
    """A binding of a replica of my-model, created at created, as the API server returns it."""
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
                    "creationTimestamp": created,
                    "labels": {
                        "modelplane.ai/deployment": "my-model",
                        "modelplane.ai/fleet-scheduler": "default",
                        "modelplane.ai/cluster": spec["clusterName"],
                    },
                },
                "spec": spec,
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


def _binding(*, name: str, namespace: str, spec: dict) -> fnv1.Resource:
    """A binding the scheduler composes for a replica of my-model, labelled with its cluster."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "labels": {
                        "modelplane.ai/deployment": "my-model",
                        "modelplane.ai/fleet-scheduler": "default",
                        "modelplane.ai/cluster": spec["clusterName"],
                    },
                },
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


def _status(*, status: dict) -> fnv1.Resource:
    """The scheduler's desired status, and its readiness."""
    return fnv1.Resource(resource=resource.dict_to_struct({"status": status}), ready=fnv1.READY_TRUE)


def _to_dict(msg: message.Message) -> dict:
    """msg as a dict with sorted keys, so pytest's diff of two lines them up."""
    return json.loads(json_format.MessageToJson(msg, sort_keys=True))


COMPOSE_CASES = [
    # Crossplane runs a function once before it has fetched what the function
    # requires. Crossplane would delete any binding the function didn't return.
    Case(
        name="RequirementsPending",
        reason="Until Crossplane has fetched what the scheduler requires, it returns every binding and usage it observed, and its status, unchanged.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    spec=v1alpha1.Spec(),
                    status=v1alpha1.Status(
                        replicas=v1alpha1.Replicas(placed=1, waiting=0, draining=1),
                        unsettled=[v1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="Preempted")],
                    ),
                ),
                resources={
                    "binding-ml-team.my-model-0": _observed_binding(
                        name="my-model-0",
                        namespace="ml-team",
                        created="2026-12-02T09:00:00Z",
                        spec={
                            "clusterName": "cluster-a",
                            "priorityClassName": "production",
                            "drain": {"reason": "Preempted", "until": "2026-12-02T09:05:30Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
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
                composite=fnv1.Resource(
                    resource=resource.dict_to_struct(
                        {
                            "status": {
                                "replicas": {"placed": 1, "waiting": 0, "draining": 1},
                                "unsettled": [{"namespace": "ml-team", "name": "my-model-0", "reason": "Preempted"}],
                            }
                        }
                    )
                ),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        spec={
                            "clusterName": "cluster-a",
                            "priorityClassName": "production",
                            "drain": {"reason": "Preempted", "until": "2026-12-02T09:05:30Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    Case(
        name="ReplicaPlaced",
        reason="A replica is bound to the cluster with room, a ClusterUsage protects its class but nothing protects the scheduler, and with nothing unsettled the TTL is the default.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class="production")]
                ),
                "priority-classes": fnv1.Resources(items=[_priority_class(name="production", value=1000)]),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_status(status={"replicas": {"placed": 1, "waiting": 0, "draining": 0}}),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        spec={
                            "clusterName": "cluster-a",
                            "priorityClassName": "production",
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    Case(
        name="ReplicaWaits",
        reason="A replica no cluster could run gets no binding and no ClusterUsage of its class, the scheduler's status says why it waits, and the scheduler runs again within ten seconds.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
            required_resources={
                "clusters": fnv1.Resources(),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class="production")]
                ),
                "priority-classes": fnv1.Resources(items=[_priority_class(name="production", value=1000)]),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=10)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 0, "waiting": 1, "draining": 0},
                        "unsettled": [
                            {
                                "namespace": "ml-team",
                                "name": "my-model-0",
                                "reason": "NoMatchingCluster",
                            }
                        ],
                    }
                ),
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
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
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_status(status={"replicas": {"placed": 1, "waiting": 0, "draining": 0}}),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        spec={
                            "clusterName": "cluster-b",
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    # cluster-a's labels no longer match the scheduler's clusterSelector, so
    # the replica on it drains, for the scheduler's five-second drain period.
    # Its binding says when the drain ends.
    Case(
        name="DrainDeadline",
        reason="A replica whose drain, as its binding records it, ends sooner than the default TTL sets the TTL to when it ends.",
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
                        created="2026-12-02T09:00:00Z",
                        spec={
                            "clusterName": "cluster-a",
                            "drain": {"reason": "ClusterUnsuitable", "until": "2026-12-02T09:05:03Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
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
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={"region": "eu"})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=3)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 1, "waiting": 0, "draining": 1},
                        "unsettled": [{"namespace": "ml-team", "name": "my-model-0", "reason": "ClusterUnsuitable"}],
                    }
                ),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        spec={
                            "clusterName": "cluster-a",
                            "drain": {"reason": "ClusterUnsuitable", "until": "2026-12-02T09:05:03Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    # cluster-a's labels no longer match the scheduler's clusterSelector, so
    # the replica on it drains, for the scheduler's minute-long drain period,
    # which ends half a second from now.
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
                        created="2026-12-02T09:00:00Z",
                        spec={
                            "clusterName": "cluster-a",
                            "drain": {"reason": "ClusterUnsuitable", "until": "2026-12-02T09:05:00.500000Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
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
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={"region": "eu"})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=1)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 1, "waiting": 0, "draining": 1},
                        "unsettled": [{"namespace": "ml-team", "name": "my-model-0", "reason": "ClusterUnsuitable"}],
                    }
                ),
                resources={
                    "binding-ml-team.my-model-0": _binding(
                        name="my-model-0",
                        namespace="ml-team",
                        spec={
                            "clusterName": "cluster-a",
                            "drain": {"reason": "ClusterUnsuitable", "until": "2026-12-02T09:05:00.500000Z"},
                            "engines": [
                                {
                                    "name": "main",
                                    "nodePoolName": "gpu",
                                    "members": [
                                        {
                                            "role": "Standalone",
                                            "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                        }
                                    ],
                                }
                            ],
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    # Crossplane forgot my-model-0's binding when it deleted it, but the
    # binding hasn't gone yet.
    Case(
        name="BindingDeleting",
        reason="A replica whose binding is still being deleted gets no new binding, and waits, Unbinding, until it's gone.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelReplicaBinding",
                                    "metadata": {
                                        "name": "my-model-0",
                                        "namespace": "ml-team",
                                        "uid": "8d4c7a52-0b8f-4d1b-9a43-6b2f0f3f9d11",
                                        "creationTimestamp": "2026-12-02T09:00:00Z",
                                        "deletionTimestamp": "2026-12-02T09:04:58Z",
                                        "finalizers": ["composite.apiextensions.crossplane.io"],
                                        "labels": {
                                            "modelplane.ai/deployment": "my-model",
                                            "modelplane.ai/fleet-scheduler": "default",
                                            "modelplane.ai/cluster": "cluster-a",
                                        },
                                    },
                                    "spec": {
                                        "clusterName": "cluster-a",
                                        "engines": [
                                            {
                                                "name": "main",
                                                "nodePoolName": "gpu",
                                                "members": [
                                                    {
                                                        "role": "Standalone",
                                                        "deviceRequests": [
                                                            {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                        ],
                                                    }
                                                ],
                                            }
                                        ],
                                    },
                                }
                            )
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=10)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 0, "waiting": 1, "draining": 0},
                        "unsettled": [
                            {
                                "namespace": "ml-team",
                                "name": "my-model-0",
                                "reason": "Unbinding",
                            }
                        ],
                    }
                ),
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    # my-model-0's placement on cluster-a timed out at 08:50:08. The status the
    # scheduler wrote then says to avoid cluster-a until 09:05:08.
    Case(
        name="AvoidCarried",
        reason=(
            "A waiting replica avoids the cluster its status entry says until the time it says, which sets the TTL "
            "when that's sooner than the waiting TTL."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    spec=v1alpha1.Spec(),
                    status=v1alpha1.Status(
                        replicas=v1alpha1.Replicas(placed=0, waiting=1, draining=0),
                        unsettled=[
                            v1alpha1.UnsettledItem(
                                namespace="ml-team",
                                name="my-model-0",
                                reason="Unbinding",
                                avoidCluster=v1alpha1.AvoidCluster(
                                    name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 5, 8, tzinfo=datetime.UTC)
                                ),
                            )
                        ],
                    ),
                ),
            ),
            required_resources={
                "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
                "replicas": fnv1.Resources(
                    items=[_replica(name="my-model-0", namespace="ml-team", priority_class=None)]
                ),
                "priority-classes": fnv1.Resources(),
                "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=8)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 0, "waiting": 1, "draining": 0},
                        "unsettled": [
                            {
                                "namespace": "ml-team",
                                "name": "my-model-0",
                                "reason": "InsufficientCapacity",
                                "avoidCluster": {"name": "cluster-a", "until": "2026-12-02T09:05:08Z"},
                            }
                        ],
                    }
                ),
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
    # Someone deleted my-model-0's binding, which Crossplane still references
    # while the binding's finalizer runs.
    Case(
        name="ObservedBindingDeleting",
        reason="A binding Crossplane still references but that's being deleted isn't composed again, and its replica waits, Unbinding, until it's gone.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(spec=v1alpha1.Spec(), status=None),
                resources={
                    "binding-ml-team.my-model-0": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "modelplane.ai/v1alpha1",
                                "kind": "ModelReplicaBinding",
                                "metadata": {
                                    "name": "my-model-0",
                                    "namespace": "ml-team",
                                    "uid": "8d4c7a52-0b8f-4d1b-9a43-6b2f0f3f9d11",
                                    "creationTimestamp": "2026-12-02T09:00:00Z",
                                    "deletionTimestamp": "2026-12-02T09:04:58Z",
                                    "finalizers": ["composite.apiextensions.crossplane.io"],
                                    "labels": {
                                        "modelplane.ai/deployment": "my-model",
                                        "modelplane.ai/fleet-scheduler": "default",
                                        "modelplane.ai/cluster": "cluster-a",
                                    },
                                },
                                "spec": {
                                    "clusterName": "cluster-a",
                                    "engines": [
                                        {
                                            "name": "main",
                                            "nodePoolName": "gpu",
                                            "members": [
                                                {
                                                    "role": "Standalone",
                                                    "deviceRequests": [
                                                        {"name": "gpu", "deviceClassName": "gpu.nvidia.com"}
                                                    ],
                                                }
                                            ],
                                        }
                                    ],
                                },
                            }
                        )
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
                "bindings": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=10)),
            desired=fnv1.State(
                composite=_status(
                    status={
                        "replicas": {"placed": 0, "waiting": 1, "draining": 0},
                        "unsettled": [
                            {
                                "namespace": "ml-team",
                                "name": "my-model-0",
                                "reason": "Unbinding",
                            }
                        ],
                    }
                ),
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
                    "bindings": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplicaBinding",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/fleet-scheduler": "default"}),
                    ),
                }
            ),
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: Case) -> None:
    """RunFunction binds the replicas the scheduler places, and records the rest in its status."""
    runner = fn.FunctionRunner(clock=lambda: datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC))
    got = asyncio.run(runner.RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason


def test_compose_invalid_input() -> None:
    """RunFunction fails the pass when a required resource doesn't match its schema, rather than planning without it."""
    # A ModelPriorityClass's schema requires its value.
    req = fnv1.RunFunctionRequest(
        observed=fnv1.State(composite=_xr(spec=v1alpha1.Spec(), status=None)),
        required_resources={
            "clusters": fnv1.Resources(items=[_cluster(name="cluster-a", labels={})]),
            "replicas": fnv1.Resources(
                items=[_replica(name="my-model-0", namespace="ml-team", priority_class="production")]
            ),
            "priority-classes": fnv1.Resources(
                items=[
                    fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "modelplane.ai/v1alpha1",
                                "kind": "ModelPriorityClass",
                                "metadata": {"name": "production"},
                                "spec": {},
                            }
                        )
                    )
                ]
            ),
            "namespaces": fnv1.Resources(items=[_namespace(name="ml-team", labels={})]),
            "bindings": fnv1.Resources(),
        },
    )
    runner = fn.FunctionRunner(clock=lambda: datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC))
    with pytest.raises(pydantic.ValidationError, match=r"spec\.value"):
        asyncio.run(runner.RunFunction(req, None))


@dataclasses.dataclass
class TrimCase:
    """A test case for fn.trim."""

    name: str
    reason: str
    entries: list[v1alpha1.UnsettledItem]
    waiting: set[tuple[str, str]]
    room: int
    want: list[v1alpha1.UnsettledItem]


# With the managedFields that record them, an entry for a replica named like
# a-0 in ml-team takes 290 bytes with reason Queued, 293 with Preempted, 301
# with ClusterUnsuitable, 304 with InsufficientCapacity, and 473 with
# InsufficientCapacity and a cluster it avoids.
TRIM_CASES = [
    TrimCase(
        name="WithinLimit",
        reason="Entries that fit are all kept, in order.",
        entries=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="b-0", reason="ClusterUnsuitable"),
        ],
        waiting={("ml-team", "a-0")},
        room=524288,
        want=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="b-0", reason="ClusterUnsuitable"),
        ],
    ),
    TrimCase(
        name="PlacedDroppedFirst",
        reason="Over the limit, the last placed replicas' entries go before any waiting one, and the rest keep their order.",
        entries=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="b-0", reason="Preempted"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="c-0", reason="InsufficientCapacity"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="ClusterUnsuitable"),
        ],
        waiting={("ml-team", "a-0"), ("ml-team", "c-0")},
        room=900,
        want=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="b-0", reason="Preempted"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="c-0", reason="InsufficientCapacity"),
        ],
    ),
    TrimCase(
        name="LastWaitingDropped",
        reason=(
            "Over the limit, the last waiting entries go, including a small one after a large one that didn't fit, "
            "and so does every placed replica's entry, though one would fit in the room they leave."
        ),
        entries=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
            v1alpha1.UnsettledItem(namespace="ml-team", name="b-0", reason="ClusterUnsuitable"),
            v1alpha1.UnsettledItem(
                namespace="ml-team",
                name="c-0",
                reason="InsufficientCapacity",
                avoidCluster=v1alpha1.AvoidCluster(
                    name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC)
                ),
            ),
            v1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="Queued"),
        ],
        waiting={("ml-team", "a-0"), ("ml-team", "c-0"), ("ml-team", "d-0")},
        room=700,
        want=[
            v1alpha1.UnsettledItem(namespace="ml-team", name="a-0", reason="Queued"),
        ],
    ),
]


@pytest.mark.parametrize("case", TRIM_CASES, ids=lambda case: case.name)
def test_trim(case: TrimCase) -> None:
    """trim keeps status.unsettled within its room, giving waiting replicas' entries the room first."""
    assert fn.trim(case.entries, case.waiting, case.room) == case.want, case.reason
