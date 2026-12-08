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

"""Compose a GKE cluster with networking, node pools, and service accounts.

This function provisions the GCP infrastructure for an inference environment:
a VPC with a subnet, a GKE cluster with system and GPU node pools, a service
account with container.admin IAM, and ProviderConfigs for provider-kubernetes
and provider-helm to reach the cluster.
"""

from typing import Literal

import grpc
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.infrastructure.gkecluster import v1alpha1
from models.io.crossplane.m.helm.providerconfig import v1beta1 as helmpcv1beta1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1
from models.io.crossplane.m.kubernetes.providerconfig import v1alpha1 as k8spcv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1
from models.io.upbound.m.gcp.cloudplatform.projectiammember import v1beta1 as iamv1beta1
from models.io.upbound.m.gcp.cloudplatform.projectservice import (
    v1beta1 as projectsvcv1beta1,
)
from models.io.upbound.m.gcp.cloudplatform.serviceaccount import v1beta1 as sav1beta1
from models.io.upbound.m.gcp.cloudplatform.serviceaccountkey import (
    v1beta1 as sakeyv1beta1,
)
from models.io.upbound.m.gcp.clusterproviderconfig import v1beta1 as gcpcpcv1beta1
from models.io.upbound.m.gcp.compute.network import v1beta1 as networkv1beta1
from models.io.upbound.m.gcp.compute.subnetwork import v1beta1 as subnetv1beta1
from models.io.upbound.m.gcp.container.cluster import v1beta1 as clusterv1beta1
from models.io.upbound.m.gcp.container.nodepool import v1beta1 as nodepoolv1beta1
from models.io.upbound.m.gcp.providerconfig import v1beta1 as gcppcv1beta1

# Subnet secondary range names. These couple the subnet definition to
# the cluster's ipAllocationPolicy — both must use the same names.
_RANGE_PODS = "pods"
_RANGE_SERVICES = "services"

# System pool injected into a GKE cluster to host control-plane
# components (Envoy Gateway, LeaderWorkerSet, cert-manager, etc.) when the
# spec declares no System pool of its own. Declared System pools compose
# like any other pool and replace this default.
_SYSTEM_POOL_NAME = "system"
_SYSTEM_POOL_MACHINE_TYPE = "e2-standard-4"
_SYSTEM_POOL_NODE_COUNT = 1
_SYSTEM_POOL_MIN_NODE_COUNT = 1
_SYSTEM_POOL_MAX_NODE_COUNT = 2

# Labels written on GKE node pools. compose-model-deployment reads
# these labels for GPU scheduling.
_LABEL_GPU = "modelplane.ai/gpu"
_LABEL_POOL = "modelplane.ai/pool"

# Taint on GPU pools, so only workloads that tolerate it schedule there and
# the autoscaler doesn't add GPU nodes for pods that don't need one. GKE only
# adds this taint itself to a GPU pool created while a non-GPU pool already
# runs, and the system and GPU pools are created together, so it's set
# explicitly. The value is the one GKE's own taint carries.
_GPU_TAINT_KEY = "nvidia.com/gpu"
_GPU_TAINT_VALUE = "present"
_GPU_TAINT_EFFECT = "NO_SCHEDULE"

# Label and taint on CPU inference pools. The label is what the serving
# stack's dra-driver-cpu selects its nodes by; the taint keeps system
# workloads off the pool as the GPU taint does on GPU pools, and engine
# pods tolerate it (compose-model-replica).
_LABEL_CPU = "modelplane.ai/cpu"
_CPU_TAINT_KEY = "modelplane.ai/cpu"
_CPU_TAINT_VALUE = "true"
_CPU_TAINT_EFFECT = "NO_SCHEDULE"

# GKE's cluster autoscaler uses this label to recognise a node pool as one whose
# nodes run the NVIDIA GPU DRA driver, and so models the DRA ResourceSlices such
# a node would publish. Without it the autoscaler can't tell that a new node
# would satisfy a pod's GPU ResourceClaim, so a pool sitting at zero nodes never
# scales up: the claim binds only against a ResourceSlice, and no slice exists
# until a node is already running. Setting it lets a GPU pool cold-start from
# minNodeCount 0.
_LABEL_GPU_DRA_DRIVER = "cloud.google.com/gke-nvidia-gpu-dra-driver"

