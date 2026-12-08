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

"""Compose an InferenceCluster.

This function orchestrates the internal XRs that make up an inference
cluster. It dispatches on the cluster source (GKE, EKS, etc., or
Existing) to determine how the cluster is obtained, then composes a
ServingStack on it.

Node pools reference a class that describes their hardware: Inference
pools an InferenceClass, System pools a SystemClass. For provisioned
clusters the class's provisioning block describes how to build the
pool (for an InferenceClass, a GPU pool when it names an accelerator,
a CPU pool when it doesn't); for BYO (Existing) clusters an
InferenceClass is a pure description of pools that already exist.
Either way, an InferenceClass's devices populate
status.schedulablePools so the scheduler can match models.

For provisioned clusters, a system node pool hosts control-plane
components (Envoy Gateway, Prometheus, etc.). A default one is
injected automatically unless the user declares their own pools with
role System, which pass through to the cloud cluster XR and replace
the injected default.

nodePools may be omitted entirely: the cluster then has no Inference
pools and serves no models of its own, but the system pool and serving
stack still come up, so it can host just the inference gateway.
"""

from typing import Final, Literal

import grpc
import pydantic
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.agent.poolobservation import v1alpha1 as pov1alpha1
from models.ai.modelplane.capacityreservation import v1alpha1 as crv1alpha1
from models.ai.modelplane.inferenceclass import v1alpha1 as iclv1alpha1
from models.ai.modelplane.inferencecluster import v1alpha1
from models.ai.modelplane.inferencegateway import v1alpha1 as igv1alpha1
from models.ai.modelplane.infrastructure.akscluster import v1alpha1 as aksv1alpha1
from models.ai.modelplane.infrastructure.civocluster import v1alpha1 as civov1alpha1
from models.ai.modelplane.infrastructure.coreweavecluster import v1alpha1 as coreweavev1alpha1
from models.ai.modelplane.infrastructure.ekscluster import v1alpha1 as eksv1alpha1
from models.ai.modelplane.infrastructure.gkecluster import v1alpha1 as gkev1alpha1
from models.ai.modelplane.infrastructure.nebiuscluster import v1alpha1 as nebiusv1alpha1
from models.ai.modelplane.infrastructure.servingstack import v1alpha1 as ssv1alpha1
from models.ai.modelplane.infrastructure.upcloudcluster import v1alpha1 as upcloudv1alpha1
from models.ai.modelplane.infrastructure.vultrcluster import v1alpha1 as vultrv1alpha1
from models.ai.modelplane.modelcache import v1alpha1 as mcv1alpha1
from models.ai.modelplane.systemclass import v1alpha1 as sclv1alpha1
from models.io.crossplane.apiextensions.managedresourceactivationpolicy import (
    v1alpha1 as mrapv1alpha1,
)
from models.io.crossplane.m.kubernetes.clusterproviderconfig import (
    v1alpha1 as k8scpcv1alpha1,
)
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1
from models.io.crossplane.protection.clusterusage import v1beta1 as clusterusagev1beta1
from models.io.crossplane.protection.usage import v1beta1 as usagev1beta1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

# Cluster source discriminator values from the XRD enum. The Literal
# mirrors ServingStack spec.cloud, so passing a wrong or unsupported
# cloud fails type checking; Final makes each constant a literal type.
Cloud = Literal["GKE", "EKS", "AKS", "Nebius", "Vultr", "Civo", "CoreWeave", "UpCloud", "Existing"]
CLUSTER_SOURCE_GKE: Final = "GKE"
CLUSTER_SOURCE_EKS: Final = "EKS"
CLUSTER_SOURCE_AKS: Final = "AKS"
CLUSTER_SOURCE_NEBIUS: Final = "Nebius"
CLUSTER_SOURCE_VULTR: Final = "Vultr"
CLUSTER_SOURCE_CIVO: Final = "Civo"
CLUSTER_SOURCE_COREWEAVE: Final = "CoreWeave"
CLUSTER_SOURCE_UPCLOUD: Final = "UpCloud"
CLUSTER_SOURCE_EXISTING: Final = "Existing"

# Composed resource key of the cloud cluster XR for each source Modelplane provisions.
_CLUSTER_RESOURCE_KEYS: Final[dict[str, str]] = {
    CLUSTER_SOURCE_GKE: "gke-cluster",
    CLUSTER_SOURCE_EKS: "eks-cluster",
    CLUSTER_SOURCE_AKS: "aks-cluster",
    CLUSTER_SOURCE_NEBIUS: "nebius-cluster",
    CLUSTER_SOURCE_VULTR: "vultr-cluster",
    CLUSTER_SOURCE_CIVO: "civo-cluster",
    CLUSTER_SOURCE_COREWEAVE: "coreweave-cluster",
    CLUSTER_SOURCE_UPCLOUD: "upcloud-cluster",
}

# Conditions reporting which provisioning stage the cluster is in: Accepted,
# then ClusterReady and NodePoolsReady, relayed from the cloud cluster XR, then
# ServingStackReady. A stage is Pending on an earlier one only until it's
# composed. After that it reports its own state, so a running cluster's
# ServingStackReady stays True while a new node pool provisions.
CONDITION_TYPE_ACCEPTED = "Accepted"
CONDITION_TYPE_CLUSTER_READY = "ClusterReady"
CONDITION_TYPE_NODE_POOLS_READY = "NodePoolsReady"
CONDITION_TYPE_SERVING_STACK_READY = "ServingStackReady"

CONDITION_REASON_AVAILABLE = "Available"
CONDITION_REASON_PENDING = "Pending"
CONDITION_REASON_PROVISIONING = "Provisioning"
CONDITION_REASON_EXISTING = "Existing"
CONDITION_REASON_WAITING_FOR_CLASSES = "WaitingForClasses"
CONDITION_REASON_WAITING_FOR_RESERVATIONS = "WaitingForReservations"
CONDITION_REASON_INVALID_NODE_POOL = "InvalidNodePool"
CONDITION_REASON_UNSUPPORTED_DEVICES = "UnsupportedDevices"

# status.nodePools[].state of a pool the cloud cluster XR doesn't report.
_POOL_STATE_PENDING = "Pending"

# The DRA drivers each cloud supports. A hand-kept mirror of
# supported_drivers() in compose-serving-stack's stacks package -
# functions are self-contained by design - which the
# supported-drivers-mirror flake check holds in sync. EKS's dra.net
# arrives outside the serving stack (compose_eks_cluster installs the
# EFA DRA driver when a pool asks for the fabric). Existing has no entry
# because it never gates: a claimed driver beyond the stack's own
# installs nothing and is never rejected - the rule, and why, is stated
# on the stacks package's join() in compose-serving-stack.
_SUPPORTED_DRA_DRIVERS: dict[Cloud, frozenset[str]] = {
    CLUSTER_SOURCE_GKE: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_EKS: frozenset({"gpu.nvidia.com", "dra.cpu", "dra.net"}),
    CLUSTER_SOURCE_AKS: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_NEBIUS: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_VULTR: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_CIVO: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_COREWEAVE: frozenset({"gpu.nvidia.com", "dra.cpu"}),
    CLUSTER_SOURCE_UPCLOUD: frozenset({"gpu.nvidia.com", "dra.cpu"}),
}

# InferenceClass device claim values. An unset claim means DRA.
_CLAIM_DRA = "DRA"

# Composed resource key for the backend XR.
BACKEND_RESOURCE_KEY = "serving-stack"

# Composed resource key for the ClusterProviderConfig that reaches the cluster.
CLUSTER_PROVIDER_CONFIG_RESOURCE_KEY = "cluster-provider-config-kubernetes"

# Composed resource key for the ClusterUsage that blocks the InferenceCluster's
# deletion while anything composes objects onto it.
#
# NOTE(negz): The key predates the guard covering more than ModelReplicas.
# Crossplane deletes a composed resource whose key disappears before it applies
# the one that replaces it, so renaming the key would drop the guard for a
# moment on upgrade.
_DELETION_GUARD_RESOURCE_KEY = "usage-replicas"

# Label stamped on ModelReplicas by compose-model-deployment, and on ModelRoutes
# by compose-model-service, carrying the name of the InferenceCluster the object
# is scheduled to. This function selects both by it to hold the deletion guard
# and to find the namespaces whose mirror it must compose on the cluster. Kept
# in sync with those functions' _LABEL_CLUSTER.
_LABEL_CLUSTER = "modelplane.ai/cluster"

# A namespaced resource in control-plane namespace `ml-team` composes its objects
# into child_name("mp", "ml-team") on the cluster, e.g. `mp-ml-team-1a2b3`, so a
# name need only be unique within a team. The hash keeps a long team namespace
# within Kubernetes' 63 character limit, and the prefix keeps a team namespace
# named `default` or `kube-system` off the cluster's own. provider-kubernetes
# won't create that namespace, so this function does, one per team that has a
# ModelReplica, ModelRoute or ModelCache on the cluster. The name and label are a
# cross-function contract with compose-model-replica, compose-model-route and
# compose-model-cache, whose objects land there, and with both gateways'
# listeners, which select routes by the label.
_NS_PREFIX = "mp"
_NS_LABEL = "modelplane.ai/namespace"

# Secret type that couples compose-gke-cluster (writer) to this function
# (reader). Every other secret type is a provider identity type, passed through
# to the ProviderConfigs unchanged.
_SECRET_TYPE_KUBECONFIG = "Kubeconfig"

# The modelplane-system namespace. Used for the ServingStack XR,
# ClusterProviderConfig secretRefs, and status.namespace.
_NAMESPACE_SYSTEM = "modelplane-system"

# The cluster agent, which the serving stack installs, reports a pool's nodes
# and free devices in the status of a PoolObservation. It reports its Healthy
# condition Unknown, with this reason, when it can't observe the pool.
_AGENT_CONDITION_HEALTHY = "Healthy"
_AGENT_REASON_OBSERVATION_FAILED = "ObservationFailed"

# provider-kubernetes stops receiving watch events once the token in a
# cluster's kubeconfig expires, which on EKS is after 15 minutes. A watched
# PoolObservation then only reaches this XR when it's polled, every 10 minutes
# by default, so it's polled more often.
# TODO(negz): Remove once provider-kubernetes fixes this.
# https://github.com/crossplane-contrib/provider-kubernetes/issues/598
_ANNOTATION_POLL_INTERVAL = "crossplane.io/poll-interval"
_POOL_OBSERVATION_POLL_INTERVAL = "30s"

# Accelerator type naming an NVIDIA H100 in an InferenceClass. On Civo,
# a pool of single-H100 nodes needs the serving stack to load that
# pool's GPU driver with NVLink disabled (see civo_nvlink_disabled_pools).
_ACCELERATOR_H100 = "nvidia-h100"

# Identity type for GCP service account credentials.
_IDENTITY_TYPE_GCP = "GoogleApplicationCredentials"

# Identity type for Nebius service account credentials.
_IDENTITY_TYPE_NEBIUS = "NebiusServiceAccountCredentials"

# The managed resource kinds each cloud's cluster XR composes, and so the
# ManagedResourceDefinitions its activation policy activates. Only this
# cluster-scoped XR can compose the (cluster-scoped) policy; the namespaced
# cluster XRs it composes cannot. Keep each list in sync with the resources
# compose-<cloud>-cluster composes - a kind composed but missing here never
# gets a CRD, and composing it fails the whole reconcile. provider-helm and
# provider-kubernetes are omitted: the Configuration's own policy keeps those
# active for every control plane.
_ACTIVATE_AWS = (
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
)
_ACTIVATE_GCP = (
    "projectiammembers.cloudplatform.gcp.m.upbound.io",
    "projectservices.cloudplatform.gcp.m.upbound.io",
    "serviceaccounts.cloudplatform.gcp.m.upbound.io",
    "serviceaccountkeys.cloudplatform.gcp.m.upbound.io",
    "networks.compute.gcp.m.upbound.io",
    "subnetworks.compute.gcp.m.upbound.io",
    "clusters.container.gcp.m.upbound.io",
    "nodepools.container.gcp.m.upbound.io",
)
_ACTIVATE_AZURE = (
    "kubernetesclusters.containerservice.azure.m.upbound.io",
    "kubernetesclusternodepools.containerservice.azure.m.upbound.io",
    "subnets.network.azure.m.upbound.io",
    "virtualnetworks.network.azure.m.upbound.io",
    "resourcegroups.azure.m.upbound.io",
)
_ACTIVATE_NEBIUS = (
    "filesystems.compute.nebius.m.upbound.io",
    "gpuclusters.compute.nebius.m.upbound.io",
    "clusters.mk8s.nebius.m.upbound.io",
    "nodegroups.mk8s.nebius.m.upbound.io",
    "networks.vpc.nebius.m.upbound.io",
    "subnets.vpc.nebius.m.upbound.io",
)
_ACTIVATE_VULTR = (
    "kubernetes.vke.vultr.m.upbound.io",
    "kubernetesnodepools.vke.vultr.m.upbound.io",
)
_ACTIVATE_CIVO = (
    "clusters.kubernetes.civo.m.upbound.io",
    "nodepools.kubernetes.civo.m.upbound.io",
    "networks.vpc.civo.m.upbound.io",
    "firewalls.vpc.civo.m.upbound.io",
)
_ACTIVATE_COREWEAVE = (
    "clusters.cks.coreweave.m.upbound.io",
    "vpcs.networking.coreweave.m.upbound.io",
)
_ACTIVATE_UPCLOUD = (
    "kubernetesclusters.uks.m.upcloud.com",
    "kubernetesnodegroups.uks.m.upcloud.com",
    "networks.network.m.upcloud.com",
)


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


