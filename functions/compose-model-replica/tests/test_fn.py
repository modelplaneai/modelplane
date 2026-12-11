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

"""Tests for the compose-model-replica function.

Every resource the function composes on the remote cluster lands in
mp-ml-team-51733, the namespace mirroring the replica's.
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
from models.ai.modelplane.fleetscheduler import v1alpha1 as fsv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class Case:
    """A test case for compose-model-replica."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    want: fnv1.RunFunctionResponse


@dataclasses.dataclass
class ScheduledCase:
    """A test case for fn.scheduled."""

    name: str
    reason: str
    binding: mrbv1alpha1.ModelReplicaBinding
    want: resource.Condition


@dataclasses.dataclass
class UnboundCase:
    """A test case for fn.unbound_scheduled."""

    name: str
    reason: str
    labels: dict[str, str]
    schedulers: list[fsv1alpha1.FleetScheduler]
    want: resource.Condition


def _binding(*, engines: list[str]) -> fnv1.Resource:
    """The required ModelReplicaBinding test-replica, which placed the named engines on cluster-a.

    Each engine has one Standalone member on the pool frontier, claiming a
    GPU through the DeviceClass gpu.nvidia.com.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {
                    "name": "test-replica",
                    "namespace": "ml-team",
                    "uid": "8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    "creationTimestamp": "2026-12-02T10:04:12Z",
                },
                "spec": {
                    "clusterName": "cluster-a",
                    "engines": [
                        {
                            "name": engine,
                            "nodePoolName": "frontier",
                            "members": [
                                {
                                    "role": "Standalone",
                                    "deviceRequests": [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}],
                                }
                            ],
                        }
                        for engine in engines
                    ],
                },
            }
        )
    )


def _binding_selector() -> fnv1.ResourceSelector:
    """The requirement for the binding named for the replica, in the replica's namespace."""
    return fnv1.ResourceSelector(
        api_version="modelplane.ai/v1alpha1", kind="ModelReplicaBinding", match_name="test-replica", namespace="ml-team"
    )


def _desired_replica(*, pools: list[dict] | None, ready: fnv1.Ready) -> fnv1.Resource:
    """The desired ModelReplica, placed on cluster-a by the binding with UID 8845b948, with pools in its status if it has any."""
    status: dict = {
        "clusterName": "cluster-a",
        "bindingUID": "8845b948-1afb-4b8a-a2f1-ac13dcd09778",
        "remoteName": "test-replica-7206d",
    }
    if pools is not None:
        status["pools"] = pools
    return fnv1.Resource(resource=resource.dict_to_struct({"status": status}), ready=ready)


def _model_replica(*, binding_uid: str | None, copies: int, conditions: list[v1alpha1.Condition]) -> fnv1.Resource:
    """The ModelReplica XR test-replica in ml-team, replica 0 of my-deployment, with one Standalone engine.

    Its status says the binding with binding_uid placed it, unless that is None, and has conditions.

    The device request's CEL selector is as compose-model-deployment copies it from the deployment.
    """
    xr = v1alpha1.ModelReplica(
        metadata=metav1.ObjectMeta(
            name="test-replica",
            namespace="ml-team",
            labels={"modelplane.ai/deployment": "my-deployment", "modelplane.ai/replica-index": "0"},
        ),
        status=(
            v1alpha1.Status(bindingUID=binding_uid, conditions=conditions or None)
            if binding_uid or conditions
            else None
        ),
        spec=v1alpha1.SpecModel1(
            engines=[
                v1alpha1.Engine(
                    name="main",
                    copies=copies,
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
                                                cel='device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0'
                                            )
                                        ],
                                    ),
                                ]
                            ),
                            template=v1alpha1.Template(
                                spec=v1alpha1.Spec(
                                    containers=[
                                        v1alpha1.Container(
                                            name="engine",
                                            image="vllm/vllm-openai:latest",
                                            args=["--model=Qwen/Qwen3-0.6B"],
                                        ),
                                    ],
                                ),
                            ),
                        ),
                    ],
                ),
            ],
        ),
    )
    return fnv1.Resource(resource=resource.dict_to_struct(xr.model_dump(exclude_none=True, mode="json", by_alias=True)))


def _prefill_decode_replica(
    *,
    binding_uid: str | None,
    serving: v1alpha1.Serving,
    decode_init_containers: list[v1alpha1.InitContainer] | None,
) -> fnv1.Resource:
    """The ModelReplica XR test-replica in ml-team, replica 0 of my-deployment, serving PrefillDecode from a prefill and a decode engine.

    Each engine's pod runs only its engine container, plus decode_init_containers
    in the decode pod if given, so with None the decode pod has no sidecar.
    """
    xr = v1alpha1.ModelReplica(
        metadata=metav1.ObjectMeta(
            name="test-replica",
            namespace="ml-team",
            labels={"modelplane.ai/deployment": "my-deployment", "modelplane.ai/replica-index": "0"},
        ),
        status=v1alpha1.Status(bindingUID=binding_uid) if binding_uid else None,
        spec=v1alpha1.SpecModel1(
            serving=serving,
            engines=[
                v1alpha1.Engine(
                    name="prefill",
                    phase="Prefill",
                    copies=1,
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
                                                cel='device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0'
                                            )
                                        ],
                                    ),
                                ]
                            ),
                            template=v1alpha1.Template(
                                spec=v1alpha1.Spec(
                                    containers=[
                                        v1alpha1.Container(
                                            name="engine",
                                            image="vllm/vllm-openai:latest",
                                            args=["--model=Qwen/Qwen3-0.6B"],
                                        ),
                                    ],
                                ),
                            ),
                        ),
                    ],
                ),
                v1alpha1.Engine(
                    name="decode",
                    phase="Decode",
                    copies=1,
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
                                                cel='device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0'
                                            )
                                        ],
                                    ),
                                ]
                            ),
                            template=v1alpha1.Template(
                                spec=v1alpha1.Spec(
                                    initContainers=decode_init_containers,
                                    containers=[
                                        v1alpha1.Container(
                                            name="engine",
                                            image="vllm/vllm-openai:latest",
                                            args=["--model=Qwen/Qwen3-0.6B"],
                                        ),
                                    ],
                                ),
                            ),
                        ),
                    ],
                ),
            ],
        ),
    )
    return fnv1.Resource(resource=resource.dict_to_struct(xr.model_dump(exclude_none=True, mode="json", by_alias=True)))