# A node pool backed by a reservation consumes it as a specific reservation, so
# GKE creates the pool's nodes only from that reservation and never from
# on-demand capacity. GKE identifies the reservation by this key, with the
# reservation's name, or projects/<project>/reservations/<name> for a
# reservation shared from another project.
_RESERVATION_AFFINITY_SPECIFIC = "SPECIFIC_RESERVATION"
_RESERVATION_AFFINITY_KEY = "compute.googleapis.com/reservation-name"

# Secret types written to XR status. compose-inference-cluster reads
# these to wire the kubeconfig and SA key into ProviderConfigs. The SA key's
# type is the provider identity it authenticates as (see _IDENTITY_TYPE_GCP).
_SECRET_TYPE_KUBECONFIG = "Kubeconfig"

# Secret keys within the Kubernetes Secrets created by GCP providers.
_SECRET_KEY_KUBECONFIG = "kubeconfig"
_SECRET_KEY_GCP_SA = "private_key"

# Identity type for GCP service account credentials.
_IDENTITY_TYPE_GCP = "GoogleApplicationCredentials"

# Annotation the provider sets on a managed resource with its external name
# (the cloud-assigned name). Read from the Network to learn its VPC name.
_ANNOTATION_EXTERNAL_NAME = "crossplane.io/external-name"

# Name of the RWX StorageClass Modelplane composes for ModelCache when the
# user doesn't bring their own. Backed by Filestore Enterprise, pinned to the
# cluster's VPC (Filestore CSI defaults to the `default` VPC otherwise).
_MANAGED_STORAGE_CLASS = "modelplane-rwx"

# Management policies that exclude Delete, used for the RWX StorageClass Object
# installed on the workload cluster. It exists only to configure the cluster and
# is only ever deleted because the whole GKECluster - and the cluster itself - is
# being torn down. Deleting it then means asking provider-kubernetes to reach a
# cluster whose kubeconfig Secret has already been deleted, which wedges its
# finalizer and hangs the composite. Orphaning it sidesteps that: the in-cluster
# StorageClass dies with the cluster. Crossplane names composed resources
# deterministically from the owner XR's UID and the composition resource name, so
# if this MR is ever deleted out of band the recomposed MR takes the same name
# and provider-kubernetes adopts the existing StorageClass rather than erroring.
_ManagementPolicy = Literal["Observe", "Create", "Update", "Delete", "LateInitialize", "*"]
_ORPHAN_MANAGEMENT: list[_ManagementPolicy] = ["Observe", "Create", "Update"]

# GKE node configuration.
_GKE_IMAGE_TYPE = "COS_CONTAINERD"
_GKE_OAUTH_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# Conditions reporting which provisioning stage the cluster is in. The cluster
# is everything this XR composes except the user's node pools: network, Filestore
# API, service account and IAM, control plane, system node pool, ProviderConfigs
# and the RWX StorageClass. compose-inference-cluster relays both conditions
# onto the InferenceCluster.
CONDITION_TYPE_CLUSTER_READY = "ClusterReady"
CONDITION_TYPE_NODE_POOLS_READY = "NodePoolsReady"

CONDITION_REASON_AVAILABLE = "Available"
CONDITION_REASON_PENDING = "Pending"
CONDITION_REASON_PROVISIONING = "Provisioning"
CONDITION_REASON_FAILED = "Failed"

# status.nodePools[].state values.
_POOL_STATE_PENDING = "Pending"
_POOL_STATE_PROVISIONING = "Provisioning"
_POOL_STATE_READY = "Ready"
_POOL_STATE_FAILED = "Failed"

# upjet sets this condition False, with the provider's error as its message,
# when its last create, update or delete of the external resource failed. It's
# the only failure signal read: a managed resource is also Synced=False while it
# waits for a reference to resolve, which is routine during provisioning.
_CONDITION_LAST_ASYNC_OPERATION = "LastAsyncOperation"


def _first(failures: list[str]) -> str:
    """The first failure, noting how many more there are."""
    if len(failures) == 1:
        return failures[0]
    return f"{failures[0]} (and {len(failures) - 1} more)"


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


def _kubeconfig_secret_name(xr: v1alpha1.GKECluster) -> str:
    """Derive the kubeconfig secret name from the XR."""
    return resource.child_name(_name(xr.metadata), "kubeconfig")


