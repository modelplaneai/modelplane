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

"""Tests for the compose-gke-cluster function."""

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
from models.ai.modelplane.infrastructure.gkecluster import v1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class Case:
    """A test case for compose-gke-cluster."""

    name: str
    reason: str
    req: fnv1.RunFunctionRequest
    want: fnv1.RunFunctionResponse


def _xr(*, credentials: v1alpha1.Credentials | None, node_pools: list[v1alpha1.NodePool]) -> fnv1.Resource:
    """The observed GKECluster XR, with the given credentials and node pools."""
    xr = v1alpha1.GKECluster(
        metadata=metav1.ObjectMeta(
            name="test-cluster",
            namespace="modelplane-system",
        ),
        spec=v1alpha1.Spec(
            region="us-central1",
            credentials=credentials,
            nodePools=node_pools,
        ),
    )
    return fnv1.Resource(resource=resource.dict_to_struct(xr.model_dump(exclude_none=True, mode="json", by_alias=True)))


def _desired_xr(*, node_pools: list[dict]) -> fnv1.Resource:
    """The desired XR, publishing node_pools' states, its connection Secrets and cache StorageClass."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "status": {
                    "nodePools": node_pools,
                    "secrets": [
                        {
                            "type": "Kubeconfig",
                            "name": "test-cluster-kubeconfig-55b57",
                            "key": "kubeconfig",
                        },
                        {
                            "type": "GoogleApplicationCredentials",
                            "name": "test-cluster-sa-key-3295c",
                            "key": "private_key",
                        },
                    ],
                    "cache": {"storageClassName": "modelplane-rwx"},
                },
            }
        ),
    )


def _gcp_provider_config(*, kind: str, name: str, namespace: str | None) -> fnv1.Resource:
    """The GCP provider config the function requires, in a namespace if given."""
    metadata = {"name": name}
    if namespace is not None:
        metadata["namespace"] = namespace
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "gcp.m.upbound.io/v1beta1",
                "kind": kind,
                "metadata": metadata,
                "spec": {
                    "projectID": "my-gcp-project",
                    "credentials": {
                        "source": "Secret",
                        "secretRef": {
                            "name": "gcp-credentials",
                            "namespace": "crossplane-system",
                            "key": "credentials",
                        },
                    },
                },
            }
        ),
    )


def _network(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed VPC Network."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "compute.gcp.m.upbound.io/v1beta1",
                "kind": "Network",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "autoCreateSubnetworks": False,
                    },
                },
            }
        ),
        ready=ready,
    )


def _projectservice_filestore(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed ProjectService that enables the Filestore API."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "cloudplatform.gcp.m.upbound.io/v1beta1",
                "kind": "ProjectService",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "service": "file.googleapis.com",
                        "disableOnDestroy": False,
                    },
                },
            }
        ),
        ready=ready,
    )


def _subnet(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed Subnetwork, with secondary ranges for pods and services."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "compute.gcp.m.upbound.io/v1beta1",
                "kind": "Subnetwork",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "region": "us-central1",
                        "networkSelector": {"matchControllerRef": True},
                        "ipCidrRange": "10.0.0.0/24",
                        "secondaryIpRange": [
                            {"rangeName": "pods", "ipCidrRange": "10.1.0.0/16"},
                            {"rangeName": "services", "ipCidrRange": "10.2.0.0/16"},
                        ],
                    },
                },
            }
        ),
        ready=ready,
    )


def _cluster(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed GKE Cluster."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "Cluster",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "location": "us-central1",
                        "deletionProtection": False,
                        "removeDefaultNodePool": True,
                        "initialNodeCount": 1,
                        "minMasterVersion": "1.35",
                        "networkSelector": {"matchControllerRef": True},
                        "subnetworkSelector": {"matchControllerRef": True},
                        "ipAllocationPolicy": {
                            "clusterSecondaryRangeName": "pods",
                            "servicesSecondaryRangeName": "services",
                        },
                        "releaseChannel": {"channel": "REGULAR"},
                        "workloadIdentityConfig": {
                            "workloadPool": "my-gcp-project.svc.id.goog",
                        },
                        "addonsConfig": {
                            "gcpFilestoreCsiDriverConfig": {"enabled": True},
                        },
                    },
                    "writeConnectionSecretToRef": {
                        "name": "test-cluster-kubeconfig-55b57",
                    },
                },
            }
        ),
        ready=ready,
    )


def _nodepool_system(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed system NodePool the function injects when the spec declares no System pool."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "NodePool",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "location": "us-central1",
                        "clusterSelector": {"matchControllerRef": True},
                        "initialNodeCount": 1,
                        "autoscaling": {"minNodeCount": 1, "maxNodeCount": 2},
                        "nodeConfig": {
                            "machineType": "e2-standard-4",
                            "imageType": "COS_CONTAINERD",
                            "oauthScopes": [
                                "https://www.googleapis.com/auth/cloud-platform",
                            ],
                            "labels": {"modelplane.ai/pool": "system"},
                        },
                    },
                },
            }
        ),
        ready=ready,
    )


def _nodepool_gpu(
    *, cred_kind: str, cred_name: str, reservation_affinity: dict | None, ready: fnv1.Ready
) -> fnv1.Resource:
    """The composed NodePool for the XR's gpu-pool, consuming a reservation unless reservation_affinity is None."""
    node_config: dict = {
        "machineType": "a2-highgpu-8g",
        "diskSizeGb": 100,
        "imageType": "COS_CONTAINERD",
        "oauthScopes": [
            "https://www.googleapis.com/auth/cloud-platform",
        ],
        "guestAccelerator": [
            {
                "type": "nvidia-tesla-a100",
                "count": 8,
                "gpuDriverInstallationConfig": {
                    "gpuDriverVersion": "DEFAULT",
                },
            },
        ],
        "labels": {
            "modelplane.ai/gpu": "nvidia-tesla-a100",
            "modelplane.ai/pool": "gpu-pool",
            "cloud.google.com/gke-nvidia-gpu-dra-driver": "true",
        },
        "taint": [
            {
                "key": "nvidia.com/gpu",
                "value": "present",
                "effect": "NO_SCHEDULE",
            },
        ],
    }
    if reservation_affinity is not None:
        node_config["reservationAffinity"] = reservation_affinity
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "NodePool",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "location": "us-central1",
                        "clusterSelector": {"matchControllerRef": True},
                        "initialNodeCount": 1,
                        "autoscaling": {"minNodeCount": 0, "maxNodeCount": 8},
                        "nodeConfig": node_config,
                    },
                },
            }
        ),
        ready=ready,
    )


