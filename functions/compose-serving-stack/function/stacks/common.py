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

"""Hand-written components on every cloud and every stack.

Modelplane's own half of the serving stack, where the Standard and
Dynamo stacks don't differ: the gateway path (Envoy Gateway, Envoy AI
Gateway and its CRDs, the Gateway API Inference Extension CRDs, the
gateway namespace, and the EnvoyProxy gateway_proxy builds from the
cloud's Service settings), the gateway's PKI (a self-signed
Issuer and trust-manager), the DRA critical-pods quotas, the cluster
agent, and the device stacks every cloud pins identically - today
dra-driver-cpu, whose nodes look the same whatever provisioned them.

The GatewayClass and Gateway are deliberately absent: they read
spec.gateway (className, hostname), which is per-cluster configuration,
so the function renders them itself.

Versions here are Modelplane's pins: this file carries what no
generator resolves - the contract surface a ModelReplica composes
against, whose versions have nothing to do with the GPU hardware (see
design/serving-stack-generation.md, "Component sources").
"""

import pathlib
from typing import Any

import yaml

from function.stacks.components import Chart, Component, Manifests

# The AI Gateway controller supplies the ext-proc extension server that
# Envoy Gateway delegates InferencePool backend resolution to, so
# HTTPRoute -> InferencePool backendRefs (disaggregated serving) route.
_AI_GATEWAY_NAMESPACE = "envoy-ai-gateway-system"
_AI_GATEWAY_REPO = "oci://docker.io/envoyproxy"
# AIGatewayRoute's streamIdleTimeout, which resets a backend that hangs
# before the first token so the request can be retried elsewhere, arrived in
# Envoy AI Gateway v1.1.0. Agent Router (Envoy AI Gateway's new name) v1.3.0
# adds the OpenAI Decisions API, /v1/decisions.
_AI_GATEWAY_VERSION = "v1.3.0"

# The header an InferenceGateway stamps the authenticated caller's identity
# onto, mapped into AI Gateway request metadata (see the ai-gateway
# component below).
_CALLER_HEADER = "x-modelplane-caller"

# The cluster gateway's cert-manager Issuer that signs its CA. Composed on
# every cluster (see the gateway-selfsigned-issuer component); fn.py's PKI
# names it as the CA certificate's issuer, so the two must agree.
SELFSIGNED_ISSUER = "modelplane-selfsigned"

# trust-manager republishes the cluster CA's certificate into a ConfigMap
# without its private key, which is what lets the control plane read the
# certificate to hand to an InferenceGateway. Modelplane's pin: it's gateway-path
# contract surface, not hardware, so no generator resolves it.
_TRUST_MANAGER_VERSION = "v0.25.0"

# Must match the namespace every cloud half installs the NVIDIA DRA
# driver into - generated and hand-written alike - so this quota lands
# where the kubelet plugin runs.
_NVIDIA_DRA_DRIVER_NAMESPACE = "nvidia-dra-driver"

# The namespace the dra-driver-cpu component below installs into; its
# critical-pods quota must land in the same place.
_CPU_DRA_DRIVER_NAMESPACE = "dra-driver-cpu"

# The cluster agent is Modelplane's own. Its chart and image share one
# repository, tagged 0.2.0 and v0.2.0 respectively, and the chart's default
# image tag is its appVersion. The schema dependency on the agent's CRDs in
# crossplane-project.yaml pins the same version.
_CLUSTER_AGENT_REPO = "oci://xpkg.upbound.io/modelplane"
_CLUSTER_AGENT_VERSION = "0.2.0"

_CRDS_DIR = pathlib.Path(__file__).parent / "crds"


def _crds(filename: str) -> list[dict[str, Any]]:
    """Load the CRDs from a YAML file vendored under stacks/crds/."""
    return [
        doc
        for doc in yaml.safe_load_all((_CRDS_DIR / filename).read_text())
        if doc and doc.get("kind") == "CustomResourceDefinition"
    ]


