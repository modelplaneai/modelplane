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

"""Tests for the compose-inference-cluster function."""

import asyncio
import dataclasses
import json

import pytest
from crossplane.function import resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from function import fn
from google.protobuf import duration_pb2 as durationpb
from google.protobuf import json_format, message
from google.protobuf import struct_pb2 as structpb
from models.ai.modelplane.inferencecluster import v1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class ComposeCase:
    """A test case for RunFunction."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    want: fnv1.RunFunctionResponse


@dataclasses.dataclass
class GatewayHostnameCase:
    """A test case for _gateway_hostname."""

    name: str
    reason: str
    cluster_name: str
    want: str


def _inference_cluster(*, cluster: v1alpha1.Cluster, node_pools: list[v1alpha1.NodePool] | None) -> fnv1.Resource:
    """The observed InferenceCluster XR, test-cluster, with node_pools unless they're None."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            v1alpha1.InferenceCluster(
                metadata=metav1.ObjectMeta(name="test-cluster", namespace="modelplane-system"),
                spec=v1alpha1.Spec(cluster=cluster, nodePools=node_pools),
            ).model_dump(exclude_none=True, mode="json", by_alias=True)
        ),
    )


def _desired_inference_cluster(
    *, schedulable_pools: list[dict], node_pools: list[dict] | None, cache: dict | None, gateway: dict | None
) -> fnv1.Resource:
    """The desired InferenceCluster XR's status, with its node pools, cache and gateway unless they're None."""
    status: dict = {
        "providerConfigRef": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
        "namespace": "modelplane-system",
        "schedulablePools": schedulable_pools,
    }
    if node_pools is not None:
        status["nodePools"] = node_pools
    if cache is not None:
        status["cache"] = cache
    if gateway is not None:
        status["gateway"] = gateway
    return fnv1.Resource(resource=resource.dict_to_struct({"status": status}))


def _inference_class(*, name: str, count: int, memory: str, provisioning: dict) -> fnv1.Resource:
    """An InferenceClass of count DRA-claimed NVIDIA GPUs with memory each, as its class requirement returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "InferenceClass",
                "metadata": {"name": name},
                "spec": {
                    "devices": [
                        {
                            "name": "gpu",
                            "claim": "DRA",
                            "driver": "gpu.nvidia.com",
                            "deviceClassName": "gpu.nvidia.com",
                            "count": count,
                            "capacity": {"memory": {"value": memory}},
                        },
                    ],
                    "provisioning": provisioning,
                },
            }
        )
    )


def _cpu_inference_class(*, name: str, cpus: str, provisioning: dict) -> fnv1.Resource:
    """An InferenceClass of one DRA-claimed CPU device of cpus cores, as its class requirement returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "InferenceClass",
                "metadata": {"name": name},
                "spec": {
                    "devices": [
                        {
                            "name": "cpu",
                            "claim": "DRA",
                            "driver": "dra.cpu",
                            "deviceClassName": "dra.cpu",
                            "count": 1,
                            "capacity": {"cpu": {"value": cpus}},
                        },
                    ],
                    "provisioning": provisioning,
                },
            }
        )
    )


def _system_class(*, name: str, provisioning: dict) -> fnv1.Resource:
    """A SystemClass describing a System pool's machines, as its class requirement returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "SystemClass",
                "metadata": {"name": name},
                "spec": {"provisioning": provisioning},
            }
        )
    )


def _capacity_reservation(*, name: str, spec: dict) -> fnv1.Resource:
    """A CapacityReservation with spec, as its reservation requirement returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "CapacityReservation",
                "metadata": {"name": name},
                "spec": spec,
            }
        )
    )


def _inference_gateway(*, name: str, cluster: str, status: dict | None) -> fnv1.Resource:
    """An InferenceGateway on cluster, as the gateways requirement returns it, with status unless it's None."""
    gateway: dict = {
        "apiVersion": "modelplane.ai/v1alpha1",
        "kind": "InferenceGateway",
        "metadata": {"name": name},
        "spec": {"clusterName": cluster},
    }
    if status is not None:
        gateway["status"] = status
    return fnv1.Resource(resource=resource.dict_to_struct(gateway))


def _model_cache(*, name: str, namespace: str, cluster: str) -> fnv1.Resource:
    """A ModelCache staged onto cluster, as the model-caches requirement returns it."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "ModelCache",
                "metadata": {"name": name, "namespace": namespace},
                "spec": {"source": "HuggingFace"},
                "status": {"clusters": [{"name": cluster, "phase": "Ready"}]},
            }
        )
    )


def _observed_activation_policy(*, activated: list[str]) -> fnv1.Resource:
    """The observed ManagedResourceActivationPolicy, reporting the kinds it has activated."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "apiextensions.crossplane.io/v1alpha1",
                "kind": "ManagedResourceActivationPolicy",
                "status": {"activated": activated},
            }
        )
    )


def _observed_serving_stack(*, gateway: dict) -> fnv1.Resource:
    """The observed ServingStack, Ready, with the gateway status it has published."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "ServingStack",
                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                "status": {"conditions": [{"type": "Ready", "status": "True"}], "gateway": gateway},
            }
        )
    )


def _activation_policy(*, activate: list[str], ready: fnv1.Ready) -> fnv1.Resource:
    """The composed ManagedResourceActivationPolicy, activating a cloud's managed resource kinds."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "apiextensions.crossplane.io/v1alpha1",
                "kind": "ManagedResourceActivationPolicy",
                "spec": {"activate": activate},
            }
        ),
        ready=ready,
    )


def _gke_cluster(*, credentials: dict | None, reservation: dict | None, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed GKECluster with l4-pool, using credentials and backing l4-pool with reservation unless they're
    None."""
    pool: dict = {
        "name": "l4-pool",
        "role": "GPU",
        "machineType": "g2-standard-48",
        "nodeCount": 2,
        "minNodeCount": None,
        "maxNodeCount": 4,
        "diskSizeGb": 100,
        "gpu": {"acceleratorType": "nvidia-l4", "acceleratorCount": 1},
        "zones": ["us-central1-a"],
    }
    if reservation is not None:
        pool["reservation"] = reservation
    spec: dict = {
        "region": "us-central1",
        "kubernetesVersion": "1.35",
        "nodePools": [pool],
    }
    if credentials is not None:
        spec["credentials"] = credentials
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "GKECluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _eks_cluster(
    *,
    zones: list[str],
    capacity_reservation: dict | None,
    fabric: str | None,
    system_pool: dict | None,
    ready: fnv1.Ready,
) -> fnv1.Resource:
    """The composed EKSCluster with l4-pool in zones, setting its capacityReservation, fabric,
    and a leading user System pool unless they're None."""
    pool: dict = {
        "name": "l4-pool",
        "role": "GPU",
        "instanceType": "g6.xlarge",
        "nodeCount": 2,
        "minNodeCount": None,
        "maxNodeCount": 4,
        "diskSizeGb": 100,
        "gpu": {"acceleratorType": "nvidia-l4"},
        "zones": zones,
    }
    if capacity_reservation is not None:
        pool["capacityReservation"] = capacity_reservation
    if fabric is not None:
        pool["fabric"] = fabric
    spec: dict = {"region": "us-west-2", "kubernetesVersion": "1.36", "nodePools": [pool]}
    if system_pool is not None:
        spec["nodePools"] = [system_pool, pool]
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "EKSCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _observed_eks_cluster(
    *, ready: bool, conditions: list[dict], node_pools: list[dict], cache: dict | None
) -> fnv1.Resource:
    """The observed EKSCluster with l4-pool, reporting conditions and node_pools, and its cache unless it's None."""
    status: dict = {
        "conditions": [
            {**c, "lastTransitionTime": "2024-01-01T00:00:00Z"}
            for c in [
                {"type": "Ready", "status": "True", "reason": "Available"}
                if ready
                else {"type": "Ready", "status": "False", "reason": "Creating"},
                *conditions,
            ]
        ],
        "nodePools": node_pools,
        "secrets": [{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
    }
    if cache is not None:
        status["cache"] = cache
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "EKSCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": {
                    "region": "us-west-2",
                    "nodePools": [{"name": "l4-pool", "role": "GPU", "instanceType": "g6.xlarge", "nodeCount": 2}],
                },
                "status": status,
            }
        )
    )


def _vultr_cluster(*, credentials: dict | None, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed VultrCluster with l40s-pool, using credentials unless they're None."""
    spec: dict = {
        "region": "ewr",
        "kubernetesVersion": "v1.36.6+1",
        "nodePools": [
            {
                "name": "l40s-pool",
                "role": "GPU",
                "plan": "vcg-l40s-16c-180g-48vram",
                "nodeCount": 2,
                "maxNodeCount": 4,
                "gpu": {"acceleratorType": "nvidia-l40s"},
            },
        ],
    }
    if credentials is not None:
        spec["credentials"] = credentials
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "VultrCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _vultr_cluster_cpu(*, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed VultrCluster with cpu-pool, a CPU-role pool with no gpu block."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "VultrCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": {
                    "region": "ewr",
                    "kubernetesVersion": "v1.36.6+1",
                    "nodePools": [
                        {
                            "name": "cpu-pool",
                            "role": "CPU",
                            "plan": "vc2-6c-16gb",
                            "nodeCount": 2,
                            "maxNodeCount": 4,
                        },
                    ],
                },
            }
        ),
        ready=ready,
    )


def _civo_cluster(*, node_pools: list[dict], credentials: dict | None, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed CivoCluster in LON1 with node_pools, using credentials unless they're None."""
    spec: dict = {"region": "LON1", "nodePools": node_pools}
    if credentials is not None:
        spec["credentials"] = credentials
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "CivoCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _coreweave_cluster(*, node_pools: list[dict], credentials: dict | None, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed CoreWeaveCluster in US-EAST-04A with node_pools, using credentials unless they're None."""
    spec: dict = {"zone": "US-EAST-04A", "nodePools": node_pools}
    if credentials is not None:
        spec["credentials"] = credentials
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "CoreWeaveCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _upcloud_cluster(
    *, node_pools: list[dict], credentials: dict | None, autoscaler: dict | None, ready: fnv1.Ready
) -> fnv1.Resource:
    """The composed UpCloudCluster in fi-hel2 with node_pools, using credentials and autoscaler unless they're None."""
    spec: dict = {"zone": "fi-hel2", "kubernetesVersion": "1.36", "nodePools": node_pools}
    if credentials is not None:
        spec["credentials"] = credentials
    if autoscaler is not None:
        spec["autoscaler"] = autoscaler
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "UpCloudCluster",
                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _cluster_provider_config(*, kubeconfig: str, identity: dict | None) -> fnv1.Resource:
    """The ClusterProviderConfig reaching test-cluster with the kubeconfig Secret, as identity unless it's None."""
    spec: dict = {
        "credentials": {
            "source": "Secret",
            "secretRef": {"namespace": "modelplane-system", "name": kubeconfig, "key": "kubeconfig"},
        },
    }
    if identity is not None:
        spec["identity"] = identity
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "ClusterProviderConfig",
                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                "spec": spec,
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _serving_stack(
    *,
    cloud: str,
    secrets: list[dict],
    client_cas: list[dict] | None,
    gpu: dict | None,
    ready: fnv1.Ready,
    dra_drivers: tuple[str, ...],
) -> fnv1.Resource:
    """The composed ServingStack, its gateway accepting client_cas, and its spec.gpu set to gpu, unless they're None.

    dra_drivers is the drivers the cluster's classes claim, always stamped
    on the spec.
    """
    gateway: dict = {"hostname": "gateway-test-cluster-09532.modelplane-system.svc.cluster.local"}
    if client_cas is not None:
        gateway["clientCAs"] = client_cas
    spec: dict = {
        "cloud": cloud,
        "gateway": gateway,
        "stack": "Standard",
        "secrets": secrets,
        "draDrivers": list(dra_drivers),
    }
    if gpu is not None:
        spec["gpu"] = gpu
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                "kind": "ServingStack",
                "metadata": {"name": "test-cluster-serving-stack-fd00b", "namespace": "modelplane-system"},
                "spec": spec,
            }
        ),
        ready=ready,
    )


def _backend_usage(*, cluster_kind: str) -> fnv1.Resource:
    """The composed Usage holding the cluster_kind cluster XR until the ServingStack is gone."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "Usage",
                "metadata": {"namespace": "modelplane-system"},
                "spec": {
                    "of": {
                        "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                        "kind": cluster_kind,
                        "resourceSelector": {"matchControllerRef": True},
                    },
                    "by": {
                        "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                        "kind": "ServingStack",
                        "resourceSelector": {"matchControllerRef": True},
                    },
                    "replayDeletion": True,
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _guard_cluster_usage(*, reason: str) -> fnv1.Resource:
    """The reason-only ClusterUsage the deletion guard composes for test-cluster."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "ClusterUsage",
                "spec": {
                    "of": {
                        "apiVersion": "modelplane.ai/v1alpha1",
                        "kind": "InferenceCluster",
                        "resourceRef": {"name": "test-cluster"},
                    },
                    "reason": reason,
                    "replayDeletion": True,
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _input_usage(*, kind: str, name: str) -> fnv1.Resource:
    """The ClusterUsage blocking deletion of an InferenceClass or CapacityReservation test-cluster uses."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "ClusterUsage",
                "spec": {
                    "of": {"apiVersion": "modelplane.ai/v1alpha1", "kind": kind, "resourceRef": {"name": name}},
                    "reason": f"InferenceCluster test-cluster uses this {kind}",
                    "replayDeletion": True,
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _namespace_object(*, team: str, name: str) -> fnv1.Resource:
    """The composed Object that mirrors team's namespace onto the cluster as the Namespace name."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "metadata": {"namespace": "modelplane-system"},
                "spec": {
                    "managementPolicies": ["Observe", "Create", "Update"],
                    "providerConfigRef": {
                        "kind": "ClusterProviderConfig",
                        "name": "test-cluster-cluster-kubeconfig-d0f89",
                    },
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "v1",
                            "kind": "Namespace",
                            "metadata": {"name": name, "labels": {"modelplane.ai/namespace": team}},
                        },
                    },
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _pool_observation(*, pool: str) -> fnv1.Resource:
    """The composed Object that creates a PoolObservation of pool on the cluster, watched and polled, without deleting it, and marked ready."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "metadata": {
                    "namespace": "modelplane-system",
                    "annotations": {"crossplane.io/poll-interval": "30s"},
                },
                "spec": {
                    "providerConfigRef": {
                        "kind": "ClusterProviderConfig",
                        "name": "test-cluster-cluster-kubeconfig-d0f89",
                    },
                    "readiness": {"policy": "SuccessfulCreate"},
                    "watch": True,
                    "managementPolicies": ["Observe", "Create", "Update"],
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "agent.modelplane.ai/v1alpha1",
                            "kind": "PoolObservation",
                            "metadata": {"name": pool},
                            "spec": {"poolName": pool},
                        },
                    },
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _observed_pool_observation(*, pool: str, status: dict) -> fnv1.Resource:
    """The observed Object for pool's PoolObservation, whose remote manifest carries the status the agent reported."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "metadata": {"namespace": "modelplane-system"},
                "spec": {
                    "providerConfigRef": {
                        "kind": "ClusterProviderConfig",
                        "name": "test-cluster-cluster-kubeconfig-d0f89",
                    },
                    "readiness": {"policy": "SuccessfulCreate"},
                    "watch": True,
                    "managementPolicies": ["Observe", "Create", "Update"],
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "agent.modelplane.ai/v1alpha1",
                            "kind": "PoolObservation",
                            "metadata": {"name": pool},
                            "spec": {"poolName": pool},
                        },
                    },
                },
                "status": {
                    "atProvider": {
                        "manifest": {
                            "apiVersion": "agent.modelplane.ai/v1alpha1",
                            "kind": "PoolObservation",
                            "metadata": {"name": pool},
                            "spec": {"poolName": pool},
                            "status": status,
                        },
                    },
                },
            }
        ),
    )