def _nodepool_sys(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed NodePool for the XR's declared sys System pool, which, unlike the injected
    default system pool, carries the schema's diskSizeGb default."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "NodePool",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "location": "us-central1",
                        "clusterSelector": {"matchControllerRef": True},
                        "initialNodeCount": 2,
                        "autoscaling": {"minNodeCount": 1, "maxNodeCount": 3},
                        "nodeConfig": {
                            "machineType": "e2-standard-8",
                            "diskSizeGb": 100,
                            "imageType": "COS_CONTAINERD",
                            "oauthScopes": [
                                "https://www.googleapis.com/auth/cloud-platform",
                            ],
                            "labels": {"modelplane.ai/pool": "sys"},
                        },
                    },
                },
            }
        ),
        ready=ready,
    )


def _observed_nodepool(*, ready_status: str) -> fnv1.Resource:
    """An observed NodePool whose Ready condition carries the given status."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "NodePool",
                "spec": {"forProvider": {}},
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": ready_status,
                            "reason": "Available" if ready_status == "True" else "Creating",
                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _nodepool_cpu(*, cred_kind: str, cred_name: str) -> fnv1.Resource:
    """The composed NodePool for the XR's cpu-pool."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "container.gcp.m.upbound.io/v1beta1",
                "kind": "NodePool",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "location": "us-central1",
                        "clusterSelector": {"matchControllerRef": True},
                        "initialNodeCount": 1,
                        "autoscaling": {"minNodeCount": 0, "maxNodeCount": 8},
                        "nodeConfig": {
                            "machineType": "e2-standard-8",
                            "diskSizeGb": 100,
                            "imageType": "COS_CONTAINERD",
                            "oauthScopes": [
                                "https://www.googleapis.com/auth/cloud-platform",
                            ],
                            "labels": {
                                "modelplane.ai/pool": "cpu-pool",
                                "modelplane.ai/cpu": "true",
                            },
                            "taint": [
                                {
                                    "key": "modelplane.ai/cpu",
                                    "value": "true",
                                    "effect": "NO_SCHEDULE",
                                },
                            ],
                        },
                    },
                },
            }
        ),
    )