COMPONENTS: list[Component] = [
    Chart(
        key="envoy-gateway",
        release="mp-gateway-helm",
        namespace="envoy-gateway-system",
        chart="gateway-helm",
        repository="oci://docker.io/envoyproxy",
        # Agent Router v1.3.0 is tested against Envoy Gateway v1.10.0 with
        # Gateway API v1.6.1 (its release notes' dependency table). The chart
        # carries the Envoy Gateway and Gateway API v1.6.1 CRDs in crds/,
        # which Helm installs with a new release but never upgrades.
        version="v1.10.0",
        # cert-manager lives in every cloud half - generated or
        # hand-written - so this edge crosses the halves and resolves
        # against the joined list. Envoy Gateway needs it for its
        # webhooks.
        depends_on=["cert-manager"],
        # The extensionManager block points Envoy Gateway at the Envoy AI
        # Gateway controller's ext-proc server and declares InferencePool
        # a backend resource, so HTTPRoute -> InferencePool backendRefs
        # resolve. enableBackend turns on the Backend API the AI Gateway
        # relies on.
        values={
            "config": {
                "envoyGateway": {
                    "extensionApis": {"enableBackend": True},
                    "extensionManager": {
                        "hooks": {
                            "xdsTranslator": {
                                "translation": {
                                    "listener": {"includeAll": True},
                                    "route": {"includeAll": True},
                                    "cluster": {"includeAll": True},
                                    "secret": {"includeAll": True},
                                },
                                "post": ["Translation", "Cluster", "Route"],
                            },
                        },
                        "service": {
                            "fqdn": {
                                "hostname": f"ai-gateway-controller.{_AI_GATEWAY_NAMESPACE}.svc.cluster.local",
                                "port": 1063,
                            },
                        },
                        "backendResources": [
                            {
                                "group": "inference.networking.k8s.io",
                                "kind": "InferencePool",
                                "version": "v1",
                            },
                        ],
                    },
                },
            },
        },
    ),
    Chart(
        key="ai-gateway-crds",
        release="mp-ai-gateway-crds-helm",
        namespace=_AI_GATEWAY_NAMESPACE,
        chart="ai-gateway-crds-helm",
        repository=_AI_GATEWAY_REPO,
        version=_AI_GATEWAY_VERSION,
        # ai-gateway depends on this chart.
        wait=True,
    ),
    Chart(
        key="ai-gateway",
        release="mp-ai-gateway-helm",
        namespace=_AI_GATEWAY_NAMESPACE,
        chart="ai-gateway-helm",
        repository=_AI_GATEWAY_REPO,
        version=_AI_GATEWAY_VERSION,
        depends_on=["ai-gateway-crds"],
        # logRequestHeaderAttributes copies the caller identity into the
        # io.envoy.ai_gateway metadata namespace, so an InferenceGateway's
        # access log can read the caller from metadata rather than the
        # request header. The header is stripped before a request reaches
        # a backend Modelplane doesn't operate, so reading the log from the
        # header would lose the caller from the third-party records that
        # attribute provider spend.
        #
        # Before v1.2.0, any non-empty mapping made the PostTranslateModify
        # hook fail on a filter chain without an HTTP connection manager,
        # taking down the xDS update of a Gateway with a co-located
        # TCP/UDPRoute (envoyproxy/ai-gateway#2600). v1.2.0 skips those
        # chains (envoyproxy/ai-gateway#2601).
        values={"controller": {"logRequestHeaderAttributes": f"{_CALLER_HEADER}:caller"}},
    ),
    # Gateway API Inference Extension CRDs, providing the InferencePool
    # that disaggregated replicas front their decode endpoints with.
    # Vendored from the upstream release's manifests.yaml.
    Manifests(
        key="gaie-crds",
        manifests=_crds("gaie.yaml"),
    ),
    # Both gateways live here, with the fleet gateway's own healthz and redirect
    # routes, and nothing else provisions the namespace. The gateways' listeners
    # select routes by the modelplane.ai/namespace label, so this namespace carries
    # it too, beside the team namespaces compose-inference-cluster mirrors here.
    # Without it the gateways' own routes wouldn't attach.
    Manifests(
        key="gateway-namespace",
        manifests=[
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": "modelplane-system",
                    "labels": {"modelplane.ai/namespace": "modelplane-system"},
                },
            },
        ],
    ),
    # The cluster gateway's mTLS trust anchor. A self-signed Issuer signs the
    # per-cluster CA (fn.py's compose_gateway_pki), which signs the gateway's
    # serving certificate. Every cluster's gateway CA roots in it.
    # Ordered after cert-manager (its CRDs and admission webhook) and the
    # namespace it lives in.
    Manifests(
        key="gateway-selfsigned-issuer",
        depends_on=["cert-manager", "gateway-namespace"],
        manifests=[
            {
                "apiVersion": "cert-manager.io/v1",
                "kind": "Issuer",
                "metadata": {"name": SELFSIGNED_ISSUER, "namespace": "modelplane-system"},
                "spec": {"selfSigned": {}},
            },
        ],
    ),
    # trust-manager republishes the cluster CA's certificate into a ConfigMap
    # without its private key, so the control plane reads the certificate
    # through a Bundle (fn.py's compose_gateway_pki) rather than the Secret that
    # holds the key too.
    #
    # Ordered after the self-signed Issuer, not just cert-manager: this chart
    # ships its own Issuer and Certificate for its webhook, and Helm applies
    # custom resources last, so installed alongside cert-manager they lose a
    # race with its validating webhook and the release fails terminally
    # (nothing sets rollbackLimit). An Issuer we composed reporting Ready proves
    # the same webhook admits the same kind, and a component's install gate
    # waits for exactly that.
    Chart(
        key="trust-manager",
        release="mp-trust-manager",
        namespace="modelplane-system",
        chart="trust-manager",
        repository="oci://quay.io/jetstack/charts",
        version=_TRUST_MANAGER_VERSION,
        depends_on=["gateway-selfsigned-issuer"],
        values={
            # Kept because the Bundles are Objects owned by other XRs, and an
            # Object whose CRD has gone can't be observed, so it never
            # finalizes.
            "crds": {"enabled": True, "keep": True},
            "app": {"trust": {"namespace": "modelplane-system"}},
            # The default package is a public-CA trust store, for Bundles that
            # set useDefaultCAs. These trust one private CA each, so disabling
            # it drops an init container and the image pull it waits on.
            "defaultPackage": {"enabled": False},
        },
    ),
    # The DRA driver's kubelet plugin runs at system-node-critical
    # priority. GKE only admits such pods in a namespace whose
    # ResourceQuota permits those priority classes; without it the
    # daemonset gets FailedCreate and never publishes ResourceSlices.
    # Laid down wherever the NVIDIA stack installs: it only grants
    # headroom, so it's harmless on clusters that don't restrict them,
    # but the tag keeps it off clusters where nothing creates the
    # nvidia-dra-driver namespace, where the Object could never apply.
    Manifests(
        key="dra-driver-critical-pods-quota",
        dra_drivers=["gpu.nvidia.com"],
        manifests=[
            {
                "apiVersion": "v1",
                "kind": "ResourceQuota",
                "metadata": {
                    "name": "allow-critical-pods",
                    "namespace": _NVIDIA_DRA_DRIVER_NAMESPACE,
                },
                "spec": {
                    "hard": {"pods": "1000"},
                    "scopeSelector": {
                        "matchExpressions": [
                            {
                                "operator": "In",
                                "scopeName": "PriorityClass",
                                "values": [
                                    "system-node-critical",
                                    "system-cluster-critical",
                                ],
                            },
                        ],
                    },
                },
            },
        ],
    ),
    # Publishes each CPU node's cores as DRA devices and registers the
    # dra.cpu DeviceClass CPU classes claim through: one device per NUMA
    # node (the chart's default grouped mode), with the node's
    # allocatable CPUs as consumable capacity. A claimed device pins the
    # engine container to a cpuset. Pinned here because a CPU node needs
    # the same driver whatever provisioned it, so every cloud - Existing
    # included - installs the one pin. The nodeSelector keeps it to CPU
    # pools, which every cluster composition labels modelplane.ai/cpu;
    # the tolerations are set because the chart's default is a keyless
    # wildcard, which AKS rejects at admission and the e2e toleration
    # audit flags - the CPU taint is the only one the selector can land
    # the driver behind. reservedCPUs holds cores 0-1 back for the OS
    # and kubelet, so a class's capacity.cpu is the node's vCPUs less
    # two - a fixed, documented value rather than a per-pool knob
    # someone must keep in step with the class by hand.
    Chart(
        key="dra-driver-cpu",
        release="mp-dra-driver-cpu",
        namespace=_CPU_DRA_DRIVER_NAMESPACE,
        chart="dra-driver-cpu",
        repository="oci://registry.k8s.io/dra-driver-cpu/charts",
        version="0.3.0",
        dra_drivers=["dra.cpu"],
        values={
            "nodeSelector": {"modelplane.ai/cpu": "true"},
            "tolerations": [
                {"key": "modelplane.ai/cpu", "operator": "Exists", "effect": "NoSchedule"},
            ],
            "driverConfig": {"reservedCPUs": "0-1"},
        },
    ),
    # dra-driver-cpu's daemonset runs at system-node-critical priority
    # like the NVIDIA kubelet plugin above, so its namespace needs the
    # same quota on GKE.
    Manifests(
        key="dra-driver-cpu-critical-pods-quota",
        dra_drivers=["dra.cpu"],
        manifests=[
            {
                "apiVersion": "v1",
                "kind": "ResourceQuota",
                "metadata": {
                    "name": "allow-critical-pods",
                    "namespace": _CPU_DRA_DRIVER_NAMESPACE,
                },
                "spec": {
                    "hard": {"pods": "1000"},
                    "scopeSelector": {
                        "matchExpressions": [
                            {
                                "operator": "In",
                                "scopeName": "PriorityClass",
                                "values": [
                                    "system-node-critical",
                                    "system-cluster-critical",
                                ],
                            },
                        ],
                    },
                },
            },
        ],
    ),
    # The cluster agent reports the free devices on each pool's nodes,
    # and whether each replica's pods have scheduled, in the status of the
    # PoolObservations compose-inference-cluster creates and the
    # ReplicaObservations compose-model-replica creates. The fleet scheduler
    # places replicas by what it reports. It counts a node with a
    # NoSchedule or NoExecute taint not in toleratedTaints as
    # unschedulable, so the list must match the taints engine pods
    # tolerate: compose-model-replica's _POOL_TOLERATIONS.
    Chart(
        key="cluster-agent",
        release="mp-cluster-agent",
        namespace="modelplane-system",
        chart="cluster-agent",
        repository=_CLUSTER_AGENT_REPO,
        version=_CLUSTER_AGENT_VERSION,
        values={
            "toleratedTaints": [
                "nvidia.com/gpu:NoSchedule",
                "amd.com/gpu:NoSchedule",
                "modelplane.ai/cpu:NoSchedule",
            ],
        },
        depends_on=["gateway-namespace"],
    ),
]