def _to_dict(msg: message.Message) -> dict:
    """msg as a dict with sorted keys, so pytest's diff of two lines them up."""
    return json.loads(json_format.MessageToJson(msg, sort_keys=True))


# Every want requires what the function reads, before it composes anything: the
# ModelReplicas and ModelRoutes labelled for test-cluster, across all
# namespaces; every ModelCache, since a cache fans out to many clusters and so
# can't be label-selected to one, leaving the function to filter by
# status.clusters[]; every InferenceGateway, since the cluster gateway accepts
# client certificates from each of their CAs, which is how an InferenceGateway
# proves itself; and the InferenceClass behind each node pool.
#
# A cloud cluster's case observes its ManagedResourceActivationPolicy with every
# kind in status.activated, so the function composes the cluster XR rather than
# waiting for activation, unless the case says otherwise.
#
# gateway-test-cluster-09532.modelplane-system.svc.cluster.local is the internal
# name Modelplane derives for test-cluster's gateway, which
# compose-inference-gateway resolves.
COMPOSE_CASES = [
    ComposeCase(
        name="ExistingCluster",
        reason="An Existing cluster composes a ClusterProviderConfig and a ServingStack from its kubeconfig Secret.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ExistingNonGCPIdentity",
        reason="An Existing cluster threads its non-GCP identity's type into the ClusterProviderConfig and the ServingStack's secrets.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(
                            secretRef=v1alpha1.SecretRef(name="my-kubeconfig"),
                            identitySecretRef=v1alpha1.IdentitySecretRef(
                                name="nebius-creds",
                                key="credentials.json",
                                type="NebiusServiceAccountCredentials",
                            ),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig",
                        identity={
                            "type": "NebiusServiceAccountCredentials",
                            "source": "Secret",
                            "secretRef": {
                                "namespace": "modelplane-system",
                                "name": "nebius-creds",
                                "key": "credentials.json",
                            },
                        },
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[
                            {"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"},
                            {
                                "type": "NebiusServiceAccountCredentials",
                                "name": "nebius-creds",
                                "key": "credentials.json",
                            },
                        ],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKEFirstPass",
        reason="With no GKECluster observed yet, a GKE cluster composes only the activation policy and the GKECluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": _gke_cluster(credentials=None, reservation=None, ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The System pool replaces the default compose-gke-cluster would otherwise
    # inject, and hosts no GPUs, so status.schedulablePools lists only the GPU
    # pool.
    ComposeCase(
        name="GKESystemPool",
        reason="A user System pool passes through to the GKECluster's spec with its SystemClass's machine type and disk, and status.schedulablePools lists only the GPU pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-e2-standard-8",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-e2-standard-8": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-e2-standard-8",
                            provisioning={
                                "provider": "GKE",
                                "gke": {"machineType": "e2-standard-8"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l4-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-systemclass-sys-e2-standard-8": _input_usage(kind="SystemClass", name="sys-e2-standard-8"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "us-central1",
                                    "kubernetesVersion": "1.35",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "machineType": "e2-standard-8",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 3,
                                        },
                                        {
                                            "name": "l4-pool",
                                            "role": "GPU",
                                            "machineType": "g2-standard-48",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                            "minNodeCount": None,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-l4", "acceleratorCount": 1},
                                            "zones": ["us-central1-a"],
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "system-class-sys-e2-standard-8": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-e2-standard-8"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The GKECluster XRD defaults the autoscaling bounds, so a fixed-size
    # System pool pins both to its node count rather than omitting them.
    ComposeCase(
        name="GKESystemPoolFixed",
        reason="A System pool without maxNodeCount is fixed-size, pinning the GKECluster pool's autoscaling bounds to its node count.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-e2-standard-8",
                            nodeCount=2,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-e2-standard-8": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-e2-standard-8",
                            provisioning={
                                "provider": "GKE",
                                "gke": {"machineType": "e2-standard-8"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l4-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-systemclass-sys-e2-standard-8": _input_usage(kind="SystemClass", name="sys-e2-standard-8"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "us-central1",
                                    "kubernetesVersion": "1.35",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "machineType": "e2-standard-8",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                            "minNodeCount": 2,
                                            "maxNodeCount": 2,
                                        },
                                        {
                                            "name": "l4-pool",
                                            "role": "GPU",
                                            "machineType": "g2-standard-48",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                            "minNodeCount": None,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-l4", "acceleratorCount": 1},
                                            "zones": ["us-central1-a"],
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "system-class-sys-e2-standard-8": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-e2-standard-8"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKEClassWrongProvider",
        reason="A GKE node pool whose InferenceClass has no GKE provisioning block is rejected with a fatal result.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            results=[
                fnv1.Result(severity=fnv1.SEVERITY_FATAL, message="InferenceClass gpu-l4 has no GKE provisioning block")
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InvalidNodePool",
                    message="InferenceClass gpu-l4 has no GKE provisioning block",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKEReservation",
        reason="A node pool referencing a GKE CapacityReservation passes the reservation's name through to the GKECluster pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-calendar"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-calendar": fnv1.Resources(
                    items=[
                        _capacity_reservation(
                            name="l4-calendar",
                            spec={
                                "provider": "GKE",
                                "gke": {"zone": "us-central1-a", "name": "l4-calendar"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-capacityreservation-l4-calendar": _input_usage(
                        kind="CapacityReservation", name="l4-calendar"
                    ),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": _gke_cluster(
                        credentials=None,
                        reservation={"name": "l4-calendar"},
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "reservation-l4-calendar": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-calendar"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # An invalid node pool fails the reconcile, so Crossplane applies none of its
    # desired state, and an existing GKECluster isn't deleted for being missing
    # from it. Crossplane still sets the conditions.
    ComposeCase(
        name="GKEReservationZoneMismatch",
        reason="A node pool referencing a GKE CapacityReservation in a zone it isn't restricted to is rejected with a fatal result.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a", "us-central1-b"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-calendar"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-calendar": fnv1.Resources(
                    items=[
                        _capacity_reservation(
                            name="l4-calendar",
                            spec={"provider": "GKE", "gke": {"zone": "us-central1-a", "name": "l4-calendar"}},
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-capacityreservation-l4-calendar": _input_usage(
                        kind="CapacityReservation", name="l4-calendar"
                    ),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "reservation-l4-calendar": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-calendar"
                    ),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="Node pool l4-pool must set zones to [us-central1-a] to use CapacityReservation l4-calendar",
                ),
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InvalidNodePool",
                    message="Node pool l4-pool must set zones to [us-central1-a] to use CapacityReservation l4-calendar",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKEReservationWrongProvider",
        reason="A GKE node pool referencing an EKS CapacityReservation is rejected with a fatal result.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-block"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-block": fnv1.Resources(
                    items=[
                        _capacity_reservation(
                            name="l4-block",
                            spec={
                                "provider": "EKS",
                                "eks": {"region": "us-west-2", "type": "CapacityBlock", "id": "cr-0123456789abcdef0"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-capacityreservation-l4-block": _input_usage(kind="CapacityReservation", name="l4-block"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "reservation-l4-block": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-block"
                    ),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="CapacityReservation l4-block is for EKS, not GKE",
                ),
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InvalidNodePool",
                    message="CapacityReservation l4-block is for EKS, not GKE",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKEReservationMissing",
        reason="A node pool referencing a CapacityReservation that doesn't exist fails the reconcile until the reservation exists.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-calendar"),
                        ),
                    ],
                ),
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-calendar": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "reservation-l4-calendar": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-calendar"
                    ),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="Waiting for CapacityReservations: l4-calendar",
                ),
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForReservations",
                    message="Waiting for CapacityReservations: l4-calendar",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ReservationNotYetFetched",
        reason="Before Crossplane has fetched its CapacityReservation, the function asks for it and waits, without failing the reconcile.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-calendar"),
                        ),
                    ],
                ),
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "reservation-l4-calendar": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-calendar"
                    ),
                },
            ),
        ),
    ),
    ComposeCase(
        name="GKECredentials",
        reason="A GKE cluster's credentials pass through to the GKECluster's spec.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="GKE",
                        gke=v1alpha1.Gke(
                            region="us-central1",
                            credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-gcp-account"),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": _gke_cluster(
                        credentials={"type": "ProviderConfig", "name": "my-gcp-account"},
                        reservation=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="GKENoNodePools",
        reason="nodePools is optional, so a cluster with none composes a GKECluster with no pools and empty status.schedulablePools, able to host only the inference gateway.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=None,
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(schedulable_pools=[], node_pools=[], cache=None, gateway=None),
                resources={
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "us-central1",
                                    "kubernetesVersion": "1.35",
                                    "nodePools": [],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ExistingServingStackReady",
        reason="Once its ServingStack is observed Ready with an address, an Existing cluster relays the address, reports ServingStackReady, and composes a PoolObservation for each pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "pool-observation-l4-pool": _pool_observation(pool="l4-pool"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ExistingCPUPoolObserved",
        reason="Once its ServingStack is Ready, an Existing cluster composes a PoolObservation for its CPU pool as well as its NVIDIA GPU pool, and publishes the agent's observation of the CPU pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                        v1alpha1.NodePool(name="cpu-pool", className="cpu", nodeCount=1, maxNodeCount=2),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                    # The agent counts the CPU pool's node, tainted
                    # modelplane.ai/cpu, as schedulable.
                    "pool-observation-cpu-pool": _observed_pool_observation(
                        pool="cpu-pool",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "True",
                                    "reason": "PoolHealthy",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 1, "ready": 1, "schedulable": 1},
                            "unschedulablePods": 0,
                            "devices": [
                                {"deviceClassName": "dra.cpu", "nodes": 1, "allocatable": 1, "allocated": 0},
                            ],
                            "nodesByFreeDevices": [{"freeDevices": {"dra.cpu": 1}, "nodes": 1}],
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "class-cpu": fnv1.Resources(
                    items=[
                        _cpu_inference_class(
                            name="cpu",
                            cpus="6",
                            provisioning={"provider": "Civo", "civo": {"size": "g4p.kube.medium"}},
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                        {
                            "name": "cpu-pool",
                            "nodes": 2,
                            "observedNodes": 1,
                            "nodesByFreeDevices": [{"freeDevices": {"dra.cpu": 1}, "nodes": 1}],
                            "devices": [
                                {
                                    "name": "cpu",
                                    "claim": "DRA",
                                    "driver": "dra.cpu",
                                    "deviceClassName": "dra.cpu",
                                    "count": 1,
                                    "capacity": {"cpu": {"value": "6"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-cpu": _input_usage(kind="InferenceClass", name="cpu"),
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("dra.cpu", "gpu.nvidia.com"),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "pool-observation-l4-pool": _pool_observation(pool="l4-pool"),
                    "pool-observation-cpu-pool": _pool_observation(pool="cpu-pool"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                    "class-cpu": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="cpu"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # The PoolObservation status is what the agent reported for a pool of one
    # g6.12xlarge node with three of its four L4s allocated.
    ComposeCase(
        name="ExistingPoolObserved",
        reason="Once the agent reports on a pool, the cluster publishes the nodes the pool has, how many devices are free on them, and when the agent last saw a claim allocated on them.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="gpu-l4x4-a", className="gpu-l4x4", nodeCount=1, maxNodeCount=3),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                    "pool-observation-gpu-l4x4-a": _observed_pool_observation(
                        pool="gpu-l4x4-a",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "True",
                                    "reason": "PoolHealthy",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "ScaleUpBlocked",
                                    "status": "False",
                                    "reason": "NoUnschedulablePods",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 1, "ready": 1, "schedulable": 1},
                            "unschedulablePods": 0,
                            "devices": [
                                {"deviceClassName": "gpu.nvidia.com", "nodes": 1, "allocatable": 4, "allocated": 3},
                            ],
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 1}, "nodes": 1}],
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4x4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4x4",
                            count=4,
                            memory="23034Mi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.12xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 4},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "gpu-l4x4-a",
                            "nodes": 3,
                            "observedNodes": 1,
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 1}, "nodes": 1}],
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                    "capacity": {"memory": {"value": "23034Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4x4": _input_usage(kind="InferenceClass", name="gpu-l4x4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                        dra_drivers=("gpu.nvidia.com",),
                    ),
                    "pool-observation-gpu-l4x4-a": _pool_observation(pool="gpu-l4x4-a"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4x4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4x4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="ExistingPoolNotObservable",
        reason="A pool the agent reports it can't observe publishes no observation, rather than an observation of an empty pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="gpu-l4x4-a", className="gpu-l4x4", nodeCount=1, maxNodeCount=3),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                    "pool-observation-gpu-l4x4-a": _observed_pool_observation(
                        pool="gpu-l4x4-a",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "Unknown",
                                    "reason": "ObservationFailed",
                                    "message": "cannot observe pool: boom",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "ScaleUpBlocked",
                                    "status": "Unknown",
                                    "reason": "ObservationFailed",
                                    "message": "cannot observe pool: boom",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 0, "ready": 0, "schedulable": 0},
                            "unschedulablePods": 0,
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4x4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4x4",
                            count=4,
                            memory="23034Mi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.12xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 4},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "gpu-l4x4-a",
                            "nodes": 3,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                    "capacity": {"memory": {"value": "23034Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4x4": _input_usage(kind="InferenceClass", name="gpu-l4x4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                        dra_drivers=("gpu.nvidia.com",),
                    ),
                    "pool-observation-gpu-l4x4-a": _pool_observation(pool="gpu-l4x4-a"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4x4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4x4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # One of the pool's two nodes is cordoned, so the histogram counts only
    # the other.
    ComposeCase(
        name="ExistingPoolUnhealthy",
        reason="A pool the agent observes as unhealthy, but not unobservable, still publishes its observation.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="gpu-l4x4-a", className="gpu-l4x4", nodeCount=2, maxNodeCount=3),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                    "pool-observation-gpu-l4x4-a": _observed_pool_observation(
                        pool="gpu-l4x4-a",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "False",
                                    "reason": "NodesCordoned",
                                    "message": "1 of 2 nodes cordoned",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "ScaleUpBlocked",
                                    "status": "False",
                                    "reason": "NoUnschedulablePods",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 2, "ready": 2, "schedulable": 1},
                            "unschedulablePods": 0,
                            "devices": [
                                {"deviceClassName": "gpu.nvidia.com", "nodes": 2, "allocatable": 4, "allocated": 3},
                            ],
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 1}, "nodes": 1}],
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4x4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4x4",
                            count=4,
                            memory="23034Mi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.12xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 4},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "gpu-l4x4-a",
                            "nodes": 3,
                            "observedNodes": 2,
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 1}, "nodes": 1}],
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                    "capacity": {"memory": {"value": "23034Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4x4": _input_usage(kind="InferenceClass", name="gpu-l4x4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                        dra_drivers=("gpu.nvidia.com",),
                    ),
                    "pool-observation-gpu-l4x4-a": _pool_observation(pool="gpu-l4x4-a"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4x4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4x4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # The agent's schema requires each bucket to count at least one node.
    ComposeCase(
        name="ExistingPoolObservationInvalid",
        reason="A pool whose observation doesn't match the agent's schema publishes no observation, rather than failing the whole cluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="gpu-l4x4-a", className="gpu-l4x4", nodeCount=1, maxNodeCount=3),
                    ],
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                    "pool-observation-gpu-l4x4-a": _observed_pool_observation(
                        pool="gpu-l4x4-a",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "True",
                                    "reason": "PoolHealthy",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "ScaleUpBlocked",
                                    "status": "False",
                                    "reason": "NoUnschedulablePods",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 1, "ready": 1, "schedulable": 1},
                            "unschedulablePods": 0,
                            "devices": [
                                {"deviceClassName": "gpu.nvidia.com", "nodes": 1, "allocatable": 4, "allocated": 3},
                            ],
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 1}, "nodes": 0}],
                            "lastAllocationTime": "2026-10-20T10:05:40.318204Z",
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4x4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4x4",
                            count=4,
                            memory="23034Mi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.12xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 4},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "gpu-l4x4-a",
                            "nodes": 3,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                    "capacity": {"memory": {"value": "23034Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4x4": _input_usage(kind="InferenceClass", name="gpu-l4x4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                        dra_drivers=("gpu.nvidia.com",),
                    ),
                    "pool-observation-gpu-l4x4-a": _pool_observation(pool="gpu-l4x4-a"),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_WARNING,
                    message="Ignoring the cluster agent's observation of pool gpu-l4x4-a: it does not match the "
                    "agent's schema (1 problems), so the pool is counted in whole nodes.",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4x4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4x4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # The agent hasn't seen a claim allocated on the pool, so it reports no
    # allocation time.
    ComposeCase(
        name="ExistingPoolObservationKept",
        reason="A PoolObservation that already exists stays composed when the ServingStack stops being Ready, so the agent's reports keep flowing.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="gpu-l4x4-a", className="gpu-l4x4", nodeCount=1, maxNodeCount=3),
                    ],
                ),
                resources={
                    "serving-stack": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "ServingStack",
                                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                                "status": {
                                    "conditions": [{"type": "Ready", "status": "False"}],
                                    "gateway": {"address": "34.55.100.10"},
                                },
                            }
                        ),
                    ),
                    "pool-observation-gpu-l4x4-a": _observed_pool_observation(
                        pool="gpu-l4x4-a",
                        status={
                            "observedGeneration": 1,
                            "conditions": [
                                {
                                    "type": "Healthy",
                                    "status": "True",
                                    "reason": "PoolHealthy",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                                {
                                    "type": "ScaleUpBlocked",
                                    "status": "False",
                                    "reason": "NoUnschedulablePods",
                                    "message": "",
                                    "lastTransitionTime": "2026-10-20T10:00:00Z",
                                    "observedGeneration": 1,
                                },
                            ],
                            "nodes": {"total": 1, "ready": 1, "schedulable": 1},
                            "unschedulablePods": 0,
                            "devices": [
                                {"deviceClassName": "gpu.nvidia.com", "nodes": 1, "allocatable": 4, "allocated": 0},
                            ],
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 4}, "nodes": 1}],
                        },
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4x4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4x4",
                            count=4,
                            memory="23034Mi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.12xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 4},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "gpu-l4x4-a",
                            "nodes": 3,
                            "observedNodes": 1,
                            "nodesByFreeDevices": [{"freeDevices": {"gpu.nvidia.com": 4}, "nodes": 1}],
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 4,
                                    "capacity": {"memory": {"value": "23034Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway={"address": "34.55.100.10"},
                ),
                resources={
                    "usage-inferenceclass-gpu-l4x4": _input_usage(kind="InferenceClass", name="gpu-l4x4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                        dra_drivers=("gpu.nvidia.com",),
                    ),
                    "pool-observation-gpu-l4x4-a": _pool_observation(pool="gpu-l4x4-a"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4x4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4x4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="EKSFirstPass",
        reason="With no EKSCluster observed yet, an EKS cluster composes only the activation policy and the EKSCluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="EKSPoolsProvisioning",
        reason="With its EKSCluster reporting the cluster ready and its pool provisioning, an EKS cluster relays both stages and the pool's state, and ServingStackReady waits on NodePoolsReady.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=False,
                        conditions=[
                            {"type": "ClusterReady", "status": "True", "reason": "Available"},
                            {
                                "type": "NodePoolsReady",
                                "status": "False",
                                "reason": "Provisioning",
                                "message": "0 of 1 node pools ready",
                            },
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Provisioning"},
                        ],
                        cache=None,
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Provisioning"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="0 of 1 node pools ready",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="EKSPoolFailed",
        reason="With its EKSCluster reporting a failed pool while the cluster provisions, an EKS cluster relays the failure and the provider's error.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=False,
                        conditions=[
                            {
                                "type": "ClusterReady",
                                "status": "False",
                                "reason": "Provisioning",
                                "message": "12 of 52 resources ready",
                            },
                            {
                                "type": "NodePoolsReady",
                                "status": "False",
                                "reason": "Failed",
                                "message": "1 of 1 node pools failed: l4-pool",
                            },
                        ],
                        node_pools=[
                            {
                                "name": "l4-pool",
                                "state": "Failed",
                                "message": "nodegroup-l4-pool: async create failed: InsufficientInstanceCapacity",
                            },
                        ],
                        cache=None,
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {
                            "name": "l4-pool",
                            "state": "Failed",
                            "message": "nodegroup-l4-pool: async create failed: InsufficientInstanceCapacity",
                        },
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="12 of 52 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Failed",
                    message="1 of 1 node pools failed: l4-pool",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The ClusterProviderConfig is built only from the kubeconfig, so it's
    # recreated once the kubeconfig is observed again. It is never emitted with
    # an empty secretRef.
    ComposeCase(
        name="EKSObservedCPC",
        reason="With a ClusterProviderConfig observed but no EKSCluster yet, an EKS cluster leaves the ClusterProviderConfig out of desired state.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "cluster-provider-config-kubernetes": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "ClusterProviderConfig",
                                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                                "spec": {
                                    "credentials": {
                                        "source": "Secret",
                                        "secretRef": {
                                            "namespace": "modelplane-system",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    },
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The GKE kubeconfig has no embedded credentials, hence the service account
    # identity on the ClusterProviderConfig.
    ComposeCase(
        name="GKEReady",
        reason="Once its GKECluster is Ready, a GKE cluster composes the ClusterProviderConfig, ServingStack and Usage, and relays its RWX StorageClass.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "us-central1",
                                    "nodePools": [
                                        {
                                            "name": "system",
                                            "role": "System",
                                            "machineType": "e2-standard-4",
                                            "maxNodeCount": 3,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "l4-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2026-06-08T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "cache": {"storageClassName": "modelplane-rwx"},
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                        {
                                            "type": "GoogleApplicationCredentials",
                                            "name": "test-cluster-sa-key-fghij",
                                            "key": "credentials.json",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": _gke_cluster(credentials=None, reservation=None, ready=fnv1.READY_TRUE),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde",
                        identity={
                            "type": "GoogleApplicationCredentials",
                            "source": "Secret",
                            "secretRef": {
                                "namespace": "modelplane-system",
                                "name": "test-cluster-sa-key-fghij",
                                "key": "credentials.json",
                            },
                        },
                    ),
                    "serving-stack": _serving_stack(
                        cloud="GKE",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[
                            {"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"},
                            {
                                "type": "GoogleApplicationCredentials",
                                "name": "test-cluster-sa-key-fghij",
                                "key": "credentials.json",
                            },
                        ],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-gke-by-backend": _backend_usage(cluster_kind="GKECluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="GKE cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="EKSReady",
        reason="Once its EKSCluster is Ready, an EKS cluster composes the ClusterProviderConfig, ServingStack and Usage, and relays its status.cache.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=True,
                        conditions=[
                            {"type": "ClusterReady", "status": "True", "reason": "Available"},
                            {"type": "NodePoolsReady", "status": "True", "reason": "Available"},
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Ready"},
                        ],
                        cache={"storageClassName": "modelplane-rwx-efs"},
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-efs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="EKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-eks-by-backend": _backend_usage(cluster_kind="EKSCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="EKS cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # An EKSCluster that was Ready goes unready whenever one of its resources
    # does. Every Object on the cluster still reaches it through the
    # ClusterProviderConfig, so dropping it would have Crossplane delete it from
    # under them.
    ComposeCase(
        name="EKSUnreadyKeepsCPC",
        reason="With its EKSCluster gone unready after composing the ClusterProviderConfig and ServingStack, an EKS cluster keeps both.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=False,
                        conditions=[
                            {"type": "ClusterReady", "status": "True", "reason": "Available"},
                            {
                                "type": "NodePoolsReady",
                                "status": "False",
                                "reason": "Provisioning",
                                "message": "0 of 1 node pools ready",
                            },
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Provisioning"},
                        ],
                        cache={"storageClassName": "modelplane-rwx-efs"},
                    ),
                    "cluster-provider-config-kubernetes": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "ClusterProviderConfig",
                                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                            }
                        ),
                    ),
                    "serving-stack": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "ServingStack",
                                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                                "spec": {
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Provisioning"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-efs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="EKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-eks-by-backend": _backend_usage(cluster_kind="EKSCluster"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="0 of 1 node pools ready",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # compose-eks-cluster turns the pool's capacityReservation into a
    # CAPACITY_BLOCK node group.
    ComposeCase(
        name="PoolAddedStackReady",
        reason="With a node pool provisioning on a running cluster whose ServingStack is Ready, ServingStackReady stays True while NodePoolsReady is Provisioning.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=False,
                        conditions=[
                            {"type": "ClusterReady", "status": "True", "reason": "Available"},
                            {
                                "type": "NodePoolsReady",
                                "status": "False",
                                "reason": "Provisioning",
                                "message": "0 of 1 node pools ready",
                            },
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Provisioning"},
                        ],
                        cache={"storageClassName": "modelplane-rwx-efs"},
                    ),
                    "cluster-provider-config-kubernetes": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "ClusterProviderConfig",
                                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                            }
                        ),
                    ),
                    "serving-stack": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "ServingStack",
                                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                                "spec": {
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Provisioning"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-efs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="EKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "pool-observation-l4-pool": _pool_observation(pool="l4-pool"),
                    "usage-eks-by-backend": _backend_usage(cluster_kind="EKSCluster"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="0 of 1 node pools ready",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # compose-eks-cluster turns the pool's capacityReservation into a
    # CAPACITY_BLOCK node group.
    ComposeCase(
        name="EKSClusterFunctionFailed",
        reason="With its EKSCluster still Ready but its stage conditions Unknown after a fatal error in its function, an EKS cluster relays ClusterReady and NodePoolsReady as Unknown rather than True.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=True,
                        conditions=[
                            {
                                "type": "ClusterReady",
                                "status": "Unknown",
                                "reason": "FatalError",
                                "message": "A fatal error occurred before the status of this condition could be determined.",
                            },
                            {
                                "type": "NodePoolsReady",
                                "status": "Unknown",
                                "reason": "FatalError",
                                "message": "A fatal error occurred before the status of this condition could be determined.",
                            },
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Ready"},
                        ],
                        cache={"storageClassName": "modelplane-rwx-efs"},
                    ),
                    "cluster-provider-config-kubernetes": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "ClusterProviderConfig",
                                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                            }
                        ),
                    ),
                    "serving-stack": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "ServingStack",
                                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                                "spec": {
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-efs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="EKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-eks-by-backend": _backend_usage(cluster_kind="EKSCluster"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_UNKNOWN,
                    reason="FatalError",
                    message="A fatal error occurred before the status of this condition could be determined.",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_UNKNOWN,
                    reason="FatalError",
                    message="A fatal error occurred before the status of this condition could be determined.",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # compose_pool_observations only checks the pools' roles once the
    # backend is Ready, so this case runs with a Ready ServingStack.
    ComposeCase(
        name="SystemPoolNoObservation",
        reason="With the ServingStack Ready, a PoolObservation is composed for the Inference pool but not for the System pool, which hosts no models.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-m6i-2xlarge",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "eks-cluster": _observed_eks_cluster(
                        ready=False,
                        conditions=[
                            {"type": "ClusterReady", "status": "True", "reason": "Available"},
                            {
                                "type": "NodePoolsReady",
                                "status": "False",
                                "reason": "Provisioning",
                                "message": "0 of 1 node pools ready",
                            },
                        ],
                        node_pools=[
                            {"name": "l4-pool", "state": "Provisioning"},
                        ],
                        cache={"storageClassName": "modelplane-rwx-efs"},
                    ),
                    "cluster-provider-config-kubernetes": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                                "kind": "ClusterProviderConfig",
                                "metadata": {"name": "test-cluster-cluster-kubeconfig-d0f89"},
                            }
                        ),
                    ),
                    "serving-stack": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "ServingStack",
                                "metadata": {"name": "test-cluster-serving-stack-fd00b"},
                                "spec": {
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-m6i-2xlarge": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-m6i-2xlarge",
                            provisioning={
                                "provider": "EKS",
                                "eks": {"instanceType": "m6i.2xlarge", "diskSizeGb": 200},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Provisioning"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-efs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-systemclass-sys-m6i-2xlarge": _input_usage(kind="SystemClass", name="sys-m6i-2xlarge"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool={
                            "name": "sys-pool",
                            "role": "System",
                            "instanceType": "m6i.2xlarge",
                            "diskSizeGb": 200,
                            "nodeCount": 2,
                            "minNodeCount": 1,
                            "maxNodeCount": 3,
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="EKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "pool-observation-l4-pool": _pool_observation(pool="l4-pool"),
                    "usage-eks-by-backend": _backend_usage(cluster_kind="EKSCluster"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "system-class-sys-m6i-2xlarge": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-m6i-2xlarge"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="0 of 1 node pools ready",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # compose-eks-cluster turns the pool's capacityReservation into a
    # CAPACITY_BLOCK node group.
    ComposeCase(
        name="EKSCapacityBlock",
        reason="A node pool referencing a Capacity Block CapacityReservation passes its type and ID through to the EKSCluster pool's capacityReservation.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-block"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-block": fnv1.Resources(
                    items=[
                        _capacity_reservation(
                            name="l4-block",
                            spec={
                                "provider": "EKS",
                                "eks": {"region": "us-west-2", "type": "CapacityBlock", "id": "cr-0123456789abcdef0"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-capacityreservation-l4-block": _input_usage(kind="CapacityReservation", name="l4-block"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a"],
                        capacity_reservation={"type": "CapacityBlock", "id": "cr-0123456789abcdef0"},
                        fabric=None,
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "reservation-l4-block": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-block"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # compose-eks-cluster turns the pool's fabric into EFA launch-template
    # interfaces.
    ComposeCase(
        name="EKSReservationWrongRegion",
        reason="A node pool referencing a CapacityReservation in another region is rejected with a fatal result.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a"],
                            reservationRef=v1alpha1.ReservationRef(name="l4-block"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "reservation-l4-block": fnv1.Resources(
                    items=[
                        _capacity_reservation(
                            name="l4-block",
                            spec={
                                "provider": "EKS",
                                "eks": {"region": "us-east-2", "type": "CapacityBlock", "id": "cr-0123456789abcdef0"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-capacityreservation-l4-block": _input_usage(kind="CapacityReservation", name="l4-block"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "reservation-l4-block": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="CapacityReservation", match_name="l4-block"
                    ),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="CapacityReservation l4-block is in region us-east-2, but the cluster is in us-west-2",
                )
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InvalidNodePool",
                    message="CapacityReservation l4-block is in region us-east-2, but the cluster is in us-west-2",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # compose-eks-cluster turns the pool's fabric into EFA launch-template
    # interfaces.
    ComposeCase(
        name="EKSFabricEFA",
        reason="A node pool that opts into the EFA fabric passes fabric.type through to the EKSCluster pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a"],
                            fabric=v1alpha1.Fabric(type="EFA"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a"],
                        capacity_reservation=None,
                        fabric="EFA",
                        system_pool=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The System pool replaces the default compose-eks-cluster would otherwise
    # inject, and hosts no GPUs, so status.schedulablePools lists only the GPU
    # pool.
    ComposeCase(
        name="EKSSystemPool",
        reason="A user System pool passes through to the EKSCluster's spec with its SystemClass's instance type and disk, and status.schedulablePools lists only the GPU pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-m6i-2xlarge",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-m6i-2xlarge": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-m6i-2xlarge",
                            provisioning={
                                "provider": "EKS",
                                "eks": {"instanceType": "m6i.2xlarge", "diskSizeGb": 200},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l4-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-systemclass-sys-m6i-2xlarge": _input_usage(kind="SystemClass", name="sys-m6i-2xlarge"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool={
                            "name": "sys-pool",
                            "role": "System",
                            "instanceType": "m6i.2xlarge",
                            "diskSizeGb": 200,
                            "nodeCount": 2,
                            "minNodeCount": 1,
                            "maxNodeCount": 3,
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "system-class-sys-m6i-2xlarge": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-m6i-2xlarge"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # EKS rejects a node group whose desired size is below its autoscaling
    # floor, so an autoscaled System pool that leaves nodeCount at its
    # default of 1 is seeded at minNodeCount instead.
    ComposeCase(
        name="EKSSystemPoolSeeded",
        reason="An autoscaled System pool without nodeCount seeds the EKSCluster pool at minNodeCount, which EKS would otherwise reject.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-m6i-2xlarge",
                            minNodeCount=2,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-m6i-2xlarge": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-m6i-2xlarge",
                            provisioning={
                                "provider": "EKS",
                                "eks": {"instanceType": "m6i.2xlarge", "diskSizeGb": 200},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l4-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-systemclass-sys-m6i-2xlarge": _input_usage(kind="SystemClass", name="sys-m6i-2xlarge"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool={
                            "name": "sys-pool",
                            "role": "System",
                            "instanceType": "m6i.2xlarge",
                            "diskSizeGb": 200,
                            "nodeCount": 2,
                            "minNodeCount": 2,
                            "maxNodeCount": 3,
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "system-class-sys-m6i-2xlarge": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-m6i-2xlarge"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The EKSCluster XRD defaults the autoscaling bounds, so a fixed-size
    # System pool pins both to its node count rather than omitting them.
    ComposeCase(
        name="EKSSystemPoolFixed",
        reason="A System pool without maxNodeCount is fixed-size, pinning the EKSCluster pool's autoscaling bounds to its node count.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-m6i-2xlarge",
                            nodeCount=2,
                        ),
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4-eks",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-west-2a", "us-west-2b"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4-eks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4-eks",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "EKS",
                                "eks": {
                                    "instanceType": "g6.xlarge",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-m6i-2xlarge": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-m6i-2xlarge",
                            provisioning={
                                "provider": "EKS",
                                "eks": {"instanceType": "m6i.2xlarge", "diskSizeGb": 200},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l4-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4-eks": _input_usage(kind="InferenceClass", name="gpu-l4-eks"),
                    "usage-systemclass-sys-m6i-2xlarge": _input_usage(kind="SystemClass", name="sys-m6i-2xlarge"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "eks-cluster": _eks_cluster(
                        zones=["us-west-2a", "us-west-2b"],
                        capacity_reservation=None,
                        fabric=None,
                        system_pool={
                            "name": "sys-pool",
                            "role": "System",
                            "instanceType": "m6i.2xlarge",
                            "diskSizeGb": 200,
                            "nodeCount": 2,
                            "minNodeCount": 2,
                            "maxNodeCount": 2,
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4-eks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4-eks"
                    ),
                    "system-class-sys-m6i-2xlarge": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-m6i-2xlarge"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="SystemClassWrongProvider",
        reason="An EKS System pool whose SystemClass has no EKS provisioning block is rejected with a fatal result.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-gke",
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "system-class-sys-gke": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-gke",
                            provisioning={
                                "provider": "GKE",
                                "gke": {"machineType": "e2-standard-8"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-systemclass-sys-gke": _input_usage(kind="SystemClass", name="sys-gke"),
                    "activation": _activation_policy(
                        activate=[
                            "eips.ec2.aws.m.upbound.io",
                            "internetgateways.ec2.aws.m.upbound.io",
                            "launchtemplates.ec2.aws.m.upbound.io",
                            "natgateways.ec2.aws.m.upbound.io",
                            "routes.ec2.aws.m.upbound.io",
                            "routetables.ec2.aws.m.upbound.io",
                            "routetableassociations.ec2.aws.m.upbound.io",
                            "securitygroups.ec2.aws.m.upbound.io",
                            "securitygroupegressrules.ec2.aws.m.upbound.io",
                            "securitygroupingressrules.ec2.aws.m.upbound.io",
                            "subnets.ec2.aws.m.upbound.io",
                            "vpcs.ec2.aws.m.upbound.io",
                            "filesystems.efs.aws.m.upbound.io",
                            "mounttargets.efs.aws.m.upbound.io",
                            "addons.eks.aws.m.upbound.io",
                            "clusters.eks.aws.m.upbound.io",
                            "clusterauths.eks.aws.m.upbound.io",
                            "nodegroups.eks.aws.m.upbound.io",
                            "podidentityassociations.eks.aws.m.upbound.io",
                            "policies.iam.aws.m.upbound.io",
                            "roles.iam.aws.m.upbound.io",
                            "rolepolicyattachments.iam.aws.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "system-class-sys-gke": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-gke"
                    ),
                },
            ),
            results=[
                fnv1.Result(severity=fnv1.SEVERITY_FATAL, message="SystemClass sys-gke has no EKS provisioning block")
            ],
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="InvalidNodePool",
                    message="SystemClass sys-gke has no EKS provisioning block",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # minNodeCount stays unset so the pool's autoscaling floor defaults to its
    # node count downstream.
    ComposeCase(
        name="NebiusFirstPass",
        reason="With no NebiusCluster observed yet, a Nebius cluster composes only the activation policy and a NebiusCluster carrying its pool's InfiniBand fabric.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Nebius", nebius=v1alpha1.Nebius()),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="h100-pool",
                            className="gpu-h100-nebius",
                            nodeCount=2,
                            maxNodeCount=4,
                            fabric=v1alpha1.Fabric(
                                type="InfiniBand",
                                infiniband=v1alpha1.Infiniband(fabric="fabric-2"),
                            ),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-nebius": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-nebius",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {
                                    "platform": "gpu-h100-sxm",
                                    "preset": "8gpu-128vcpu-1600gb",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-nebius": _input_usage(kind="InferenceClass", name="gpu-h100-nebius"),
                    "activation": _activation_policy(
                        activate=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "nebius-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "NebiusCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "platform": "gpu-h100-sxm",
                                            "preset": "8gpu-128vcpu-1600gb",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100", "driversPreset": "cuda13.0"},
                                            "fabric": {"type": "InfiniBand", "infiniband": {"fabric": "fabric-2"}},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-nebius": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-nebius"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The mk8s kubeconfig has no embedded credentials, hence the identity. The
    # credentials Secret carries a namespace: it is the Nebius
    # ClusterProviderConfig's Secret, which lives outside modelplane-system.
    ComposeCase(
        name="NebiusReady",
        reason="Once its NebiusCluster is Ready, a Nebius cluster composes a ClusterProviderConfig with the Nebius identity, the ServingStack and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Nebius", nebius=v1alpha1.Nebius()),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="h100-pool",
                            className="gpu-h100-nebius",
                            nodeCount=2,
                            maxNodeCount=4,
                            fabric=v1alpha1.Fabric(
                                type="InfiniBand",
                                infiniband=v1alpha1.Infiniband(fabric="fabric-2"),
                            ),
                        ),
                    ],
                ),
                resources={
                    "nebius-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "NebiusCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "nodePools": [
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "platform": "gpu-h100-sxm",
                                            "preset": "8gpu-128vcpu-1600gb",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "h100-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                        {
                                            "type": "NebiusServiceAccountCredentials",
                                            "name": "nebius-credentials",
                                            "key": "credentials.json",
                                            "namespace": "crossplane-system",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-nebius": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-nebius",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {
                                    "platform": "gpu-h100-sxm",
                                    "preset": "8gpu-128vcpu-1600gb",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-nebius": _input_usage(kind="InferenceClass", name="gpu-h100-nebius"),
                    "activation": _activation_policy(
                        activate=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "nebius-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "NebiusCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "platform": "gpu-h100-sxm",
                                            "preset": "8gpu-128vcpu-1600gb",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100", "driversPreset": "cuda13.0"},
                                            "fabric": {"type": "InfiniBand", "infiniband": {"fabric": "fabric-2"}},
                                        },
                                    ],
                                },
                            }
                        ),
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde",
                        identity={
                            "type": "NebiusServiceAccountCredentials",
                            "source": "Secret",
                            "secretRef": {
                                "namespace": "crossplane-system",
                                "name": "nebius-credentials",
                                "key": "credentials.json",
                            },
                        },
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Nebius",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[
                            {"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"},
                            {
                                "type": "NebiusServiceAccountCredentials",
                                "name": "nebius-credentials",
                                "key": "credentials.json",
                                "namespace": "crossplane-system",
                            },
                        ],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-nebius-by-backend": _backend_usage(cluster_kind="NebiusCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Nebius cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-nebius": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-nebius"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # The pool's nodeCount defaults to 1 in the XRD.
    ComposeCase(
        name="NebiusSystemPool",
        reason="A user System pool passes through to the NebiusCluster's spec with its SystemClass's platform and preset.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Nebius", nebius=v1alpha1.Nebius()),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-cpu-d3",
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="h100-pool",
                            className="gpu-h100-nebius",
                            nodeCount=2,
                            maxNodeCount=4,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-nebius": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-nebius",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {
                                    "platform": "gpu-h100-sxm",
                                    "preset": "8gpu-128vcpu-1600gb",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-cpu-d3": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-cpu-d3",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {"platform": "cpu-d3", "preset": "8vcpu-32gb"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "h100-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-nebius": _input_usage(kind="InferenceClass", name="gpu-h100-nebius"),
                    "usage-systemclass-sys-cpu-d3": _input_usage(kind="SystemClass", name="sys-cpu-d3"),
                    "activation": _activation_policy(
                        activate=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "nebius-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "NebiusCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "platform": "cpu-d3",
                                            "preset": "8vcpu-32gb",
                                            "diskSizeGb": 100,
                                            "nodeCount": 1,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 3,
                                        },
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "platform": "gpu-h100-sxm",
                                            "preset": "8gpu-128vcpu-1600gb",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100", "driversPreset": "cuda13.0"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-nebius": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-nebius"
                    ),
                    "system-class-sys-cpu-d3": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-cpu-d3"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # Nebius node groups are natively fixed-size when the bounds are
    # omitted, and minNodeCount floors the node count, as on Civo.
    ComposeCase(
        name="NebiusSystemPoolFixed",
        reason="A System pool without maxNodeCount passes through fixed-size, its minNodeCount folded into the NebiusCluster pool's node count as a floor.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Nebius", nebius=v1alpha1.Nebius()),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-cpu-d3",
                            minNodeCount=2,
                        ),
                        v1alpha1.NodePool(
                            name="h100-pool",
                            className="gpu-h100-nebius",
                            nodeCount=2,
                            maxNodeCount=4,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-nebius": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-nebius",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {
                                    "platform": "gpu-h100-sxm",
                                    "preset": "8gpu-128vcpu-1600gb",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-cpu-d3": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-cpu-d3",
                            provisioning={
                                "provider": "Nebius",
                                "nebius": {"platform": "cpu-d3", "preset": "8vcpu-32gb"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "h100-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-nebius": _input_usage(kind="InferenceClass", name="gpu-h100-nebius"),
                    "usage-systemclass-sys-cpu-d3": _input_usage(kind="SystemClass", name="sys-cpu-d3"),
                    "activation": _activation_policy(
                        activate=[
                            "filesystems.compute.nebius.m.upbound.io",
                            "gpuclusters.compute.nebius.m.upbound.io",
                            "clusters.mk8s.nebius.m.upbound.io",
                            "nodegroups.mk8s.nebius.m.upbound.io",
                            "networks.vpc.nebius.m.upbound.io",
                            "subnets.vpc.nebius.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "nebius-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "NebiusCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "platform": "cpu-d3",
                                            "preset": "8vcpu-32gb",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                        },
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "platform": "gpu-h100-sxm",
                                            "preset": "8gpu-128vcpu-1600gb",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100", "driversPreset": "cuda13.0"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-nebius": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-nebius"
                    ),
                    "system-class-sys-cpu-d3": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-cpu-d3"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The fabric is the plain string - Azure has no user-selectable fabric ID.
    # The pool sets minNodeCount to 1, as an AKS GPU pool must, because the AKS
    # autoscaler can't scale a DRA pool up from zero nodes.
    ComposeCase(
        name="AKSFirstPass",
        reason="With no AKSCluster observed yet, an AKS cluster composes only the activation policy and an AKSCluster carrying its pool's fabric and minNodeCount.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="AKS", aks=v1alpha1.Aks(location="westeurope")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="h100pool",
                            className="gpu-h100-aks",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=4,
                            fabric=v1alpha1.Fabric(type="InfiniBand"),
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-aks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-aks",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "AKS",
                                "aks": {
                                    "vmSize": "Standard_ND96isr_H100_v5",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "h100pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-aks": _input_usage(kind="InferenceClass", name="gpu-h100-aks"),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "aks-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "AKSCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "location": "westeurope",
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "h100pool",
                                            "role": "GPU",
                                            "vmSize": "Standard_ND96isr_H100_v5",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                            "fabric": "InfiniBand",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-aks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-aks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The kubeconfig embeds a client certificate, so the ClusterProviderConfig
    # carries no identity (unlike GKE and Nebius).
    ComposeCase(
        name="AKSReady",
        reason="Once its AKSCluster is Ready, an AKS cluster composes a ClusterProviderConfig without identity, the ServingStack and the Usage, and relays its status.cache.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="AKS", aks=v1alpha1.Aks(location="westeurope")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="h100pool",
                            className="gpu-h100-aks",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=4,
                            fabric=v1alpha1.Fabric(type="InfiniBand"),
                        ),
                    ],
                ),
                resources={
                    "aks-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "AKSCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "location": "westeurope",
                                    "nodePools": [
                                        {
                                            "name": "h100pool",
                                            "role": "GPU",
                                            "vmSize": "Standard_ND96isr_H100_v5",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "h100pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                    "cache": {"storageClassName": "modelplane-rwx-fs"},
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-aks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-aks",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "AKS",
                                "aks": {
                                    "vmSize": "Standard_ND96isr_H100_v5",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "h100pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-fs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-aks": _input_usage(kind="InferenceClass", name="gpu-h100-aks"),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "aks-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "AKSCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "location": "westeurope",
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "h100pool",
                                            "role": "GPU",
                                            "vmSize": "Standard_ND96isr_H100_v5",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                            "fabric": "InfiniBand",
                                        },
                                    ],
                                },
                            }
                        ),
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="AKS",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-aks-by-backend": _backend_usage(cluster_kind="AKSCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="AKS cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-aks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-aks"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # The System pool's nodeCount defaults to 1 in the XRD.
    ComposeCase(
        name="AKSSystemPool",
        reason="A user System pool passes through to the AKSCluster's spec with its SystemClass's VM size.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="AKS", aks=v1alpha1.Aks(location="westeurope")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="syspool",
                            role="System",
                            className="sys-d8s-v5",
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="h100pool",
                            className="gpu-h100-aks",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=4,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-aks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-aks",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "AKS",
                                "aks": {
                                    "vmSize": "Standard_ND96isr_H100_v5",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-d8s-v5": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-d8s-v5",
                            provisioning={
                                "provider": "AKS",
                                "aks": {"vmSize": "Standard_D8s_v5"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "h100pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "h100pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-aks": _input_usage(kind="InferenceClass", name="gpu-h100-aks"),
                    "usage-systemclass-sys-d8s-v5": _input_usage(kind="SystemClass", name="sys-d8s-v5"),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "aks-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "AKSCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "location": "westeurope",
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "syspool",
                                            "role": "System",
                                            "vmSize": "Standard_D8s_v5",
                                            "diskSizeGb": 100,
                                            "nodeCount": 1,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 3,
                                        },
                                        {
                                            "name": "h100pool",
                                            "role": "GPU",
                                            "vmSize": "Standard_ND96isr_H100_v5",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-aks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-aks"
                    ),
                    "system-class-sys-d8s-v5": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-d8s-v5"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The AKSCluster XRD defaults the autoscaling bounds, so a fixed-size
    # System pool pins both to its node count, floored by minNodeCount.
    ComposeCase(
        name="AKSSystemPoolFixed",
        reason="A System pool without maxNodeCount is fixed-size, pinning the AKSCluster pool's autoscaling bounds to its minNodeCount-floored node count.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="AKS", aks=v1alpha1.Aks(location="westeurope")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="syspool",
                            role="System",
                            className="sys-d8s-v5",
                            minNodeCount=2,
                        ),
                        v1alpha1.NodePool(
                            name="h100pool",
                            className="gpu-h100-aks",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=4,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-aks": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-aks",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "AKS",
                                "aks": {
                                    "vmSize": "Standard_ND96isr_H100_v5",
                                    "diskSizeGb": 200,
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-d8s-v5": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-d8s-v5",
                            provisioning={
                                "provider": "AKS",
                                "aks": {"vmSize": "Standard_D8s_v5"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "h100pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "h100pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-aks": _input_usage(kind="InferenceClass", name="gpu-h100-aks"),
                    "usage-systemclass-sys-d8s-v5": _input_usage(kind="SystemClass", name="sys-d8s-v5"),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.containerservice.azure.m.upbound.io",
                            "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
                            "subnets.network.azure.m.upbound.io",
                            "virtualnetworks.network.azure.m.upbound.io",
                            "resourcegroups.azure.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "aks-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "AKSCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "location": "westeurope",
                                    "kubernetesVersion": "1.34",
                                    "nodePools": [
                                        {
                                            "name": "syspool",
                                            "role": "System",
                                            "vmSize": "Standard_D8s_v5",
                                            "diskSizeGb": 100,
                                            "nodeCount": 2,
                                            "minNodeCount": 2,
                                            "maxNodeCount": 2,
                                        },
                                        {
                                            "name": "h100pool",
                                            "role": "GPU",
                                            "vmSize": "Standard_ND96isr_H100_v5",
                                            "diskSizeGb": 200,
                                            "nodeCount": 2,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-aks": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-aks"
                    ),
                    "system-class-sys-d8s-v5": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-d8s-v5"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # A kind is missing while, for example, a provider is still installing.
    # Leaving the policy not ready keeps the composite from reporting ready.
    # Observing the policy with one kind missing, here
    # nodepools.container.gcp.m.upbound.io, exercises the all-kinds check rather
    # than the policy-absent branch.
    ComposeCase(
        name="KindNotActivated",
        reason="While its activation policy is missing one kind and no GKECluster is observed, a GKE cluster composes only the policy, not ready.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # Once the cluster is observed, the function keeps composing it even when
    # its activation policy isn't observed, so an activation blip never drops a
    # provisioned cluster from desired state.
    ComposeCase(
        name="ActivationBlip",
        reason="With its GKECluster observed but no activation policy, a GKE cluster keeps composing the GKECluster and everything built on it.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="l4-pool",
                            className="gpu-l4",
                            nodeCount=2,
                            maxNodeCount=4,
                            zones=["us-central1-a"],
                        ),
                    ],
                ),
                resources={
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "us-central1",
                                    "nodePools": [
                                        {
                                            "name": "system",
                                            "role": "System",
                                            "machineType": "e2-standard-4",
                                            "maxNodeCount": 3,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "l4-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2026-06-08T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "cache": {"storageClassName": "modelplane-rwx"},
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                        {
                                            "type": "GoogleApplicationCredentials",
                                            "name": "test-cluster-sa-key-fghij",
                                            "key": "credentials.json",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l4-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "activation": _activation_policy(
                        activate=[
                            "projectiammembers.cloudplatform.gcp.m.upbound.io",
                            "projectservices.cloudplatform.gcp.m.upbound.io",
                            "serviceaccounts.cloudplatform.gcp.m.upbound.io",
                            "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
                            "networks.compute.gcp.m.upbound.io",
                            "subnetworks.compute.gcp.m.upbound.io",
                            "clusters.container.gcp.m.upbound.io",
                            "nodepools.container.gcp.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "gke-cluster": _gke_cluster(credentials=None, reservation=None, ready=fnv1.READY_TRUE),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde",
                        identity={
                            "type": "GoogleApplicationCredentials",
                            "source": "Secret",
                            "secretRef": {
                                "namespace": "modelplane-system",
                                "name": "test-cluster-sa-key-fghij",
                                "key": "credentials.json",
                            },
                        },
                    ),
                    "serving-stack": _serving_stack(
                        cloud="GKE",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[
                            {"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"},
                            {
                                "type": "GoogleApplicationCredentials",
                                "name": "test-cluster-sa-key-fghij",
                                "key": "credentials.json",
                            },
                        ],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-gke-by-backend": _backend_usage(cluster_kind="GKECluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="GKE cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # minNodeCount stays unset so the pool's autoscaling floor defaults to its
    # node count downstream.
    ComposeCase(
        name="VultrFirstPass",
        reason="With no VultrCluster observed yet, a Vultr cluster composes only the activation policy and the VultrCluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr", vultr=v1alpha1.Vultr(region="ewr", kubernetesVersion="v1.36.6+1")
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-vultr": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-vultr",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {
                                    "plan": "vcg-l40s-16c-180g-48vram",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-vultr": _input_usage(kind="InferenceClass", name="gpu-l40s-vultr"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": _vultr_cluster(credentials=None, ready=fnv1.READY_UNSPECIFIED),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-vultr"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The System pool replaces the default compose-vultr-cluster would
    # otherwise inject, and hosts no GPUs, so status.schedulablePools lists
    # only the GPU pool. The pool's nodeCount defaults to 1 in the XRD.
    ComposeCase(
        name="VultrSystemPool",
        reason="A user System pool passes through to the VultrCluster's spec with its SystemClass's plan, and status.schedulablePools lists only the GPU pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr", vultr=v1alpha1.Vultr(region="ewr", kubernetesVersion="v1.36.6+1")
                    ),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-vhp",
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-vultr": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-vultr",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {
                                    "plan": "vcg-l40s-16c-180g-48vram",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-vhp": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-vhp",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {"plan": "vhp-8c-16gb-intel"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l40s-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-vultr": _input_usage(kind="InferenceClass", name="gpu-l40s-vultr"),
                    "usage-systemclass-sys-vhp": _input_usage(kind="SystemClass", name="sys-vhp"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "VultrCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "ewr",
                                    "kubernetesVersion": "v1.36.6+1",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "plan": "vhp-8c-16gb-intel",
                                            "nodeCount": 1,
                                            "minNodeCount": 1,
                                            "maxNodeCount": 3,
                                        },
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "plan": "vcg-l40s-16c-180g-48vram",
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-l40s"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-vultr"
                    ),
                    "system-class-sys-vhp": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-vhp"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # Vultr node pools are natively fixed-size when the bounds are omitted,
    # and minNodeCount floors the node count, as on Civo.
    ComposeCase(
        name="VultrSystemPoolFixed",
        reason="A System pool without maxNodeCount passes through fixed-size, its minNodeCount folded into the VultrCluster pool's node count as a floor.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr", vultr=v1alpha1.Vultr(region="ewr", kubernetesVersion="v1.36.6+1")
                    ),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-vhp",
                            minNodeCount=2,
                        ),
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-vultr": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-vultr",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {
                                    "plan": "vcg-l40s-16c-180g-48vram",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-vhp": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-vhp",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {"plan": "vhp-8c-16gb-intel"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l40s-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-vultr": _input_usage(kind="InferenceClass", name="gpu-l40s-vultr"),
                    "usage-systemclass-sys-vhp": _input_usage(kind="SystemClass", name="sys-vhp"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "VultrCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "ewr",
                                    "kubernetesVersion": "v1.36.6+1",
                                    "nodePools": [
                                        {
                                            "name": "sys-pool",
                                            "role": "System",
                                            "plan": "vhp-8c-16gb-intel",
                                            "nodeCount": 2,
                                        },
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "plan": "vcg-l40s-16c-180g-48vram",
                                            "nodeCount": 2,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-l40s"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-vultr"
                    ),
                    "system-class-sys-vhp": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-vhp"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="VultrCredentials",
        reason="A Vultr cluster's credentials pass through to the VultrCluster's spec.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr",
                        vultr=v1alpha1.Vultr(
                            region="ewr",
                            kubernetesVersion="v1.36.6+1",
                            credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-vultr-account"),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-vultr": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-vultr",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {
                                    "plan": "vcg-l40s-16c-180g-48vram",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-vultr": _input_usage(kind="InferenceClass", name="gpu-l40s-vultr"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": _vultr_cluster(
                        credentials={"type": "ProviderConfig", "name": "my-vultr-account"}, ready=fnv1.READY_UNSPECIFIED
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-vultr"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The VKE kubeconfig embeds static client certificates, so the
    # ClusterProviderConfig carries no identity (unlike Nebius). VultrCluster
    # reports no cache StorageClass, so status.cache stays unset.
    ComposeCase(
        name="VultrReady",
        reason="Once its VultrCluster is Ready, a Vultr cluster composes a ClusterProviderConfig without identity, the ServingStack and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr", vultr=v1alpha1.Vultr(region="ewr", kubernetesVersion="v1.36.6+1")
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "vultr-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "VultrCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "ewr",
                                    "kubernetesVersion": "v1.36.6+1",
                                    "nodePools": [
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "plan": "vcg-l40s-16c-180g-48vram",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "l40s-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-vultr": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-vultr",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {
                                    "plan": "vcg-l40s-16c-180g-48vram",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-vultr": _input_usage(kind="InferenceClass", name="gpu-l40s-vultr"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": _vultr_cluster(credentials=None, ready=fnv1.READY_TRUE),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Vultr",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-vultr-by-backend": _backend_usage(cluster_kind="VultrCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Vultr cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-vultr"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A class with no accelerator describes a CPU pool: the VultrCluster pool is
    # CPU-role with no gpu block, the ServingStack installs the dra.cpu stack,
    # and the class's CPU device lists in schedulablePools like any other.
    ComposeCase(
        name="VultrReadyCPUPool",
        reason="Once its VultrCluster is Ready, a Vultr cluster whose pool's class names no accelerator composes a CPU-role pool, a ServingStack claiming dra.cpu and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Vultr", vultr=v1alpha1.Vultr(region="ewr", kubernetesVersion="v1.36.6+1")
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="cpu-pool", className="cpu-vultr", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "vultr-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "VultrCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "ewr",
                                    "kubernetesVersion": "v1.36.6+1",
                                    "nodePools": [
                                        {
                                            "name": "cpu-pool",
                                            "role": "CPU",
                                            "plan": "vc2-6c-16gb",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "cpu-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-cpu-vultr": fnv1.Resources(
                    items=[
                        _cpu_inference_class(
                            name="cpu-vultr",
                            cpus="6",
                            provisioning={
                                "provider": "Vultr",
                                "vultr": {"plan": "vc2-6c-16gb"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "cpu-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "cpu-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "cpu",
                                    "claim": "DRA",
                                    "driver": "dra.cpu",
                                    "deviceClassName": "dra.cpu",
                                    "count": 1,
                                    "capacity": {"cpu": {"value": "6"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-cpu-vultr": _input_usage(kind="InferenceClass", name="cpu-vultr"),
                    "activation": _activation_policy(
                        activate=["kubernetes.vke.vultr.m.upbound.io", "kubernetesnodepools.vke.vultr.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "vultr-cluster": _vultr_cluster_cpu(ready=fnv1.READY_TRUE),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Vultr",
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                        dra_drivers=("dra.cpu",),
                    ),
                    "usage-vultr-by-backend": _backend_usage(cluster_kind="VultrCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Vultr cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-cpu-vultr": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="cpu-vultr"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # minNodeCount stays unset so the pool's autoscaling floor defaults to its
    # node count downstream.
    ComposeCase(
        name="CivoFirstPass",
        reason="With no CivoCluster observed yet, a Civo cluster composes only the activation policy and the CivoCluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Civo", civo=v1alpha1.Civo(region="LON1")),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-civo", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-civo",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.l40s.kube.x1",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-civo": _input_usage(kind="InferenceClass", name="gpu-l40s-civo"),
                    "activation": _activation_policy(
                        activate=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "civo-cluster": _civo_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "size": "an.g1.l40s.kube.x1",
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-civo": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-civo"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="CivoCredentials",
        reason="A Civo cluster's credentials pass through to the CivoCluster's spec.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Civo",
                        civo=v1alpha1.Civo(
                            region="LON1",
                            credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-civo-account"),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-civo", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-civo",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.l40s.kube.x1",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-civo": _input_usage(kind="InferenceClass", name="gpu-l40s-civo"),
                    "activation": _activation_policy(
                        activate=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "civo-cluster": _civo_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "size": "an.g1.l40s.kube.x1",
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials={"type": "ProviderConfig", "name": "my-civo-account"},
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-civo": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-civo"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The Civo kubeconfig embeds static client certificates, so the
    # ClusterProviderConfig carries no identity (unlike Nebius). CivoCluster
    # reports no cache StorageClass, so status.cache stays unset.
    ComposeCase(
        name="CivoReady",
        reason="Once its CivoCluster is Ready, a Civo cluster composes a ClusterProviderConfig without identity, the ServingStack and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Civo", civo=v1alpha1.Civo(region="LON1")),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-civo", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "civo-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "CivoCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "LON1",
                                    "nodePools": [
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "size": "an.g1.l40s.kube.x1",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "l40s-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-civo",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.l40s.kube.x1",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-civo": _input_usage(kind="InferenceClass", name="gpu-l40s-civo"),
                    "activation": _activation_policy(
                        activate=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "civo-cluster": _civo_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "size": "an.g1.l40s.kube.x1",
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Civo",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-civo-by-backend": _backend_usage(cluster_kind="CivoCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Civo cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-civo": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-civo"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A lone H100 SXM has NVLink links but no peer, so the serving stack must
    # load that pool's driver with NVreg_NvLinkDisable=1. CivoReady's L40S pool
    # gets no spec.gpu.
    #
    # The request still returns the gpu-l40s-civo class, which no node pool
    # references, and the observed CivoCluster still reports l40s-pool in its
    # spec. The function reads neither.
    ComposeCase(
        name="CivoSingleH100",
        reason="Once its CivoCluster is Ready, a Civo cluster whose pool has one H100 per node disables NVLink for that pool in the ServingStack's spec.gpu.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Civo", civo=v1alpha1.Civo(region="LON1")),
                    node_pools=[
                        v1alpha1.NodePool(name="h100-pool", className="gpu-h100-civo", nodeCount=1),
                    ],
                ),
                resources={
                    "civo-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "CivoCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "region": "LON1",
                                    "nodePools": [
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "size": "an.g1.l40s.kube.x1",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "nodePools": [{"name": "h100-pool", "state": "Ready"}],
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-civo",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.l40s.kube.x1",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "class-gpu-h100-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-civo",
                            count=1,
                            memory="81559Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.h100.kube.x1",
                                    "accelerator": {"type": "nvidia-h100", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 1,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-civo": _input_usage(kind="InferenceClass", name="gpu-h100-civo"),
                    "activation": _activation_policy(
                        activate=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "civo-cluster": _civo_cluster(
                        node_pools=[
                            {
                                "name": "h100-pool",
                                "role": "GPU",
                                "size": "an.g1.h100.kube.x1",
                                "nodeCount": 1,
                                "gpu": {"acceleratorType": "nvidia-h100"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Civo",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu={"pools": [{"name": "h100-pool", "disableNvLink": True}]},
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-civo-by-backend": _backend_usage(cluster_kind="CivoCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="Civo cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-civo": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-civo"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="CoreWeaveFirstPass",
        reason="With no CoreWeaveCluster observed yet, a CoreWeave cluster composes only the activation policy and the CoreWeaveCluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="CoreWeave", coreweave=v1alpha1.Coreweave(zone="US-EAST-04A")),
                    node_pools=[
                        v1alpha1.NodePool(name="h100-pool", className="gpu-h100-coreweave", nodeCount=1),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-coreweave": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-coreweave",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "CoreWeave",
                                "coreweave": {
                                    "instanceType": "gd-8xh100ib-i128",
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 1,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-coreweave": _input_usage(
                        kind="InferenceClass", name="gpu-h100-coreweave"
                    ),
                    "activation": _activation_policy(
                        activate=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "coreweave-cluster": _coreweave_cluster(
                        node_pools=[
                            {
                                "name": "h100-pool",
                                "role": "GPU",
                                "instanceType": "gd-8xh100ib-i128",
                                "nodeCount": 1,
                                "gpu": {"acceleratorType": "nvidia-h100"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-coreweave": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-coreweave"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="CoreWeaveCredentials",
        reason=(
            "A CoreWeave cluster's credentials, Kubernetes version and autoscaling bounds pass through to the "
            "CoreWeaveCluster's spec."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="CoreWeave",
                        coreweave=v1alpha1.Coreweave(
                            zone="US-EAST-04A",
                            kubernetesVersion="1.36",
                            credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-coreweave-org"),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="h100-pool",
                            className="gpu-h100-coreweave",
                            nodeCount=1,
                            minNodeCount=0,
                            maxNodeCount=4,
                        ),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-coreweave": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-coreweave",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "CoreWeave",
                                "coreweave": {
                                    "instanceType": "gd-8xh100ib-i128",
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-coreweave": _input_usage(
                        kind="InferenceClass", name="gpu-h100-coreweave"
                    ),
                    "activation": _activation_policy(
                        activate=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "coreweave-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "CoreWeaveCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "zone": "US-EAST-04A",
                                    "kubernetesVersion": "1.36",
                                    "credentials": {"type": "ProviderConfig", "name": "my-coreweave-org"},
                                    "nodePools": [
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "instanceType": "gd-8xh100ib-i128",
                                            "nodeCount": 1,
                                            "minNodeCount": 0,
                                            "maxNodeCount": 4,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-coreweave": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-coreweave"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # compose-coreweave-cluster renders the kubeconfig with a CoreWeave API
    # access token, so the ClusterProviderConfig carries no identity (unlike
    # Nebius). The CoreWeaveCluster reports its cache StorageClass, which is
    # relayed to status.cache.
    ComposeCase(
        name="CoreWeaveReady",
        reason=(
            "Once its CoreWeaveCluster is Ready, a CoreWeave cluster composes a ClusterProviderConfig without "
            "identity, the ServingStack and the Usage, and relays the cache StorageClass."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="CoreWeave", coreweave=v1alpha1.Coreweave(zone="US-EAST-04A")),
                    node_pools=[
                        v1alpha1.NodePool(name="h100-pool", className="gpu-h100-coreweave", nodeCount=1),
                    ],
                ),
                resources={
                    "coreweave-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "CoreWeaveCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "zone": "US-EAST-04A",
                                    "nodePools": [
                                        {
                                            "name": "h100-pool",
                                            "role": "GPU",
                                            "instanceType": "gd-8xh100ib-i128",
                                            "nodeCount": 1,
                                            "gpu": {"acceleratorType": "nvidia-h100"},
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "nodePools": [{"name": "h100-pool", "state": "Ready"}],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                    "cache": {"storageClassName": "modelplane-rwx-fs"},
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-gpu-h100-coreweave": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-h100-coreweave",
                            count=8,
                            memory="81559Mi",
                            provisioning={
                                "provider": "CoreWeave",
                                "coreweave": {
                                    "instanceType": "gd-8xh100ib-i128",
                                    "accelerator": {"type": "nvidia-h100", "count": 8},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "h100-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "h100-pool",
                            "nodes": 1,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 8,
                                    "capacity": {"memory": {"value": "81559Mi"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-fs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-h100-coreweave": _input_usage(
                        kind="InferenceClass", name="gpu-h100-coreweave"
                    ),
                    "activation": _activation_policy(
                        activate=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "coreweave-cluster": _coreweave_cluster(
                        node_pools=[
                            {
                                "name": "h100-pool",
                                "role": "GPU",
                                "instanceType": "gd-8xh100ib-i128",
                                "nodeCount": 1,
                                "gpu": {"acceleratorType": "nvidia-h100"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="CoreWeave",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-coreweave-by-backend": _backend_usage(cluster_kind="CoreWeaveCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="CoreWeave cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-h100-coreweave": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-h100-coreweave"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A class with no accelerator describes a CPU pool: the CoreWeaveCluster
    # pool is CPU-role with no gpu block, and the ServingStack installs the
    # dra.cpu stack.
    ComposeCase(
        name="CoreWeaveCPUPool",
        reason=(
            "Once its CoreWeaveCluster is Ready, a CoreWeave cluster whose pool's class names no accelerator "
            "composes a CPU-role pool and a ServingStack claiming dra.cpu."
        ),
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="CoreWeave", coreweave=v1alpha1.Coreweave(zone="US-EAST-04A")),
                    node_pools=[
                        v1alpha1.NodePool(name="cpu-pool", className="cpu-coreweave", nodeCount=1),
                    ],
                ),
                resources={
                    "coreweave-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "CoreWeaveCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "zone": "US-EAST-04A",
                                    "nodePools": [
                                        {
                                            "name": "cpu-pool",
                                            "role": "CPU",
                                            "instanceType": "cd-gp-i64-erapids",
                                            "nodeCount": 1,
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "nodePools": [{"name": "cpu-pool", "state": "Ready"}],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                    "cache": {"storageClassName": "modelplane-rwx-fs"},
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"]
                    ),
                },
            ),
            required_resources={
                "class-cpu-coreweave": fnv1.Resources(
                    items=[
                        _cpu_inference_class(
                            name="cpu-coreweave",
                            cpus="64",
                            provisioning={
                                "provider": "CoreWeave",
                                "coreweave": {"instanceType": "cd-gp-i64-erapids"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "cpu-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "cpu-pool",
                            "nodes": 1,
                            "devices": [
                                {
                                    "name": "cpu",
                                    "claim": "DRA",
                                    "driver": "dra.cpu",
                                    "deviceClassName": "dra.cpu",
                                    "count": 1,
                                    "capacity": {"cpu": {"value": "64"}},
                                },
                            ],
                        },
                    ],
                    cache={"storageClassName": "modelplane-rwx-fs"},
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-cpu-coreweave": _input_usage(kind="InferenceClass", name="cpu-coreweave"),
                    "activation": _activation_policy(
                        activate=["clusters.cks.coreweave.m.upbound.io", "vpcs.networking.coreweave.m.upbound.io"],
                        ready=fnv1.READY_TRUE,
                    ),
                    "coreweave-cluster": _coreweave_cluster(
                        node_pools=[
                            {
                                "name": "cpu-pool",
                                "role": "CPU",
                                "instanceType": "cd-gp-i64-erapids",
                                "nodeCount": 1,
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="CoreWeave",
                        dra_drivers=("dra.cpu",),
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-coreweave-by-backend": _backend_usage(cluster_kind="CoreWeaveCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="CoreWeave cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-cpu-coreweave": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="cpu-coreweave"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="UpCloudFirstPass",
        reason="With no UpCloudCluster observed yet, an UpCloud cluster composes only the activation policy and the UpCloudCluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="UpCloud",
                        upcloud=v1alpha1.Upcloud(
                            zone="fi-hel2",
                            autoscaler=v1alpha1.Autoscaler(secretRef=v1alpha1.SecretRefModel(name="upcloud-api")),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-upcloud", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-upcloud": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-upcloud",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "UpCloud",
                                "upcloud": {
                                    "plan": "GPU-8xCPU-64GB-1xL40S",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-upcloud": _input_usage(
                        kind="InferenceClass", name="gpu-l40s-upcloud"
                    ),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "upcloud-cluster": _upcloud_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "plan": "GPU-8xCPU-64GB-1xL40S",
                                "diskSizeGb": 100,
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials=None,
                        autoscaler={"secretRef": {"name": "upcloud-api", "key": "token"}},
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-upcloud": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-upcloud"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="UpCloudCredentials",
        reason="An UpCloud cluster's credentials pass through to the UpCloudCluster's spec.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="UpCloud",
                        upcloud=v1alpha1.Upcloud(
                            zone="fi-hel2",
                            credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-upcloud-account"),
                            autoscaler=v1alpha1.Autoscaler(secretRef=v1alpha1.SecretRefModel(name="upcloud-api")),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-upcloud", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-upcloud": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-upcloud",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "UpCloud",
                                "upcloud": {
                                    "plan": "GPU-8xCPU-64GB-1xL40S",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Pending"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-upcloud": _input_usage(
                        kind="InferenceClass", name="gpu-l40s-upcloud"
                    ),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "upcloud-cluster": _upcloud_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "plan": "GPU-8xCPU-64GB-1xL40S",
                                "diskSizeGb": 100,
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials={"type": "ProviderConfig", "name": "my-upcloud-account"},
                        autoscaler={"secretRef": {"name": "upcloud-api", "key": "token"}},
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-upcloud": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-upcloud"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The UKS kubeconfig embeds static client certificates, so the
    # ClusterProviderConfig carries no identity (unlike Nebius).
    # UpCloudCluster reports no cache StorageClass, so status.cache stays
    # unset.
    ComposeCase(
        name="UpCloudReady",
        reason="Once its UpCloudCluster is Ready, an UpCloud cluster composes a ClusterProviderConfig without identity, the ServingStack and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="UpCloud",
                        upcloud=v1alpha1.Upcloud(
                            zone="fi-hel2",
                            autoscaler=v1alpha1.Autoscaler(secretRef=v1alpha1.SecretRefModel(name="upcloud-api")),
                        ),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-upcloud", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "upcloud-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "UpCloudCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "zone": "fi-hel2",
                                    "nodePools": [
                                        {
                                            "name": "l40s-pool",
                                            "role": "GPU",
                                            "plan": "GPU-8xCPU-64GB-1xL40S",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "nodePools": [{"name": "l40s-pool", "state": "Ready"}],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-upcloud": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-upcloud",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "UpCloud",
                                "upcloud": {
                                    "plan": "GPU-8xCPU-64GB-1xL40S",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "l40s-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-upcloud": _input_usage(
                        kind="InferenceClass", name="gpu-l40s-upcloud"
                    ),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "upcloud-cluster": _upcloud_cluster(
                        node_pools=[
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "plan": "GPU-8xCPU-64GB-1xL40S",
                                "diskSizeGb": 100,
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials=None,
                        autoscaler={"secretRef": {"name": "upcloud-api", "key": "token"}},
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="UpCloud",
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        dra_drivers=("gpu.nvidia.com",),
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-upcloud-by-backend": _backend_usage(cluster_kind="UpCloudCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="UpCloud cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-upcloud": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-upcloud"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    ComposeCase(
        name="UpCloudCPUPool",
        reason="Once its UpCloudCluster is Ready, an UpCloud cluster whose pool's class names no accelerator composes a CPU-role pool, a ServingStack claiming dra.cpu and the Usage.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="UpCloud",
                        upcloud=v1alpha1.Upcloud(zone="fi-hel2"),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="cpu-pool", className="cpu-upcloud", nodeCount=2),
                    ],
                ),
                resources={
                    "upcloud-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "UpCloudCluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "spec": {
                                    "zone": "fi-hel2",
                                    "nodePools": [
                                        {
                                            "name": "cpu-pool",
                                            "role": "CPU",
                                            "plan": "PREMIUM-8xCPU-32GB",
                                            "nodeCount": 2,
                                        },
                                    ],
                                },
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                                        },
                                    ],
                                    "nodePools": [{"name": "cpu-pool", "state": "Ready"}],
                                    "secrets": [
                                        {
                                            "type": "Kubeconfig",
                                            "name": "test-cluster-kubeconfig-abcde",
                                            "key": "kubeconfig",
                                        },
                                    ],
                                },
                            }
                        ),
                    ),
                    "activation": _observed_activation_policy(
                        activated=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-cpu-upcloud": fnv1.Resources(
                    items=[
                        _cpu_inference_class(
                            name="cpu-upcloud",
                            cpus="6",
                            provisioning={
                                "provider": "UpCloud",
                                "upcloud": {"plan": "PREMIUM-8xCPU-32GB"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[{"name": "cpu-pool", "state": "Ready"}],
                    schedulable_pools=[
                        {
                            "name": "cpu-pool",
                            "nodes": 2,
                            "devices": [
                                {
                                    "name": "cpu",
                                    "claim": "DRA",
                                    "driver": "dra.cpu",
                                    "deviceClassName": "dra.cpu",
                                    "count": 1,
                                    "capacity": {"cpu": {"value": "6"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-cpu-upcloud": _input_usage(kind="InferenceClass", name="cpu-upcloud"),
                    "activation": _activation_policy(
                        activate=[
                            "kubernetesclusters.uks.m.upcloud.com",
                            "kubernetesnodegroups.uks.m.upcloud.com",
                            "networks.network.m.upcloud.com",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "upcloud-cluster": _upcloud_cluster(
                        node_pools=[
                            {
                                "name": "cpu-pool",
                                "role": "CPU",
                                "plan": "PREMIUM-8xCPU-32GB",
                                "diskSizeGb": 100,
                                "nodeCount": 2,
                            },
                        ],
                        credentials=None,
                        autoscaler=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="test-cluster-kubeconfig-abcde", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="UpCloud",
                        secrets=[{"type": "Kubeconfig", "name": "test-cluster-kubeconfig-abcde", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        dra_drivers=("dra.cpu",),
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "usage-upcloud-by-backend": _backend_usage(cluster_kind="UpCloudCluster"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_NORMAL, message="UpCloud cluster ready, composing backend")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-cpu-upcloud": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="cpu-upcloud"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # The System pool replaces the default compose-civo-cluster would otherwise
    # inject, and hosts no GPUs, so status.schedulablePools lists only the GPU
    # pool.
    # Civo System pools are fixed-size (the XRD rejects maxNodeCount on them),
    # so minNodeCount only floors the node count the CivoCluster carries, and
    # neither bound passes through.
    ComposeCase(
        name="CivoSystemPool",
        reason="A user System pool passes through to the CivoCluster's spec as a fixed-size pool sized by its SystemClass, and status.schedulablePools lists only the GPU pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="Civo", civo=v1alpha1.Civo(region="LON1")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-g4p-medium",
                            minNodeCount=1,
                        ),
                        v1alpha1.NodePool(name="l40s-pool", className="gpu-l40s-civo", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "activation": _observed_activation_policy(
                        activated=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ]
                    ),
                },
            ),
            required_resources={
                "class-gpu-l40s-civo": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l40s-civo",
                            count=1,
                            memory="46068Mi",
                            provisioning={
                                "provider": "Civo",
                                "civo": {
                                    "size": "an.g1.l40s.kube.x1",
                                    "accelerator": {"type": "nvidia-l40s", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
                "system-class-sys-g4p-medium": fnv1.Resources(
                    items=[
                        _system_class(
                            name="sys-g4p-medium",
                            provisioning={
                                "provider": "Civo",
                                "civo": {"size": "g4p.kube.medium"},
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=[
                        {"name": "l40s-pool", "state": "Pending"},
                    ],
                    schedulable_pools=[
                        {
                            "name": "l40s-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "46068Mi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l40s-civo": _input_usage(kind="InferenceClass", name="gpu-l40s-civo"),
                    "usage-systemclass-sys-g4p-medium": _input_usage(kind="SystemClass", name="sys-g4p-medium"),
                    "activation": _activation_policy(
                        activate=[
                            "clusters.kubernetes.civo.m.upbound.io",
                            "nodepools.kubernetes.civo.m.upbound.io",
                            "networks.vpc.civo.m.upbound.io",
                            "firewalls.vpc.civo.m.upbound.io",
                        ],
                        ready=fnv1.READY_TRUE,
                    ),
                    "civo-cluster": _civo_cluster(
                        node_pools=[
                            {
                                "name": "sys-pool",
                                "role": "System",
                                "size": "g4p.kube.medium",
                                "nodeCount": 1,
                            },
                            {
                                "name": "l40s-pool",
                                "role": "GPU",
                                "size": "an.g1.l40s.kube.x1",
                                "nodeCount": 2,
                                "maxNodeCount": 4,
                                "gpu": {"acceleratorType": "nvidia-l40s"},
                            },
                        ],
                        credentials=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l40s-civo": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l40s-civo"
                    ),
                    "system-class-sys-g4p-medium": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-g4p-medium"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The deletion guard cases, ReplicasRoutesAndCaches through ClassUnresolved,
    # observe an existing cluster along with whatever uses it.
    #
    # One reason-only ClusterUsage blocks deletion whatever the count or
    # namespace of its users. The mirrored namespaces are the deduplicated union
    # of team-a (replica), team-b (replica and route), team-c (route) and team-d
    # (cache staging onto this cluster). A cache staging only onto another
    # cluster (team-e) is filtered out by its status.clusters[], proving the
    # namespaces track what actually lands here.
    ComposeCase(
        name="ReplicasRoutesAndCaches",
        reason="ModelReplicas, ModelRoutes and ModelCaches across namespaces compose one ClusterUsage naming each kind, and mirror the namespaces that land here.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-replicas": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelReplica",
                                    "metadata": {
                                        "name": "deploy-test-cluster-0",
                                        "namespace": "team-a",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        ),
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelReplica",
                                    "metadata": {
                                        "name": "deploy-test-cluster-0",
                                        "namespace": "team-b",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        ),
                    ],
                ),
                "model-routes": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelRoute",
                                    "metadata": {
                                        "name": "svc-eu",
                                        "namespace": "team-b",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        ),
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelRoute",
                                    "metadata": {
                                        "name": "svc-eu",
                                        "namespace": "team-c",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        ),
                    ],
                ),
                "model-caches": fnv1.Resources(
                    items=[
                        _model_cache(name="qwen", namespace="team-d", cluster="test-cluster"),
                        _model_cache(name="kimi", namespace="team-e", cluster="other-cluster"),
                    ],
                ),
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-replicas": _guard_cluster_usage(
                        reason="ModelReplicas, ModelRoutes and ModelCaches use this InferenceCluster"
                    ),
                    "namespace-team-a": _namespace_object(team="team-a", name="mp-team-a-bd964"),
                    "namespace-team-b": _namespace_object(team="team-b", name="mp-team-b-6bd62"),
                    "namespace-team-c": _namespace_object(team="team-c", name="mp-team-c-d79d9"),
                    "namespace-team-d": _namespace_object(team="team-d", name="mp-team-d-c2383"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A ModelRoute composes its routing Objects through the cluster's
    # ClusterProviderConfig, so it needs the cluster as much as a replica does.
    ComposeCase(
        name="RouteOnCluster",
        reason="A ModelRoute on the cluster, with no replica there, composes the guard and mirrors its team's namespace.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-routes": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelRoute",
                                    "metadata": {
                                        "name": "svc-eu",
                                        "namespace": "team-c",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        )
                    ]
                ),
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-replicas": _guard_cluster_usage(reason="ModelRoutes use this InferenceCluster"),
                    "namespace-team-c": _namespace_object(team="team-c", name="mp-team-c-d79d9"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A ModelCache composes its PVC through the cluster's ClusterProviderConfig,
    # so it needs the cluster as much as a replica does.
    ComposeCase(
        name="CacheOnCluster",
        reason="A ModelCache staging onto the cluster, with no replica there, composes the guard and mirrors its team's namespace.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-caches": fnv1.Resources(
                    items=[_model_cache(name="qwen", namespace="team-d", cluster="test-cluster")]
                ),
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-replicas": _guard_cluster_usage(reason="ModelCaches use this InferenceCluster"),
                    "namespace-team-d": _namespace_object(team="team-d", name="mp-team-d-c2383"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # An InferenceGateway composes its Gateway and routing Objects through the
    # cluster's ClusterProviderConfig just as a replica does. It is cluster
    # scoped, so it has no namespace to mirror.
    ComposeCase(
        name="GatewayOnCluster",
        reason="An InferenceGateway on the cluster composes the guard but mirrors no namespace.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "gateways": fnv1.Resources(
                    items=[_inference_gateway(name="public", cluster="test-cluster", status=None)]
                ),
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "usage-replicas": _guard_cluster_usage(reason="InferenceGateways use this InferenceCluster"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # This is the teardown transition - the last user is gone, so the function
    # stops composing the guard. The replica and route requirements are empty
    # but present, as Crossplane returns them when a selector matches nothing.
    ComposeCase(
        name="NothingOnCluster",
        reason="With only a ModelCache and an InferenceGateway on another cluster, the cluster composes no ClusterUsage and is deletable.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-replicas": fnv1.Resources(),
                "model-routes": fnv1.Resources(),
                "model-caches": fnv1.Resources(
                    items=[_model_cache(name="kimi", namespace="team-e", cluster="other-cluster")]
                ),
                "gateways": fnv1.Resources(
                    items=[_inference_gateway(name="elsewhere", cluster="other-cluster", status=None)]
                ),
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        _inference_class(
                            name="gpu-l4",
                            count=1,
                            memory="24Gi",
                            provisioning={
                                "provider": "GKE",
                                "gke": {
                                    "machineType": "g2-standard-48",
                                    "diskSizeGb": 100,
                                    "accelerator": {"type": "nvidia-l4", "count": 1},
                                },
                            },
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[
                        {
                            "name": "l4-pool",
                            "nodes": 4,
                            "devices": [
                                {
                                    "name": "gpu",
                                    "claim": "DRA",
                                    "driver": "gpu.nvidia.com",
                                    "deviceClassName": "gpu.nvidia.com",
                                    "count": 1,
                                    "capacity": {"memory": {"value": "24Gi"}},
                                },
                            ],
                        },
                    ],
                    cache=None,
                    gateway=None,
                ),
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=("gpu.nvidia.com",),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                ),
            ],
        ),
    ),
    # A missing InferenceClass fails the reconcile, so Crossplane applies none
    # of its desired state and an existing cluster XR isn't deleted for being
    # missing from it.
    ComposeCase(
        name="ClassUnresolved",
        reason="With its class unresolved, the function fails the reconcile, reporting the missing class on Accepted.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-replicas": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelReplica",
                                    "metadata": {
                                        "name": "deploy-test-cluster-0",
                                        "namespace": "team-a",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        )
                    ]
                ),
                # Crossplane fetched the class, and it doesn't exist.
                "class-gpu-l4": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="ModelReplicas use this InferenceCluster"),
                    "namespace-team-a": _namespace_object(team="team-a", name="mp-team-a-bd964"),
                },
            ),
            results=[fnv1.Result(severity=fnv1.SEVERITY_FATAL, message="Waiting for InferenceClasses: gpu-l4")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForClasses",
                    message="Waiting for InferenceClasses: gpu-l4",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
            ],
        ),
    ),
    # A missing SystemClass fails the reconcile the same way a missing
    # InferenceClass does, so an existing cluster XR isn't deleted for being
    # missing from desired state.
    ComposeCase(
        name="SystemClassUnresolved",
        reason="With its System pool's class unresolved, the function fails the reconcile, reporting the missing SystemClass on Accepted.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="EKS", eks=v1alpha1.Eks(region="us-west-2")),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys-pool",
                            role="System",
                            className="sys-m6i-2xlarge",
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                    ],
                ),
            ),
            required_resources={
                # Crossplane fetched the class, and it doesn't exist.
                "system-class-sys-m6i-2xlarge": fnv1.Resources(),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(),
            results=[fnv1.Result(severity=fnv1.SEVERITY_FATAL, message="Waiting for SystemClasses: sys-m6i-2xlarge")],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "system-class-sys-m6i-2xlarge": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="SystemClass", match_name="sys-m6i-2xlarge"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="WaitingForClasses",
                    message="Waiting for SystemClasses: sys-m6i-2xlarge",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for Accepted",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for NodePoolsReady",
                ),
            ],
        ),
    ),
    # The hostname gate, which is what keeps a cluster off the schedule until
    # traffic to it is mutually authenticated in both directions. These cases
    # observe an existing cluster's ServingStack ready, with whatever it and the
    # fleet's InferenceGateways have published so far. The gateway name is
    # Modelplane's own, so nothing configures it. An InferenceGateway running on
    # test-cluster also composes the deletion guard.
    #
    # This cluster's CA lets an InferenceGateway tell it reached the right
    # cluster, and an InferenceGateway CA makes the cluster gateway demand a
    # client certificate.
    ComposeCase(
        name="ClassNotYetFetched",
        reason="Before Crossplane has fetched its class, the function asks for it and waits, without failing the reconcile.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
            ),
            required_resources={
                "model-replicas": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "ModelReplica",
                                    "metadata": {
                                        "name": "deploy-test-cluster-0",
                                        "namespace": "team-a",
                                        "labels": {"modelplane.ai/cluster": "test-cluster"},
                                    },
                                }
                            )
                        )
                    ]
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="ModelReplicas use this InferenceCluster"),
                    "namespace-team-a": _namespace_object(team="team-a", name="mp-team-a-bd964"),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
        ),
    ),
    # The devices gate fires on a cluster that is already running - a shared
    # class edited to claim a driver the cloud can't serve. Everything after
    # the gate composes the cluster, so a bare return would empty the desired
    # state and Crossplane would garbage-collect the cloud cluster XR, the
    # ServingStack and their Usages. The fatal result is what stops that:
    # Crossplane returns before applying desired state or collecting anything,
    # and still applies the condition. This is the case that regresses if the
    # gate goes back to returning without a fatal result.
    ComposeCase(
        name="UnsupportedDriverHolds",
        reason="A running cluster whose class turns unsupported gets a fatal result, so Crossplane holds its resources instead of collecting them, and its stages keep reporting the running cluster.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(source="GKE", gke=v1alpha1.Gke(region="us-central1")),
                    node_pools=[
                        v1alpha1.NodePool(name="l4-pool", className="gpu-l4", nodeCount=2, maxNodeCount=4),
                    ],
                ),
                resources={
                    "gke-cluster": fnv1.Resource(
                        resource=resource.dict_to_struct(
                            {
                                "apiVersion": "infrastructure.modelplane.ai/v1alpha1",
                                "kind": "GKECluster",
                                "metadata": {"name": "test-cluster", "namespace": "modelplane-system"},
                                "status": {
                                    "conditions": [
                                        {
                                            "type": "Ready",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2026-06-08T00:00:00Z",
                                        },
                                        {
                                            "type": "ClusterReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2026-06-08T00:00:00Z",
                                        },
                                        {
                                            "type": "NodePoolsReady",
                                            "status": "True",
                                            "reason": "Available",
                                            "lastTransitionTime": "2026-06-08T00:00:00Z",
                                        },
                                    ],
                                    "nodePools": [{"name": "l4-pool", "state": "Ready"}],
                                },
                            }
                        ),
                    ),
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                },
            ),
            required_resources={
                "class-gpu-l4": fnv1.Resources(
                    items=[
                        fnv1.Resource(
                            resource=resource.dict_to_struct(
                                {
                                    "apiVersion": "modelplane.ai/v1alpha1",
                                    "kind": "InferenceClass",
                                    "metadata": {"name": "gpu-l4"},
                                    "spec": {
                                        "devices": [
                                            {
                                                "name": "gpu",
                                                "claim": "DRA",
                                                "driver": "gpu.amd.com",
                                                "deviceClassName": "gpu.amd.com",
                                                "count": 1,
                                                "capacity": {"memory": {"value": "24Gi"}},
                                            },
                                        ],
                                        "provisioning": {
                                            "provider": "GKE",
                                            "gke": {
                                                "machineType": "g2-standard-48",
                                                "diskSizeGb": 100,
                                                "accelerator": {"type": "nvidia-l4", "count": 1},
                                            },
                                        },
                                    },
                                }
                            )
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                resources={
                    "usage-inferenceclass-gpu-l4": _input_usage(kind="InferenceClass", name="gpu-l4"),
                },
            ),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_FATAL,
                    message="class gpu-l4 claims gpu.amd.com; GKE clusters support dra.cpu, gpu.nvidia.com",
                ),
            ],
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                    "class-gpu-l4": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1", kind="InferenceClass", match_name="gpu-l4"
                    ),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="UnsupportedDevices",
                    message="class gpu-l4 claims gpu.amd.com; GKE clusters support dra.cpu, gpu.nvidia.com",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # The hostname gate, which is what keeps a cluster off the schedule until
    # traffic to it is mutually authenticated in both directions. These cases
    # observe an existing cluster's ServingStack ready, with whatever it and the
    # fleet's InferenceGateways have published so far. The gateway name is
    # Modelplane's own, so nothing configures it. An InferenceGateway running on
    # test-cluster also composes the deletion guard.
    #
    # This cluster's CA lets an InferenceGateway tell it reached the right
    # cluster, and an InferenceGateway CA makes the cluster gateway demand a
    # client certificate.
    ComposeCase(
        name="MutuallyAuthenticated",
        reason="With an address, this cluster's CA and an InferenceGateway CA all published, the cluster publishes its gateway hostname.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=None,
                ),
                resources={
                    "serving-stack": _observed_serving_stack(
                        gateway={"address": "34.55.100.10", "caCertificate": "cluster-ca"}
                    ),
                },
            ),
            required_resources={
                "gateways": fnv1.Resources(
                    items=[
                        _inference_gateway(
                            name="fleet-0", cluster="test-cluster", status={"clientCACertificate": "fleet-ca"}
                        )
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[],
                    cache=None,
                    gateway={
                        "address": "34.55.100.10",
                        "caCertificate": "cluster-ca",
                        "hostname": "gateway-test-cluster-09532.modelplane-system.svc.cluster.local",
                    },
                ),
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="InferenceGateways use this InferenceCluster"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=(),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=[{"name": "fleet-0", "certificate": "fleet-ca"}],
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # The case that matters: the cluster gateway only demands a client
    # certificate when it has a CA to check against, and with none it serves no
    # Gateway at all. Publishing the hostname anyway would make the cluster
    # schedulable when nothing is listening on it, so every request routed there
    # would be stranded.
    ComposeCase(
        name="NoGatewayCA",
        reason="With no InferenceGateway CA published, the cluster publishes its address and CA but no hostname.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=None,
                ),
                resources={
                    "serving-stack": _observed_serving_stack(
                        gateway={"address": "34.55.100.10", "caCertificate": "cluster-ca"}
                    ),
                },
            ),
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[],
                    cache=None,
                    gateway={"address": "34.55.100.10", "caCertificate": "cluster-ca"},
                ),
                resources={
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=(),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=None,
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # Without this cluster's CA an InferenceGateway can't validate the cluster
    # gateway it reaches, so it would have to fall back to the public trust
    # store.
    ComposeCase(
        name="NoClusterCA",
        reason="Without this cluster's CA, the cluster publishes its address but no hostname.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=None,
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"address": "34.55.100.10"}),
                },
            ),
            required_resources={
                "gateways": fnv1.Resources(
                    items=[
                        _inference_gateway(
                            name="fleet-0", cluster="test-cluster", status={"clientCACertificate": "fleet-ca"}
                        )
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None, schedulable_pools=[], cache=None, gateway={"address": "34.55.100.10"}
                ),
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="InferenceGateways use this InferenceCluster"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=(),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=[{"name": "fleet-0", "certificate": "fleet-ca"}],
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # A hostname that resolves to nothing strands every request routed to it,
    # and the CA is republished from the same status.
    ComposeCase(
        name="NoAddress",
        reason="Before its ServingStack publishes an address, the cluster publishes no gateway status, not even its CA.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=None,
                ),
                resources={
                    "serving-stack": _observed_serving_stack(gateway={"caCertificate": "cluster-ca"}),
                },
            ),
            required_resources={
                "gateways": fnv1.Resources(
                    items=[
                        _inference_gateway(
                            name="fleet-0", cluster="test-cluster", status={"clientCACertificate": "fleet-ca"}
                        )
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(schedulable_pools=[], node_pools=None, cache=None, gateway=None),
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="InferenceGateways use this InferenceCluster"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=(),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=[{"name": "fleet-0", "certificate": "fleet-ca"}],
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
    # Any InferenceGateway may forward to this cluster, and these CAs are what
    # switches the cluster gateway's mTLS listener on. One that hasn't published
    # a CA yet is left out rather than holding the others back, and the list is
    # sorted so it doesn't churn.
    ComposeCase(
        name="ManyGatewayCAs",
        reason="The ServingStack accepts the CA of every InferenceGateway that has published one, on any cluster, sorted by name.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_inference_cluster(
                    cluster=v1alpha1.Cluster(
                        source="Existing",
                        existing=v1alpha1.Existing(secretRef=v1alpha1.SecretRef(name="my-kubeconfig")),
                    ),
                    node_pools=None,
                ),
                resources={
                    "serving-stack": _observed_serving_stack(
                        gateway={"address": "34.55.100.10", "caCertificate": "cluster-ca"}
                    ),
                },
            ),
            required_resources={
                "gateways": fnv1.Resources(
                    items=[
                        _inference_gateway(
                            name="fleet-0", cluster="test-cluster", status={"clientCACertificate": "fleet-0-ca"}
                        ),
                        _inference_gateway(
                            name="fleet-1", cluster="test-cluster", status={"clientCACertificate": "fleet-1-ca"}
                        ),
                        _inference_gateway(name="aaa", cluster="elsewhere", status={"clientCACertificate": "aaa-ca"}),
                        _inference_gateway(name="pending", cluster="elsewhere", status={}),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_inference_cluster(
                    node_pools=None,
                    schedulable_pools=[],
                    cache=None,
                    gateway={
                        "address": "34.55.100.10",
                        "caCertificate": "cluster-ca",
                        "hostname": "gateway-test-cluster-09532.modelplane-system.svc.cluster.local",
                    },
                ),
                resources={
                    "usage-replicas": _guard_cluster_usage(reason="InferenceGateways use this InferenceCluster"),
                    "cluster-provider-config-kubernetes": _cluster_provider_config(
                        kubeconfig="my-kubeconfig", identity=None
                    ),
                    "serving-stack": _serving_stack(
                        cloud="Existing",
                        dra_drivers=(),
                        secrets=[{"type": "Kubeconfig", "name": "my-kubeconfig", "key": "kubeconfig"}],
                        client_cas=[
                            {"name": "aaa", "certificate": "aaa-ca"},
                            {"name": "fleet-0", "certificate": "fleet-0-ca"},
                            {"name": "fleet-1", "certificate": "fleet-1-ca"},
                        ],
                        gpu=None,
                        ready=fnv1.READY_TRUE,
                    ),
                },
            ),
            context=structpb.Struct(),
            requirements=fnv1.Requirements(
                resources={
                    "model-replicas": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelReplica",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-routes": fnv1.ResourceSelector(
                        api_version="modelplane.ai/v1alpha1",
                        kind="ModelRoute",
                        match_labels=fnv1.MatchLabels(labels={"modelplane.ai/cluster": "test-cluster"}),
                    ),
                    "model-caches": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="ModelCache"),
                    "gateways": fnv1.ResourceSelector(api_version="modelplane.ai/v1alpha1", kind="InferenceGateway"),
                },
            ),
            conditions=[
                fnv1.Condition(
                    type="Accepted",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Existing",
                ),
                fnv1.Condition(
                    type="ServingStackReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: ComposeCase) -> None:
    """RunFunction composes the resources an InferenceCluster needs."""
    got = asyncio.run(fn.FunctionRunner().RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason


# The derived gateway hostname doubles as an SNI and a certificate SAN, so two
# clusters must never derive the same one. These cases call _gateway_hostname
# directly, because through RunFunction each cluster name would need a whole
# compose case, renaming every resource the function names after the cluster.
GATEWAY_HOSTNAME_CASES = [
    # A dotted cluster name is a DNS-1123 subdomain, but the first segment of
    # the hostname has to be one DNS-1035 label.
    #
    # With DashedTwin, this pins that eu.example and eu-example hash
    # differently: the hash covers the raw cluster name, before dots become
    # dashes. Sharing one hostname, a cluster's Service would shadow the other's
    # under a certificate it accepts.
    GatewayHostnameCase(
        name="DottedName",
        reason="A dotted cluster name becomes a single DNS label, hashed before its dots become dashes.",
        cluster_name="eu.example",
        want="gateway-eu-example-ad4f6.modelplane-system.svc.cluster.local",
    ),
    GatewayHostnameCase(
        name="DashedTwin",
        reason="A dashed cluster name hashes to a gateway hostname distinct from its dotted twin's.",
        cluster_name="eu-example",
        want="gateway-eu-example-1a2b0.modelplane-system.svc.cluster.local",
    ),
]


@pytest.mark.parametrize("case", GATEWAY_HOSTNAME_CASES, ids=lambda case: case.name)
def test_gateway_hostname(case: GatewayHostnameCase) -> None:
    """_gateway_hostname derives a cluster's gateway hostname."""
    assert fn._gateway_hostname(case.cluster_name) == case.want, case.reason


def _composer(*, source: fn.Cloud, devices_by_class: dict[str, list[dict]]) -> fn.Composer:
    """A Composer for a test-cluster of the given source whose resolved
    classes each declare the given devices, calling the derivation and
    gate directly - through RunFunction every combination would need a
    whole compose case."""
    cluster = v1alpha1.Cluster(source=source)
    req = fnv1.RunFunctionRequest(
        observed=fnv1.State(composite=_inference_cluster(cluster=cluster, node_pools=None)),
    )
    composer = fn.Composer(req, fnv1.RunFunctionResponse())
    for name, devices in devices_by_class.items():
        composer.classes[name] = fn.iclv1alpha1.InferenceClass.model_validate(
            {
                "apiVersion": "modelplane.ai/v1alpha1",
                "kind": "InferenceClass",
                "metadata": {"name": name},
                "spec": {"devices": devices},
            }
        )
    return composer


def test_dra_drivers_sorted() -> None:
    """dra_drivers collects each claim: DRA device's driver once, sorted."""
    composer = _composer(
        source="Existing",
        devices_by_class={
            "nvidia-a": [{"name": "gpu", "claim": "DRA", "driver": "gpu.nvidia.com", "deviceClassName": "g"}],
            "nvidia-b": [{"name": "gpu", "claim": "DRA", "driver": "gpu.nvidia.com", "deviceClassName": "g"}],
            "cpu": [{"name": "cpu", "claim": "DRA", "driver": "dra.cpu", "deviceClassName": "dra.cpu"}],
        },
    )
    assert composer.dra_drivers() == ["dra.cpu", "gpu.nvidia.com"]


def test_dra_drivers_synthetic() -> None:
    """A Synthetic device is never claimed: its driver names the attribute
    domain its CEL selectors read, not an installable stack, so it stays
    off spec.draDrivers. An unset claim defaults to DRA and counts."""
    composer = _composer(
        source="Existing",
        devices_by_class={
            "efa": [
                {"name": "gpu", "driver": "gpu.nvidia.com", "deviceClassName": "g"},
                {"name": "fabric", "claim": "Synthetic", "driver": "fabric.example.com"},
            ],
        },
    )
    assert composer.dra_drivers() == ["gpu.nvidia.com"]


def test_unsupported_devices() -> None:
    """Classes claiming drivers their cloud can't serve gate Accepted
    with UnsupportedDevices, naming every offending class, and stop with
    a fatal result so a running cluster holds its existing resources
    rather than being garbage-collected."""
    composer = _composer(
        source="Vultr",
        devices_by_class={
            "amd-mi355x-8x": [
                {"name": "gpu", "claim": "DRA", "driver": "gpu.amd.com", "deviceClassName": "gpu.amd.com"},
            ],
            "nvidia-l40s": [
                {"name": "gpu", "claim": "DRA", "driver": "gpu.nvidia.com", "deviceClassName": "gpu.nvidia.com"},
            ],
            "efa": [
                {"name": "efa", "claim": "DRA", "driver": "dra.net", "deviceClassName": "efa.networking.k8s.aws"},
            ],
        },
    )
    assert composer.check_devices_supported("Vultr") is False
    conditions = {c.type: c for c in composer.rsp.conditions}
    assert conditions["Accepted"].status == fnv1.STATUS_CONDITION_FALSE
    assert conditions["Accepted"].reason == "UnsupportedDevices"
    assert conditions["Accepted"].message == (
        "class amd-mi355x-8x claims gpu.amd.com; class efa claims dra.net; "
        "Vultr clusters support dra.cpu, gpu.nvidia.com"
    )
    assert [(r.severity, r.message) for r in composer.rsp.results] == [
        (
            fnv1.SEVERITY_FATAL,
            "class amd-mi355x-8x claims gpu.amd.com; class efa claims dra.net; "
            "Vultr clusters support dra.cpu, gpu.nvidia.com",
        ),
    ]


def test_external_driver() -> None:
    """dra.net is declared external on EKS - compose_eks_cluster installs
    the EFA driver - so it passes there and gates everywhere else."""
    devices = {
        "efa": [{"name": "efa", "claim": "DRA", "driver": "dra.net", "deviceClassName": "efa.networking.k8s.aws"}],
    }
    assert _composer(source="EKS", devices_by_class=devices).check_devices_supported("EKS") is True
    assert _composer(source="GKE", devices_by_class=devices).check_devices_supported("GKE") is False


def test_existing_never_gates() -> None:
    """Existing is BYO: any driver is treated as externally installed, so
    nothing gates - a typo'd driver surfaces when its ResourceClaim can't
    allocate, not as a condition."""
    composer = _composer(
        source="Existing",
        devices_by_class={
            "byo": [{"name": "gpu", "claim": "DRA", "driver": "gpu.example.com", "deviceClassName": "g"}],
        },
    )
    assert composer.check_devices_supported("Existing") is True
    assert list(composer.rsp.conditions) == []