def _service_account(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed GCP ServiceAccount."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "cloudplatform.gcp.m.upbound.io/v1beta1",
                "kind": "ServiceAccount",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "displayName": "Crossplane GKECluster test-cluster",
                    },
                },
            }
        ),
        ready=ready,
    )


def _service_account_key(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed ServiceAccountKey."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "cloudplatform.gcp.m.upbound.io/v1beta1",
                "kind": "ServiceAccountKey",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "serviceAccountIdSelector": {"matchControllerRef": True},
                    },
                    "writeConnectionSecretToRef": {
                        "name": "test-cluster-sa-key-3295c",
                    },
                },
            }
        ),
        ready=ready,
    )


def _provider_config(*, api_version: str) -> fnv1.Resource:
    """The provider-kubernetes or provider-helm ProviderConfig for the composed cluster, which is always ready."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": api_version,
                "kind": "ProviderConfig",
                "metadata": {"name": "test-cluster-kubeconfig-55b57"},
                "spec": {
                    "credentials": {
                        "source": "Secret",
                        "secretRef": {
                            "name": "test-cluster-kubeconfig-55b57",
                            "namespace": "modelplane-system",
                            "key": "kubeconfig",
                        },
                    },
                    "identity": {
                        "type": "GoogleApplicationCredentials",
                        "source": "Secret",
                        "secretRef": {
                            "name": "test-cluster-sa-key-3295c",
                            "namespace": "modelplane-system",
                            "key": "private_key",
                        },
                    },
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _observed_resource(*, ready: bool) -> fnv1.Resource:
    """An observed managed resource, Ready or not."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True" if ready else "False",
                            "reason": "Available" if ready else "Creating",
                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _observed_network(*, ready: bool) -> fnv1.Resource:
    """The observed Network, whose external name is the VPC the Filestore StorageClass is pinned to."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "compute.gcp.m.upbound.io/v1beta1",
                "kind": "Network",
                "metadata": {
                    "annotations": {"crossplane.io/external-name": "test-cluster-abc12"},
                },
                "spec": {
                    "forProvider": {
                        "autoCreateSubnetworks": False,
                    },
                },
                "status": {
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True" if ready else "False",
                            "reason": "Available" if ready else "Creating",
                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _observed_service_account(*, ready: bool) -> fnv1.Resource:
    """The observed ServiceAccount, whose email the IAM binding grants roles to."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "cloudplatform.gcp.m.upbound.io/v1beta1",
                "kind": "ServiceAccount",
                "spec": {"forProvider": {}},
                "status": {
                    "atProvider": {
                        "email": "test-sa@my-gcp-project.iam.gserviceaccount.com",
                    },
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True" if ready else "False",
                            "reason": "Available" if ready else "Creating",
                            "lastTransitionTime": "2024-01-01T00:00:00Z",
                        },
                    ],
                },
            }
        ),
    )