def gateway_proxy(service: dict[str, Any]) -> Manifests:
    """The EnvoyProxy the GatewayClass references, configuring the
    LoadBalancer Service of every gateway on the cluster.

    service is the cloud's settings for that Service, a subset of Envoy
    Gateway's KubernetesServiceSpec. The cluster gateway uses this EnvoyProxy
    as is, and compose-inference-gateway's EnvoyProxy merges onto it, which
    gives both gateways' Services these settings.

    externalTrafficPolicy is pinned to Cluster over whatever service says.
    Envoy Gateway defaults it to Local, which some clouds' load balancers
    reject (Nebius returns SyncLoadBalancerFailed and never assigns an
    external IP). Cluster is accepted by every cloud Modelplane runs on, and
    neither gateway needs client source-IP preservation. A CKS webhook sets
    Local regardless, which CKS's load balancers accept.
    """
    return Manifests(
        key="gateway-proxy",
        depends_on=["gateway-namespace"],
        manifests=[
            {
                "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                "kind": "EnvoyProxy",
                "metadata": {"name": "cluster-gateway", "namespace": "modelplane-system"},
                "spec": {
                    "provider": {
                        "type": "Kubernetes",
                        "kubernetes": {
                            "envoyService": {**service, "externalTrafficPolicy": "Cluster"},
                        },
                    },
                },
            },
        ],
    )