def _sa_key_secret_name(xr: v1alpha1.GKECluster) -> str:
    """Derive the SA key secret name from the XR."""
    return resource.child_name(_name(xr.metadata), "sa-key")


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
        self.xr = v1alpha1.GKECluster(**resource.struct_to_dict(req.observed.composite.resource))
        self.project: str | None = None

    def _cred_kind(self) -> str:
        creds = self.xr.spec.credentials
        return creds.type if creds and creds.type else "ClusterProviderConfig"

    def _cred_name(self) -> str:
        creds = self.xr.spec.credentials
        return creds.name if creds and creds.name else "default"

    def _keep_injected_system_pool(self) -> bool:
        """Whether to compose the injected default system pool.

        Always when the spec declares no System pool. When it does, an
        already-existing injected pool is kept until a declared System pool
        is observed Ready, so the serving stack has nodes to run on during
        the handover; after that the injected pool drops out of desired
        state and is deleted. (The InferenceCluster XRD reserves the name
        system, so a declared pool can never take over the injected one's
        resource key.)"""
        system_pools = [p for p in self.xr.spec.nodePools if p.role == "System"]
        if not system_pools:
            return True
        if f"nodepool-{_SYSTEM_POOL_NAME}" not in self.req.observed.resources:
            return False
        return not any(
            resource.get_condition(self.req.observed.resources.get(f"nodepool-{p.name}"), "Ready").status == "True"
            for p in system_pools
        )

    def resolve_project(self) -> str | None:
        """Fetch the GCP provider config and return its projectID.

        The GCP provider late-initializes projectID from the
        ProviderConfig/ClusterProviderConfig into most managed resources, so the
        value is needed explicitly only where that does not happen: the
        workloadPool string in the GKE cluster spec, and the ProjectIAMMember,
        which creates with an empty project unless it is set.

        When the ProviderConfig is transiently gone but the cluster already
        exists, falls back to the project embedded in the observed cluster's
        workloadPool so a mistakenly deleted config doesn't tear down the
        cluster. A recreated config takes over on the next reconcile."""
        cred_kind = self._cred_kind()
        cred_name = self._cred_name()
        response.require_resources(
            self.rsp,
            name="gcp-provider-config",
            api_version="gcp.m.upbound.io/v1beta1",
            kind=cred_kind,
            match_name=cred_name,
            namespace=_namespace(self.xr.metadata) if cred_kind == "ProviderConfig" else None,
        )
        d = request.get_required_resource(self.req, "gcp-provider-config")
        if d is None:
            project = self._observed_project()
            if project:
                response.normal(
                    self.rsp,
                    f"GCP {cred_kind} {cred_name} not found; keeping the project the composed cluster already uses",
                )
                return project
            response.normal(self.rsp, f"Waiting for GCP {cred_kind} {cred_name}")
            response.set_conditions(
                self.rsp,
                resource.Condition(
                    typ=CONDITION_TYPE_CLUSTER_READY,
                    status="False",
                    reason=CONDITION_REASON_PROVISIONING,
                    message=f"Waiting for GCP {cred_kind} {cred_name}",
                ),
                resource.Condition(
                    typ=CONDITION_TYPE_NODE_POOLS_READY,
                    status="False",
                    reason=CONDITION_REASON_PENDING,
                    message=f"Waiting for {CONDITION_TYPE_CLUSTER_READY}",
                ),
            )
            # Nothing is composed while waiting for the project, and an XR with
            # no composed resources would otherwise be trivially ready.
            self.rsp.desired.composite.ready = fnv1.READY_FALSE
            return None
        if cred_kind == "ClusterProviderConfig":
            pc = gcpcpcv1beta1.ClusterProviderConfig.model_validate(d)
        else:
            pc = gcppcv1beta1.ProviderConfig.model_validate(d)
        return pc.spec.projectID

    def _observed_project(self) -> str | None:
        """Read the GCP project from the observed GKE Cluster's workloadPool.

        Format: {project}.svc.id.goog — None before the cluster is observed."""
        observed = self.req.observed.resources.get("cluster")
        if not observed:
            return None
        cluster = clusterv1beta1.Cluster.model_validate(resource.struct_to_dict(observed.resource))
        if not cluster.spec or not cluster.spec.forProvider:
            return None
        wid = cluster.spec.forProvider.workloadIdentityConfig
        if not wid or not wid.workloadPool:
            return None
        suffix = ".svc.id.goog"
        pool = wid.workloadPool
        return pool[: -len(suffix)] if pool.endswith(suffix) else None

    def compose(self) -> None:
        self.project = self.resolve_project()
        if not self.project:
            return
        self.compose_network()
        self.compose_filestore_api()
        self.compose_subnet()
        self.compose_cluster()
        self.compose_node_pools()
        self.compose_service_account()
        self.compose_iam_binding()
        self.compose_provider_configs()
        self.compose_storage_class()
        self.mark_readiness()
        node_pools = self.node_pool_statuses()
        self.derive_conditions(node_pools)
        self.write_status(node_pools)

    def compose_network(self) -> None:
        resource.update(
            self.rsp.desired.resources["network"],
            networkv1beta1.Network(
                spec=networkv1beta1.Spec(
                    providerConfigRef=networkv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=networkv1beta1.ForProvider(
                        autoCreateSubnetworks=False,
                    ),
                ),
            ),
        )

    def compose_filestore_api(self) -> None:
        """Enable file.googleapis.com so the Filestore CSI addon can provision
        RWX volumes (fresh projects have it disabled → PVCs Pending with
        SERVICE_DISABLED)."""
        resource.update(
            self.rsp.desired.resources["projectservice-filestore"],
            projectsvcv1beta1.ProjectService(
                spec=projectsvcv1beta1.Spec(
                    providerConfigRef=projectsvcv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=projectsvcv1beta1.ForProvider(
                        service="file.googleapis.com",
                        disableOnDestroy=False,
                    ),
                ),
            ),
        )

    def compose_subnet(self) -> None:
        networking = self.xr.spec.networking or v1alpha1.Networking()

        resource.update(
            self.rsp.desired.resources["subnet"],
            subnetv1beta1.Subnetwork(
                spec=subnetv1beta1.Spec(
                    providerConfigRef=subnetv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=subnetv1beta1.ForProvider(
                        region=self.xr.spec.region,
                        networkSelector=subnetv1beta1.NetworkSelector(
                            matchControllerRef=True,
                        ),
                        ipCidrRange=networking.nodeCidr,
                        secondaryIpRange=[
                            subnetv1beta1.SecondaryIpRangeItem(
                                rangeName=_RANGE_PODS,
                                ipCidrRange=networking.podCidr,
                            ),
                            subnetv1beta1.SecondaryIpRangeItem(
                                rangeName=_RANGE_SERVICES,
                                ipCidrRange=networking.serviceCidr,
                            ),
                        ],
                    ),
                ),
            ),
        )

    def compose_cluster(self) -> None:
        resource.update(
            self.rsp.desired.resources["cluster"],
            clusterv1beta1.Cluster(
                spec=clusterv1beta1.Spec(
                    providerConfigRef=clusterv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=clusterv1beta1.ForProvider(
                        location=self.xr.spec.region,
                        deletionProtection=False,
                        removeDefaultNodePool=True,
                        initialNodeCount=1,
                        minMasterVersion=self.xr.spec.kubernetesVersion,
                        networkSelector=clusterv1beta1.NetworkSelector(
                            matchControllerRef=True,
                        ),
                        subnetworkSelector=clusterv1beta1.SubnetworkSelector(
                            matchControllerRef=True,
                        ),
                        ipAllocationPolicy=clusterv1beta1.IpAllocationPolicy(
                            clusterSecondaryRangeName=_RANGE_PODS,
                            servicesSecondaryRangeName=_RANGE_SERVICES,
                        ),
                        releaseChannel=clusterv1beta1.ReleaseChannel(
                            channel="REGULAR",
                        ),
                        workloadIdentityConfig=clusterv1beta1.WorkloadIdentityConfig(
                            workloadPool=f"{self.project}.svc.id.goog",
                        ),
                        # Enable the Filestore CSI driver addon so the
                        # modelplane-rwx StorageClass has a provisioner. Without
                        # it the ModelCache RWX PVC stays Pending forever (we
                        # enable file.googleapis.com and compose the
                        # StorageClass, but nothing runs the provisioner).
                        addonsConfig=clusterv1beta1.AddonsConfig(
                            gcpFilestoreCsiDriverConfig=clusterv1beta1.GcpFilestoreCsiDriverConfig(
                                enabled=True,
                            ),
                        ),
                    ),
                    writeConnectionSecretToRef=clusterv1beta1.WriteConnectionSecretToRef(
                        name=_kubeconfig_secret_name(self.xr),
                    ),
                ),
            ),
        )

    def compose_node_pools(self) -> None:
        if self._keep_injected_system_pool():
            self._compose_system_pool()
        for pool in self.xr.spec.nodePools:
            node_config = nodepoolv1beta1.NodeConfig(
                machineType=pool.machineType,
                diskSizeGb=pool.diskSizeGb,
                imageType=_GKE_IMAGE_TYPE,
                oauthScopes=[_GKE_OAUTH_SCOPE],
            )

            if pool.role == "GPU" and pool.gpu:
                node_config.guestAccelerator = [
                    nodepoolv1beta1.GuestAcceleratorItem(
                        type=pool.gpu.acceleratorType,
                        count=pool.gpu.acceleratorCount,
                        gpuDriverInstallationConfig=nodepoolv1beta1.GpuDriverInstallationConfig(
                            gpuDriverVersion="DEFAULT",
                        ),
                    ),
                ]
                node_config.labels = {
                    _LABEL_GPU: pool.gpu.acceleratorType,
                    _LABEL_POOL: pool.name,
                    _LABEL_GPU_DRA_DRIVER: "true",
                }
                node_config.taint = [
                    nodepoolv1beta1.TaintItem(key=_GPU_TAINT_KEY, value=_GPU_TAINT_VALUE, effect=_GPU_TAINT_EFFECT),
                ]
            elif pool.role == "CPU":
                node_config.labels = {
                    _LABEL_POOL: pool.name,
                    _LABEL_CPU: "true",
                }
                node_config.taint = [
                    nodepoolv1beta1.TaintItem(key=_CPU_TAINT_KEY, value=_CPU_TAINT_VALUE, effect=_CPU_TAINT_EFFECT),
                ]
            else:
                node_config.labels = {
                    _LABEL_POOL: pool.name,
                }

            if pool.reservation:
                name = pool.reservation.name
                if pool.reservation.project:
                    name = f"projects/{pool.reservation.project}/reservations/{name}"
                node_config.reservationAffinity = nodepoolv1beta1.ReservationAffinity(
                    consumeReservationType=_RESERVATION_AFFINITY_SPECIFIC,
                    key=_RESERVATION_AFFINITY_KEY,
                    values=[name],
                )

            np = nodepoolv1beta1.NodePool(
                spec=nodepoolv1beta1.Spec(
                    providerConfigRef=nodepoolv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=nodepoolv1beta1.ForProvider(
                        location=self.xr.spec.region,
                        clusterSelector=nodepoolv1beta1.ClusterSelector(
                            matchControllerRef=True,
                        ),
                        initialNodeCount=pool.nodeCount,
                        autoscaling=nodepoolv1beta1.Autoscaling(
                            minNodeCount=pool.minNodeCount,
                            maxNodeCount=pool.maxNodeCount,
                        ),
                        nodeConfig=node_config,
                    ),
                ),
            )

            if pool.zones:
                np.spec.forProvider.nodeLocations = [zone.root for zone in pool.zones]

            resource.update(
                self.rsp.desired.resources[f"nodepool-{pool.name}"],
                np,
            )

    def _compose_system_pool(self) -> None:
        """Compose the system node pool for control-plane components."""
        resource.update(
            self.rsp.desired.resources[f"nodepool-{_SYSTEM_POOL_NAME}"],
            nodepoolv1beta1.NodePool(
                spec=nodepoolv1beta1.Spec(
                    providerConfigRef=nodepoolv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=nodepoolv1beta1.ForProvider(
                        location=self.xr.spec.region,
                        clusterSelector=nodepoolv1beta1.ClusterSelector(
                            matchControllerRef=True,
                        ),
                        initialNodeCount=_SYSTEM_POOL_NODE_COUNT,
                        autoscaling=nodepoolv1beta1.Autoscaling(
                            minNodeCount=_SYSTEM_POOL_MIN_NODE_COUNT,
                            maxNodeCount=_SYSTEM_POOL_MAX_NODE_COUNT,
                        ),
                        nodeConfig=nodepoolv1beta1.NodeConfig(
                            machineType=_SYSTEM_POOL_MACHINE_TYPE,
                            imageType=_GKE_IMAGE_TYPE,
                            oauthScopes=[_GKE_OAUTH_SCOPE],
                            labels={
                                _LABEL_POOL: _SYSTEM_POOL_NAME,
                            },
                        ),
                    ),
                ),
            ),
        )

    def compose_service_account(self) -> None:
        resource.update(
            self.rsp.desired.resources["service-account"],
            sav1beta1.ServiceAccount(
                spec=sav1beta1.Spec(
                    providerConfigRef=sav1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=sav1beta1.ForProvider(
                        displayName=f"Crossplane GKECluster {_name(self.xr.metadata)}",
                    ),
                ),
            ),
        )

        resource.update(
            self.rsp.desired.resources["service-account-key"],
            sakeyv1beta1.ServiceAccountKey(
                spec=sakeyv1beta1.Spec(
                    providerConfigRef=sakeyv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=sakeyv1beta1.ForProvider(
                        serviceAccountIdSelector=sakeyv1beta1.ServiceAccountIdSelector(
                            matchControllerRef=True,
                        ),
                    ),
                    writeConnectionSecretToRef=sakeyv1beta1.WriteConnectionSecretToRef(
                        name=_sa_key_secret_name(self.xr),
                    ),
                ),
            ),
        )

    def compose_iam_binding(self) -> None:
        """Compose the IAM binding for the service account. Gated on the SA
        email being available in observed state."""
        sa_email = self.observed_sa_email()
        if not sa_email:
            return

        resource.update(
            self.rsp.desired.resources["iam-binding"],
            iamv1beta1.ProjectIAMMember(
                spec=iamv1beta1.Spec(
                    providerConfigRef=iamv1beta1.ProviderConfigRef(
                        kind=self._cred_kind(),
                        name=self._cred_name(),
                    ),
                    forProvider=iamv1beta1.ForProvider(
                        role="roles/container.admin",
                        member=f"serviceAccount:{sa_email}",
                        # Set explicitly. The provider late-initializes `project`
                        # from the ProviderConfig for the Network, Subnetwork and
                        # ServiceAccount, but not for this resource: it goes to
                        # create with an empty project and the GCP call 404s on
                        # "Error retrieving IAM policy for project ''".
                        project=self.project,
                    ),
                ),
            ),
        )

    def compose_provider_configs(self) -> None:
        resource.update(
            self.rsp.desired.resources["provider-config-kubernetes"],
            k8spcv1alpha1.ProviderConfig(
                metadata=metav1.ObjectMeta(name=_kubeconfig_secret_name(self.xr)),
                spec=k8spcv1alpha1.Spec(
                    credentials=k8spcv1alpha1.Credentials(
                        source="Secret",
                        secretRef=k8spcv1alpha1.SecretRef(
                            name=_kubeconfig_secret_name(self.xr),
                            namespace=_namespace(self.xr.metadata),
                            key=_SECRET_KEY_KUBECONFIG,
                        ),
                    ),
                    identity=k8spcv1alpha1.Identity(
                        type=_IDENTITY_TYPE_GCP,
                        source="Secret",
                        secretRef=k8spcv1alpha1.SecretRef(
                            name=_sa_key_secret_name(self.xr),
                            namespace=_namespace(self.xr.metadata),
                            key=_SECRET_KEY_GCP_SA,
                        ),
                    ),
                ),
            ),
        )

        resource.update(
            self.rsp.desired.resources["provider-config-helm"],
            helmpcv1beta1.ProviderConfig(
                metadata=metav1.ObjectMeta(name=_kubeconfig_secret_name(self.xr)),
                spec=helmpcv1beta1.Spec(
                    credentials=helmpcv1beta1.Credentials(
                        source="Secret",
                        secretRef=helmpcv1beta1.SecretRef(
                            name=_kubeconfig_secret_name(self.xr),
                            namespace=_namespace(self.xr.metadata),
                            key=_SECRET_KEY_KUBECONFIG,
                        ),
                    ),
                    identity=helmpcv1beta1.Identity(
                        type=_IDENTITY_TYPE_GCP,
                        source="Secret",
                        secretRef=helmpcv1beta1.SecretRef(
                            name=_sa_key_secret_name(self.xr),
                            namespace=_namespace(self.xr.metadata),
                            key=_SECRET_KEY_GCP_SA,
                        ),
                    ),
                ),
            ),
        )

    def compose_storage_class(self) -> None:
        """Compose the Filestore RWX StorageClass on the workload cluster.
        Gated on the network name: Filestore CSI defaults to the `default` VPC
        → PVCs hang, so pin parameters.network to our VPC; the VPC name carries
        a provider-generated suffix, known only once the Network is observed.
        The Object is applied through the cluster's own provider-kubernetes
        ProviderConfig. StorageClass has no Ready condition, so use
        SuccessfulCreate (DeriveFromObject would hang)."""
        network_name = self._observed_network_name()
        if not network_name:
            return
        manifest = {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": {"name": _MANAGED_STORAGE_CLASS},
            "provisioner": "filestore.csi.storage.gke.io",
            "parameters": {"tier": "enterprise", "network": network_name},
            "volumeBindingMode": "Immediate",
            "allowVolumeExpansion": True,
        }
        resource.update(
            self.rsp.desired.resources["storage-class-rwx"],
            k8sobjv1alpha1.Object(
                metadata=metav1.ObjectMeta(namespace=_namespace(self.xr.metadata)),
                spec=k8sobjv1alpha1.Spec(
                    managementPolicies=_ORPHAN_MANAGEMENT,
                    providerConfigRef=k8sobjv1alpha1.ProviderConfigRef(
                        kind="ProviderConfig",
                        name=_kubeconfig_secret_name(self.xr),
                    ),
                    readiness=k8sobjv1alpha1.Readiness(policy="SuccessfulCreate"),
                    forProvider=k8sobjv1alpha1.ForProvider(manifest=manifest),
                ),
            ),
        )
        self.rsp.desired.resources["storage-class-rwx"].ready = fnv1.READY_TRUE

    def write_status(self, node_pools: list[v1alpha1.NodePoolModel]) -> None:
        status = v1alpha1.Status(
            nodePools=node_pools,
            secrets=[
                v1alpha1.Secret(
                    type=_SECRET_TYPE_KUBECONFIG,
                    name=_kubeconfig_secret_name(self.xr),
                    key=_SECRET_KEY_KUBECONFIG,
                ),
                v1alpha1.Secret(
                    type=_IDENTITY_TYPE_GCP,
                    name=_sa_key_secret_name(self.xr),
                    key=_SECRET_KEY_GCP_SA,
                ),
            ],
            # The RWX StorageClass Modelplane composes for ModelCache.
            # Published immediately so ModelCache can target it; the class may
            # still be materialising on the workload cluster.
            cache=v1alpha1.Cache(storageClassName=_MANAGED_STORAGE_CLASS),
        )
        resource.update_status(self.rsp.desired.composite, status)

    def _observed_network_name(self) -> str | None:
        """The composed VPC network's GCP name, from the observed Network MR's
        external-name annotation (set by the provider once the network exists).
        None on early reconciles before the network is created."""
        observed = self.req.observed.resources.get("network")
        if not observed:
            return None
        network = networkv1beta1.Network.model_validate(resource.struct_to_dict(observed.resource))
        if not network.metadata or not network.metadata.annotations:
            return None
        return network.metadata.annotations.get(_ANNOTATION_EXTERNAL_NAME) or None

    def mark_readiness(self) -> None:
        """Mark composed resources as ready based on their observed conditions."""
        managed_resources = [
            "network",
            "projectservice-filestore",
            "subnet",
            "cluster",
            "service-account",
            "service-account-key",
        ]
        if self._keep_injected_system_pool():
            managed_resources.append(f"nodepool-{_SYSTEM_POOL_NAME}")
        managed_resources += [f"nodepool-{pool.name}" for pool in self.xr.spec.nodePools]
        if self.observed_sa_email():
            managed_resources.append("iam-binding")

        for r in managed_resources:
            if resource.get_condition(self.req.observed.resources.get(r), "Ready").status == "True":
                self.rsp.desired.resources[r].ready = fnv1.READY_TRUE

        self.rsp.desired.resources["provider-config-kubernetes"].ready = fnv1.READY_TRUE
        self.rsp.desired.resources["provider-config-helm"].ready = fnv1.READY_TRUE

    def pool_resources(self, pool: v1alpha1.NodePool) -> list[str]:
        """The composed resources that build pool."""
        return [f"nodepool-{pool.name}"]

    def _failures(self, resources: list[str]) -> list[str]:
        """Each composed resource whose provider reports its last operation
        failed, as its name and the provider's error."""
        failures = []
        for r in resources:
            c = resource.get_condition(self.req.observed.resources.get(r), _CONDITION_LAST_ASYNC_OPERATION)
            if c.status == "False":
                failures.append(f"{r}: {c.message}")
        return failures

    def _unready(self, resources: list[str]) -> list[str]:
        """Each of resources that isn't composed and marked ready."""
        desired = self.rsp.desired.resources
        return [r for r in resources if r not in desired or desired[r].ready != fnv1.READY_TRUE]

    def _stage_pools(self) -> list[v1alpha1.NodePool]:
        """The node pools NodePoolsReady and status.nodePools report. A System
        pool runs the cluster's controllers and serving stack, so it's part of
        ClusterReady."""
        return [pool for pool in self.xr.spec.nodePools if pool.role != "System"]

    def node_pool_statuses(self) -> list[v1alpha1.NodePoolModel]:
        """The provisioning state of each node pool, from its resources."""
        statuses = []
        for pool in self._stage_pools():
            resources = self.pool_resources(pool)
            failures = self._failures(resources)
            if failures:
                statuses.append(
                    v1alpha1.NodePoolModel(name=pool.name, state=_POOL_STATE_FAILED, message=_first(failures))
                )
            elif not any(r in self.rsp.desired.resources for r in resources):
                statuses.append(v1alpha1.NodePoolModel(name=pool.name, state=_POOL_STATE_PENDING))
            elif self._unready(resources):
                statuses.append(v1alpha1.NodePoolModel(name=pool.name, state=_POOL_STATE_PROVISIONING))
            else:
                statuses.append(v1alpha1.NodePoolModel(name=pool.name, state=_POOL_STATE_READY))
        return statuses

    def derive_conditions(self, node_pools: list[v1alpha1.NodePoolModel]) -> None:
        """Derive ClusterReady from the readiness mark_readiness set, and
        NodePoolsReady from node_pools.

        NodePoolsReady waits on ClusterReady only while no pool is Ready, so on
        a running cluster the pools report their own state while the cluster
        or a new pool provisions. A failed pool is reported Failed even while
        the cluster is still provisioning.
        """
        in_pools = {r for pool in self._stage_pools() for r in self.pool_resources(pool)}
        cluster = sorted(r for r in self.rsp.desired.resources if r not in in_pools)
        failures = self._failures(cluster)
        unready = self._unready(cluster)
        if failures:
            cluster_ready = resource.Condition(
                typ=CONDITION_TYPE_CLUSTER_READY,
                status="False",
                reason=CONDITION_REASON_FAILED,
                message=_first(failures),
            )
        elif unready:
            cluster_ready = resource.Condition(
                typ=CONDITION_TYPE_CLUSTER_READY,
                status="False",
                reason=CONDITION_REASON_PROVISIONING,
                message=f"{len(cluster) - len(unready)} of {len(cluster)} resources ready",
            )
        else:
            cluster_ready = resource.Condition(
                typ=CONDITION_TYPE_CLUSTER_READY, status="True", reason=CONDITION_REASON_AVAILABLE
            )

        failed = [p.name for p in node_pools if p.state == _POOL_STATE_FAILED]
        ready = [p.name for p in node_pools if p.state == _POOL_STATE_READY]
        if failed:
            pools_ready = resource.Condition(
                typ=CONDITION_TYPE_NODE_POOLS_READY,
                status="False",
                reason=CONDITION_REASON_FAILED,
                message=f"{len(failed)} of {len(node_pools)} node pools failed: {', '.join(failed)}",
            )
        elif cluster_ready.status != "True" and not ready:
            pools_ready = resource.Condition(
                typ=CONDITION_TYPE_NODE_POOLS_READY,
                status="False",
                reason=CONDITION_REASON_PENDING,
                message=f"Waiting for {CONDITION_TYPE_CLUSTER_READY}",
            )
        elif len(ready) < len(node_pools):
            pools_ready = resource.Condition(
                typ=CONDITION_TYPE_NODE_POOLS_READY,
                status="False",
                reason=CONDITION_REASON_PROVISIONING,
                message=f"{len(ready)} of {len(node_pools)} node pools ready",
            )
        else:
            pools_ready = resource.Condition(
                typ=CONDITION_TYPE_NODE_POOLS_READY, status="True", reason=CONDITION_REASON_AVAILABLE
            )
        response.set_conditions(self.rsp, cluster_ready, pools_ready)

    def observed_sa_email(self) -> str | None:
        """Read the service account email from observed state."""
        observed_sa = self.req.observed.resources.get("service-account")
        if not observed_sa:
            return None
        sa = sav1beta1.ServiceAccount.model_validate(resource.struct_to_dict(observed_sa.resource))
        if not sa.status or not sa.status.atProvider:
            return None
        return sa.status.atProvider.email