def _pending(typ: str, *, after: str) -> resource.Condition:
    """Condition typ False and Pending, waiting on the earlier stage after."""
    return resource.Condition(typ=typ, status="False", reason=CONDITION_REASON_PENDING, message=f"Waiting for {after}")


def _relay(observed: fnv1.Resource | None, typ: str, *, after: resource.Condition) -> resource.Condition:
    """The cloud cluster XR's condition of type typ, including an Unknown one
    Crossplane sets when the cloud cluster XR's function fails.

    A condition the cloud cluster XR doesn't report yet is Pending while the
    stage before it, after, isn't True, and Provisioning once it is.
    """
    c = resource.get_condition(observed, typ)
    if c.reason is not None:
        return resource.Condition(typ=typ, status=c.status, reason=c.reason, message=c.message)
    if after.status != "True":
        return _pending(typ, after=after.typ)
    return resource.Condition(typ=typ, status="False", reason=CONDITION_REASON_PROVISIONING)


def _system_pool_size(pool: v1alpha1.NodePool) -> int:
    """A System pool's node count, floored by minNodeCount.

    The floor applies to autoscaled and fixed pools alike: EKS and AKS
    reject a pool seeded below its autoscaling floor."""
    return max(pool.nodeCount or 1, pool.minNodeCount or 0)