def _iam_binding(*, cred_kind: str, cred_name: str, ready: fnv1.Ready) -> fnv1.Resource:
    """The composed ProjectIAMMember granting the observed service account container.admin."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "cloudplatform.gcp.m.upbound.io/v1beta1",
                "kind": "ProjectIAMMember",
                "spec": {
                    "providerConfigRef": {"kind": cred_kind, "name": cred_name},
                    "forProvider": {
                        "role": "roles/container.admin",
                        "member": "serviceAccount:test-sa@my-gcp-project.iam.gserviceaccount.com",
                        "project": "my-gcp-project",
                    },
                },
            }
        ),
        ready=ready,
    )


def _storage_class_rwx() -> fnv1.Resource:
    """The composed Filestore StorageClass, pinned to the observed Network's VPC.

    A StorageClass has no Ready condition, hence SuccessfulCreate, and the
    Object omits Delete so it dies with the cluster rather than wedging
    teardown on the deleted kubeconfig Secret.
    """
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "Object",
                "metadata": {"namespace": "modelplane-system"},
                "spec": {
                    "managementPolicies": ["Observe", "Create", "Update"],
                    "providerConfigRef": {
                        "kind": "ProviderConfig",
                        "name": "test-cluster-kubeconfig-55b57",
                    },
                    "readiness": {"policy": "SuccessfulCreate"},
                    "forProvider": {
                        "manifest": {
                            "apiVersion": "storage.k8s.io/v1",
                            "kind": "StorageClass",
                            "metadata": {"name": "modelplane-rwx"},
                            "provisioner": "filestore.csi.storage.gke.io",
                            "parameters": {
                                "tier": "enterprise",
                                "network": "test-cluster-abc12",
                            },
                            "volumeBindingMode": "Immediate",
                            "allowVolumeExpansion": True,
                        },
                    },
                },
            }
        ),
        ready=fnv1.READY_TRUE,
    )


def _observed_failed(*, message: str) -> fnv1.Resource:
    """An observed managed resource whose provider reports its last operation failed with message."""
    return fnv1.Resource(
        resource=resource.dict_to_struct(
            {
                "status": {
                    "conditions": [
                        {
                            "type": "LastAsyncOperation",
                            "status": "False",
                            "reason": "AsyncCreateFailure",
                            "message": message,
                            "lastTransitionTime": "2024-01-01T00:00:00Z",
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
    Case(
        name="FirstPass",
        reason="With nothing observed, a GKECluster composes its GCP infrastructure and ProviderConfigs, but not the IAM binding or StorageClass.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="Reservation",
        reason="A GPU pool backed by a reservation in the cluster's project consumes it as a specific reservation, named by its name alone.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                            reservation=v1alpha1.Reservation(name="a100-calendar"),
                        ),
                    ],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity={
                            "consumeReservationType": "SPECIFIC_RESERVATION",
                            "key": "compute.googleapis.com/reservation-name",
                            "values": ["a100-calendar"],
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="SharedReservation",
        reason="A GPU pool backed by a reservation shared from another project consumes it as a specific reservation, named by its project path.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                            reservation=v1alpha1.Reservation(name="a100-calendar", project="shared-reservations"),
                        ),
                    ],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity={
                            "consumeReservationType": "SPECIFIC_RESERVATION",
                            "key": "compute.googleapis.com/reservation-name",
                            "values": ["projects/shared-reservations/reservations/a100-calendar"],
                        },
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="FirstPassCPUPool",
        reason="A CPU-role node pool composes with the modelplane.ai/pool and modelplane.ai/cpu labels and the CPU taint, and no guest accelerator.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="cpu-pool",
                            role="CPU",
                            machineType="e2-standard-8",
                        ),
                    ],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "cpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-cpu-pool": _nodepool_cpu(cred_kind="ClusterProviderConfig", cred_name="default"),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    # An XR with no composed resources would aggregate to trivially ready, so
    # the function marks it not ready.
    Case(
        name="ProviderConfigMissing",
        reason="With the GCP provider config missing and no cluster observed to take the project from, a GKECluster composes nothing, isn't ready, and reports ClusterReady waiting for the provider config.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
            ),
            required_resources={"gcp-provider-config": fnv1.Resources()},
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(composite=fnv1.Resource(ready=fnv1.READY_FALSE)),
            results=[
                fnv1.Result(
                    severity=fnv1.SEVERITY_NORMAL,
                    message="Waiting for GCP ClusterProviderConfig default",
                ),
            ],
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="Waiting for GCP ClusterProviderConfig default",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="ResourcesReady",
        reason="With the service account and network observed Ready, a GKECluster marks them ready and composes the IAM binding and StorageClass from their email and external name.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "service-account": _observed_service_account(ready=True),
                    "network": _observed_network(ready=True),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_TRUE,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_TRUE,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="5 of 11 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    # The kubeconfig-based ProviderConfigs carry no providerConfigRef, so they're
    # unaffected.
    Case(
        name="CustomCredentials",
        reason="The ProviderConfig a GKECluster's spec.credentials names becomes every GCP managed resource's providerConfigRef.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=v1alpha1.Credentials(type="ProviderConfig", name="my-gcp-account"),
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "service-account": _observed_service_account(ready=False),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[
                        _gcp_provider_config(
                            kind="ProviderConfig",
                            name="my-gcp-account",
                            namespace="crossplane-system",
                        ),
                    ],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ProviderConfig",
                        cred_name="my-gcp-account",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ProviderConfig",
                        cred_name="my-gcp-account",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ProviderConfig",
                        cred_name="my-gcp-account",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ProviderConfig", cred_name="my-gcp-account", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 10 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            # A ProviderConfig, unlike a ClusterProviderConfig, is namespaced,
            # so the function requires it from the XR's namespace. Crossplane
            # wouldn't return the request's crossplane-system one for this
            # selector, but the function doesn't check its namespace.
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ProviderConfig",
                        match_name="my-gcp-account",
                        namespace="modelplane-system",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="PoolsProvisioning",
        reason="With every cluster resource observed Ready and the gpu-pool NodePool unready, ClusterReady is Available, NodePoolsReady is Provisioning and gpu-pool is Provisioning.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "network": _observed_network(ready=True),
                    "projectservice-filestore": _observed_resource(ready=True),
                    "subnet": _observed_resource(ready=True),
                    "cluster": _observed_resource(ready=True),
                    "nodepool-system": _observed_resource(ready=True),
                    "service-account-key": _observed_resource(ready=True),
                    "iam-binding": _observed_resource(ready=True),
                    "service-account": _observed_service_account(ready=True),
                    "nodepool-gpu-pool": _observed_resource(ready=False),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "cluster": _cluster(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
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
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="AllReady",
        reason="With every composed resource observed Ready, ClusterReady and NodePoolsReady are Available and gpu-pool is Ready.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "network": _observed_network(ready=True),
                    "projectservice-filestore": _observed_resource(ready=True),
                    "subnet": _observed_resource(ready=True),
                    "cluster": _observed_resource(ready=True),
                    "nodepool-system": _observed_resource(ready=True),
                    "service-account-key": _observed_resource(ready=True),
                    "iam-binding": _observed_resource(ready=True),
                    "service-account": _observed_service_account(ready=True),
                    "nodepool-gpu-pool": _observed_resource(ready=True),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Ready"}]),
                resources={
                    "network": _network(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "cluster": _cluster(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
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
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="PoolFailed",
        reason="With the gpu-pool NodePool's LastAsyncOperation False, gpu-pool is Failed with the provider's error prefixed by the resource name, and NodePoolsReady is Failed naming the pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "network": _observed_network(ready=True),
                    "projectservice-filestore": _observed_resource(ready=True),
                    "subnet": _observed_resource(ready=True),
                    "cluster": _observed_resource(ready=True),
                    "nodepool-system": _observed_resource(ready=True),
                    "service-account-key": _observed_resource(ready=True),
                    "iam-binding": _observed_resource(ready=True),
                    "service-account": _observed_service_account(ready=True),
                    "nodepool-gpu-pool": _observed_failed(
                        message="async create failed: googleapi: Error 403: Quota 'NVIDIA_A100_GPUS' exceeded. Limit: 0.0 in region us-central1."
                    ),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(
                    node_pools=[
                        {
                            "name": "gpu-pool",
                            "state": "Failed",
                            "message": "nodepool-gpu-pool: async create failed: googleapi: Error 403: Quota 'NVIDIA_A100_GPUS' exceeded. Limit: 0.0 in region us-central1.",
                        }
                    ]
                ),
                resources={
                    "network": _network(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "cluster": _cluster(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Failed",
                    message="1 of 1 node pools failed: gpu-pool",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="ClusterFailed",
        reason="With the GKE Cluster's LastAsyncOperation False, ClusterReady is Failed with the provider's error prefixed by the resource name, and NodePoolsReady is Pending on it while no pool is Ready.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "network": _observed_network(ready=True),
                    "projectservice-filestore": _observed_resource(ready=True),
                    "subnet": _observed_resource(ready=True),
                    "cluster": _observed_failed(
                        message="async create failed: googleapi: Error 400: Master version unsupported."
                    ),
                    "nodepool-system": _observed_resource(ready=True),
                    "service-account-key": _observed_resource(ready=True),
                    "iam-binding": _observed_resource(ready=True),
                    "service-account": _observed_service_account(ready=True),
                    "nodepool-gpu-pool": _observed_resource(ready=False),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Failed",
                    message="cluster: async create failed: googleapi: Error 400: Master version unsupported.",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="ClusterUnreadyPoolReady",
        reason="With the GKE Cluster unready and the gpu-pool NodePool Ready, ClusterReady is Provisioning and NodePoolsReady reports gpu-pool's own state, Available, rather than Pending.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "network": _observed_network(ready=True),
                    "projectservice-filestore": _observed_resource(ready=True),
                    "subnet": _observed_resource(ready=True),
                    "cluster": _observed_resource(ready=False),
                    "nodepool-system": _observed_resource(ready=True),
                    "service-account-key": _observed_resource(ready=True),
                    "iam-binding": _observed_resource(ready=True),
                    "service-account": _observed_service_account(ready=True),
                    "nodepool-gpu-pool": _observed_resource(ready=True),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Ready"}]),
                resources={
                    "network": _network(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "storage-class-rwx": _storage_class_rwx(),
                    "subnet": _subnet(cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_TRUE,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "iam-binding": _iam_binding(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="10 of 11 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_TRUE,
                    reason="Available",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="DeclaredSystemPool",
        reason="A System pool the spec declares composes like any other pool and replaces the injected default system node pool.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys",
                            role="System",
                            machineType="e2-standard-8",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-sys": _nodepool_sys(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="SystemPoolHandover",
        reason="A declared System pool that isn't yet Ready keeps the already-composed injected system pool, so the serving stack has nodes during the handover.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys",
                            role="System",
                            machineType="e2-standard-8",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "nodepool-system": _observed_nodepool(ready_status="True"),
                    "nodepool-sys": _observed_nodepool(ready_status="False"),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    # The injected pool stays composed, and ready, until the
                    # declared System pool can take over its components.
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_TRUE
                    ),
                    "nodepool-sys": _nodepool_sys(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="3 of 10 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="SystemPoolHandoverDone",
        reason="Once a declared System pool is observed Ready, the injected system pool drops out of desired state and the declared pool is marked ready.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[
                        v1alpha1.NodePool(
                            name="sys",
                            role="System",
                            machineType="e2-standard-8",
                            nodeCount=2,
                            minNodeCount=1,
                            maxNodeCount=3,
                        ),
                        v1alpha1.NodePool(
                            name="gpu-pool",
                            role="GPU",
                            machineType="a2-highgpu-8g",
                            gpu=v1alpha1.Gpu(acceleratorType="nvidia-tesla-a100", acceleratorCount=8),
                        ),
                    ],
                ),
                resources={
                    "nodepool-system": _observed_nodepool(ready_status="True"),
                    "nodepool-sys": _observed_nodepool(ready_status="True"),
                },
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[{"name": "gpu-pool", "state": "Provisioning"}]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-sys": _nodepool_sys(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_TRUE,
                    ),
                    "nodepool-gpu-pool": _nodepool_gpu(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        reservation_affinity=None,
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="3 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
    Case(
        name="NoNodePools",
        reason="With no node pools declared, a GKECluster still composes the injected default system pool and nothing else, so a cluster can host only the inference gateway.",
        req=fnv1.RunFunctionRequest(
            observed=fnv1.State(
                composite=_xr(
                    credentials=None,
                    node_pools=[],
                ),
            ),
            required_resources={
                "gcp-provider-config": fnv1.Resources(
                    items=[_gcp_provider_config(kind="ClusterProviderConfig", name="default", namespace=None)],
                ),
            },
        ),
        want=fnv1.RunFunctionResponse(
            meta=fnv1.ResponseMeta(ttl=durationpb.Duration(seconds=60)),
            desired=fnv1.State(
                composite=_desired_xr(node_pools=[]),
                resources={
                    "network": _network(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "projectservice-filestore": _projectservice_filestore(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "subnet": _subnet(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "cluster": _cluster(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "nodepool-system": _nodepool_system(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "service-account": _service_account(
                        cred_kind="ClusterProviderConfig",
                        cred_name="default",
                        ready=fnv1.READY_UNSPECIFIED,
                    ),
                    "service-account-key": _service_account_key(
                        cred_kind="ClusterProviderConfig", cred_name="default", ready=fnv1.READY_UNSPECIFIED
                    ),
                    "provider-config-kubernetes": _provider_config(api_version="kubernetes.m.crossplane.io/v1alpha1"),
                    "provider-config-helm": _provider_config(api_version="helm.m.crossplane.io/v1beta1"),
                },
            ),
            context=structpb.Struct(),
            conditions=[
                fnv1.Condition(
                    type="ClusterReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Provisioning",
                    message="2 of 9 resources ready",
                ),
                fnv1.Condition(
                    type="NodePoolsReady",
                    status=fnv1.STATUS_CONDITION_FALSE,
                    reason="Pending",
                    message="Waiting for ClusterReady",
                ),
            ],
            requirements=fnv1.Requirements(
                resources={
                    "gcp-provider-config": fnv1.ResourceSelector(
                        api_version="gcp.m.upbound.io/v1beta1",
                        kind="ClusterProviderConfig",
                        match_name="default",
                    ),
                },
            ),
        ),
    ),
]


@pytest.mark.parametrize("case", COMPOSE_CASES, ids=lambda case: case.name)
def test_compose(case: Case) -> None:
    """RunFunction composes GKE cluster infrastructure."""
    got = asyncio.run(fn.FunctionRunner().RunFunction(case.req, None))
    assert _to_dict(got) == _to_dict(case.want), case.reason