def _cpu_claiming_replica(*, cpu_devices: int, cpu_request: str | None, copies: int) -> fnv1.Resource:
    """The ModelReplica XR test-replica, placed by the binding with UID 8845b948, with a Standalone engine claiming CPUs.

    Its member requests a GPU, as _model_replica's does, and cpu_devices
    devices named cpu. Its engine container requests and limits cpu_request
    cores, or sets no resources if that is None.
    """
    xr = v1alpha1.ModelReplica(
        metadata=metav1.ObjectMeta(
            name="test-replica",
            namespace="ml-team",
            labels={"modelplane.ai/deployment": "my-deployment", "modelplane.ai/replica-index": "0"},
        ),
        status=v1alpha1.Status(bindingUID="8845b948-1afb-4b8a-a2f1-ac13dcd09778"),
        spec=v1alpha1.SpecModel1(
            engines=[
                v1alpha1.Engine(
                    name="main",
                    copies=copies,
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
                                                cel='device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0'
                                            )
                                        ],
                                    ),
                                    v1alpha1.Device(
                                        name="cpu",
                                        count=cpu_devices,
                                        selectors=[
                                            v1alpha1.Selector(
                                                cel='device.capacity["dra.cpu"].cpu.compareTo(quantity("4")) >= 0'
                                            )
                                        ],
                                    ),
                                ]
                            ),
                            template=v1alpha1.Template(
                                spec=v1alpha1.Spec(
                                    containers=[
                                        v1alpha1.Container(
                                            name="engine",
                                            image="vllm/vllm-openai:latest",
                                            args=["--model=Qwen/Qwen3-0.6B"],
                                            resources=(
                                                v1alpha1.Resources(
                                                    requests={"cpu": cpu_request}, limits={"cpu": cpu_request}
                                                )
                                                if cpu_request is not None
                                                else None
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
    )
    return fnv1.Resource(resource=resource.dict_to_struct(xr.model_dump(exclude_none=True, mode="json", by_alias=True)))


def _cpu_claiming_binding() -> fnv1.Resource:
    """The required ModelReplicaBinding test-replica, which placed _cpu_claiming_replica's engine on cluster-a.

    It claims the member's gpu through the DeviceClass gpu.nvidia.com, and its
    cpu through dra.cpu.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelReplicaBinding",
                "metadata": {
                    "name": "test-replica",
                    "namespace": "ml-team",
                    "uid": "8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    "creationTimestamp": "2026-12-02T10:04:12Z",
                },
                "spec": {
                    "clusterName": "cluster-a",
                    "engines": [
                        {
                            "name": "main",
                            "nodePoolName": "frontier",
                            "members": [
                                {
                                    "role": "Standalone",
                                    "deviceRequests": [
                                        {"name": "gpu", "deviceClassName": "gpu.nvidia.com"},
                                        {"name": "cpu", "deviceClassName": "dra.cpu"},
                                    ],
                                }
                            ],
                        }
                    ],
                },
            }
        )
    )


def _cluster(*, provider_config_ref: str | None, observed: bool) -> fnv1.Resource:
    """The InferenceCluster cluster-a, with no status until it reports a providerConfigRef.

    Its pool frontier, of one node with eight GPUs free, is one the cluster agent
    reports on if observed is True.
    """
    cluster = {
        "apiVersion": "modelplane.ai/v1alpha1",
        "kind": "InferenceCluster",
        "metadata": {"name": "cluster-a"},
        "spec": {
            "cluster": {"source": "Existing", "existing": {"secretRef": {"name": "k"}}},
        },
    }
    pool: dict = {"name": "frontier", "nodes": 1}
    if observed:
        pool["observedNodes"] = 1
        pool["nodesByFreeDevices"] = [{"freeDevices": {"gpu.nvidia.com": 8}, "nodes": 1}]
    if provider_config_ref is not None:
        cluster["status"] = {
            "providerConfigRef": {"name": provider_config_ref},
            "gateway": {"address": "10.0.0.1"},
            "schedulablePools": [pool],
        }
    return fnv1.Resource(resource=resource.dict_to_struct(cluster))


def _deployment(
    *,
    ready: fnv1.Ready,
    name: str,
    claim_template_name: str,
    labels: dict,
    copies: int,
    init_containers: list[dict] | None,
) -> fnv1.Resource:
    """The Object composing an engine's Deployment.

    Its pod carries the labels the collector attributes the engine's metrics by:
    the deployment, the replica, the engine and the member's role.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {
                        "policy": "DeriveFromCelQuery",
                        "celQuery": (
                            "has(object.status) && has(object.status.conditions) && "
                            'object.status.conditions.exists(c, c.type == "Available" && c.status == "True")'
                            " && has(object.status.readyReplicas) && object.status.readyReplicas >= object.spec.replicas"
                            " && has(object.status.observedGeneration)"
                            " && object.status.observedGeneration == object.metadata.generation"
                            " && has(object.status.updatedReplicas) && object.status.updatedReplicas >= object.spec.replicas"
                            " && has(object.status.replicas) && object.status.replicas == object.status.updatedReplicas"
                        ),
                    },
                    "watch": True,
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "apps/v1",
                            "kind": "Deployment",
                            "metadata": {"name": name, "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "replicas": copies,
                                "selector": {"matchLabels": {"modelplane.ai/workload": name}},
                                "strategy": {
                                    "type": "RollingUpdate",
                                    "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
                                },
                                "template": {
                                    "metadata": {"labels": labels},
                                    "spec": {
                                        "containers": [
                                            {
                                                "name": "engine",
                                                "image": "vllm/vllm-openai:latest",
                                                "args": ["--model=Qwen/Qwen3-0.6B"],
                                                "ports": [{"name": "http", "containerPort": 8000}],
                                                "volumeMounts": [{"name": "dshm", "mountPath": "/dev/shm"}],
                                                "readinessProbe": {
                                                    "httpGet": {"path": "/health", "port": 8000},
                                                    "initialDelaySeconds": 30,
                                                    "periodSeconds": 10,
                                                    "timeoutSeconds": 5,
                                                },
                                                "resources": {"claims": [{"name": "devices"}]},
                                            }
                                        ],
                                        **({"initContainers": init_containers} if init_containers else {}),
                                        "volumes": [{"name": "dshm", "emptyDir": {"medium": "Memory"}}],
                                        "nodeSelector": {"modelplane.ai/pool": "frontier"},
                                        "priorityClassName": "modelplane",
                                        "resourceClaims": [
                                            {
                                                "name": "devices",
                                                "resourceClaimTemplateName": claim_template_name,
                                            }
                                        ],
                                        "tolerations": [
                                            {
                                                "key": "nvidia.com/gpu",
                                                "operator": "Exists",
                                                "effect": "NoSchedule",
                                            },
                                            {
                                                "key": "amd.com/gpu",
                                                "operator": "Exists",
                                                "effect": "NoSchedule",
                                            },
                                            {
                                                "key": "modelplane.ai/cpu",
                                                "operator": "Exists",
                                                "effect": "NoSchedule",
                                            },
                                        ],
                                    },
                                },
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _route(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the HTTPRoute to the InferencePool."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "gateway.networking.k8s.io/v1",
                            "kind": "HTTPRoute",
                            "metadata": {"name": "test-replica-7206d", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "parentRefs": [{"name": "cluster-gateway", "namespace": "modelplane-system"}],
                                "rules": [
                                    {
                                        "matches": [
                                            {
                                                "path": {
                                                    "type": "PathPrefix",
                                                    "value": "/ml-team/test-replica-7206d/",
                                                }
                                            }
                                        ],
                                        "timeouts": {"request": "0s"},
                                        "filters": [
                                            {
                                                "type": "URLRewrite",
                                                "urlRewrite": {
                                                    "path": {
                                                        "type": "ReplacePrefixMatch",
                                                        "replacePrefixMatch": "/",
                                                    }
                                                },
                                            }
                                        ],
                                        "backendRefs": [
                                            {
                                                "group": "inference.networking.k8s.io",
                                                "kind": "InferencePool",
                                                "name": "test-replica-7206d-pool",
                                            }
                                        ],
                                    }
                                ],
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _claim_template(*, ready: fnv1.Ready, name: str) -> fnv1.Resource:
    """The Object composing an engine's ResourceClaimTemplate."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "resource.k8s.io/v1",
                            "kind": "ResourceClaimTemplate",
                            "metadata": {"name": name, "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "spec": {
                                    "devices": {
                                        "requests": [
                                            {
                                                "name": "gpu",
                                                "exactly": {
                                                    "deviceClassName": "gpu.nvidia.com",
                                                    "count": 1,
                                                    "selectors": [
                                                        {
                                                            "cel": {
                                                                "expression": 'device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("80Gi")) >= 0'
                                                            }
                                                        }
                                                    ],
                                                },
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _inference_pool(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the InferencePool fronting the engine."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "inference.networking.k8s.io/v1",
                            "kind": "InferencePool",
                            "metadata": {"name": "test-replica-7206d-pool", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "selector": {"matchLabels": {"modelplane.ai/serving": "test-replica-7206d"}},
                                "targetPorts": [{"number": 8000}],
                                "endpointPickerRef": {"name": "test-replica-7206d-epp", "port": {"number": 9002}},
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp(*, ready: fnv1.Ready, config_checksum: str) -> fnv1.Resource:
    """The Object composing the endpoint picker's Deployment, running llm-d's picker with a config.

    Its pod carries the labels the collector attributes the picker's metrics by:
    the deployment, the replica and the picker role. The picker's command line
    takes the pool and the config's path from the environment Modelplane sets.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "watch": True,
                    "readiness": {
                        "policy": "DeriveFromCelQuery",
                        "celQuery": (
                            "has(object.status) && has(object.status.conditions) && "
                            'object.status.conditions.exists(c, c.type == "Available" && c.status == "True")'
                            ' && !object.status.conditions.exists(c, c.type == "Progressing" && c.status == "False")'
                        ),
                    },
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "apps/v1",
                            "kind": "Deployment",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "replicas": 2,
                                "strategy": {"rollingUpdate": {"maxUnavailable": 1}},
                                "selector": {"matchLabels": {"app": "test-replica-7206d-epp"}},
                                "template": {
                                    "metadata": {
                                        "labels": {
                                            "app": "test-replica-7206d-epp",
                                            "modelplane.ai/role": "picker",
                                            "modelplane.ai/deployment": "my-deployment",
                                            "modelplane.ai/replica": "0",
                                        },
                                        "annotations": {"modelplane.ai/epp-config-checksum": config_checksum},
                                    },
                                    "spec": {
                                        "serviceAccountName": "test-replica-7206d-epp",
                                        "containers": [
                                            {
                                                "name": "epp",
                                                "image": "ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                                "args": [
                                                    "--pool-name=$(MODELPLANE_POOL_NAME)",
                                                    "--pool-namespace=$(MODELPLANE_POOL_NAMESPACE)",
                                                    "--pool-group=inference.networking.k8s.io",
                                                    "--config-file=$(MODELPLANE_PICKER_CONFIG)",
                                                    "--grpc-port=$(MODELPLANE_GRPC_PORT)",
                                                    "--grpc-health-port=$(MODELPLANE_GRPC_HEALTH_PORT)",
                                                    "--metrics-port=$(MODELPLANE_METRICS_PORT)",
                                                    "--metrics-endpoint-auth=false",
                                                ],
                                                "env": [
                                                    {
                                                        "name": "MODELPLANE_POOL_NAME",
                                                        "value": "test-replica-7206d-pool",
                                                    },
                                                    {"name": "MODELPLANE_POOL_NAMESPACE", "value": "mp-ml-team-51733"},
                                                    {"name": "MODELPLANE_GRPC_PORT", "value": "9002"},
                                                    {"name": "MODELPLANE_GRPC_HEALTH_PORT", "value": "9003"},
                                                    {"name": "MODELPLANE_METRICS_PORT", "value": "9090"},
                                                    {
                                                        "name": "MODELPLANE_PICKER_CONFIG",
                                                        "value": "/config/epp-config.yaml",
                                                    },
                                                ],
                                                "ports": [
                                                    {"name": "grpc", "containerPort": 9002},
                                                    {"name": "grpc-health", "containerPort": 9003},
                                                    {"name": "http", "containerPort": 9090},
                                                ],
                                                "readinessProbe": {"grpc": {"port": 9003}, "periodSeconds": 2},
                                                "volumeMounts": [{"name": "config", "mountPath": "/config"}],
                                            }
                                        ],
                                        "volumes": [
                                            {
                                                "name": "config",
                                                "configMap": {"name": "test-replica-7206d-epp"},
                                            }
                                        ],
                                        "topologySpreadConstraints": [
                                            {
                                                "maxSkew": 1,
                                                "topologyKey": "kubernetes.io/hostname",
                                                "whenUnsatisfiable": "ScheduleAnyway",
                                                "labelSelector": {"matchLabels": {"app": "test-replica-7206d-epp"}},
                                                "matchLabelKeys": ["pod-template-hash"],
                                            },
                                        ],
                                    },
                                },
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp_config(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the default endpoint picker's ConfigMap, for an engine with the default block size."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "v1",
                            "kind": "ConfigMap",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "data": {
                                "epp-config.yaml": (
                                    "apiVersion: llm-d.ai/v1\n"
                                    "kind: EndpointPickerConfig\n"
                                    "plugins:\n"
                                    "- type: approx-prefix-cache-producer\n"
                                    "  parameters:\n"
                                    "    autoTune: false\n"
                                    "    blockSizeTokens: 64\n"
                                    "    maxPrefixTokensToMatch: 131072\n"
                                    "    lruCapacityPerServer: 31250\n"
                                    "- type: prefix-cache-scorer\n"
                                    "- type: queue-scorer\n"
                                    "- type: max-score-picker\n"
                                    "schedulingProfiles:\n"
                                    "- name: default\n"
                                    "  plugins:\n"
                                    "  - pluginRef: max-score-picker\n"
                                    "  - pluginRef: prefix-cache-scorer\n"
                                    "    weight: 2\n"
                                    "  - pluginRef: queue-scorer\n"
                                    "    weight: 1\n"
                                )
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp_role(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the endpoint picker's Role."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "rbac.authorization.k8s.io/v1",
                            "kind": "Role",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "rules": [
                                {
                                    "apiGroups": [""],
                                    "resources": ["pods"],
                                    "verbs": ["get", "watch", "list"],
                                },
                                {
                                    "apiGroups": ["inference.networking.k8s.io"],
                                    "resources": ["inferencepools"],
                                    "verbs": ["get", "watch", "list"],
                                },
                                {
                                    "apiGroups": ["llm-d.ai"],
                                    "resources": ["inferenceobjectives", "inferencemodelrewrites"],
                                    "verbs": ["get", "watch", "list"],
                                },
                            ],
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp_role_binding(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the endpoint picker's RoleBinding."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "rbac.authorization.k8s.io/v1",
                            "kind": "RoleBinding",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "subjects": [
                                {
                                    "kind": "ServiceAccount",
                                    "name": "test-replica-7206d-epp",
                                    "namespace": "mp-ml-team-51733",
                                }
                            ],
                            "roleRef": {
                                "apiGroup": "rbac.authorization.k8s.io",
                                "kind": "Role",
                                "name": "test-replica-7206d-epp",
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp_service_account(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the endpoint picker's ServiceAccount."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "v1",
                            "kind": "ServiceAccount",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _epp_service(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the endpoint picker's Service."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "v1",
                            "kind": "Service",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "selector": {"app": "test-replica-7206d-epp"},
                                "ports": [
                                    {
                                        "name": "grpc-ext-proc",
                                        "port": 9002,
                                        "targetPort": 9002,
                                        "appProtocol": "http2",
                                    }
                                ],
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _replica_observation() -> fnv1.Resource:
    """The watched and polled Object creating the replica's ReplicaObservation, selecting its engine pods, and marked ready."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "metadata": {"annotations": {"crossplane.io/poll-interval": "30s"}},
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "watch": True,
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "agent.modelplane.ai/v1alpha1",
                            "kind": "ReplicaObservation",
                            "metadata": {"name": "test-replica-7206d", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "podSelector": {
                                    "matchLabels": {
                                        "modelplane.ai/deployment": "my-deployment",
                                        "modelplane.ai/placement": "test-replica-7206d",
                                        "modelplane.ai/replica": "0",
                                    },
                                    "matchExpressions": [{"key": "modelplane.ai/engine", "operator": "Exists"}],
                                },
                            },
                        }
                    },
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _observed_replica_observation(*, status: dict) -> fnv1.Resource:
    """The observed Object creating the replica's ReplicaObservation, on which the cluster agent reported status."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {"forProvider": {"manifest": {"kind": "ReplicaObservation"}}},
                "status": {
                    "atProvider": {
                        "manifest": {
                            "apiVersion": "agent.modelplane.ai/v1alpha1",
                            "kind": "ReplicaObservation",
                            "metadata": {"name": "test-replica-7206d", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "podSelector": {
                                    "matchLabels": {
                                        "modelplane.ai/deployment": "my-deployment",
                                        "modelplane.ai/placement": "test-replica-7206d",
                                        "modelplane.ai/replica": "0",
                                    },
                                    "matchExpressions": [{"key": "modelplane.ai/engine", "operator": "Exists"}],
                                },
                            },
                            "status": status,
                        },
                    },
                },
            }
        )
    )


def _epp_disruption_budget(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The Object composing the endpoint picker's PodDisruptionBudget."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {
                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "policy/v1",
                            "kind": "PodDisruptionBudget",
                            "metadata": {"name": "test-replica-7206d-epp", "namespace": "mp-ml-team-51733"},
                            "spec": {
                                "maxUnavailable": 1,
                                "selector": {"matchLabels": {"app": "test-replica-7206d-epp"}},
                                "unhealthyPodEvictionPolicy": "AlwaysAllow",
                            },
                        }
                    },
                },
            }
        ),
        ready=ready,
    )


def _observed_deployment(*, ready: bool, ready_replicas: int) -> fnv1.Resource:
    """The engine's Deployment Object as observed back.

    ready sets the Object's derived Ready condition, and ready_replicas the
    Deployment's status.readyReplicas, which a Deployment leaves out at 0.
    """
    observed_manifest: dict = {"kind": "Deployment"}
    if ready_replicas:
        observed_manifest["status"] = {"readyReplicas": ready_replicas}
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "spec": {"forProvider": {"manifest": {"kind": "Deployment"}}},
                "status": {
                    "atProvider": {"manifest": observed_manifest},
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True" if ready else "False",
                            "reason": "Available" if ready else "Unavailable",
                            "lastTransitionTime": "2025-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


# One helper plays several roles: the observed route, claim template,
# InferencePool and endpoint picker objects. The function reads only an
# observed Object's Ready condition, so they all have the same shape.
def _observed_object(*, ready: bool) -> fnv1.Resource:
    """A composed Object as observed back, with the Ready condition its readiness policy derives."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True" if ready else "False",
                            "reason": "Available" if ready else "Unavailable",
                            "lastTransitionTime": "2025-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _unsynced_object(*, message: str) -> fnv1.Resource:
    """A composed Object that's Ready, as provider-kubernetes reports one it created but now can't update."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True",
                            "reason": "Available",
                            "lastTransitionTime": "2025-01-01T00:00:00Z",
                        },
                        {
                            "type": "Synced",
                            "status": "False",
                            "reason": "ReconcileError",
                            "message": message,
                            "lastTransitionTime": "2025-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _to_dict(msg: message.Message) -> dict:
    """msg as a dict with sorted keys, so pytest's diff of two lines them up."""
    return json.loads(json_format.MessageToJson(msg, sort_keys=True))


COMPOSE_CASES = [
    # A fatal result leaves the replica's existing resources as they are, so
    # nothing is composed. Crossplane marks any condition the function doesn't
    # set Unknown, so the conditions still report the pair's observed state.
    Case(
        name="PrefillDecodeRoutingMissing",
        reason=(
            "A stored PrefillDecode replica without a router or picker that still serves stops with a fatal result, "
            "composes nothing, and reports itself accepted, serving and its pods scheduled."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    serving=v1alpha1.Serving(mode="PrefillDecode"),
                    decode_init_containers=None,
                ),
                resources={
                    "test-replica-7206d/workload-native-prefill": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/workload-native-decode": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/replica-observation": _observed_replica_observation(
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Scheduled",
                                    "status": "True",
                                    "reason": "PodsScheduled",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "Ready",
                                    "status": "True",
                                    "reason": "PodsReady",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "pods": {"total": 2, "scheduled": 2, "ready": 2},
                            "devices": [
                                {
                                    "driver": "gpu.nvidia.com",
                                    "pool": "ip-10-0-54-161.ec2.internal",
                                    "device": "gpu-2",
                                    "nodeName": "ip-10-0-54-161.ec2.internal",
                                },
                                {
                                    "driver": "gpu.nvidia.com",
                                    "pool": "ip-10-0-54-161.ec2.internal",
                                    "device": "gpu-3",
                                    "nodeName": "ip-10-0-54-161.ec2.internal",
                                },
                            ],
                            "pools": [
                                {
                                    "name": "frontier",
                                    "lastAllocationTime": "2026-10-20T10:02:13.482915Z",
                                    "nodes": [
                                        {"name": "ip-10-0-54-161.ec2.internal", "devices": {"gpu.nvidia.com": 2}},
                                    ],
                                },
                            ],
                        }
                    ),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(
                    pools=[
                        {
                            "name": "frontier",
                            "lastAllocationTime": "2026-10-20T10:02:13.482915Z",
                            "nodes": [{"name": "ip-10-0-54-161.ec2.internal", "devices": {"gpu.nvidia.com": 2}}],
                        }
                    ],
                    ready=fnv1.READY_UNSPECIFIED,
                )
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="2 of 2 engine copies ready",
                ),
                fnv1.Condition(type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="AllPodsScheduled"),
            ],
        ),
    ),
    Case(
        name="DecodeEngineDown",
        reason=(
            "A stored PrefillDecode replica whose decode engine has no ready copy isn't serving, though its "
            "prefill engine is up."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    serving=v1alpha1.Serving(mode="PrefillDecode"),
                    decode_init_containers=None,
                ),
                resources={
                    "test-replica-7206d/workload-native-prefill": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/workload-native-decode": _observed_deployment(ready=False, ready_replicas=0),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="ModelStarting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="1 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="PrefillDecodePickerMissing",
        reason=(
            "A PrefillDecode replica with router EndpointPicker but no endpointPicker stops with a fatal result and "
            "composes nothing."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    serving=v1alpha1.Serving(mode="PrefillDecode", router="EndpointPicker"),
                    decode_init_containers=None,
                )
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="CpuClaimWithoutRequest",
        reason=(
            "A serving replica whose dra.cpu claim has no engine cpu request stops with a fatal result that asks "
            "for one, and reports itself accepted and serving."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_cpu_claiming_replica(cpu_devices=1, cpu_request=None, copies=1),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/resource-claim-main-standalone-11111": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_cpu_claiming_binding()]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message=(
                        "a dra.cpu claim is sized from the engine container's cpu request, and main/standalone sets "
                        "none: set resources requests and limits cpu to the cores the claim should take, below the "
                        "device's total so the node's shared containers keep a core"
                    ),
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="1 of 1 engine copies ready",
                ),
            ],
        ),
    ),
    # The replica's devices were edited to add a CPU claim, so the observed
    # claim template is the one composed for its GPU alone.
    Case(
        name="CPUClaimTwoDevices",
        reason=(
            "A replica with one of its two copies ready that now claims two dra.cpu devices stops with a fatal result, "
            "composes nothing, and reports itself degraded from what it observes."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_cpu_claiming_replica(cpu_devices=2, cpu_request="4", copies=2),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=False, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_cpu_claiming_binding()]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message=(
                        "main/standalone claims more than one dra.cpu device, but a dra.cpu claim takes the engine "
                        "container's cpu request from a single device: claim one"
                    ),
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Degraded",
                    message="1 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    # An earlier edit gave the replica the claim template the cluster rejects,
    # and its copies serve on devices they claimed before that. The claim
    # template the replica's spec now describes is under another key.
    Case(
        name="OldClaimTemplateRejected",
        reason=(
            "A serving replica whose claim template from an earlier spec isn't ready, and which now claims two "
            "dra.cpu devices, stops with a fatal result and reports itself serving and rolling out."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_cpu_claiming_replica(cpu_devices=2, cpu_request="4", copies=1),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=False),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_cpu_claiming_binding()]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message=(
                        "main/standalone claims more than one dra.cpu device, but a dra.cpu claim takes the engine "
                        "container's cpu request from a single device: claim one"
                    ),
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="RollingOut",
                    message="1 of 1 engine copies ready",
                ),
            ],
        ),
    ),
    # Modelplane can't tell which container is the disaggregation sidecar, so
    # it composes the pair as written and warns. The warning comes before the
    # first reconcile's Composing event.
    Case(
        name="DecodeWithoutSidecar",
        reason=(
            "A PrefillDecode replica whose decode pod runs only its engine composes its engines, pool and picker, "
            "and warns that every request skips prefill."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    decode_init_containers=None,
                    serving=v1alpha1.Serving(
                        mode="PrefillDecode",
                        router="EndpointPicker",
                        endpointPicker=v1alpha1.EndpointPicker(
                            template=v1alpha1.TemplateModel(
                                spec=v1alpha1.SpecModel(
                                    containers=[
                                        v1alpha1.ContainerModel(
                                            name="epp",
                                            image="ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                            args=[
                                                "--pool-name=$(MODELPLANE_POOL_NAME)",
                                                "--pool-namespace=$(MODELPLANE_POOL_NAMESPACE)",
                                                "--pool-group=inference.networking.k8s.io",
                                                "--config-file=$(MODELPLANE_PICKER_CONFIG)",
                                                "--grpc-port=$(MODELPLANE_GRPC_PORT)",
                                                "--grpc-health-port=$(MODELPLANE_GRPC_HEALTH_PORT)",
                                                "--metrics-port=$(MODELPLANE_METRICS_PORT)",
                                                "--metrics-endpoint-auth=false",
                                            ],
                                        )
                                    ]
                                )
                            ),
                            config={"apiVersion": "llm-d.ai/v1", "kind": "EndpointPickerConfig"},
                        ),
                    ),
                )
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-prefill": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-prefill-1e7e0",
                        claim_template_name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "prefill",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Prefill",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-prefill-1e7e0",
                            "llm-d.ai/role": "prefill",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/resource-claim-prefill-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c"
                    ),
                    "test-replica-7206d/workload-native-decode": _deployment(
                        init_containers=None,
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-decode-127f1",
                        claim_template_name="test-replica-7206d-decode-standalone-devices-09b42-af95d",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "decode",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Decode",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-decode-127f1",
                            "llm-d.ai/role": "decode",
                        },
                    ),
                    "test-replica-7206d/resource-claim-decode-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-decode-standalone-devices-09b42-af95d"
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="4c194b81db917abf3b31e7820a640341cccf4740fda95be49b31bc01b9afaefb",
                    ),
                    # The user's config, rendered as JSON with its keys sorted.
                    "test-replica-7206d/epp-config": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "Object",
                                "spec": {
                                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                                    "readiness": {"policy": "SuccessfulCreate"},
                                    "forProvider": {
                                        "manifest": {
                                            "apiVersion": "v1",
                                            "kind": "ConfigMap",
                                            "metadata": {
                                                "name": "test-replica-7206d-epp",
                                                "namespace": "mp-ml-team-51733",
                                            },
                                            "data": {
                                                "epp-config.yaml": (
                                                    "{\n"
                                                    '  "apiVersion": "llm-d.ai/v1",\n'
                                                    '  "kind": "EndpointPickerConfig"\n'
                                                    "}"
                                                )
                                            },
                                        }
                                    },
                                },
                            }
                        ),
                    ),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message=(
                        "The Decode engine's serving pod has no container beside the engine. llm-d's picker sends "
                        "prefill through a sidecar in the decode pod, so without one every request skips prefill."
                    ),
                ),
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    # A plain init container exits before the engine starts, so it isn't a sidecar.
    Case(
        name="DecodeWithInitContainer",
        reason="A decode pod whose only other container is a plain init container still warns that it has no sidecar.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    decode_init_containers=[
                        v1alpha1.InitContainer.model_validate({"name": "stage", "image": "busybox"})
                    ],
                    serving=v1alpha1.Serving(
                        mode="PrefillDecode",
                        router="EndpointPicker",
                        endpointPicker=v1alpha1.EndpointPicker(
                            template=v1alpha1.TemplateModel(
                                spec=v1alpha1.SpecModel(
                                    containers=[
                                        v1alpha1.ContainerModel(
                                            name="epp",
                                            image="ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                            args=[
                                                "--pool-name=$(MODELPLANE_POOL_NAME)",
                                                "--pool-namespace=$(MODELPLANE_POOL_NAMESPACE)",
                                                "--pool-group=inference.networking.k8s.io",
                                                "--config-file=$(MODELPLANE_PICKER_CONFIG)",
                                                "--grpc-port=$(MODELPLANE_GRPC_PORT)",
                                                "--grpc-health-port=$(MODELPLANE_GRPC_HEALTH_PORT)",
                                                "--metrics-port=$(MODELPLANE_METRICS_PORT)",
                                                "--metrics-endpoint-auth=false",
                                            ],
                                        )
                                    ]
                                )
                            ),
                            config={"apiVersion": "llm-d.ai/v1", "kind": "EndpointPickerConfig"},
                        ),
                    ),
                )
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-prefill": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-prefill-1e7e0",
                        claim_template_name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "prefill",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Prefill",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-prefill-1e7e0",
                            "llm-d.ai/role": "prefill",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/resource-claim-prefill-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c"
                    ),
                    "test-replica-7206d/workload-native-decode": _deployment(
                        init_containers=[{"name": "stage", "image": "busybox"}],
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-decode-127f1",
                        claim_template_name="test-replica-7206d-decode-standalone-devices-09b42-af95d",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "decode",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Decode",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-decode-127f1",
                            "llm-d.ai/role": "decode",
                        },
                    ),
                    "test-replica-7206d/resource-claim-decode-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-decode-standalone-devices-09b42-af95d"
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="4c194b81db917abf3b31e7820a640341cccf4740fda95be49b31bc01b9afaefb",
                    ),
                    # The user's config, rendered as JSON with its keys sorted.
                    "test-replica-7206d/epp-config": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "Object",
                                "spec": {
                                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                                    "readiness": {"policy": "SuccessfulCreate"},
                                    "forProvider": {
                                        "manifest": {
                                            "apiVersion": "v1",
                                            "kind": "ConfigMap",
                                            "metadata": {
                                                "name": "test-replica-7206d-epp",
                                                "namespace": "mp-ml-team-51733",
                                            },
                                            "data": {
                                                "epp-config.yaml": (
                                                    "{\n"
                                                    '  "apiVersion": "llm-d.ai/v1",\n'
                                                    '  "kind": "EndpointPickerConfig"\n'
                                                    "}"
                                                )
                                            },
                                        }
                                    },
                                },
                            }
                        ),
                    ),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message=(
                        "The Decode engine's serving pod has no container beside the engine. llm-d's picker sends "
                        "prefill through a sidecar in the decode pod, so without one every request skips prefill."
                    ),
                ),
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    # llm-d runs its routing proxy as a native sidecar: an init container with restartPolicy Always.
    Case(
        name="DecodeWithNativeSidecar",
        reason="A decode pod with a native-sidecar init container counts as having a sidecar, so nothing warns.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_prefill_decode_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    decode_init_containers=[
                        v1alpha1.InitContainer.model_validate(
                            {"name": "proxy", "image": "proxy", "restartPolicy": "Always"}
                        )
                    ],
                    serving=v1alpha1.Serving(
                        mode="PrefillDecode",
                        router="EndpointPicker",
                        endpointPicker=v1alpha1.EndpointPicker(
                            template=v1alpha1.TemplateModel(
                                spec=v1alpha1.SpecModel(
                                    containers=[
                                        v1alpha1.ContainerModel(
                                            name="epp",
                                            image="ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0",
                                            args=[
                                                "--pool-name=$(MODELPLANE_POOL_NAME)",
                                                "--pool-namespace=$(MODELPLANE_POOL_NAMESPACE)",
                                                "--pool-group=inference.networking.k8s.io",
                                                "--config-file=$(MODELPLANE_PICKER_CONFIG)",
                                                "--grpc-port=$(MODELPLANE_GRPC_PORT)",
                                                "--grpc-health-port=$(MODELPLANE_GRPC_HEALTH_PORT)",
                                                "--metrics-port=$(MODELPLANE_METRICS_PORT)",
                                                "--metrics-endpoint-auth=false",
                                            ],
                                        )
                                    ]
                                )
                            ),
                            config={"apiVersion": "llm-d.ai/v1", "kind": "EndpointPickerConfig"},
                        ),
                    ),
                )
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill", "decode"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-prefill": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-prefill-1e7e0",
                        claim_template_name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "prefill",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Prefill",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-prefill-1e7e0",
                            "llm-d.ai/role": "prefill",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/resource-claim-prefill-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-prefill-standalone-devices-09b42-40e3c"
                    ),
                    "test-replica-7206d/workload-native-decode": _deployment(
                        init_containers=[{"name": "proxy", "image": "proxy", "restartPolicy": "Always"}],
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-decode-127f1",
                        claim_template_name="test-replica-7206d-decode-standalone-devices-09b42-af95d",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "decode",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/phase": "Decode",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-decode-127f1",
                            "llm-d.ai/role": "decode",
                        },
                    ),
                    "test-replica-7206d/resource-claim-decode-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-decode-standalone-devices-09b42-af95d"
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="4c194b81db917abf3b31e7820a640341cccf4740fda95be49b31bc01b9afaefb",
                    ),
                    # The user's config, rendered as JSON with its keys sorted.
                    "test-replica-7206d/epp-config": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "Object",
                                "spec": {
                                    "providerConfigRef": {"kind": "ClusterProviderConfig", "name": "cluster-a-pc"},
                                    "readiness": {"policy": "SuccessfulCreate"},
                                    "forProvider": {
                                        "manifest": {
                                            "apiVersion": "v1",
                                            "kind": "ConfigMap",
                                            "metadata": {
                                                "name": "test-replica-7206d-epp",
                                                "namespace": "mp-ml-team-51733",
                                            },
                                            "data": {
                                                "epp-config.yaml": (
                                                    "{\n"
                                                    '  "apiVersion": "llm-d.ai/v1",\n'
                                                    '  "kind": "EndpointPickerConfig"\n'
                                                    "}"
                                                )
                                            },
                                        }
                                    },
                                },
                            }
                        ),
                    ),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    # The function only asserts readiness for a resource it can see in observed
    # state.
    Case(
        name="ClusterResolved",
        reason=(
            "With its cluster resolved, a first reconcile composes a native Deployment fronted by an InferencePool and "
            "endpoint picker, and marks none of it ready."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[])
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(
                    type="ModelAccepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Deploying",
                ),
                fnv1.Condition(
                    type="ModelServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                ),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="Replaced",
        reason=(
            "A replica placed anew, on another cluster or back on the one it left, composes everything under keys "
            "and names for its new placement and nothing under its last, so Crossplane deletes what the last one "
            "left, and its status records the new binding."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="c4d1a2b7-5e60-4f43-9a2e-1b7d3f6e8a90", copies=1, conditions=[]),
                resources={
                    "test-replica-cbab8/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-cbab8/model-route": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        init_containers=None,
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(
                    type="ModelAccepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Deploying",
                ),
                fnv1.Condition(
                    type="ModelServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                ),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    # A replica returns to waiting with its resources on its last cluster still
    # observed. Composing none of them has Crossplane delete them, and
    # ModelPodsScheduled stops relaying what that cluster's agent last saw.
    # UNBOUND_CASES covers each way the schedulers can explain a replica.
    Case(
        name="Waiting",
        reason=(
            "A replica with no binding composes nothing, says why the FleetScheduler that selects its namespace's "
            "labels lists it as waiting, and reports its model and pods waiting, with the XR not ready."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[]),
                "namespace": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "v1",
                                    "kind": "Namespace",
                                    "metadata": {"name": "ml-team", "labels": {"team": "ml"}},
                                }
                            )
                        )
                    ]
                ),
                "schedulers": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "FleetScheduler",
                                    "metadata": {"name": "default"},
                                    "spec": {"namespaceSelector": {"matchLabels": {"team": "ml"}}},
                                    "status": {
                                        "replicas": {"placed": 3, "waiting": 1, "draining": 0},
                                        "unsettled": [
                                            {
                                                "namespace": "ml-team",
                                                "name": "test-replica",
                                                "reason": "InsufficientCapacity",
                                            },
                                        ],
                                    },
                                }
                            )
                        ),
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=fnv1.Resource(ready=fnv1.READY_FALSE)),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    # Namespaces and FleetSchedulers are cluster-scoped, so
                    # neither requirement has a namespace.
                    "namespace": fnv1.ResourceSelector(api_version="v1", kind="Namespace", match_name="ml-team"),
                    "schedulers": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="FleetScheduler"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Scheduled",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InsufficientCapacity",
                    message=(
                        "No cluster has room, and preempting less important replicas wouldn't make enough, or its "
                        "class never preempts"
                    ),
                ),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(type="ModelReady", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"
                ),
            ],
        ),
    ),
    Case(
        name="BindingMismatch",
        reason=(
            "A binding that doesn't place an engine its replica now has gets a fatal result, which leaves the "
            "replica's existing resources as they are until the FleetScheduler places it again, and returns the "
            "conditions the replica has, so Crossplane doesn't mark them Unknown."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(
                    binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
                    copies=1,
                    conditions=[
                        v1alpha1.Condition(
                            type="Scheduled",
                            status="True",
                            reason="Scheduled",
                            lastTransitionTime=datetime.datetime(2026, 12, 2, 10, 6, 0, tzinfo=datetime.UTC),
                        ),
                        v1alpha1.Condition(
                            type="ModelAccepted",
                            status="True",
                            reason="Accepted",
                            lastTransitionTime=datetime.datetime(2026, 12, 2, 10, 6, 0, tzinfo=datetime.UTC),
                        ),
                        v1alpha1.Condition(
                            type="ModelServing",
                            status="True",
                            reason="Serving",
                            lastTransitionTime=datetime.datetime(2026, 12, 2, 10, 6, 0, tzinfo=datetime.UTC),
                        ),
                        v1alpha1.Condition(
                            type="ModelReady",
                            status="True",
                            reason="AllCopiesReady",
                            message="1 of 1 engine copies ready",
                            lastTransitionTime=datetime.datetime(2026, 12, 2, 10, 6, 0, tzinfo=datetime.UTC),
                        ),
                        v1alpha1.Condition(
                            type="ModelPodsScheduled",
                            status="True",
                            reason="AllPodsScheduled",
                            lastTransitionTime=datetime.datetime(2026, 12, 2, 10, 6, 0, tzinfo=datetime.UTC),
                        ),
                    ],
                ),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["prefill"])]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message=(
                        "Waiting for the FleetScheduler to place the replica as it is now: the binding doesn't place "
                        "the Standalone member of engine main"
                    ),
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(resources={"binding": _binding_selector()}),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="1 of 1 engine copies ready",
                ),
                fnv1.Condition(type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="AllPodsScheduled"),
            ],
        ),
    ),
    Case(
        name="ObservationKept",
        reason="A replica keeps its ReplicaObservation once composed, even when its cluster stops publishing an observation of its pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/replica-observation": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "Object",
                                "spec": {"forProvider": {"manifest": {"kind": "ReplicaObservation"}}},
                            }
                        )
                    ),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        init_containers=None,
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(
                    type="ModelAccepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Deploying",
                ),
                fnv1.Condition(
                    type="ModelServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                ),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="ObservationRelayed",
        reason=(
            "A replica relays that the agent has seen its pods scheduled, when it first saw their claims allocated on "
            "each pool, and the nodes its devices are on."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/replica-observation": _observed_replica_observation(
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Scheduled",
                                    "status": "True",
                                    "reason": "PodsScheduled",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "Ready",
                                    "status": "False",
                                    "reason": "Starting",
                                    "message": "0 of 1 pods ready",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "pods": {"total": 1, "scheduled": 1, "ready": 0},
                            "devices": [
                                {
                                    "driver": "gpu.nvidia.com",
                                    "pool": "ip-10-0-54-161.ec2.internal",
                                    "device": "gpu-2",
                                    "nodeName": "ip-10-0-54-161.ec2.internal",
                                },
                            ],
                            "pools": [
                                {
                                    "name": "frontier",
                                    "lastAllocationTime": "2026-10-20T10:02:13.482915Z",
                                    "nodes": [
                                        {
                                            "name": "ip-10-0-54-161.ec2.internal",
                                            "devices": {"gpu.nvidia.com": 1},
                                        },
                                    ],
                                },
                            ],
                        }
                    ),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(
                    pools=[
                        {
                            "name": "frontier",
                            "lastAllocationTime": "2026-10-20T10:02:13.482915Z",
                            "nodes": [{"name": "ip-10-0-54-161.ec2.internal", "devices": {"gpu.nvidia.com": 1}}],
                        }
                    ],
                    ready=fnv1.READY_UNSPECIFIED,
                ),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(
                    type="ModelAccepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Deploying",
                ),
                fnv1.Condition(
                    type="ModelServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                ),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
                fnv1.Condition(type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="AllPodsScheduled"),
            ],
        ),
    ),
    # The agent's schema requires a pool's allocation time.
    Case(
        name="ObservationInvalid",
        reason="A replica whose observation doesn't match the agent's schema can't tell whether its pods bound, rather than failing.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/replica-observation": _observed_replica_observation(
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Scheduled",
                                    "status": "True",
                                    "reason": "PodsScheduled",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "Ready",
                                    "status": "False",
                                    "reason": "Starting",
                                    "message": "0 of 1 pods ready",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "pods": {"total": 1, "scheduled": 1, "ready": 0},
                            "devices": [
                                {
                                    "driver": "gpu.nvidia.com",
                                    "pool": "ip-10-0-54-161.ec2.internal",
                                    "device": "gpu-2",
                                    "nodeName": "ip-10-0-54-161.ec2.internal",
                                },
                            ],
                            "pools": [{"name": "frontier"}],
                        }
                    ),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Ignoring the cluster agent's observation of this replica: it does not match the agent's "
                    "schema (1 problems).",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(
                    type="ModelAccepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Deploying",
                ),
                fnv1.Condition(
                    type="ModelServing",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                ),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="AgentNotReporting",
        reason="A replica on a cluster whose agent reports on none of its pools composes no ReplicaObservation and reports no ModelPodsScheduled condition.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[])
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
            ],
        ),
    ),
    # The engine changed from a Leader and Worker to Standalone, so its
    # LeaderWorkerSet's Object is still observed. Leaving workload-llmd-main out
    # of desired has Crossplane delete that Object, which deletes the
    # LeaderWorkerSet and frees its GPUs for the Deployment.
    Case(
        name="WorkloadKindChanged",
        reason=(
            "With the engine's LeaderWorkerSet still observed, the Deployment is composed under its own backend's key "
            "and the LeaderWorkerSet's is dropped, so the old workload's readiness doesn't count."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-llmd-main": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "Object",
                                "status": {
                                    "atProvider": {"manifest": {"status": {"readyReplicas": 1}}},
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2025-01-01T00:00:00Z",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_UNSPECIFIED,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Composing vllm/vllm-openai:latest on cluster-a",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="Deploying"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForModel",
                    message="0 of 1 engine copies ready",
                ),
            ],
        ),
    ),
    # Nothing is composed while waiting, so the XR is marked not ready rather
    # than left to aggregate to trivially ready.
    Case(
        name="ClusterUnresolved",
        reason="Before its cluster resolves, a replica composes nothing and reports waiting, with the XR not ready.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[])
            ),
            required_resources={"binding": fnv1.Resources(items=[_binding(engines=["main"])])},
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_FALSE)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Waiting for cluster to be resolved",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(type="ModelReady", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
            ],
        ),
    ),
    Case(
        name="NewBindingUnresolved",
        reason="A replica whose new binding is for a cluster that hasn't resolved can't tell whether its pods bound, rather than reporting them as the last placement left them.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="c4d1a2b7-5e60-4f43-9a2e-1b7d3f6e8a90", copies=1, conditions=[])
            ),
            required_resources={"binding": fnv1.Resources(items=[_binding(engines=["main"])])},
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_FALSE)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Waiting for cluster to be resolved",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(type="ModelReady", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="FirstBindingUnresolved",
        reason="A replica placed for the first time on a cluster that hasn't resolved can't tell whether its pods bound.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(composite=_model_replica(binding_uid=None, copies=1, conditions=[])),
            required_resources={"binding": fnv1.Resources(items=[_binding(engines=["main"])])},
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_FALSE)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Waiting for cluster to be resolved",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(type="ModelReady", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="NoProviderConfigRef",
        reason=(
            "A replica whose cluster has no providerConfigRef yet composes nothing and reports waiting, with the XR "
            "not ready."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[])
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref=None, observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=_desired_replica(pools=None, ready=fnv1.READY_FALSE)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Waiting for cluster providerConfigRef",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForCluster"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
                fnv1.Condition(type="ModelReady", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForModel"),
            ],
        ),
    ),
    # The route and claim template have no runtime readiness to wait on, so
    # their SuccessfulCreate Objects report Ready once applied. The "Composing
    # ..." event fires only on the first reconcile, before the workload is
    # observed, so there are no results.
    Case(
        name="ResourcesObserved",
        reason=(
            "With the workload observed Available and the route and claim template observed Ready, each is marked "
            "ready, while the unobserved routing objects stay unready, so the replica waits for its routing."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_TRUE,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForRouting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForRouting",
                    message="1 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="ResourceUnsynced",
        reason=(
            "A composed Object that provider-kubernetes can't apply to the cluster is reported in a warning, "
            "since Crossplane's Synced on the replica covers only applying the Object itself."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _unsynced_object(
                        message='cannot apply object: admission webhook "routes.example.com" denied the request'
                    ),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        init_containers=None,
                        copies=1,
                        ready=fnv1.READY_TRUE,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message=(
                        "Can't apply model-route to cluster-a: cannot apply object: admission webhook "
                        '"routes.example.com" denied the request'
                    ),
                ),
            ],
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForRouting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForRouting",
                    message="1 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    # An observed Object that isn't Ready is how a Service that failed to apply
    # looks, say because its name was invalid. Being observed isn't being
    # applied, and Crossplane holds the XR unready with it.
    Case(
        name="PickerServiceUnready",
        reason=(
            "With everything observed but the endpoint picker's Service Object not Ready, that Object stays unready "
            "and the replica waits for its routing."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=False),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_TRUE,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_UNSPECIFIED),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForRouting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForRouting",
                    message="1 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    # The Object's CEL-derived Ready is False. Crossplane holds the XR unready
    # with it, because the gateway fails closed without a picker, whatever the
    # InferencePool's failureMode says.
    Case(
        name="PickerUnavailable",
        reason=(
            "With everything observed but the endpoint picker's Object reporting Ready False, as it does until its "
            "Deployment is Available, that Object stays unready and the replica waits for its routing."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=1, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=False),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        copies=1,
                        ready=fnv1.READY_TRUE,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_UNSPECIFIED,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="WaitingForRouting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForRouting",
                    message="1 of 1 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="OneCopyDown",
        reason=(
            "With one of two copies ready and the routing in place, the replica serves through the ready copy but "
            "isn't at full capacity: ModelServing is True and ModelReady is False, and the workload stays unready."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=False, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_UNSPECIFIED,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Degraded",
                    message="1 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="ClaimChangedWhileServing",
        reason=(
            "With the member's device requests changed, the old claim template observed under the old key, and one "
            "of two copies ready, the replica keeps serving while the new template is created."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=False, ready_replicas=1),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-11111": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_UNSPECIFIED,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Degraded",
                    message="1 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="NoCopyReady",
        reason=("With no copy ready, the replica has started but isn't serving, whatever its routing."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=False, ready_replicas=0),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_UNSPECIFIED,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_FALSE, reason="ModelStarting"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="ModelStarting",
                    message="0 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="RollingOut",
        reason=(
            "With every copy ready but the workload not yet, as during a rolling update, the replica serves "
            "and reports itself rolling out rather than degraded."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=False, ready_replicas=2),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_UNSPECIFIED,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="RollingOut",
                    message="2 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="AllCopiesReady",
        reason=("With both copies ready and the routing in place, the replica is serving at full capacity."),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=2),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_TRUE,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="2 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="ClaimChangedAllReady",
        reason=(
            "With every copy ready and the changed claim template not yet observed, the replica serves but isn't "
            "ready until the new template is: ModelServing is True and ModelReady is False, rolling out."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=2),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-11111": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=False)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_TRUE,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_UNSPECIFIED, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="RollingOut",
                    message="2 of 2 engine copies ready",
                ),
            ],
        ),
    ),
    Case(
        name="ObservationComposedWhileServing",
        reason=(
            "A serving replica keeps serving at full capacity when the agent starts reporting on its pool, while the "
            "ReplicaObservation it then composes isn't yet observed."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=2),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        ready=fnv1.READY_TRUE,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                        init_containers=None,
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="2 of 2 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
    Case(
        name="NewBindingObserved",
        reason=(
            "A replica whose new binding composes a ReplicaObservation reports ModelPodsScheduled once, as waiting "
            "for the observation, not as the last placement left it."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_model_replica(binding_uid="c4d1a2b7-5e60-4f43-9a2e-1b7d3f6e8a90", copies=2, conditions=[]),
                resources={
                    "test-replica-7206d/workload-native-main": _observed_deployment(ready=True, ready_replicas=2),
                    "test-replica-7206d/model-route": _observed_object(ready=True),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _observed_object(ready=True),
                    "test-replica-7206d/inference-pool": _observed_object(ready=True),
                    "test-replica-7206d/epp": _observed_object(ready=True),
                    "test-replica-7206d/epp-config": _observed_object(ready=True),
                    "test-replica-7206d/epp-role": _observed_object(ready=True),
                    "test-replica-7206d/epp-rolebinding": _observed_object(ready=True),
                    "test-replica-7206d/epp-serviceaccount": _observed_object(ready=True),
                    "test-replica-7206d/epp-service": _observed_object(ready=True),
                    "test-replica-7206d/epp-disruption-budget": _observed_object(ready=True),
                },
            ),
            required_resources={
                "binding": fnv1.Resources(items=[_binding(engines=["main"])]),
                "cluster": fnv1.Resources(items=[_cluster(provider_config_ref="cluster-a-pc", observed=True)]),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_replica(pools=None, ready=fnv1.READY_UNSPECIFIED),
                resources={
                    "test-replica-7206d/workload-native-main": _deployment(
                        init_containers=None,
                        ready=fnv1.READY_TRUE,
                        copies=2,
                        name="test-replica-7206d-main-697b0",
                        claim_template_name="test-replica-7206d-main-standalone-devices-09b42-749c1",
                        labels={
                            "modelplane.ai/deployment": "my-deployment",
                            "modelplane.ai/engine": "main",
                            "modelplane.ai/replica": "0",
                            "modelplane.ai/placement": "test-replica-7206d",
                            "modelplane.ai/role": "Standalone",
                            "modelplane.ai/serving": "test-replica-7206d",
                            "modelplane.ai/workload": "test-replica-7206d-main-697b0",
                        },
                    ),
                    "test-replica-7206d/model-route": _route(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/resource-claim-main-standalone-09b42": _claim_template(
                        ready=fnv1.READY_TRUE, name="test-replica-7206d-main-standalone-devices-09b42-749c1"
                    ),
                    "test-replica-7206d/inference-pool": _inference_pool(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp": _epp(
                        ready=fnv1.READY_TRUE,
                        config_checksum="844e155abb86f2cd60a84bd6a048c712b2bb2957c3fbb09c7fa1ea8edd0771be",
                    ),
                    "test-replica-7206d/epp-config": _epp_config(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-role": _epp_role(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-rolebinding": _epp_role_binding(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-serviceaccount": _epp_service_account(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-service": _epp_service(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/epp-disruption-budget": _epp_disruption_budget(ready=fnv1.READY_TRUE),
                    "test-replica-7206d/replica-observation": _replica_observation(),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "binding": _binding_selector(),
                    "cluster": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        match_name="cluster-a",
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(type="Scheduled", status=fnv1.STATUS_CONDITION_TRUE, reason="Scheduled"),
                fnv1.Condition(type="ModelAccepted", status=fnv1.STATUS_CONDITION_TRUE, reason="Accepted"),
                fnv1.Condition(type="ModelServing", status=fnv1.STATUS_CONDITION_TRUE, reason="Serving"),
                fnv1.Condition(
                    type="ModelReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="AllCopiesReady",
                    message="2 of 2 engine copies ready",
                ),
                fnv1.Condition(
                    type="ModelPodsScheduled", status=fnv1.STATUS_CONDITION_UNKNOWN, reason="WaitingForObservation"
                ),
            ],
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: Case) -> None:
    """RunFunction dispatches to a backend to compose serving resources on a remote cluster."""
    got = asyncio.run(fn.FunctionRunner().RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason


SCHEDULED_CASES = [
    ScheduledCase(
        name="Placed",
        reason="A binding that neither preempts nor drains makes the replica Scheduled.",
        binding=mrbv1alpha1.ModelReplicaBinding(
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
            ),
        ),
        want=resource.Condition(typ="Scheduled", status="True", reason="Scheduled"),
    ),
    ScheduledCase(
        name="Preempting",
        reason="A binding that preempts makes the replica Scheduled with the reason Preempting.",
        binding=mrbv1alpha1.ModelReplicaBinding(
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
                preemption=mrbv1alpha1.Preemption(
                    victims=[
                        mrbv1alpha1.Victim(
                            namespace="research",
                            name="eval-replica",
                            bindingUID="3f1a6c2e-0d4b-4e7a-9b8c-5e2f1a7d9c03",
                        )
                    ]
                ),
            ),
        ),
        want=resource.Condition(
            typ="Scheduled",
            status="True",
            reason="Preempting",
            message="Waiting for less important replicas to stop and free its room",
        ),
    ),
    ScheduledCase(
        name="Preempted",
        reason="A binding that drains because it was preempted makes the replica Scheduled with the reason Preempted, saying when it leaves its cluster.",
        binding=mrbv1alpha1.ModelReplicaBinding(
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
                drain=mrbv1alpha1.Drain(
                    reason="Preempted", until=datetime.datetime(2026, 12, 2, 10, 5, 12, tzinfo=datetime.UTC)
                ),
            ),
        ),
        want=resource.Condition(
            typ="Scheduled",
            status="True",
            reason="Preempted",
            message="Leaving cluster-a at 2026-12-02T10:05:12Z: a more important replica needs its room",
        ),
    ),
    ScheduledCase(
        name="ClusterUnsuitable",
        reason="A binding that drains because its cluster no longer suits the replica makes the replica Scheduled with the reason ClusterUnsuitable, saying when it leaves its cluster.",
        binding=mrbv1alpha1.ModelReplicaBinding(
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
                drain=mrbv1alpha1.Drain(
                    reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 10, 5, 12, tzinfo=datetime.UTC)
                ),
            ),
        ),
        want=resource.Condition(
            typ="Scheduled",
            status="True",
            reason="ClusterUnsuitable",
            message="Leaving cluster-a at 2026-12-02T10:05:12Z: the cluster no longer suits the replica",
        ),
    ),
    ScheduledCase(
        name="NotSelected",
        reason="A binding that drains because its scheduler no longer selects the replica's namespace makes the replica Scheduled with the reason NotSelected, saying when it leaves its cluster.",
        binding=mrbv1alpha1.ModelReplicaBinding(
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
                drain=mrbv1alpha1.Drain(
                    reason="NotSelected", until=datetime.datetime(2026, 12, 2, 10, 5, 12, tzinfo=datetime.UTC)
                ),
            ),
        ),
        want=resource.Condition(
            typ="Scheduled",
            status="True",
            reason="NotSelected",
            message="Leaving cluster-a at 2026-12-02T10:05:12Z: the replica's namespace no longer matches its FleetScheduler's namespaceSelector",
        ),
    ),
]