def _gateway_hostname(cluster_name: str) -> str:
    """The internal name an InferenceGateway addresses this cluster's gateway by.

    Modelplane derives and resolves this itself, so a platform publishes no DNS
    per cluster: compose-inference-gateway composes a Service of this name on
    each InferenceGateway's cluster, pointing at this cluster's gateway address.
    The name doubles as the SNI an InferenceGateway sends and the SAN on this
    cluster
    gateway's serving certificate, so it is stable and identical from every
    cluster.

    The first label is the Service's name, which must be a DNS-1035 label:
    lowercase alphanumeric and '-', starting with a letter. A cluster name is a
    DNS-1123 subdomain, so it may contain dots or start with a digit; the
    "gateway" literal keeps the label starting with a letter. child_name hashes
    the raw cluster name, so two clusters whose names differ only in '.' versus
    '-' still get distinct labels; the dots are replaced afterwards, in the
    result rather than the input, so the sanitising can't collapse that
    distinction. NOTE(negz): assumes the cluster's DNS domain is the default
    cluster.local.
    """
    label = resource.child_name("gateway", cluster_name).replace(".", "-")
    return f"{label}.{_NAMESPACE_SYSTEM}.svc.cluster.local"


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
        self.xr = v1alpha1.InferenceCluster(**resource.struct_to_dict(req.observed.composite.resource))
        # Resolved InferenceClasses, keyed by class name. Populated by
        # resolve_classes().
        self.classes: dict[str, iclv1alpha1.InferenceClass] = {}
        # Resolved SystemClasses, keyed by class name. Populated by
        # resolve_classes().
        self.system_classes: dict[str, sclv1alpha1.SystemClass] = {}
        # Resolved CapacityReservations, keyed by reservation name. Populated by
        # resolve_reservations().
        self.reservations: dict[str, crv1alpha1.CapacityReservation] = {}
        # Client CA per InferenceGateway, keyed by gateway name.
        self.gateway_cas: dict[str, str] = {}

    def compose(self) -> None:  # noqa: PLR0912 - one branch per cluster source
        # Crossplane discards a function's desired resources on any reconcile
        # that still has unfulfilled required resources, and re-invokes it once
        # they resolve. So every resource this function reads is required here,
        # up front, before any desired state is composed: that keeps them all on
        # the first invocation for Crossplane to resolve in one pass, rather than
        # a later require costing another round-trip on which this run's desired
        # state is thrown away.
        self.require_inputs()

        # The deletion guard, namespaces, and gateway CAs all run before any
        # early return: none depends on the cluster's source. Gating the guard
        # behind it would drop its ClusterUsage on a reconcile that returns
        # early without failing, and let the cluster be deleted while something
        # still uses it.
        self.compose_deletion_guard()
        self.compose_namespaces()
        self.resolve_gateway_cas()

        cluster = self.xr.spec.cluster
        if not cluster:
            response.warning(self.rsp, "spec.cluster is required")
            return

        if not self.resolve_classes() or not self.resolve_reservations():
            return

        self.compose_input_usages()

        source = cluster.source
        if not self.check_devices_supported(source):
            return

        if source == CLUSTER_SOURCE_GKE:
            self.compose_gke(cluster.gke)
        elif source == CLUSTER_SOURCE_EKS:
            self.compose_eks(cluster.eks)
        elif source == CLUSTER_SOURCE_AKS:
            self.compose_aks(cluster.aks)
        elif source == CLUSTER_SOURCE_NEBIUS:
            self.compose_nebius(cluster.nebius)
        elif source == CLUSTER_SOURCE_VULTR:
            self.compose_vultr(cluster.vultr)
        elif source == CLUSTER_SOURCE_CIVO:
            self.compose_civo(cluster.civo)
        elif source == CLUSTER_SOURCE_COREWEAVE:
            self.compose_coreweave(cluster.coreweave)
        elif source == CLUSTER_SOURCE_UPCLOUD:
            self.compose_upcloud(cluster.upcloud)
        elif source == CLUSTER_SOURCE_EXISTING:
            self.compose_existing(cluster.existing)
        else:
            response.warning(self.rsp, f"unsupported cluster source: {source}")
            return

        self.compose_pool_observations()

    def compose_activation(self, kinds: tuple[str, ...]) -> None:
        """Activate the cloud managed resource kinds the cluster XR composes.

        The policy is cluster scoped, so only this cluster-scoped XR can compose
        it; the namespaced cluster XR it composes cannot. _activation_ready then
        gates the cluster XR on the policy taking effect, so its managed
        resources aren't composed before the API server knows their kinds.
        """
        resource.update(
            self.rsp.desired.resources["activation"],
            mrapv1alpha1.ManagedResourceActivationPolicy(
                spec=mrapv1alpha1.Spec(activate=list(kinds)),
            ),
        )

    def _activation_ready(self, kinds: tuple[str, ...]) -> bool:
        """Whether the policy this function composed has activated every kind.

        Read from the policy's own status.activated (the definitions it has set
        Active), so no ManagedResourceDefinition (each of which carries a full
        CRD schema) has to be pulled into the request. The policy reports
        Healthy even when it matched no definitions, e.g. while a provider is
        still installing, so this checks the kinds are present rather than
        trusting Healthy.

        TODO(negz): gate on an Established condition instead once the policy
        reports one (crossplane/crossplane#7822). status.activated means the
        policy set these definitions Active, not that their CRDs exist, so a
        managed resource composed in the window before a CRD is served can
        still fail its apply until the next reconcile.
        """
        activation = self.req.observed.resources.get("activation")
        if activation is None:
            return False
        status = resource.struct_to_dict(activation.resource).get("status") or {}
        activated = status.get("activated") or []
        return all(kind in activated for kind in kinds)

    def require_inputs(self) -> None:
        """Require every resource this function reads. See compose() for why up front.

        The ModelReplicas and ModelRoutes scheduled to this cluster (by
        _LABEL_CLUSTER), and the ModelCaches staging onto it, drive the deletion
        guard and the mirrored namespaces; the InferenceGateways carry the
        client CAs the cluster gateway must accept, and those running here also
        drive the guard; and the InferenceClasses, SystemClasses and
        CapacityReservations back the node pools.
        """
        name = _name(self.xr.metadata)
        for kind, key in (("ModelReplica", "model-replicas"), ("ModelRoute", "model-routes")):
            response.require_resources(
                self.rsp,
                name=key,
                api_version="modelplane.ai/v1alpha1",
                kind=kind,
                match_labels={_LABEL_CLUSTER: name},
            )
        # ModelCaches can't be label-selected to a cluster (one cache fans out to
        # many), so require them all and filter by status.clusters[] in
        # caches_on_cluster. A ModelCacheHydration, one per cluster and
        # _LABEL_CLUSTER-selectable like the replicas and routes, is the eventual
        # replacement.
        response.require_resources(
            self.rsp,
            name="model-caches",
            api_version="modelplane.ai/v1alpha1",
            kind="ModelCache",
        )
        response.require_resources(
            self.rsp,
            name="gateways",
            api_version="modelplane.ai/v1alpha1",
            kind="InferenceGateway",
        )
        for class_name in sorted({p.className for p in (self.xr.spec.nodePools or []) if p.role != "System"}):
            response.require_resources(
                self.rsp,
                name=f"class-{class_name}",
                api_version="modelplane.ai/v1alpha1",
                kind="InferenceClass",
                match_name=class_name,
            )
        for class_name in sorted({p.className for p in (self.xr.spec.nodePools or []) if p.role == "System"}):
            response.require_resources(
                self.rsp,
                name=f"system-class-{class_name}",
                api_version="modelplane.ai/v1alpha1",
                kind="SystemClass",
                match_name=class_name,
            )
        for reservation_name in sorted(
            {p.reservationRef.name for p in (self.xr.spec.nodePools or []) if p.reservationRef}
        ):
            response.require_resources(
                self.rsp,
                name=f"reservation-{reservation_name}",
                api_version="modelplane.ai/v1alpha1",
                kind="CapacityReservation",
                match_name=reservation_name,
            )

    def compose_deletion_guard(self) -> None:
        """Block deletion of the InferenceCluster while anything composes onto it.

        ModelReplicas, ModelRoutes, ModelCaches and InferenceGateways all compose
        provider-kubernetes Objects onto the cluster through its
        ClusterProviderConfig. Deleting the InferenceCluster out from under any
        of them strands those Objects: they lose the ClusterProviderConfig (and
        the cluster) they need to finalize, and they wedge until their
        finalizers are removed by hand.

        Most of them are namespaced and the InferenceCluster is cluster scoped,
        so a Usage can't reference the cluster from them: a namespaced Usage's
        `by` can't reach a namespaced resource from the cluster's scope, and a
        ClusterUsage's `by` can't reach a namespaced resource at all. So instead
        of protecting the cluster *by* its users, this protects it with a
        ClusterUsage that has no `by` at all. A reason-only Usage blocks
        deletion of its `of` resource until the Usage itself is gone.

        The guard is composed while any user is observed (required in
        require_inputs): a ModelReplica or ModelRoute labelled for this cluster,
        a ModelCache staging onto it, or an InferenceGateway running on it. When
        the last goes the function stops composing it; if a delete was already
        attempted, replayDeletion re-issues it once the ClusterUsage is gone.
        """
        name = _name(self.xr.metadata)
        gateways = [
            igv1alpha1.InferenceGateway.model_validate(g) for g in request.get_required_resources(self.req, "gateways")
        ]
        in_use = {
            "ModelReplicas": bool(request.get_required_resources(self.req, "model-replicas")),
            "ModelRoutes": bool(request.get_required_resources(self.req, "model-routes")),
            "ModelCaches": bool(self.caches_on_cluster()),
            "InferenceGateways": any(gw.spec.clusterName == name for gw in gateways),
        }
        users = [kind for kind, used in in_use.items() if used]
        if not users:
            return
        # Names the kinds in use, so whoever's delete is refused knows what to
        # delete first.
        reason = f"{users[0]} use this InferenceCluster"
        if len(users) > 1:
            reason = f"{', '.join(users[:-1])} and {users[-1]} use this InferenceCluster"

        resource.update(
            self.rsp.desired.resources[_DELETION_GUARD_RESOURCE_KEY],
            clusterusagev1beta1.ClusterUsage(
                spec=clusterusagev1beta1.Spec(
                    of=clusterusagev1beta1.Of(
                        apiVersion="modelplane.ai/v1alpha1",
                        kind="InferenceCluster",
                        resourceRef=clusterusagev1beta1.ResourceRef(name=name),
                    ),
                    reason=reason,
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources[_DELETION_GUARD_RESOURCE_KEY].ready = fnv1.READY_TRUE

    def compose_input_usages(self) -> None:
        """Block deletion of the InferenceClasses, SystemClasses and
        CapacityReservations the node pools reference.

        The function fails every reconcile while one of them is missing, so
        deleting one in use would stop this cluster reconciling until it's
        recreated. Each ClusterUsage blocks that delete while this cluster
        references the class or reservation. Once it doesn't, the function stops
        composing the ClusterUsage, and replayDeletion re-issues a delete that
        was already attempted.

        The ClusterUsages give a reason rather than naming this cluster as
        their `by`. Crossplane keeps a Usage with a `by` until the `by` is gone,
        and a foreground delete of this cluster waits for its composed
        ClusterUsages, so neither would ever finish.
        """
        name = _name(self.xr.metadata)
        inputs = (
            [("InferenceClass", c) for c in self.classes]
            + [("SystemClass", s) for s in self.system_classes]
            + [("CapacityReservation", r) for r in self.reservations]
        )
        for kind, ref in inputs:
            key = f"usage-{kind.lower()}-{ref}"
            resource.update(
                self.rsp.desired.resources[key],
                clusterusagev1beta1.ClusterUsage(
                    spec=clusterusagev1beta1.Spec(
                        of=clusterusagev1beta1.Of(
                            apiVersion="modelplane.ai/v1alpha1",
                            kind=kind,
                            resourceRef=clusterusagev1beta1.ResourceRef(name=ref),
                        ),
                        reason=f"InferenceCluster {name} uses this {kind}",
                        replayDeletion=True,
                    ),
                ),
            )
            self.rsp.desired.resources[key].ready = fnv1.READY_TRUE

    def caches_on_cluster(self) -> list[mcv1alpha1.ModelCache]:
        """The ModelCaches staging onto this cluster.

        Caches carry no cluster label, since one fans out to many clusters, so
        this filters the fleet-wide list to those whose status.clusters[] names
        this cluster.
        """
        name = _name(self.xr.metadata)
        staged = []
        for c in request.get_required_resources(self.req, "model-caches"):
            cache = mcv1alpha1.ModelCache.model_validate(c)
            if cache.status and cache.status.clusters and any(sc.name == name for sc in cache.status.clusters):
                staged.append(cache)
        return staged

    def compose_namespaces(self) -> None:
        """Compose the mirrored namespace each team's objects land in on the cluster.

        A ModelReplica, ModelRoute or ModelCache in control-plane namespace
        `ml-team` composes its objects into `mp-ml-team-<hash>` here, but
        provider-kubernetes won't create that namespace, so this does, one per team
        with any of the three on the cluster.

        The namespace is composed no-Delete so a team's namespace outlives the
        removal of any one of its objects. It's marked ready unconditionally: a
        namespace appearing for a newly-scheduled team must not flap the whole
        cluster's readiness, and a real failure to create it surfaces on the
        object whose own objects can't land.
        """
        name = _name(self.xr.metadata)
        # Replicas and routes are label-selected to this cluster, so every one
        # returned counts.
        namespaces = {
            _namespace(metav1.ObjectMeta.model_validate(o["metadata"]))
            for key in ("model-replicas", "model-routes")
            for o in request.get_required_resources(self.req, key)
        }
        namespaces |= {_namespace(c.metadata) for c in self.caches_on_cluster()}

        pc = resource.child_name(name, "cluster-kubeconfig")
        for ns in sorted(namespaces):
            obj = k8sobjv1alpha1.Object(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=k8sobjv1alpha1.Spec(
                    providerConfigRef=k8sobjv1alpha1.ProviderConfigRef(
                        kind="ClusterProviderConfig",
                        name=pc,
                    ),
                    readiness=k8sobjv1alpha1.Readiness(policy="SuccessfulCreate"),
                    forProvider=k8sobjv1alpha1.ForProvider(
                        manifest={
                            "apiVersion": "v1",
                            "kind": "Namespace",
                            "metadata": {"name": resource.child_name(_NS_PREFIX, ns), "labels": {_NS_LABEL: ns}},
                        }
                    ),
                ),
            )
            obj.spec.managementPolicies = ["Observe", "Create", "Update"]
            key = f"namespace-{ns}"
            resource.update(self.rsp.desired.resources[key], obj)
            self.rsp.desired.resources[key].ready = fnv1.READY_TRUE

    def compose_pool_observations(self) -> None:
        """Compose a PoolObservation on the cluster for each of its pools.

        The cluster agent reports each pool's nodes and free devices in the
        status of its PoolObservation, which schedulable_pools publishes. The
        agent and the PoolObservation CRD arrive with the serving stack, so
        they're first composed once the stack is ready, and kept after.

        provider-kubernetes watches each one, and polls it often in case the
        watch has stopped (see _POOL_OBSERVATION_POLL_INTERVAL), so the agent's
        reports reach this XR soon after they change. Each is
        marked ready unconditionally: the scheduler falls back to whole-node
        accounting for a pool it has no observation of, so a missing one mustn't
        hold up the cluster.

        Each is composed no-Delete. Nothing holds the cluster until they're
        gone, so deleting one could race the cluster's own deletion and never
        finish. A PoolObservation left on a cluster, or for a pool that's since
        been removed, has no effect on scheduling.
        """
        backend_ready = (
            resource.get_condition(self.req.observed.resources.get(BACKEND_RESOURCE_KEY), "Ready").status == "True"
        )
        pc = resource.child_name(_name(self.xr.metadata), "cluster-kubeconfig")
        for pool in self.xr.spec.nodePools or []:
            # System pools host no models, so nothing schedules against them
            # and nothing reads an observation of one.
            if pool.role == "System":
                continue
            key = f"pool-observation-{pool.name}"
            if not (backend_ready or key in self.req.observed.resources):
                continue
            obj = k8sobjv1alpha1.Object(
                metadata=metav1.ObjectMeta(
                    namespace=_NAMESPACE_SYSTEM,
                    annotations={_ANNOTATION_POLL_INTERVAL: _POOL_OBSERVATION_POLL_INTERVAL},
                ),
                spec=k8sobjv1alpha1.Spec(
                    providerConfigRef=k8sobjv1alpha1.ProviderConfigRef(kind="ClusterProviderConfig", name=pc),
                    readiness=k8sobjv1alpha1.Readiness(policy="SuccessfulCreate"),
                    watch=True,
                    forProvider=k8sobjv1alpha1.ForProvider(
                        manifest=pov1alpha1.PoolObservation(
                            apiVersion="agent.modelplane.ai/v1alpha1",
                            kind="PoolObservation",
                            metadata=metav1.ObjectMeta(name=pool.name),
                            spec=pov1alpha1.Spec(poolName=pool.name),
                        ).model_dump(exclude_unset=True),
                    ),
                ),
            )
            obj.spec.managementPolicies = ["Observe", "Create", "Update"]
            resource.update(self.rsp.desired.resources[key], obj)
            self.rsp.desired.resources[key].ready = fnv1.READY_TRUE

    def observed_pool(self, pool_name: str) -> pov1alpha1.Status | None:
        """The status of a pool's PoolObservation, or None until the agent has observed it.

        The agent reports its conditions Unknown, and no nodes or devices, when
        it can't observe a pool. That's no observation at all, rather than an
        observation of an empty pool. So is a status that doesn't match the
        agent's schema, which an agent other than the version Modelplane
        installs could report. Raising would fail the whole cluster.
        """
        observed = self.req.observed.resources.get(f"pool-observation-{pool_name}")
        if not observed:
            return None
        try:
            obj = k8sobjv1alpha1.Object.model_validate(resource.struct_to_dict(observed.resource))
            if not obj.status or not obj.status.atProvider or not obj.status.atProvider.manifest:
                return None
            po = pov1alpha1.PoolObservation.model_validate(obj.status.atProvider.manifest)
        except pydantic.ValidationError as err:
            response.warning(
                self.rsp,
                f"Ignoring the cluster agent's observation of pool {pool_name}: it does not match the agent's "
                f"schema ({err.error_count()} problems), so the pool is counted in whole nodes.",
            )
            return None
        if po.status is None:
            return None
        healthy = next((c for c in po.status.conditions or [] if c.type == _AGENT_CONDITION_HEALTHY), None)
        if healthy is None or healthy.reason == _AGENT_REASON_OBSERVATION_FAILED:
            return None
        return po.status

    def resolve_gateway_cas(self) -> None:
        """Collect the client CA of every InferenceGateway in the fleet.

        Any gateway may forward to this cluster, and each signs its client
        certificate with a CA of its own, so the cluster gateway has to accept
        all of them. Read here rather than on the ServingStack because a
        ServingStack knows only its own cluster, and this is fleet-wide state.

        A gateway that hasn't published a CA yet is skipped. Its cluster's
        cert-manager may still be installing, and refusing traffic from every
        gateway because one isn't ready would be worse than accepting the rest.
        """
        for g in request.get_required_resources(self.req, "gateways"):
            gw = igv1alpha1.InferenceGateway.model_validate(g)
            if gw.status and gw.status.clientCACertificate:
                self.gateway_cas[_name(gw.metadata)] = gw.status.clientCACertificate

    def resolve_classes(self) -> bool:
        """Declare and fetch every class referenced by
        spec.nodePools[].className (required in require_inputs): an
        InferenceClass per Inference pool, a SystemClass per System pool.
        Returns False, having failed the reconcile, if any is missing."""
        class_names = sorted({p.className for p in (self.xr.spec.nodePools or []) if p.role != "System"})
        system_class_names = sorted({p.className for p in (self.xr.spec.nodePools or []) if p.role == "System"})

        missing: list[str] = []
        for name in class_names:
            # Crossplane only fetches a required resource after the function
            # asks for it, and won't fetch at all if the result is fatal. An
            # absent key means Crossplane hasn't fetched it yet, so wait for it.
            if f"class-{name}" not in self.req.required_resources:
                return False
            d = request.get_required_resource(self.req, f"class-{name}")
            if d is None:
                missing.append(name)
                continue
            self.classes[name] = iclv1alpha1.InferenceClass.model_validate(d)

        if missing:
            self.fail(CONDITION_REASON_WAITING_FOR_CLASSES, f"Waiting for InferenceClasses: {', '.join(missing)}")
            return False

        missing = []
        for name in system_class_names:
            if f"system-class-{name}" not in self.req.required_resources:
                return False
            d = request.get_required_resource(self.req, f"system-class-{name}")
            if d is None:
                missing.append(name)
                continue
            self.system_classes[name] = sclv1alpha1.SystemClass.model_validate(d)

        if missing:
            self.fail(CONDITION_REASON_WAITING_FOR_CLASSES, f"Waiting for SystemClasses: {', '.join(missing)}")
            return False

        return True

    def resolve_reservations(self) -> bool:
        """Fetch every CapacityReservation referenced by
        spec.nodePools[].reservationRef (required in require_inputs). Returns
        False, having failed the reconcile, if any is missing."""
        names = sorted({p.reservationRef.name for p in (self.xr.spec.nodePools or []) if p.reservationRef})

        missing: list[str] = []
        for name in names:
            # Wait for Crossplane to fetch it. See resolve_classes.
            if f"reservation-{name}" not in self.req.required_resources:
                return False
            d = request.get_required_resource(self.req, f"reservation-{name}")
            if d is None:
                missing.append(name)
                continue
            self.reservations[name] = crv1alpha1.CapacityReservation.model_validate(d)

        if missing:
            self.fail(
                CONDITION_REASON_WAITING_FOR_RESERVATIONS, f"Waiting for CapacityReservations: {', '.join(missing)}"
            )
            return False

        return True

    def dra_drivers(self) -> list[str]:
        """DRA driver names claimed across the referenced classes' devices.

        Collected verbatim onto ServingStack spec.draDrivers, which filters
        the cloud's tagged components to the device stacks the cluster's
        classes actually claim. Only claim: DRA devices count: a Synthetic
        device is described for scheduling and never claimed, and its driver
        is only the attribute domain its CEL selectors read, not an
        installable stack. Sorted, so the ServingStack spec is stable across
        reconciles.
        """
        drivers: set[str] = set()
        for cls in self.classes.values():
            for device in cls.spec.devices:
                if (device.claim or _CLAIM_DRA) == _CLAIM_DRA:
                    drivers.add(device.driver)
        return sorted(drivers)

    def check_devices_supported(self, source: Cloud) -> bool:
        """Gate on a class claiming a driver the cloud's stack can't serve.

        Checked here, before any cluster or ServingStack is composed, because
        the cluster would provision devices nothing can drive. A typo'd or
        not-yet-supported driver lands here too; unknown and unsupported are
        the same failure. Existing never gates (see _SUPPORTED_DRA_DRIVERS).
        Gating is a fatal result, so a cluster already running when a class
        turns unsupported holds its existing resources. Every offending class
        is named, so fixing one doesn't just surface the next.
        """
        if source == CLUSTER_SOURCE_EXISTING:
            return True
        supported = _SUPPORTED_DRA_DRIVERS[source]
        offending = []
        for name in sorted(self.classes):
            claimed = {d.driver for d in self.classes[name].spec.devices if (d.claim or _CLAIM_DRA) == _CLAIM_DRA}
            unsupported = claimed - supported
            if unsupported:
                offending.append(f"class {name} claims {', '.join(sorted(unsupported))}")
        if not offending:
            return True
        msg = f"{'; '.join(offending)}; {source} clusters support {', '.join(sorted(supported))}"
        # A fatal result, not a bare return: everything after this gate
        # composes the cluster, so returning an empty desired state would
        # have Crossplane garbage-collect a running cluster - the cloud
        # cluster XR, ServingStack and Usages - the moment a shared class
        # starts claiming an unsupported driver.
        self.fail(CONDITION_REASON_UNSUPPORTED_DEVICES, msg)
        return False

    def fail(self, reason: str, msg: str) -> None:
        """Stop composing the cluster, reporting why on its Accepted condition.

        The result is fatal, so Crossplane applies none of this reconcile's
        desired state. Its caller returns before composing the cluster XR, and
        Crossplane would otherwise delete an existing cluster XR that's missing
        from desired state, for example because someone deleted an
        InferenceClass or edited a node pool.

        Stages that are already composed keep reporting their own state, so a
        running cluster's ServingStackReady stays True while Accepted is False.
        """
        accepted = resource.Condition(typ=CONDITION_TYPE_ACCEPTED, status="False", reason=reason, message=msg)
        source = self.xr.spec.cluster.source if self.xr.spec.cluster else CLUSTER_SOURCE_EXISTING
        response.set_conditions(
            self.rsp,
            accepted,
            *self.stage_conditions(accepted, cluster=_CLUSTER_RESOURCE_KEYS.get(source)),
        )
        response.fatal(self.rsp, msg)

    def compose_gke(self, gke: v1alpha1.Gke | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        GKE cluster. Composes the GKECluster XR, waits for it to be ready,
        then wires its secrets into the backend."""
        if not gke:
            response.warning(self.rsp, "GKE configuration is required when source is GKE")
            return

        self.compose_activation(_ACTIVATE_GCP)
        if self._activation_ready(_ACTIVATE_GCP) or "gke-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_gke_cluster(gke):
                return

        gke_ready = resource.get_condition(self.req.observed.resources.get("gke-cluster"), "Ready").status == "True"
        kubeconfig_secret = self.observed_gke_secret(_SECRET_TYPE_KUBECONFIG)
        sa_key = self.observed_gke_secret(_IDENTITY_TYPE_GCP)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig_secret and self.keep_cluster_provider_config(cluster_ready=gke_ready):
            self.compose_cluster_provider_config(
                kubeconfig_secret.name,
                kubeconfig_secret.key,
                identity_ref=sa_key,
                identity_type=_IDENTITY_TYPE_GCP,
            )

        backend_secrets = self.resolve_gke_backend_secrets(gke_ready=gke_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_GKE)
            self.compose_gke_usage()

        if gke_ready:
            self.rsp.desired.resources["gke-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "GKE cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("gke-cluster"))
        self.derive_conditions(cluster="gke-cluster")

    def compose_eks(self, eks: v1alpha1.Eks | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        EKS cluster. Composes the EKSCluster XR, waits for it to be ready,
        then wires its kubeconfig into the backend.

        The kubeconfig from ClusterAuth contains a static bearer token that
        the AWS provider refreshes periodically, and the cluster grants the
        AWS provider's principal cluster-admin via
        bootstrapClusterCreatorAdminPermissions. So the kubeconfig alone is
        enough to reach the cluster.
        """
        if not eks:
            response.warning(self.rsp, "EKS configuration is required when source is EKS")
            return

        self.compose_activation(_ACTIVATE_AWS)
        if self._activation_ready(_ACTIVATE_AWS) or "eks-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_eks_cluster(eks):
                return

        eks_ready = resource.get_condition(self.req.observed.resources.get("eks-cluster"), "Ready").status == "True"
        kubeconfig = self.observed_eks_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=eks_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_eks_backend_secrets(eks_ready=eks_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_EKS)
            self.compose_eks_usage()

        if eks_ready:
            self.rsp.desired.resources["eks-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "EKS cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("eks-cluster"))
        self.derive_conditions(cluster="eks-cluster")

    def compose_aks(self, aks: v1alpha1.Aks | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        AKS cluster. Composes the AKSCluster XR, waits for it to be ready,
        then wires its kubeconfig into the backend.

        The kubeconfig from the cluster's connection secret embeds a client
        certificate for a cluster-admin local account, so the kubeconfig
        alone is enough to reach the cluster.
        """
        if not aks:
            response.warning(self.rsp, "AKS configuration is required when source is AKS")
            return

        self.compose_activation(_ACTIVATE_AZURE)
        if self._activation_ready(_ACTIVATE_AZURE) or "aks-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_aks_cluster(aks):
                return

        aks_ready = resource.get_condition(self.req.observed.resources.get("aks-cluster"), "Ready").status == "True"
        kubeconfig = self.observed_aks_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=aks_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_aks_backend_secrets(aks_ready=aks_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_AKS)
            self.compose_aks_usage()

        if aks_ready:
            self.rsp.desired.resources["aks-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "AKS cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("aks-cluster"))
        self.derive_conditions(cluster="aks-cluster")

    def compose_nebius(self, nebius: v1alpha1.Nebius | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        Nebius mk8s cluster. Composes the NebiusCluster XR, waits for it to
        be ready, then wires its secrets into the backend.

        The mk8s kubeconfig carries only the cluster endpoint and CA
        certificate - Nebius authenticates every client through Nebius IAM -
        so the ClusterProviderConfig authenticates as the Nebius service
        account identity relayed through the NebiusCluster's status (the
        Nebius ClusterProviderConfig's credentials Secret)
        """
        if not nebius:
            response.warning(self.rsp, "Nebius configuration is required when source is Nebius")
            return

        self.compose_activation(_ACTIVATE_NEBIUS)
        if self._activation_ready(_ACTIVATE_NEBIUS) or "nebius-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_nebius_cluster(nebius):
                return

        nebius_ready = (
            resource.get_condition(self.req.observed.resources.get("nebius-cluster"), "Ready").status == "True"
        )
        kubeconfig = self.observed_nebius_secret(_SECRET_TYPE_KUBECONFIG)
        credentials = self.observed_nebius_secret(_IDENTITY_TYPE_NEBIUS)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=nebius_ready):
            self.compose_cluster_provider_config(
                kubeconfig.name,
                kubeconfig.key,
                identity_ref=credentials,
                identity_type=_IDENTITY_TYPE_NEBIUS,
            )

        backend_secrets = self.resolve_nebius_backend_secrets(nebius_ready=nebius_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_NEBIUS)
            self.compose_nebius_usage()

        if nebius_ready:
            self.rsp.desired.resources["nebius-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "Nebius cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("nebius-cluster"))
        self.derive_conditions(cluster="nebius-cluster")

    def compose_vultr(self, vultr: v1alpha1.Vultr | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        VKE cluster. Composes the VultrCluster XR, waits for it to be ready,
        then wires its kubeconfig into the backend.

        The VKE kubeconfig embeds static client certificates, so
        the kubeconfig alone is enough to reach the
        cluster and no identity is layered on the ClusterProviderConfig.
        """
        if not vultr:
            response.warning(self.rsp, "Vultr configuration is required when source is Vultr")
            return

        self.compose_activation(_ACTIVATE_VULTR)
        if self._activation_ready(_ACTIVATE_VULTR) or "vultr-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_vultr_cluster(vultr):
                return

        vultr_ready = resource.get_condition(self.req.observed.resources.get("vultr-cluster"), "Ready").status == "True"
        kubeconfig = self.observed_vultr_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=vultr_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_vultr_backend_secrets(vultr_ready=vultr_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_VULTR)
            self.compose_vultr_usage()

        if vultr_ready:
            self.rsp.desired.resources["vultr-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "Vultr cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("vultr-cluster"))
        self.derive_conditions(cluster="vultr-cluster")

    def compose_civo(self, civo: v1alpha1.Civo | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        Civo Kubernetes cluster. Composes the CivoCluster XR, waits for it
        to be ready, then wires its kubeconfig into the backend.

        The Civo kubeconfig embeds static client certificates, so the
        kubeconfig alone is enough to reach the cluster and no identity is
        layered on the ClusterProviderConfig.
        """
        if not civo:
            response.warning(self.rsp, "Civo configuration is required when source is Civo")
            return

        self.compose_activation(_ACTIVATE_CIVO)
        if self._activation_ready(_ACTIVATE_CIVO) or "civo-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_civo_cluster(civo):
                return

        civo_ready = resource.get_condition(self.req.observed.resources.get("civo-cluster"), "Ready").status == "True"
        kubeconfig = self.observed_civo_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=civo_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_civo_backend_secrets(civo_ready=civo_ready, backend_exists=backend_exists)
        if backend_secrets or backend_exists:
            if backend_secrets:
                nvlink_disabled = self.civo_nvlink_disabled_pools()
                gpu = None
                if nvlink_disabled:
                    gpu = ssv1alpha1.Gpu(
                        pools=[ssv1alpha1.Pool(name=name, disableNvLink=True) for name in nvlink_disabled],
                    )
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_CIVO, gpu=gpu)
            self.compose_civo_usage()

        if civo_ready:
            self.rsp.desired.resources["civo-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "Civo cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("civo-cluster"))
        self.derive_conditions(cluster="civo-cluster")

    def compose_coreweave(self, coreweave: v1alpha1.Coreweave | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        CKS cluster. Its kubeconfig authenticates with a CoreWeave API access
        token, which means the ClusterProviderConfig doesn't need an
        identity.
        """
        if not coreweave:
            response.warning(self.rsp, "CoreWeave configuration is required when source is CoreWeave")
            return

        self.compose_activation(_ACTIVATE_COREWEAVE)
        if self._activation_ready(_ACTIVATE_COREWEAVE) or "coreweave-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_coreweave_cluster(coreweave):
                return

        coreweave_ready = (
            resource.get_condition(self.req.observed.resources.get("coreweave-cluster"), "Ready").status == "True"
        )
        kubeconfig = self.observed_coreweave_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=coreweave_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_coreweave_backend_secrets(
            coreweave_ready=coreweave_ready, backend_exists=backend_exists
        )
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_COREWEAVE)
            self.compose_coreweave_usage()

        if coreweave_ready:
            self.rsp.desired.resources["coreweave-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "CoreWeave cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("coreweave-cluster"))
        self.derive_conditions(cluster="coreweave-cluster")

    def compose_upcloud(self, upcloud: v1alpha1.Upcloud | None) -> None:
        """Compose an InferenceCluster backed by a Modelplane-provisioned
        UKS cluster. Composes the UpCloudCluster XR, waits for it to be
        ready, then wires its kubeconfig into the backend.

        The UKS kubeconfig embeds static client certificates, so the
        kubeconfig alone is enough to reach the cluster and no identity is
        layered on the ClusterProviderConfig.
        """
        if not upcloud:
            response.warning(self.rsp, "UpCloud configuration is required when source is UpCloud")
            return

        self.compose_activation(_ACTIVATE_UPCLOUD)
        if self._activation_ready(_ACTIVATE_UPCLOUD) or "upcloud-cluster" in self.req.observed.resources:
            self.rsp.desired.resources["activation"].ready = fnv1.READY_TRUE
            if not self.compose_upcloud_cluster(upcloud):
                return

        upcloud_ready = (
            resource.get_condition(self.req.observed.resources.get("upcloud-cluster"), "Ready").status == "True"
        )
        kubeconfig = self.observed_upcloud_secret(_SECRET_TYPE_KUBECONFIG)
        backend_exists = BACKEND_RESOURCE_KEY in self.req.observed.resources

        if kubeconfig and self.keep_cluster_provider_config(cluster_ready=upcloud_ready):
            self.compose_cluster_provider_config(kubeconfig.name, kubeconfig.key)

        backend_secrets = self.resolve_upcloud_backend_secrets(
            upcloud_ready=upcloud_ready, backend_exists=backend_exists
        )
        if backend_secrets or backend_exists:
            if backend_secrets:
                self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_UPCLOUD)
            self.compose_upcloud_usage()

        if upcloud_ready:
            self.rsp.desired.resources["upcloud-cluster"].ready = fnv1.READY_TRUE
            if not backend_exists:
                response.normal(self.rsp, "UpCloud cluster ready, composing backend")

        self.write_status(self.schedulable_pools(), self.relayed_node_pools("upcloud-cluster"))
        self.derive_conditions(cluster="upcloud-cluster")

    def compose_existing(self, existing: v1alpha1.Existing | None) -> None:
        """Compose an InferenceCluster backed by a user-supplied cluster.
        No gating needed — the kubeconfig secret is provided by the user."""
        if not existing:
            response.warning(self.rsp, "Existing cluster configuration is required when source is Existing")
            return

        identity = existing.identitySecretRef

        self.compose_cluster_provider_config(
            existing.secretRef.name,
            existing.secretRef.key,
            identity_ref=identity,
            identity_type=(identity.type or _IDENTITY_TYPE_GCP) if identity else None,
        )

        backend_secrets = [
            ssv1alpha1.Secret(type=_SECRET_TYPE_KUBECONFIG, name=existing.secretRef.name, key=existing.secretRef.key),
        ]
        if identity:
            backend_secrets.append(
                # type defaults to GCP in the XRD; coalesce so it's never None.
                ssv1alpha1.Secret(type=identity.type or _IDENTITY_TYPE_GCP, name=identity.name, key=identity.key),
            )
        self.compose_serving_stack(backend_secrets, CLUSTER_SOURCE_EXISTING)

        self.write_status(self.schedulable_pools(), None)
        self.derive_conditions(cluster=None)

    def compose_serving_stack(
        self,
        backend_secrets: list[ssv1alpha1.Secret],
        cloud: Cloud,
        *,
        gpu: ssv1alpha1.Gpu | None = None,
    ) -> None:
        """Compose a ServingStack XR with the given secrets.

        cloud names the cluster's source (this XR's spec.cluster.source)
        and selects the component list the serving stack installs,
        including cloud specifics like where the node image puts the
        NVIDIA driver. spec.draDrivers is always set - an empty list when
        no class claims a device - so the stack filters its tagged device
        stacks to the drivers the classes claim. gpu carries per-pool
        driver configuration the component list can't know at build time
        (see civo_nvlink_disabled_pools).
        """
        # The gateway's name and the CAs it should accept client certificates
        # from. The name is Modelplane's own, derived from this cluster's name;
        # the CAs are from every InferenceGateway in the fleet, because any of
        # them may forward here and each signs its client certificate with its
        # own CA.
        gateway = ssv1alpha1.Gateway(hostname=_gateway_hostname(_name(self.xr.metadata)))
        if self.gateway_cas:
            gateway.clientCAs = [
                ssv1alpha1.ClientCA(name=name, certificate=cert) for name, cert in sorted(self.gateway_cas.items())
            ]
        spec = ssv1alpha1.Spec(
            secrets=backend_secrets,
            stack=self.xr.spec.stack,
            cloud=cloud,
            gateway=gateway,
            draDrivers=[ssv1alpha1.DraDriver(d) for d in self.dra_drivers()],
        )
        if gpu is not None:
            spec.gpu = gpu
        resource.update(
            self.rsp.desired.resources[BACKEND_RESOURCE_KEY],
            ssv1alpha1.ServingStack(
                metadata=metav1.ObjectMeta(
                    name=resource.child_name(_name(self.xr.metadata), "serving-stack"),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=spec,
            ),
        )

    def keep_cluster_provider_config(self, *, cluster_ready: bool) -> bool:
        """Whether to compose the ClusterProviderConfig reaching a provisioned cluster.

        It's first composed once the cloud cluster XR is Ready, then kept while
        it's observed. The cloud cluster XR goes unready whenever any resource it
        composes does, and every Object on the cluster - its namespaces,
        PoolObservations, and every ModelReplica's and ModelRoute's - reaches it
        through this ProviderConfig, so dropping it then would have Crossplane
        delete a ProviderConfig they all still use.
        """
        return cluster_ready or CLUSTER_PROVIDER_CONFIG_RESOURCE_KEY in self.req.observed.resources

    def compose_cluster_provider_config(
        self,
        kubeconfig_name: str,
        kubeconfig_key: str | None,
        identity_ref: gkev1alpha1.Secret | nebiusv1alpha1.Secret | v1alpha1.IdentitySecretRef | None = None,
        identity_type: str | None = None,
    ) -> None:
        """Compose a ClusterProviderConfig for provider-kubernetes so that
        ModelReplicas can create Objects on the remote cluster.

        When identity_ref is set, the ProviderConfig authenticates as the given
        identity_type (the cloud IAM identity) on top of the kubeconfig instead
        of relying on the kubeconfig's embedded credentials. The identity
        secret is in modelplane-system unless the ref carries a namespace: the
        Nebius credential is reused from the Secret the cluster-scoped Nebius
        ClusterProviderConfig references, so its ref names that Secret's
        namespace explicitly.
        """
        cpc = k8scpcv1alpha1.ClusterProviderConfig(
            metadata=metav1.ObjectMeta(name=resource.child_name(_name(self.xr.metadata), "cluster-kubeconfig")),
            spec=k8scpcv1alpha1.Spec(
                credentials=k8scpcv1alpha1.Credentials(
                    source="Secret",
                    secretRef=k8scpcv1alpha1.SecretRef(
                        namespace=_NAMESPACE_SYSTEM,
                        name=kubeconfig_name,
                        key=kubeconfig_key,  # ty: ignore[invalid-argument-type]  # XRD defaults the secret key
                    ),
                ),
            ),
        )
        if identity_ref:
            cpc.spec.identity = k8scpcv1alpha1.Identity(
                type=identity_type,  # ty: ignore[invalid-argument-type]  # value comes from the XRD/GKE identity-type enums
                source="Secret",
                secretRef=k8scpcv1alpha1.SecretRef(
                    namespace=getattr(identity_ref, "namespace", None) or _NAMESPACE_SYSTEM,
                    name=identity_ref.name,
                    key=identity_ref.key,  # ty: ignore[invalid-argument-type]  # XRD defaults the secret key
                ),
            )
        resource.update(
            self.rsp.desired.resources[CLUSTER_PROVIDER_CONFIG_RESOURCE_KEY],
            cpc,
        )
        self.rsp.desired.resources[CLUSTER_PROVIDER_CONFIG_RESOURCE_KEY].ready = fnv1.READY_TRUE

    def write_status(
        self,
        schedulable_pools: list[v1alpha1.SchedulablePool],
        node_pools: list[v1alpha1.NodePoolModel] | None,
    ) -> None:
        """Write the InferenceCluster status, with status.nodePools unless node_pools is None."""
        status = v1alpha1.Status(
            providerConfigRef=v1alpha1.ProviderConfigRef(
                name=resource.child_name(_name(self.xr.metadata), "cluster-kubeconfig"),
            ),
            namespace=_NAMESPACE_SYSTEM,
            schedulablePools=schedulable_pools,
        )
        if node_pools is not None:
            status.nodePools = node_pools
        cache_storage_class = self.observed_cache_storage_class()
        if cache_storage_class:
            status.cache = v1alpha1.CacheModel(storageClassName=cache_storage_class)
        gateway_address = self.observed_gateway_address()
        if gateway_address:
            status.gateway = v1alpha1.Gateway(address=gateway_address)
            # Republished from the ServingStack so an InferenceGateway can
            # validate this cluster's gateway without reading a ServingStack,
            # which is machine-generated and not something another composition
            # should depend on the shape of.
            ca = self.observed_gateway_ca()
            if ca:
                status.gateway.caCertificate = ca
            # The hostname is what makes this cluster schedulable, so it is
            # published only once traffic to it is mutually authenticated in
            # both directions. That needs three things:
            #
            # An address, because an InferenceGateway addresses this cluster by
            # name, so publishing a name that resolves to nothing strands every
            # request routed to it.
            #
            # This cluster's CA, so an InferenceGateway can tell it reached this
            # cluster rather than whatever else answers on that address.
            #
            # At least one InferenceGateway CA, because the cluster gateway only
            # demands a client certificate when it has one to check against, and
            # a cluster gateway with nothing to trust serves nothing (see the
            # serving stack's serves_gateway). Publishing the hostname anyway
            # would make the cluster schedulable when it has no front door, so
            # every request routed to it would be stranded.
            if ca and self.gateway_cas:
                status.gateway.hostname = _gateway_hostname(_name(self.xr.metadata))
        # The SDK dumps a model in Python mode, leaving a pool's
        # lastAllocationTime a datetime a protobuf Struct can't hold.
        resource.update_status(
            self.rsp.desired.composite,
            status.model_dump(mode="json", exclude_unset=True, by_alias=True, warnings=False),
        )

    def relayed_node_pools(self, cluster: str) -> list[v1alpha1.NodePoolModel]:
        """Each node pool's state, as the cloud cluster XR composed as cluster reports it.

        A pool the cloud cluster XR doesn't report is Pending, as every pool is
        before the cloud cluster XR exists. System pools are skipped, as in
        schedulable_pools: the cloud functions never report them, so relaying
        them would show Pending forever.
        """
        observed = self.req.observed.resources.get(cluster)
        status = (resource.struct_to_dict(observed.resource).get("status") or {}) if observed else {}
        reported = {p["name"]: p for p in status.get("nodePools") or []}
        return [
            v1alpha1.NodePoolModel.model_validate(reported[pool.name])
            if pool.name in reported
            else v1alpha1.NodePoolModel(name=pool.name, state=_POOL_STATE_PENDING)
            for pool in self.xr.spec.nodePools or []
            if pool.role != "System"
        ]

    def derive_conditions(self, *, cluster: str | None) -> None:
        """Derive the stage conditions of a cluster Accepted for composing."""
        if (
            BACKEND_RESOURCE_KEY in self.rsp.desired.resources
            and resource.get_condition(self.req.observed.resources.get(BACKEND_RESOURCE_KEY), "Ready").status == "True"
        ):
            self.rsp.desired.resources[BACKEND_RESOURCE_KEY].ready = fnv1.READY_TRUE

        accepted = resource.Condition(typ=CONDITION_TYPE_ACCEPTED, status="True", reason=CONDITION_REASON_AVAILABLE)
        response.set_conditions(self.rsp, accepted, *self.stage_conditions(accepted, cluster=cluster))

    def stage_conditions(
        self, accepted: resource.Condition, *, cluster: str | None
    ) -> tuple[resource.Condition, resource.Condition, resource.Condition]:
        """ClusterReady, NodePoolsReady and ServingStackReady, relaying the first
        two from the cloud cluster XR composed as cluster. cluster is None for an
        Existing cluster, which Modelplane doesn't provision.

        A stage whose resources aren't observed yet is Pending on the stage
        before it, Accepted included.
        """
        if cluster is None:
            cluster_ready = resource.Condition(
                typ=CONDITION_TYPE_CLUSTER_READY, status="True", reason=CONDITION_REASON_EXISTING
            )
            pools_ready = resource.Condition(
                typ=CONDITION_TYPE_NODE_POOLS_READY, status="True", reason=CONDITION_REASON_EXISTING
            )
        else:
            observed = self.req.observed.resources.get(cluster)
            cluster_ready = _relay(observed, CONDITION_TYPE_CLUSTER_READY, after=accepted)
            pools_ready = _relay(observed, CONDITION_TYPE_NODE_POOLS_READY, after=cluster_ready)

        backend = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
        waiting_on = next((c.typ for c in (pools_ready, accepted) if c.status != "True"), None)
        if resource.get_condition(backend, "Ready").status == "True":
            serving_stack = resource.Condition(
                typ=CONDITION_TYPE_SERVING_STACK_READY, status="True", reason=CONDITION_REASON_AVAILABLE
            )
        elif backend is None and waiting_on is not None:
            serving_stack = _pending(CONDITION_TYPE_SERVING_STACK_READY, after=waiting_on)
        else:
            serving_stack = resource.Condition(
                typ=CONDITION_TYPE_SERVING_STACK_READY, status="False", reason=CONDITION_REASON_PROVISIONING
            )
        return cluster_ready, pools_ready, serving_stack

    def compose_gke_cluster(self, gke: v1alpha1.Gke) -> bool:
        """Compose a GKECluster XR.

        Combines the cluster-level config (region) with the GPU pools derived
        from the user's node pools + referenced classes. The project is derived
        by compose-gke-cluster from the referenced ProviderConfig. The system
        pool is injected by compose-gke-cluster unless the user declares their
        own System pools, which pass through with their SystemClass's shape.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        gke_node_pools: list[gkev1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.gke:
                    msg = f"SystemClass {pool.className} has no GKE provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                sprov = scl.spec.provisioning.gke
                system_pool = gkev1alpha1.NodePool(
                    name=pool.name,
                    role="System",
                    machineType=sprov.machineType,
                    diskSizeGb=sprov.diskSizeGb,
                    nodeCount=_system_pool_size(pool),
                    minNodeCount=pool.minNodeCount,
                    maxNodeCount=pool.maxNodeCount,
                )
                # A System pool without maxNodeCount is fixed-size, but the
                # GKECluster XRD defaults the autoscaling bounds, so omitting
                # them would autoscale the pool anyway. Pin both to the node
                # count instead.
                if pool.maxNodeCount is None:
                    system_pool.minNodeCount = system_pool.nodeCount
                    system_pool.maxNodeCount = system_pool.nodeCount
                gke_node_pools.append(system_pool)
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.gke:
                msg = f"InferenceClass {pool.className} has no GKE provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.gke
            # A class with no accelerator describes a CPU pool: a standard
            # node image, no GPU attachment, and the modelplane.ai/cpu
            # label and taint composed by compose-gke-cluster.
            node_pool = gkev1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                machineType=prov.machineType,
                diskSizeGb=prov.diskSizeGb,
                nodeCount=pool.nodeCount,
                minNodeCount=pool.minNodeCount,
                maxNodeCount=pool.maxNodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = gkev1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                    acceleratorCount=prov.accelerator.count,
                )
            # Only set zones when the pool names some: GKE requires a
            # non-empty list when zones are set, and resource.update
            # serializes with exclude_unset, so leaving it unset keeps an
            # empty list out of the GKECluster spec.
            if pool.zones:
                node_pool.zones = [gkev1alpha1.Zone(z) for z in pool.zones]
            # Only set reservation when the pool has one, so an on-demand pool's
            # GKECluster spec stays free of reservation: null.
            if pool.reservationRef:
                r = self.reservations[pool.reservationRef.name]
                if r.spec.provider != CLUSTER_SOURCE_GKE or not r.spec.gke:
                    msg = f"CapacityReservation {pool.reservationRef.name} is for {r.spec.provider}, not GKE"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                # A specific reservation only has capacity in its own zone, so a
                # pool that may create nodes in any other zone can't use it.
                if pool.zones != [r.spec.gke.zone]:
                    msg = (
                        f"Node pool {pool.name} must set zones to [{r.spec.gke.zone}] to use "
                        f"CapacityReservation {pool.reservationRef.name}"
                    )
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                node_pool.reservation = gkev1alpha1.Reservation(name=r.spec.gke.name)
                if r.spec.gke.project:
                    node_pool.reservation.project = r.spec.gke.project
            gke_node_pools.append(node_pool)

        gke_spec = gkev1alpha1.Spec(
            region=gke.region,
            kubernetesVersion=gke.kubernetesVersion,
            nodePools=gke_node_pools,
        )
        if gke.credentials:
            gke_spec.credentials = gkev1alpha1.Credentials(
                type=gke.credentials.type,
                name=gke.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["gke-cluster"],
            gkev1alpha1.GKECluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=gke_spec,
            ),
        )
        return True

    def compose_eks_cluster(self, eks: v1alpha1.Eks) -> bool:
        """Compose an EKSCluster XR.

        Combines the cluster-level config (region) with GPU node pools
        derived from the user's node pools + referenced classes. The
        system pool is injected by compose-eks-cluster unless the user
        declares their own System pools, which pass through with their
        SystemClass's shape.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        eks_node_pools: list[eksv1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.eks:
                    msg = f"SystemClass {pool.className} has no EKS provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                sprov = scl.spec.provisioning.eks
                system_pool = eksv1alpha1.NodePool(
                    name=pool.name,
                    role="System",
                    instanceType=sprov.instanceType,
                    diskSizeGb=sprov.diskSizeGb,
                    nodeCount=_system_pool_size(pool),
                    minNodeCount=pool.minNodeCount,
                    maxNodeCount=pool.maxNodeCount,
                )
                # Pin a fixed-size pool's bounds to its node count, as for
                # GKE above: the EKSCluster XRD defaults them.
                if pool.maxNodeCount is None:
                    system_pool.minNodeCount = system_pool.nodeCount
                    system_pool.maxNodeCount = system_pool.nodeCount
                eks_node_pools.append(system_pool)
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.eks:
                msg = f"InferenceClass {pool.className} has no EKS provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.eks
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above).
            node_pool = eksv1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                instanceType=prov.instanceType,
                diskSizeGb=prov.diskSizeGb,
                nodeCount=pool.nodeCount,
                minNodeCount=pool.minNodeCount,
                maxNodeCount=pool.maxNodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = eksv1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Only set zones when the pool names some, so an unzoned pool's
            # EKSCluster spec stays free of zones: [] (resource.update
            # serializes with exclude_unset).
            if pool.zones:
                node_pool.zones = [eksv1alpha1.Zone(z) for z in pool.zones]
            # Only set capacityReservation when the pool has one. resource.update
            # serializes with exclude_unset, so leaving it unset keeps it out of
            # the EKSCluster spec rather than emitting capacityReservation: null.
            if pool.reservationRef:
                r = self.reservations[pool.reservationRef.name]
                if r.spec.provider != CLUSTER_SOURCE_EKS or not r.spec.eks:
                    msg = f"CapacityReservation {pool.reservationRef.name} is for {r.spec.provider}, not EKS"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                if r.spec.eks.region != eks.region:
                    msg = (
                        f"CapacityReservation {pool.reservationRef.name} is in region {r.spec.eks.region}, "
                        f"but the cluster is in {eks.region}"
                    )
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                node_pool.capacityReservation = eksv1alpha1.CapacityReservation(
                    type=r.spec.eks.type,
                    id=r.spec.eks.id,
                )
            # Likewise only set fabric when the pool opts into one, so an
            # on-demand pool's EKSCluster spec stays free of fabric: None.
            if pool.fabric and pool.fabric.type == "EFA":
                node_pool.fabric = pool.fabric.type
            eks_node_pools.append(node_pool)

        eks_spec = eksv1alpha1.Spec(
            region=eks.region,
            kubernetesVersion=eks.kubernetesVersion,
            nodePools=eks_node_pools,
        )
        if eks.credentials:
            eks_spec.credentials = eksv1alpha1.Credentials(
                type=eks.credentials.type,
                name=eks.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["eks-cluster"],
            eksv1alpha1.EKSCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=eks_spec,
            ),
        )
        return True

    def compose_aks_cluster(self, aks: v1alpha1.Aks) -> bool:
        """Compose an AKSCluster XR.

        Combines the cluster-level config (location) with GPU node pools
        derived from the user's node pools + referenced classes. The
        system pool is injected by compose-aks-cluster unless the user
        declares their own System pools, which pass through with their
        SystemClass's shape.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        aks_node_pools: list[aksv1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.aks:
                    msg = f"SystemClass {pool.className} has no AKS provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                sprov = scl.spec.provisioning.aks
                system_pool = aksv1alpha1.NodePool(
                    name=pool.name,
                    role="System",
                    vmSize=sprov.vmSize,
                    diskSizeGb=sprov.diskSizeGb,
                    nodeCount=_system_pool_size(pool),
                    minNodeCount=pool.minNodeCount,
                    maxNodeCount=pool.maxNodeCount,
                )
                # Pin a fixed-size pool's bounds to its node count, as for
                # GKE above: the AKSCluster XRD defaults them.
                if pool.maxNodeCount is None:
                    system_pool.minNodeCount = system_pool.nodeCount
                    system_pool.maxNodeCount = system_pool.nodeCount
                aks_node_pools.append(system_pool)
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.aks:
                msg = f"InferenceClass {pool.className} has no AKS provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.aks
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above).
            node_pool = aksv1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                vmSize=prov.vmSize,
                diskSizeGb=prov.diskSizeGb,
                nodeCount=pool.nodeCount,
                minNodeCount=pool.minNodeCount,
                maxNodeCount=pool.maxNodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = aksv1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Only set zones when the pool names some: the AKSCluster XRD
            # requires a non-empty list, and many GPU VM sizes aren't zonal.
            if pool.zones:
                node_pool.zones = [aksv1alpha1.Zone(z) for z in pool.zones]
            # Only set fabric when the pool opts into one, so an on-demand
            # pool's AKSCluster spec stays free of fabric: None. Azure has no
            # user-selectable fabric identifier - a pool's VM Scale Set
            # placement group lands its nodes on one physical fabric - so any
            # infiniband block is ignored here.
            if pool.fabric and pool.fabric.type == "InfiniBand":
                node_pool.fabric = pool.fabric.type
            aks_node_pools.append(node_pool)

        aks_spec = aksv1alpha1.Spec(
            location=aks.location,
            kubernetesVersion=aks.kubernetesVersion,
            nodePools=aks_node_pools,
        )
        if aks.credentials:
            aks_spec.credentials = aksv1alpha1.Credentials(
                type=aks.credentials.type,
                name=aks.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["aks-cluster"],
            aksv1alpha1.AKSCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=aks_spec,
            ),
        )
        return True

    def compose_nebius_cluster(self, nebius: v1alpha1.Nebius) -> bool:
        """Compose a NebiusCluster XR.

        Combines the cluster-level config (project, credentials) with GPU
        node pools derived from the user's node pools + referenced classes.
        The system pool is injected by compose-nebius-cluster unless the
        user declares their own System pools, which pass through with their
        SystemClass's platform and preset.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        nebius_node_pools: list[nebiusv1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.nebius:
                    msg = f"SystemClass {pool.className} has no Nebius provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                sprov = scl.spec.provisioning.nebius
                system_pool = nebiusv1alpha1.NodePool(
                    name=pool.name,
                    role="System",
                    platform=sprov.platform,
                    preset=sprov.preset,
                    diskSizeGb=sprov.diskSizeGb,
                    nodeCount=_system_pool_size(pool),
                )
                # As for GPU pools below, only set the autoscaling bounds
                # when the pool opts in, so fixed-size pools stay fixed.
                if pool.maxNodeCount is not None:
                    system_pool.maxNodeCount = pool.maxNodeCount
                    system_pool.minNodeCount = pool.minNodeCount
                nebius_node_pools.append(system_pool)
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.nebius:
                msg = f"InferenceClass {pool.className} has no Nebius provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.nebius
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above). driversPreset rides the gpu block: a CPU
            # platform preinstalls no NVIDIA stack.
            node_pool = nebiusv1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                platform=prov.platform,
                preset=prov.preset,
                diskSizeGb=prov.diskSizeGb,
                nodeCount=pool.nodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = nebiusv1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                    driversPreset=prov.driversPreset,
                )
            # mk8s node groups are either fixed size or autoscaled, never
            # both. Only set the autoscaling bounds when the pool opts in, so
            # fixed-size pools stay fixed (resource.update serializes with
            # exclude_unset, keeping unset bounds out of the NebiusCluster
            # spec rather than emitting maxNodeCount: null).
            if pool.maxNodeCount is not None:
                node_pool.maxNodeCount = pool.maxNodeCount
            if pool.minNodeCount is not None:
                node_pool.minNodeCount = pool.minNodeCount
            # Likewise only set fabric when the pool opts into one. The XRD
            # guarantees fabric.infiniband is set when fabric.type is
            # InfiniBand; the fabric names the physical Nebius fabric the
            # NebiusCluster composes a GPU cluster on.
            if pool.fabric and pool.fabric.type == "InfiniBand" and pool.fabric.infiniband:
                node_pool.fabric = nebiusv1alpha1.Fabric(
                    type="InfiniBand",
                    infiniband=nebiusv1alpha1.Infiniband(fabric=pool.fabric.infiniband.fabric),
                )
            nebius_node_pools.append(node_pool)

        spec = nebiusv1alpha1.Spec(
            kubernetesVersion=nebius.kubernetesVersion,
            nodePools=nebius_node_pools,
        )
        if nebius.credentials:
            spec.credentials = nebiusv1alpha1.Credentials(
                type=nebius.credentials.type,
                name=nebius.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["nebius-cluster"],
            nebiusv1alpha1.NebiusCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=spec,
            ),
        )
        return True

    def compose_nebius_usage(self) -> None:
        """Block NebiusCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-nebius-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="NebiusCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-nebius-by-backend"].ready = fnv1.READY_TRUE

    def resolve_nebius_backend_secrets(
        self, *, nebius_ready: bool, backend_exists: bool
    ) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from NebiusCluster status. Falls
        back to the observed backend's spec.secrets if NebiusCluster secrets
        aren't available but the backend already exists. Entries keep their
        namespace when set - the Nebius credential is reused from the Secret
        the Nebius ClusterProviderConfig references, outside
        modelplane-system."""
        nebius_secrets = self.observed_nebius_secrets()

        if nebius_ready and nebius_secrets:
            secrets = []
            for s in nebius_secrets:
                secret = ssv1alpha1.Secret(
                    type=s.type, name=s.name, key=s.key
                )  # values come from the XRD secret-type enums
                # Only set namespace when the entry carries one, so entries in
                # the backend's own namespace stay namespace-free.
                if s.namespace:
                    secret.namespace = s.namespace
                secrets.append(secret)
            return secrets

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    secrets = []
                    for s in observed_secrets:
                        secret = ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"])
                        if s.get("namespace"):
                            secret.namespace = s["namespace"]
                        secrets.append(secret)
                    return secrets

        return None

    def observed_nebius_secrets(self) -> list[nebiusv1alpha1.Secret] | None:
        """Read the NebiusCluster's status.secrets from observed state."""
        nebius_observed = self.req.observed.resources.get("nebius-cluster")
        if not nebius_observed:
            return None
        observed_nebius = nebiusv1alpha1.NebiusCluster.model_validate(resource.struct_to_dict(nebius_observed.resource))
        if not observed_nebius.status:
            return None
        return observed_nebius.status.secrets

    def observed_nebius_secret(self, secret_type: str) -> nebiusv1alpha1.Secret | None:
        """Read a specific secret from the observed NebiusCluster status."""
        nebius_secrets = self.observed_nebius_secrets()
        if not nebius_secrets:
            return None
        return next((s for s in nebius_secrets if s.type == secret_type), None)

    def compose_vultr_cluster(self, vultr: v1alpha1.Vultr) -> bool:
        """Compose a VultrCluster XR.

        Combines the cluster-level config (region) with GPU node pools
        derived from the user's node pools + referenced classes. The
        system pool is injected by compose-vultr-cluster unless the user
        declares their own System pools, which pass through with their
        SystemClass's plan.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        vultr_node_pools: list[vultrv1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.vultr:
                    msg = f"SystemClass {pool.className} has no Vultr provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                system_pool = vultrv1alpha1.NodePool(
                    name=pool.name,
                    role="System",
                    plan=scl.spec.provisioning.vultr.plan,
                    nodeCount=_system_pool_size(pool),
                )
                # As for GPU pools below, only set the autoscaling bounds
                # when the pool opts in, so fixed-size pools stay fixed.
                if pool.maxNodeCount is not None:
                    system_pool.maxNodeCount = pool.maxNodeCount
                    system_pool.minNodeCount = pool.minNodeCount
                vultr_node_pools.append(system_pool)
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.vultr:
                msg = f"InferenceClass {pool.className} has no Vultr provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.vultr
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above).
            node_pool = vultrv1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                plan=prov.plan,
                nodeCount=pool.nodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = vultrv1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Only set the autoscaling bounds when the pool opts in, so
            # fixed-size pools stay fixed (resource.update serializes with
            # exclude_unset, keeping unset bounds out of the VultrCluster
            # spec rather than emitting maxNodeCount: null). Fabric is not
            # mapped: VKE has no EFA or InfiniBand analog yet.
            if pool.maxNodeCount is not None:
                node_pool.maxNodeCount = pool.maxNodeCount
            if pool.minNodeCount is not None:
                node_pool.minNodeCount = pool.minNodeCount
            vultr_node_pools.append(node_pool)

        vultr_spec = vultrv1alpha1.Spec(
            region=vultr.region,
            kubernetesVersion=vultr.kubernetesVersion,
            nodePools=vultr_node_pools,
        )
        if vultr.credentials:
            vultr_spec.credentials = vultrv1alpha1.Credentials(
                type=vultr.credentials.type,
                name=vultr.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["vultr-cluster"],
            vultrv1alpha1.VultrCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=vultr_spec,
            ),
        )
        return True

    def compose_vultr_usage(self) -> None:
        """Block VultrCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-vultr-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="VultrCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-vultr-by-backend"].ready = fnv1.READY_TRUE

    def resolve_vultr_backend_secrets(
        self, *, vultr_ready: bool, backend_exists: bool
    ) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from VultrCluster status. Falls
        back to the observed backend's spec.secrets if VultrCluster secrets
        aren't available but the backend already exists."""
        vultr_secrets = self.observed_vultr_secrets()

        if vultr_ready and vultr_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in vultr_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_vultr_secrets(self) -> list[vultrv1alpha1.Secret] | None:
        """Read the VultrCluster's status.secrets from observed state."""
        vultr_observed = self.req.observed.resources.get("vultr-cluster")
        if not vultr_observed:
            return None
        observed_vultr = vultrv1alpha1.VultrCluster.model_validate(resource.struct_to_dict(vultr_observed.resource))
        if not observed_vultr.status:
            return None
        return observed_vultr.status.secrets

    def observed_vultr_secret(self, secret_type: str) -> vultrv1alpha1.Secret | None:
        """Read a specific secret from the observed VultrCluster status."""
        vultr_secrets = self.observed_vultr_secrets()
        if not vultr_secrets:
            return None
        return next((s for s in vultr_secrets if s.type == secret_type), None)

    def civo_nvlink_disabled_pools(self) -> list[str]:
        """Pools whose GPU driver the serving stack must load with NVLink
        disabled. Civo's single-H100 sizes are lone H100 SXM modules whose
        NVLink links have no peer, so link bring-up fails and the driver
        never becomes ready unless loaded with NVreg_NvLinkDisable=1 (per
        Civo's GPU configuration docs). The serving stack scopes the
        setting to each listed pool through a dedicated NVIDIADriver, so
        multi-GPU pools in the same cluster keep NVLink between their
        GPUs. Pools whose class lacks a Civo provisioning block are
        skipped here and reported by compose_civo_cluster."""
        pools: list[str] = []
        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.civo:
                continue
            accelerator = cls.spec.provisioning.civo.accelerator
            if accelerator and accelerator.type == _ACCELERATOR_H100 and accelerator.count == 1:
                pools.append(pool.name)
        return pools

    def compose_civo_cluster(self, civo: v1alpha1.Civo) -> bool:
        """Compose a CivoCluster XR.

        Combines the cluster-level config (region) with GPU node pools
        derived from the user's node pools + referenced classes. The
        system pool is injected by compose-civo-cluster unless the user
        declares their own System pools, which pass through with their
        SystemClass's size.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        civo_node_pools: list[civov1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                scl = self.system_classes[pool.className]
                if not scl.spec.provisioning.civo:
                    msg = f"SystemClass {pool.className} has no Civo provisioning block"
                    self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                    return False
                civo_node_pools.append(
                    civov1alpha1.NodePool(
                        name=pool.name,
                        role="System",
                        size=scl.spec.provisioning.civo.size,
                        # The pool is fixed-size (the XRD rejects
                        # maxNodeCount on Civo System pools), so
                        # minNodeCount acts as a floor on the node count
                        # rather than an autoscaling bound.
                        nodeCount=_system_pool_size(pool),
                    )
                )
                continue
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.civo:
                msg = f"InferenceClass {pool.className} has no Civo provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.civo
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above).
            node_pool = civov1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                size=prov.size,
                nodeCount=pool.nodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = civov1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Only set the autoscaling bounds when the pool opts in, so
            # fixed-size pools stay fixed (resource.update serializes with
            # exclude_unset, keeping unset bounds out of the CivoCluster
            # spec rather than emitting maxNodeCount: null). Fabric is not
            # mapped: Civo has no EFA or InfiniBand analog.
            if pool.maxNodeCount is not None:
                node_pool.maxNodeCount = pool.maxNodeCount
            if pool.minNodeCount is not None:
                node_pool.minNodeCount = pool.minNodeCount
            civo_node_pools.append(node_pool)

        civo_spec = civov1alpha1.Spec(
            region=civo.region,
            nodePools=civo_node_pools,
        )
        # Left unset unless specified, so compose-civo-cluster lets the
        # provider pick Civo's current default version.
        if civo.kubernetesVersion is not None:
            civo_spec.kubernetesVersion = civo.kubernetesVersion
        if civo.credentials:
            civo_spec.credentials = civov1alpha1.Credentials(
                type=civo.credentials.type,
                name=civo.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["civo-cluster"],
            civov1alpha1.CivoCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=civo_spec,
            ),
        )
        return True

    def compose_civo_usage(self) -> None:
        """Block CivoCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-civo-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="CivoCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-civo-by-backend"].ready = fnv1.READY_TRUE

    def resolve_civo_backend_secrets(self, *, civo_ready: bool, backend_exists: bool) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from CivoCluster status. Falls
        back to the observed backend's spec.secrets if CivoCluster secrets
        aren't available but the backend already exists."""
        civo_secrets = self.observed_civo_secrets()

        if civo_ready and civo_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in civo_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_civo_secrets(self) -> list[civov1alpha1.Secret] | None:
        """Read the CivoCluster's status.secrets from observed state."""
        civo_observed = self.req.observed.resources.get("civo-cluster")
        if not civo_observed:
            return None
        observed_civo = civov1alpha1.CivoCluster.model_validate(resource.struct_to_dict(civo_observed.resource))
        if not observed_civo.status:
            return None
        return observed_civo.status.secrets

    def observed_civo_secret(self, secret_type: str) -> civov1alpha1.Secret | None:
        """Read a specific secret from the observed CivoCluster status."""
        civo_secrets = self.observed_civo_secrets()
        if not civo_secrets:
            return None
        return next((s for s in civo_secrets if s.type == secret_type), None)

    def compose_coreweave_cluster(self, coreweave: v1alpha1.Coreweave) -> bool:
        """Compose a CoreWeaveCluster XR from the zone and the node pools'
        classes. compose-coreweave-cluster adds the system pool. Returns
        False, having failed the reconcile, if a node pool is invalid.
        """
        coreweave_node_pools: list[coreweavev1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            # The XRD rejects System pools on CoreWeave, so every pool here
            # references an InferenceClass.
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.coreweave:
                msg = f"InferenceClass {pool.className} has no CoreWeave provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.coreweave
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above). Fabric isn't mapped, because CKS instance types
            # with InfiniBand include it.
            node_pool = coreweavev1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                instanceType=prov.instanceType,
                nodeCount=pool.nodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = coreweavev1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Set only when given. resource.update serializes with
            # exclude_unset, and assigning None would emit maxNodeCount: null.
            if pool.maxNodeCount is not None:
                node_pool.maxNodeCount = pool.maxNodeCount
            if pool.minNodeCount is not None:
                node_pool.minNodeCount = pool.minNodeCount
            coreweave_node_pools.append(node_pool)

        coreweave_spec = coreweavev1alpha1.Spec(
            zone=coreweave.zone,
            nodePools=coreweave_node_pools,
        )
        # Left unset unless specified, so the CoreWeaveCluster's default
        # version applies.
        if coreweave.kubernetesVersion is not None:
            coreweave_spec.kubernetesVersion = coreweave.kubernetesVersion
        if coreweave.credentials:
            coreweave_spec.credentials = coreweavev1alpha1.Credentials(
                type=coreweave.credentials.type,
                name=coreweave.credentials.name,
            )
        resource.update(
            self.rsp.desired.resources["coreweave-cluster"],
            coreweavev1alpha1.CoreWeaveCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=coreweave_spec,
            ),
        )
        return True

    def compose_coreweave_usage(self) -> None:
        """Block CoreWeaveCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-coreweave-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="CoreWeaveCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-coreweave-by-backend"].ready = fnv1.READY_TRUE

    def resolve_coreweave_backend_secrets(
        self, *, coreweave_ready: bool, backend_exists: bool
    ) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from CoreWeaveCluster status.
        Falls back to the observed backend's spec.secrets if CoreWeaveCluster
        secrets aren't available but the backend already exists."""
        coreweave_secrets = self.observed_coreweave_secrets()

        if coreweave_ready and coreweave_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in coreweave_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_coreweave_secrets(self) -> list[coreweavev1alpha1.Secret] | None:
        """Read the CoreWeaveCluster's status.secrets from observed state."""
        coreweave_observed = self.req.observed.resources.get("coreweave-cluster")
        if not coreweave_observed:
            return None
        observed_coreweave = coreweavev1alpha1.CoreWeaveCluster.model_validate(
            resource.struct_to_dict(coreweave_observed.resource)
        )
        if not observed_coreweave.status:
            return None
        return observed_coreweave.status.secrets

    def observed_coreweave_secret(self, secret_type: str) -> coreweavev1alpha1.Secret | None:
        """Read a specific secret from the observed CoreWeaveCluster status."""
        coreweave_secrets = self.observed_coreweave_secrets()
        if not coreweave_secrets:
            return None
        return next((s for s in coreweave_secrets if s.type == secret_type), None)

    def compose_upcloud_cluster(self, upcloud: v1alpha1.Upcloud) -> bool:
        """Compose an UpCloudCluster XR.

        Combines the cluster-level config (zone, autoscaler credentials)
        with inference node pools derived from the user's node pools +
        referenced classes, GPU or CPU by whether the class sets an
        accelerator. The system pool is injected by compose-upcloud-cluster.

        Returns False, having failed the reconcile, if a node pool is invalid.
        """
        upcloud_node_pools: list[upcloudv1alpha1.NodePool] = []

        for pool in self.xr.spec.nodePools or []:
            # The XRD rejects System pools on UpCloud, so every pool here
            # references an InferenceClass.
            cls = self.classes[pool.className]
            if not cls.spec.provisioning or not cls.spec.provisioning.upcloud:
                msg = f"InferenceClass {pool.className} has no UpCloud provisioning block"
                self.fail(CONDITION_REASON_INVALID_NODE_POOL, msg)
                return False
            prov = cls.spec.provisioning.upcloud
            # A class with no accelerator describes a CPU pool (see the GKE
            # builder above).
            node_pool = upcloudv1alpha1.NodePool(
                name=pool.name,
                role="GPU" if prov.accelerator else "CPU",
                plan=prov.plan,
                diskSizeGb=prov.diskSizeGb,
                nodeCount=pool.nodeCount,
            )
            if prov.accelerator:
                node_pool.gpu = upcloudv1alpha1.Gpu(
                    acceleratorType=prov.accelerator.type,
                )
            # Only set the autoscaling bounds when the pool opts in, so
            # fixed-size pools stay fixed (resource.update serializes with
            # exclude_unset, keeping unset bounds out of the UpCloudCluster
            # spec rather than emitting maxNodeCount: null). Fabric is not
            # mapped: UKS has no EFA or InfiniBand analog.
            if pool.maxNodeCount is not None:
                node_pool.maxNodeCount = pool.maxNodeCount
            if pool.minNodeCount is not None:
                node_pool.minNodeCount = pool.minNodeCount
            upcloud_node_pools.append(node_pool)

        upcloud_spec = upcloudv1alpha1.Spec(
            zone=upcloud.zone,
            kubernetesVersion=upcloud.kubernetesVersion,
            nodePools=upcloud_node_pools,
        )
        if upcloud.credentials:
            upcloud_spec.credentials = upcloudv1alpha1.Credentials(
                type=upcloud.credentials.type,
                name=upcloud.credentials.name,
            )
        # The autoscaler's token Secret is in modelplane-system, the
        # namespace the UpCloudCluster is composed into, so the ref passes
        # through unchanged.
        if upcloud.autoscaler:
            upcloud_spec.autoscaler = upcloudv1alpha1.Autoscaler(
                secretRef=upcloudv1alpha1.SecretRef(
                    name=upcloud.autoscaler.secretRef.name,
                    key=upcloud.autoscaler.secretRef.key,
                ),
            )
        resource.update(
            self.rsp.desired.resources["upcloud-cluster"],
            upcloudv1alpha1.UpCloudCluster(
                metadata=metav1.ObjectMeta(
                    name=_name(self.xr.metadata),
                    namespace=_NAMESPACE_SYSTEM,
                ),
                spec=upcloud_spec,
            ),
        )
        return True

    def compose_upcloud_usage(self) -> None:
        """Block UpCloudCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-upcloud-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="UpCloudCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-upcloud-by-backend"].ready = fnv1.READY_TRUE

    def resolve_upcloud_backend_secrets(
        self, *, upcloud_ready: bool, backend_exists: bool
    ) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from UpCloudCluster status. Falls
        back to the observed backend's spec.secrets if UpCloudCluster
        secrets aren't available but the backend already exists."""
        upcloud_secrets = self.observed_upcloud_secrets()

        if upcloud_ready and upcloud_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in upcloud_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_upcloud_secrets(self) -> list[upcloudv1alpha1.Secret] | None:
        """Read the UpCloudCluster's status.secrets from observed state."""
        upcloud_observed = self.req.observed.resources.get("upcloud-cluster")
        if not upcloud_observed:
            return None
        observed_upcloud = upcloudv1alpha1.UpCloudCluster.model_validate(
            resource.struct_to_dict(upcloud_observed.resource)
        )
        if not observed_upcloud.status:
            return None
        return observed_upcloud.status.secrets

    def observed_upcloud_secret(self, secret_type: str) -> upcloudv1alpha1.Secret | None:
        """Read a specific secret from the observed UpCloudCluster status."""
        upcloud_secrets = self.observed_upcloud_secrets()
        if not upcloud_secrets:
            return None
        return next((s for s in upcloud_secrets if s.type == secret_type), None)

    def compose_eks_usage(self) -> None:
        """Block EKSCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-eks-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="EKSCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-eks-by-backend"].ready = fnv1.READY_TRUE

    def resolve_eks_backend_secrets(self, *, eks_ready: bool, backend_exists: bool) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from EKSCluster status. Falls
        back to the observed backend's spec.secrets if EKSCluster secrets
        aren't available but the backend already exists."""
        eks_secrets = self.observed_eks_secrets()

        if eks_ready and eks_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in eks_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_eks_secrets(self) -> list[eksv1alpha1.Secret] | None:
        """Read the EKSCluster's status.secrets from observed state."""
        eks_observed = self.req.observed.resources.get("eks-cluster")
        if not eks_observed:
            return None
        observed_eks = eksv1alpha1.EKSCluster.model_validate(resource.struct_to_dict(eks_observed.resource))
        if not observed_eks.status:
            return None
        return observed_eks.status.secrets

    def observed_eks_secret(self, secret_type: str) -> eksv1alpha1.Secret | None:
        """Read a specific secret from the observed EKSCluster status."""
        eks_secrets = self.observed_eks_secrets()
        if not eks_secrets:
            return None
        return next((s for s in eks_secrets if s.type == secret_type), None)

    def compose_aks_usage(self) -> None:
        """Block AKSCluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-aks-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="AKSCluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-aks-by-backend"].ready = fnv1.READY_TRUE

    def resolve_aks_backend_secrets(self, *, aks_ready: bool, backend_exists: bool) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from AKSCluster status. Falls
        back to the observed backend's spec.secrets if AKSCluster secrets
        aren't available but the backend already exists."""
        aks_secrets = self.observed_aks_secrets()

        if aks_ready and aks_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in aks_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def observed_aks_secrets(self) -> list[aksv1alpha1.Secret] | None:
        """Read the AKSCluster's status.secrets from observed state."""
        aks_observed = self.req.observed.resources.get("aks-cluster")
        if not aks_observed:
            return None
        observed_aks = aksv1alpha1.AKSCluster.model_validate(resource.struct_to_dict(aks_observed.resource))
        if not observed_aks.status:
            return None
        return observed_aks.status.secrets

    def observed_aks_secret(self, secret_type: str) -> aksv1alpha1.Secret | None:
        """Read a specific secret from the observed AKSCluster status."""
        aks_secrets = self.observed_aks_secrets()
        if not aks_secrets:
            return None
        return next((s for s in aks_secrets if s.type == secret_type), None)

    def compose_gke_usage(self) -> None:
        """Block GKECluster deletion until the backend is deleted."""
        resource.update(
            self.rsp.desired.resources["usage-gke-by-backend"],
            usagev1beta1.Usage(
                metadata=metav1.ObjectMeta(namespace=_NAMESPACE_SYSTEM),
                spec=usagev1beta1.Spec(
                    of=usagev1beta1.Of(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="GKECluster",
                        resourceSelector=usagev1beta1.ResourceSelectorModel(matchControllerRef=True),
                    ),
                    by=usagev1beta1.By(
                        apiVersion="infrastructure.modelplane.ai/v1alpha1",
                        kind="ServingStack",
                        resourceSelector=usagev1beta1.ResourceSelector(matchControllerRef=True),
                    ),
                    replayDeletion=True,
                ),
            ),
        )
        self.rsp.desired.resources["usage-gke-by-backend"].ready = fnv1.READY_TRUE

    def resolve_gke_backend_secrets(self, *, gke_ready: bool, backend_exists: bool) -> list[ssv1alpha1.Secret] | None:
        """Resolve secrets for the backend from GKECluster status. Falls
        back to the observed backend's spec.secrets if GKECluster secrets aren't
        available but the backend already exists."""
        gke_secrets = self.observed_gke_secrets()

        if gke_ready and gke_secrets:
            return [ssv1alpha1.Secret(type=s.type, name=s.name, key=s.key) for s in gke_secrets]

        if backend_exists:
            observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
            if observed:
                d = resource.struct_to_dict(observed.resource)
                observed_secrets = d.get("spec", {}).get("secrets", [])
                if observed_secrets:
                    return [ssv1alpha1.Secret(type=s["type"], name=s["name"], key=s["key"]) for s in observed_secrets]

        return None

    def schedulable_pools(self) -> list[v1alpha1.SchedulablePool]:
        """Derive status.schedulablePools from each pool's class and observation.

        The class declares the node's devices (DRA-style); the pool declares how
        many nodes it can have. We copy the class's devices verbatim so
        ModelDeployment.nodeSelector can match against them, and record the node
        count. Once the cluster agent has observed the pool, we also record the
        nodes it has now and how many devices are free on them, which the
        scheduler fits replicas against. Nothing here is specific to GPUs: a CPU
        pool's dra.cpu device lists like any other. System pools host no models,
        so they don't appear here.
        """
        pools = []
        for pool in self.xr.spec.nodePools or []:
            if pool.role == "System":
                continue
            cls = self.classes[pool.className]
            # Copy the class's devices verbatim, from the InferenceClass's model
            # to the InferenceCluster's. model_dump drops None fields, keeping
            # the typed attribute value objects (string/version/bool/int) one-of
            # clean. by_alias keeps DRA's wire names (bool/int) rather than the
            # generated bool_/int_ attributes.
            schedulable = v1alpha1.SchedulablePool(
                name=pool.name,
                nodes=pool.maxNodeCount or pool.nodeCount,
                devices=[
                    v1alpha1.Device.model_validate(d.model_dump(by_alias=True, exclude_none=True))
                    for d in cls.spec.devices
                ],
            )
            observed = self.observed_pool(pool.name)
            if observed is not None:
                schedulable.observedNodes = observed.nodes.total
                schedulable.nodesByFreeDevices = [
                    v1alpha1.NodesByFreeDevice.model_validate(b.model_dump(exclude_none=True))
                    for b in observed.nodesByFreeDevices or []
                ]
                # The agent reports a time once a claim has allocated devices
                # on the pool.
                if observed.lastAllocationTime is not None:
                    schedulable.lastAllocationTime = observed.lastAllocationTime
            pools.append(schedulable)
        return pools

    def observed_gke_secrets(self) -> list[gkev1alpha1.Secret] | None:
        """Read the GKECluster's status.secrets from observed state."""
        gke_observed = self.req.observed.resources.get("gke-cluster")
        if not gke_observed:
            return None
        observed_gke = gkev1alpha1.GKECluster.model_validate(resource.struct_to_dict(gke_observed.resource))
        if not observed_gke.status:
            return None
        return observed_gke.status.secrets

    def observed_gke_secret(self, secret_type: str) -> gkev1alpha1.Secret | None:
        """Read a specific secret from the observed GKECluster status."""
        gke_secrets = self.observed_gke_secrets()
        if not gke_secrets:
            return None
        return next((s for s in gke_secrets if s.type == secret_type), None)

    def observed_gateway_ca(self) -> str | None:
        """The cluster gateway's CA certificate, from the observed backend.

        Read by dict rather than through a typed model, matching
        observed_gateway_address, so it works for any backend following the
        status.gateway contract.
        """
        observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
        if not observed:
            return None
        d = resource.struct_to_dict(observed.resource)
        return d.get("status", {}).get("gateway", {}).get("caCertificate")

    def observed_gateway_address(self) -> str | None:
        """Read the backend's gateway address from observed state.
        Uses dict access instead of a typed model so it works for any
        backend that follows the status.gateway.address contract."""
        observed = self.req.observed.resources.get(BACKEND_RESOURCE_KEY)
        if not observed:
            return None
        d = resource.struct_to_dict(observed.resource)
        return d.get("status", {}).get("gateway", {}).get("address")

    def observed_cache_storage_class(self) -> str | None:
        """The effective ModelCache RWX StorageClass name, relayed up so
        ModelCache can target it without reaching into the cluster XRs.

        For provisioned clusters it comes from the backing cluster's
        status.cache.storageClassName, which reports the Modelplane-managed
        class. Vultr, Civo and UpCloud are absent: their cluster XRs report
        no cache StorageClass (none of the three has RWX storage usable for
        the cache - UpCloud's File Storage NFS has no CSI driver).
        For Existing clusters there is no cluster XR, so it's the
        user-supplied name. None until the cluster XR reports it."""
        provisioned = {
            CLUSTER_SOURCE_GKE: ("gke-cluster", gkev1alpha1.GKECluster),
            CLUSTER_SOURCE_EKS: ("eks-cluster", eksv1alpha1.EKSCluster),
            CLUSTER_SOURCE_AKS: ("aks-cluster", aksv1alpha1.AKSCluster),
            CLUSTER_SOURCE_NEBIUS: ("nebius-cluster", nebiusv1alpha1.NebiusCluster),
            CLUSTER_SOURCE_COREWEAVE: ("coreweave-cluster", coreweavev1alpha1.CoreWeaveCluster),
        }
        cluster = self.xr.spec.cluster
        if cluster.source in provisioned:
            key, model = provisioned[cluster.source]
            return self._observed_cluster_cache_class(key, model)
        if cluster.source == CLUSTER_SOURCE_EXISTING and cluster.existing and cluster.existing.cache:
            return cluster.existing.cache.storageClassName
        return None

    def _observed_cluster_cache_class(
        self,
        key: str,
        model: type[gkev1alpha1.GKECluster]
        | type[eksv1alpha1.EKSCluster]
        | type[aksv1alpha1.AKSCluster]
        | type[nebiusv1alpha1.NebiusCluster]
        | type[coreweavev1alpha1.CoreWeaveCluster],
    ) -> str | None:
        """Read status.cache.storageClassName from an observed cluster XR."""
        observed = self.req.observed.resources.get(key)
        if not observed:
            return None
        cluster = model.model_validate(resource.struct_to_dict(observed.resource))
        if cluster.status and cluster.status.cache and cluster.status.cache.storageClassName:
            return cluster.status.cache.storageClassName
        return None