@pytest.mark.parametrize("case", SCHEDULED_CASES, ids=lambda case: case.name)
def test_scheduled(case: ScheduledCase) -> None:
    """A placed replica's Scheduled condition reports whether its binding preempts or drains."""
    assert fn.scheduled(case.binding) == case.want, case.reason


UNBOUND_CASES = [
    UnboundCase(
        name="NoSchedulers",
        reason="A replica with no FleetScheduler to select its namespace is Scheduled False with NoFleetScheduler.",
        labels={"team": "ml"},
        schedulers=[],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="NoFleetScheduler",
            message="No FleetScheduler selects this replica's namespace",
        ),
    ),
    UnboundCase(
        name="NotSelected",
        reason="A scheduler whose namespaceSelector doesn't match the namespace's labels doesn't select it, though it lists the replica.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "research"})),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Queued",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="NoFleetScheduler",
            message="No FleetScheduler selects this replica's namespace",
        ),
    ),
    UnboundCase(
        name="NotListed",
        reason="A scheduler that selects a replica but lists only others hasn't reported on it yet, so the replica is Pending.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="research",
                            name="test-replica",
                            reason="Queued",
                        ),
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="other-replica",
                            reason="Queued",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="Unknown",
            reason="Pending",
            message="Its FleetScheduler hasn't reported on this replica yet",
        ),
    ),
    UnboundCase(
        name="NoMatchingCluster",
        reason="A replica its scheduler says no cluster could ever run says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="NoMatchingCluster",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="NoMatchingCluster",
            message="No Ready cluster could run this replica, even an empty one, given its selector, tolerations, devices and cache",
        ),
    ),
    UnboundCase(
        name="Unbinding",
        reason="A replica its scheduler holds back until its previous binding is deleted says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Unbinding",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="Unbinding",
            message="Waits for its previous binding to be deleted, since it can have only one",
        ),
    ),
    UnboundCase(
        name="InsufficientCapacity",
        reason="A replica its scheduler says no cluster has room for says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="InsufficientCapacity",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="InsufficientCapacity",
            message="No cluster has room, and preempting less important replicas wouldn't make enough, or its class never preempts",
        ),
    ),
    UnboundCase(
        name="Queued",
        reason="A replica its scheduler says would fit but waits behind others says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Queued",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="Queued",
            message="Would fit the room clusters have, but replicas ahead of it in the order take that room first",
        ),
    ),
    UnboundCase(
        name="AvoidsCluster",
        reason="A replica that waits, avoiding a cluster where its pods didn't all bind in time, says which and until when.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Queued",
                            avoidCluster=fsv1alpha1.AvoidCluster(
                                name="cluster-a", until=datetime.datetime(2026, 12, 2, 10, 19, 40, tzinfo=datetime.UTC)
                            ),
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="Queued",
            message=(
                "Would fit the room clusters have, but replicas ahead of it in the order take that room first. "
                "Its pods didn't all bind on cluster-a in time, so it avoids it until 2026-12-02T10:19:40Z"
            ),
        ),
    ),
    UnboundCase(
        name="PriorityClassNotFound",
        reason="A replica whose class doesn't exist says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="PriorityClassNotFound",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="PriorityClassNotFound",
            message="Names a ModelPriorityClass that doesn't exist",
        ),
    ),
    UnboundCase(
        name="ReplicaInvalid",
        reason="A replica whose nodeSelector doesn't compile says so.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="ReplicaInvalid",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="ReplicaInvalid",
            message="Has a nodeSelector that doesn't compile",
        ),
    ),
    UnboundCase(
        name="Deleting",
        reason="A scheduler that's being deleted doesn't select the replica, though its stale status lists it.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(
                    name="default",
                    deletionTimestamp=metav1.Time(datetime.datetime(2026, 12, 2, 10, 4, 13, tzinfo=datetime.UTC)),
                ),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Queued",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="NoFleetScheduler",
            message="No FleetScheduler selects this replica's namespace",
        ),
    ),
    UnboundCase(
        name="SecondScheduler",
        reason="A replica takes its reason from the scheduler that selects its namespace, not from another that lists it but doesn't select it.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="research"),
                spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "research"})),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="InsufficientCapacity",
                        ),
                    ]
                ),
            ),
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="ml"),
                spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Queued",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="False",
            reason="Queued",
            message="Would fit the room clusters have, but replicas ahead of it in the order take that room first",
        ),
    ),
    UnboundCase(
        name="Placed",
        reason="A replica a scheduler lists as preempting is placed, so its binding is yet to arrive and its state is Unknown.",
        labels={"team": "ml"},
        schedulers=[
            fsv1alpha1.FleetScheduler(
                metadata=metav1.ObjectMeta(name="default"),
                spec=fsv1alpha1.Spec(),
                status=fsv1alpha1.Status(
                    unsettled=[
                        fsv1alpha1.UnsettledItem(
                            namespace="ml-team",
                            name="test-replica",
                            reason="Preempting",
                        ),
                    ]
                ),
            ),
        ],
        want=resource.Condition(
            typ="Scheduled",
            status="Unknown",
            reason="Pending",
            message="Its FleetScheduler has placed this replica, and its binding hasn't arrived yet",
        ),
    ),
]


@pytest.mark.parametrize("case", UNBOUND_CASES, ids=lambda case: case.name)
def test_unbound(case: UnboundCase) -> None:
    """A replica with no binding takes its Scheduled condition from the FleetSchedulers that select its namespace."""
    assert fn.unbound_scheduled("ml-team", "test-replica", case.labels, case.schedulers) == case.want, case.reason


@dataclasses.dataclass
class SelectsCase:
    """A test case for fn.selects."""

    name: str
    reason: str
    labels: dict[str, str]
    scheduler: fsv1alpha1.FleetScheduler
    want: bool


# compose-fleet-scheduler matches a namespaceSelector's matchLabels the same
# way, with no code shared between the two.
SELECTS_CASES = [
    SelectsCase(
        name="EmptySelector",
        reason="An empty selector selects every namespace.",
        labels={"team": "ml"},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector()),
        ),
        want=True,
    ),
    SelectsCase(
        name="EmptyLabels",
        reason="An empty matchLabels selects every namespace.",
        labels={},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={})),
        ),
        want=True,
    ),
    SelectsCase(
        name="UnlabelledNamespace",
        reason="A selector with a label selects no namespace without labels.",
        labels={},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
        ),
        want=False,
    ),
    SelectsCase(
        name="Matching",
        reason="A namespace with the label of the selector's matchLabels is selected.",
        labels={"team": "ml"},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
        ),
        want=True,
    ),
    SelectsCase(
        name="ExtraLabels",
        reason="A namespace with labels beyond the selector's is selected.",
        labels={"team": "ml", "tier": "prod"},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
        ),
        want=True,
    ),
    SelectsCase(
        name="OtherValue",
        reason="A namespace whose label has another value isn't selected.",
        labels={"team": "research"},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml"})),
        ),
        want=False,
    ),
    SelectsCase(
        name="MissingLabel",
        reason="A namespace needs every one of the selector's labels.",
        labels={"team": "ml"},
        scheduler=fsv1alpha1.FleetScheduler(
            metadata=metav1.ObjectMeta(name="default"),
            spec=fsv1alpha1.Spec(
                namespaceSelector=fsv1alpha1.NamespaceSelector(matchLabels={"team": "ml", "tier": "prod"})
            ),
        ),
        want=False,
    ),
]


@pytest.mark.parametrize("case", SELECTS_CASES, ids=lambda case: case.name)
def test_selects(case: SelectsCase) -> None:
    """A scheduler selects the namespaces whose labels have all of its namespaceSelector's matchLabels."""
    assert fn.selects(case.scheduler, case.labels) == case.want, case.reason
