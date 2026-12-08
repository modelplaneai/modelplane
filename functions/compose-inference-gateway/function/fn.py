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

"""Compose the InferenceGateway: the front door for inference requests.

The gateway runs on an InferenceCluster, using the Envoy Gateway, Envoy AI
Gateway, cert-manager and trust-manager its serving stack installs.

A cluster hosts at most one InferenceGateway, because the objects it composes
there have fixed names, so a second would overwrite the first. Where two
InferenceGateways name one cluster one wins (see owns_cluster) and the other
reports ClusterAlreadyHasGateway.

What a request meets here, in order: TLS terminates on the listener; the
caller's key is matched against the Secrets auth selects and resolved to an
identity stamped on the request; the model named in the body picks an
AIGatewayRoute that compose-model-route composed for a ModelService; and that
route's backends, also composed there, translate the request for whichever
endpoint wins. This function owns everything gateway-scoped, and nothing
per-service.
"""

import copy
import ipaddress
import json
import re

import grpc
from crossplane.function import logging, request, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.inferencegateway import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

# Condition types this function sets on the InferenceGateway.
CONDITION_TYPE_GATEWAY_READY = "GatewayReady"

CONDITION_REASON_GATEWAY_PROGRAMMED = "GatewayProgrammed"
CONDITION_REASON_WAITING_FOR_CLUSTER = "WaitingForCluster"
CONDITION_REASON_WAITING_FOR_GATEWAY = "WaitingForGateway"
CONDITION_REASON_WAITING_FOR_AI_GATEWAY_ROUTE = "WaitingForAIGatewayRoute"
CONDITION_REASON_WAITING_FOR_ENVOY_DEPLOYMENT = "WaitingForEnvoyDeployment"
CONDITION_REASON_CLUSTER_TAKEN = "ClusterAlreadyHasGateway"
CONDITION_REASON_SECRETS_MISSING = "SecretsMissing"
CONDITION_REASON_AUTH_NOT_ACCEPTED = "CallerAuthNotAccepted"

# Namespace every composed object lands in on the gateway's cluster. The
# ServingStack already creates it there.
REMOTE_NAMESPACE = "modelplane-system"

# The label every namespace holding routes for this gateway carries: the team
# namespaces compose-inference-cluster mirrors here, and modelplane-system itself,
# which holds the gateway's own healthz and redirect routes. The listeners select
# on it, so a route attaches from any of them. A cross-function contract with
# compose-inference-cluster and compose-serving-stack, which labels
# modelplane-system.
_NS_LABEL = "modelplane.ai/namespace"

# The namespace on the control plane holding a gateway's Secrets: caller keys
# and TLS certificates. An InferenceGateway is cluster-scoped, so it has no
# namespace of its own to read them from.
CONTROL_PLANE_NAMESPACE = "modelplane-system"

# Names of the objects composed onto the gateway's cluster. One InferenceGateway
# per cluster, so these are fixed names rather than derived from the XR's.
_GATEWAY_NAME = "inference-gateway"
_HEALTHZ_NAME = "inference-gateway-healthz"
_CALLERS_NAME = "inference-gateway-callers"
_FAILOVER_NAME = "inference-gateway-failover"
_CLIENT_TRAFFIC_NAME = "inference-gateway-client-traffic"
_REDIRECT_NAME = "inference-gateway-redirect"
_AI_GATEWAY_ANCHOR_NAME = "inference-gateway-anchor"
_AI_GATEWAY_ANCHOR_HEADER = "x-modelplane-gateway-anchor"
_AI_GATEWAY_ANCHOR_HEADER_VALUE = "true"

# Where Envoy Gateway runs the Gateway's proxy, and the name the EnvoyProxy pins
# its Deployment to. Envoy Gateway otherwise names it with a hash, which
# readiness would have to track to observe it.
_ENVOY_GATEWAY_NAMESPACE = "envoy-gateway-system"
_ENVOY_DEPLOYMENT_NAME = "envoy-modelplane-system-inference-gateway"

# UpCloud's cloud controller reads a load balancer's configuration from this
# annotation on the LoadBalancer Service (see _envoy_service).
_UPCLOUD_LB_CONFIG_ANNOTATION = "service.beta.kubernetes.io/upcloud-load-balancer-config"

# The Gateway's listener names. When the gateway terminates TLS, inference binds
# to the HTTPS listener alone (compose-model-route sets the AIGatewayRoute's
# sectionName to match), so a caller's credentials never cross the wire in the
# clear; :80 then carries only /healthz and a redirect to :443.
_LISTENER_HTTP = "http"
_LISTENER_HTTPS = "https"

# The GatewayClass the ServingStack installs. Its XRD defaults className to
# this, and a cluster hosting an InferenceGateway is one the ServingStack has
# already reconciled, so the class exists.
_GATEWAY_CLASS = "envoy"

# The header the gateway stamps the resolved caller identity onto. Requests to
# an endpoint Modelplane doesn't operate have it removed again, by the
# AIServiceBackend compose-model-route composes for that endpoint.
_CALLER_HEADER = "x-modelplane-caller"

# Where the gateway serves each API. These follow the AI Gateway chart's
# endpointConfig defaults (rootPrefix "/", openai "", anthropic "/anthropic"),
# which the ServingStack leaves alone.
_OPENAI_PREFIX = "/v1"
_ANTHROPIC_PREFIX = "/anthropic/v1"

# The path a geo-DNS record or a fronting edge health checks to decide whether
# this gateway is in rotation.
_HEALTHZ_PATH = "/healthz"

# The cluster gateway serves HTTPS here. The resolving Service and its
# EndpointSlice carry the port so it reads coherently, though Envoy resolves the
# name to an address and connects on the Backend's own port regardless.
_CLUSTER_GATEWAY_PORT = 443

# This gateway's own PKI, issued by cert-manager on its cluster, which the
# serving stack installs there. A composition function runs on every reconcile
# and must be a pure function of its inputs, so it can't generate key material.
#
# A self-signed issuer signs a CA, published both as a ClusterIssuer and, via a
# Bundle, as its certificate in status. compose-model-route issues a client
# certificate from the ClusterIssuer into each team's namespace, which the
# gateway presents to a cluster gateway. Every InferenceCluster accepts client
# certificates from this CA. The CA's private key never leaves this cluster.
_SELFSIGNED_ISSUER = "inference-gateway-selfsigned"
_CLIENT_CA_ISSUER = "inference-gateway-ca"
_CLIENT_CA_SECRET = "inference-gateway-ca"

# The trust-manager Bundle republishing the client CA's certificate, and so also
# the ConfigMap it syncs, which is what the control plane reads. See
# compose_client_pki.
_CLIENT_CA_BUNDLE = "inference-gateway-ca"

# A cert-manager Certificate is Ready once it has issued.
_CERTIFICATE_READY_CEL = (
    "has(object.status) && has(object.status.conditions) && "
    "object.status.conditions.exists(c, c.type == 'Ready' && c.status == 'True')"
)

# A trust-manager Bundle is Synced once it has written its target ConfigMaps.
_BUNDLE_SYNCED_CEL = (
    "has(object.status) && has(object.status.conditions) && "
    "object.status.conditions.exists(c, c.type == 'Synced' && c.status == 'True')"
)

# A Gateway is ready once it has an address to hand out.
_GATEWAY_READY_CEL = "has(object.status) && has(object.status.addresses) && object.status.addresses.size() > 0"

# A Gateway API policy reports acceptance per attachment, under
# status.ancestors[].conditions rather than status.conditions.
_POLICY_ACCEPTED_CEL = (
    "has(object.status) && has(object.status.ancestors) && "
    "object.status.ancestors.exists(a, has(a.conditions) && "
    "a.conditions.exists(c, c.type == 'Accepted' && c.status == 'True'))"
)

# An AIGatewayRoute reports acceptance under status.conditions, unlike a Gateway
# API policy.
_AI_GATEWAY_ROUTE_ACCEPTED_CEL = (
    "has(object.status) && has(object.status.conditions) && "
    "object.status.conditions.exists(c, c.type == 'Accepted' && c.status == 'True')"
)

# AI Gateway writes its ext-proc config hash to the proxy's pod template once a
# route is attached, and its webhook injects the ext-proc into every pod created
# while one is. The anchor route keeps one attached, so every pod runs the
# ext-proc once the template carries the hash and no pod predates it. One
# available pod is enough, so a drained or evicted pod doesn't take the gateway
# out of readiness while the other serves.
_ENVOY_DEPLOYMENT_ROLLED_OUT_CEL = (
    "has(object.spec.template.metadata.annotations) && "
    "'aigateway.envoyproxy.io/extproc-config-hash' in object.spec.template.metadata.annotations && "
    "has(object.status) && "
    "has(object.status.observedGeneration) && object.status.observedGeneration >= object.metadata.generation && "
    "has(object.status.updatedReplicas) && has(object.status.replicas) && "
    "object.status.updatedReplicas == object.status.replicas && "
    "has(object.status.availableReplicas) && object.status.availableReplicas > 0"
)

# Kubernetes injects ndots:5 into every pod, which tells the resolver to try each
# search domain before a name with fewer than five dots. Every hostname this
# gateway resolves has fewer: a provider like api.together.xyz has two, a cluster
# gateway's name three or four. So each lookup first issues one query per search
# domain, and any that a cluster's upstream resolver answers slowly or not at all
# stalls the whole resolution. Envoy then warms the cluster with no endpoints and
# answers 503, having logged only DNS timeouts.
#
# ndots:1 makes these names absolute, so the search domains are skipped. It costs
# the ability to reach a bare single-label name, which no backend uses.
#
# Envoy Gateway has no field for a pod's dnsConfig, so this goes through its
# deployment patch.
_NDOTS_PATCH = {"spec": {"template": {"spec": {"dnsConfig": {"options": [{"name": "ndots", "value": "1"}]}}}}}

# Two proxy pods, so one restarting, being evicted or rolling during an upgrade
# doesn't take the gateway down. They prefer separate nodes and zones rather than
# requiring them, since a cluster that only hosts a gateway may have one small
# node, and a disruption budget stops a drain evicting both at once.
_PROXY_REPLICAS = 2

# The labels Envoy Gateway puts on this Gateway's proxy pods, which is what
# spreading them selects on.
_PROXY_POD_LABELS = {
    "gateway.envoyproxy.io/owning-gateway-name": _GATEWAY_NAME,
    "gateway.envoyproxy.io/owning-gateway-namespace": REMOTE_NAMESPACE,
}

# How long a stopping proxy pod keeps serving requests already in flight, and
# the default for spec.proxy.drainTimeout. It matches the ModelService default
# request timeout, so a response started just before a restart can finish
# unless its service allows longer. Envoy Gateway adds five minutes to it for
# the pod's termination grace period; the same margin is applied here, so an
# explicit drainTimeout moves the grace period with it.
_DRAIN_TIMEOUT = "300s"

# The margin Envoy Gateway adds to the drain timeout for the pod's termination
# grace period, past the draining itself.
_GRACE_MARGIN = 300


def _seconds(duration: str) -> int:
    """A Kubernetes duration string as seconds. Only the units the XRD's
    drainTimeout pattern admits: hours, minutes, seconds, milliseconds."""
    total = 0
    for value, unit in re.findall(r"([0-9]+)(h|m|s|ms)", duration):
        total += int(value) * {"h": 3600, "m": 60, "s": 1, "ms": 0}[unit]
    return total


# The metadata namespace the AI Gateway's ext-proc writes per-request values to.
_AI_METADATA = "io.envoy.ai_gateway"


def _md(key: str) -> str:
    """An access log command operator reading one AI Gateway metadata key."""
    return f"%DYNAMIC_METADATA({_AI_METADATA}:{key})%"


# One usage record per request, attributing its tokens to a caller. Engine
# metrics are per-model, with no caller dimension.
#
# The token counts come from metadata rather than the response body because the
# ext-proc has already parsed them, including from a streamed response's final
# usage frame, which it asks the backend for on our behalf.
#
# The caller comes from metadata for a different reason. The header carrying it
# is removed before a request reaches a backend Modelplane doesn't operate, so
# as not to disclose a tenant to a third-party provider. Reading the header here
# would drop the caller from the records that price provider spend.
_USAGE_RECORD = {
    "caller": _md("caller"),
    "service": "%REQ(X-AI-EG-MODEL)%",
    # The AIServiceBackend that served, as "<namespace>/<name>". That is a
    # ModelRoute's copy of a ModelEndpoint rather than the endpoint itself: it
    # sits in the team's mirrored namespace, named child_name(<route>,
    # <endpoint>). The ModelEndpoint's own identity isn't available to the
    # gateway: it has no notion of one. Joining a record back to a ModelEndpoint
    # therefore means recomputing that name from the route and the endpoint.
    "endpoint": _md("ai_service_backend_name"),
    "served_model": _md("model_name_override"),
    "response_model": _md("response_model"),
    "input_tokens": _md("llm_input_token"),
    "output_tokens": _md("llm_output_token"),
    "total_tokens": _md("llm_total_token"),
    "status": "%RESPONSE_CODE%",
    "duration_ms": "%DURATION%",
    "start_time": "%START_TIME%",
}


def _name(md) -> str:  # noqa: ANN001  # generated ObjectMeta models vary by kind
    """The name of a resource, from its generated ObjectMeta."""
    return md.name if md and md.name else ""


_IP_VERSION_6 = 6


def _ip_version(address: str) -> int | None:
    """The IP version of an address, or None if it isn't an IP literal.

    A cluster gateway's address is either an IP literal or a load balancer's own
    DNS name, and the two are resolved differently.
    """
    try:
        return ipaddress.ip_address(address).version
    except ValueError:
        return None


def _url_host(address: str) -> str:
    """An address as it appears in a URL authority, IPv6 bracketed.

    A bare IPv6 literal collides with the port separator in a URL, so it has to
    be wrapped in brackets; a hostname or IPv4 literal is used unchanged.
    """
    return f"[{address}]" if _ip_version(address) == _IP_VERSION_6 else address


def _k8s_object(provider_config: str, manifest: dict, *, ready_when: str | None = None) -> k8sobjv1alpha1.Object:
    """Wrap a manifest in a provider-kubernetes Object for the gateway's cluster.

    The Object's own namespace is set explicitly because an InferenceGateway is
    cluster-scoped, and Crossplane only defaults a composed namespaced
    resource's namespace from a namespaced composite. Left unset, every reconcile
    fails with "an empty namespace may not be set when a resource name is
    provided" before composing anything.

    Readiness defaults to SuccessfulCreate, which suits Secrets and other
    objects with no runtime status worth waiting on. ready_when derives it from
    a CEL query over the observed object.
    """
    readiness = (
        k8sobjv1alpha1.Readiness(policy="DeriveFromCelQuery", celQuery=ready_when)
        if ready_when is not None
        else k8sobjv1alpha1.Readiness(policy="SuccessfulCreate")
    )
    return k8sobjv1alpha1.Object(
        metadata=metav1.ObjectMeta(namespace=CONTROL_PLANE_NAMESPACE),
        spec=k8sobjv1alpha1.Spec(
            providerConfigRef=k8sobjv1alpha1.ProviderConfigRef(
                kind="ClusterProviderConfig",
                name=provider_config,
            ),
            readiness=readiness,
            forProvider=k8sobjv1alpha1.ForProvider(manifest=manifest),
        ),
    )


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
        Composer(req, rsp).compose()
        return rsp


class Composer:
    def __init__(self, req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse) -> None:
        self.req = req
        self.rsp = rsp
        self.xr = v1alpha1.InferenceGateway(**resource.struct_to_dict(req.observed.composite.resource))
        self.cluster: icv1alpha1.InferenceCluster | None = None
        self.caller_secrets: list[dict] = []
        self.tls_secrets: list[dict] = []

    def compose(self) -> None:
        if not self.resolve_inputs():
            return
        self.resolve_secrets()
        self.compose_secrets()
        self.compose_envoy_proxy()
        self.compose_envoy_deployment()
        self.compose_gateway()
        self.compose_ai_gateway_anchor()
        self.compose_client_pki()
        self.compose_cluster_names()
        self.compose_caller_auth()
        self.compose_failover_policy()
        self.compose_client_traffic_policy()
        self.compose_healthz()
        self.compose_redirect()
        self.write_status()
        self.mark_ready()
        self.derive_conditions()

    def mark_ready(self) -> None:
        """Mark each composed resource ready once its observed counterpart is.

        The composition pipeline has no auto-ready function, so a composed
        resource is Ready only when this function says so.
        """
        for key, res in self.rsp.desired.resources.items():
            if resource.get_condition(self.req.observed.resources.get(key), "Ready").status == "True":
                res.ready = fnv1.READY_TRUE

    def resolve_inputs(self) -> bool:
        """Require the gateway's cluster, its Secrets, and the other gateways.

        Returns False, having set conditions, only when the cluster can't be
        resolved or is owned by another gateway: without its ClusterProviderConfig
        there is nowhere to compose. A missing Secret doesn't gate here (see
        resolve_secrets).
        """
        # Every InferenceGateway, to settle which one owns this cluster.
        response.require_resources(
            self.rsp,
            name="gateways",
            api_version="modelplane.ai/v1alpha1",
            kind="InferenceGateway",
        )
        # Every InferenceCluster: this gateway's own, for its ProviderConfig and
        # to settle ownership, and the rest to resolve each cluster gateway's name
        # to its address here (see compose_cluster_names).
        response.require_resources(
            self.rsp,
            name="clusters",
            api_version="modelplane.ai/v1alpha1",
            kind="InferenceCluster",
        )
        api_key = self.xr.spec.auth.apiKey if self.xr.spec.auth else None
        if api_key:
            response.require_resources(
                self.rsp,
                name="caller-secrets",
                api_version="v1",
                kind="Secret",
                namespace=CONTROL_PLANE_NAMESPACE,
                match_labels=dict(api_key.secretSelector.matchLabels),
            )
        for i, ref in enumerate(self.xr.spec.tls.certificateRefs if self.xr.spec.tls else []):
            response.require_resources(
                self.rsp,
                name=f"tls-secret-{i}",
                api_version="v1",
                kind="Secret",
                namespace=CONTROL_PLANE_NAMESPACE,
                match_name=ref.name,
            )

        # A requirement key is absent until it resolves, which is how the SDK
        # distinguishes unresolved from resolved-empty.
        if "clusters" not in self.req.required_resources or "gateways" not in self.req.required_resources:
            self.not_ready(
                CONDITION_REASON_WAITING_FOR_CLUSTER,
                "Waiting for the gateway's cluster and the other gateways to resolve",
            )
            return False

        for c in request.get_required_resources(self.req, "clusters"):
            cluster = icv1alpha1.InferenceCluster.model_validate(c)
            if _name(cluster.metadata) == self.xr.spec.clusterName:
                self.cluster = cluster
                break
        if self.cluster is None:
            self.not_ready(
                CONDITION_REASON_WAITING_FOR_CLUSTER,
                f"InferenceCluster {self.xr.spec.clusterName} does not exist",
            )
            return False

        if not self.owns_cluster():
            return False

        if not (
            self.cluster.status and self.cluster.status.providerConfigRef and self.cluster.status.providerConfigRef.name
        ):
            self.not_ready(
                CONDITION_REASON_WAITING_FOR_CLUSTER,
                f"InferenceCluster {self.xr.spec.clusterName} has not published a providerConfigRef",
            )
            return False

        return True

    def owns_cluster(self) -> bool:
        """Whether this gateway is the one that runs on its cluster.

        Two gateways on one cluster would compose the same fixed-name objects
        and overwrite each other, so the incumbent wins: whichever already has
        an address keeps it, and a gateway created later reports
        ClusterAlreadyHasGateway. Taking the cluster over would delete the
        incumbent's Gateway and bring its load balancer back on a different
        address.

        With no incumbent, the oldest wins, and the lowest name breaks a tie in
        creation time. Both are stable across reconciles and identical in every
        gateway's function.
        """
        mine = _name(self.xr.metadata)
        rivals: list[tuple[int, str, str]] = []
        for g in request.get_required_resources(self.req, "gateways"):
            gw = v1alpha1.InferenceGateway.model_validate(g)
            if gw.spec.clusterName != self.xr.spec.clusterName:
                continue
            serving = bool(gw.status and gw.status.address)
            # creationTimestamp is a RootModel wrapping a datetime, so age
            # comes off the datetime it holds. An unset one sorts oldest,
            # which only happens before the API server has stamped it.
            stamp = gw.metadata.creationTimestamp if gw.metadata else None
            created = stamp.root.isoformat() if stamp else ""
            # Sorts incumbents first, then by age, then by name.
            rivals.append((0 if serving else 1, created, _name(gw.metadata)))
        rivals.sort()
        if rivals and rivals[0][2] != mine:
            self.not_ready(
                CONDITION_REASON_CLUSTER_TAKEN,
                f"InferenceCluster {self.xr.spec.clusterName} already hosts InferenceGateway {rivals[0][2]}",
            )
            return False
        return True

    def resolve_secrets(self) -> None:
        """Resolve the caller-key and TLS Secrets this gateway propagates.

        A missing Secret keeps the gateway from reporting ready (see
        derive_conditions) but doesn't gate the composition: withdrawing the
        Gateway to wait for it would delete its load balancer and move the
        address callers use. A missing TLS Secret leaves the HTTPS listener
        unprogrammed; missing caller keys leave the auth policy denying every
        request, see compose_caller_auth.
        """
        if self.xr.spec.auth:
            # Sorted by name because order decides which key wins: when two
            # Secrets hold the same caller name, Envoy Gateway keeps the one
            # listed first and silently skips the rest. Unsorted, the winner
            # would depend on the order the API server happens to list them in.
            self.caller_secrets = sorted(
                request.get_required_resources(self.req, "caller-secrets"),
                key=lambda s: s["metadata"]["name"],
            )
        for i, _ in enumerate(self.xr.spec.tls.certificateRefs if self.xr.spec.tls else []):
            found = request.get_required_resources(self.req, f"tls-secret-{i}")
            if found:
                self.tls_secrets.append(found[0])

    @property
    def pc(self) -> str:
        """The ClusterProviderConfig targeting the gateway's cluster."""
        assert self.cluster and self.cluster.status and self.cluster.status.providerConfigRef
        return self.cluster.status.providerConfigRef.name or ""

    def _gateway_listeners(self) -> list[dict]:
        """The Gateway's listeners: HTTP on 80 always, HTTPS on 443 when
        the gateway terminates TLS.

        compose_gateway composes these, and _envoy_service derives
        UpCloud's load balancer frontends from the same list, so a
        listener added here reaches both.
        """
        allowed = {
            "namespaces": {
                "from": "Selector",
                "selector": {"matchExpressions": [{"key": _NS_LABEL, "operator": "Exists"}]},
            }
        }
        listeners: list[dict] = [
            {
                "name": _LISTENER_HTTP,
                "protocol": "HTTP",
                "port": 80,
                "allowedRoutes": allowed,
            }
        ]
        if self.xr.spec.tls:
            listeners.append(
                {
                    "name": _LISTENER_HTTPS,
                    "protocol": "HTTPS",
                    "port": 443,
                    "tls": {
                        "mode": "Terminate",
                        "certificateRefs": [{"name": r.name} for r in self.xr.spec.tls.certificateRefs],
                    },
                    "allowedRoutes": allowed,
                }
            )
        return listeners

    def _envoy_service(self) -> dict:
        """This gateway's LoadBalancer Service settings, merged over what
        the GatewayClass-level EnvoyProxy already says.

        The Service name is pinned on every cloud, keeping this one code
        path with only the annotation depending on the cloud. On UpCloud
        the pin is load-bearing: the controller truncates
        <cluster UUID>-<namespace>-<Service name> to 64 characters with
        no unique suffix (upcloud-cloud-controller-manager#14), the
        generated envoy-modelplane-system-* names agree on everything the
        truncation keeps, and every load balancer after the first fails
        with RESOURCE_ALREADY_EXISTS. This name differs from the cluster
        gateway's within what the truncation keeps.

        On UpCloud the Service also carries the load balancer config
        annotation with a TCP frontend per listener. The controller
        matches config frontends to Service ports by name (Envoy Gateway
        names a port <protocol>-<port>), and the class-level config from
        the serving stack names only the cluster gateway's https-443
        port - this gateway's ports differ, so it carries its own list.
        The override replaces the class-level JSON value whole, so a key
        added to the stack's UpCloud config (stacks/clouds/upcloud.py)
        must be mirrored here.
        """
        service: dict = {"name": _GATEWAY_NAME}
        if self.cluster and self.cluster.spec.cluster.source == "UpCloud":
            frontends = [
                {"name": f"{listener['protocol'].lower()}-{listener['port']}", "mode": "tcp"}
                for listener in self._gateway_listeners()
            ]
            service["annotations"] = {_UPCLOUD_LB_CONFIG_ANNOTATION: json.dumps({"frontends": frontends})}
        return service

    def compose_secrets(self) -> None:
        """Copy the gateway's Secrets to its cluster.

        The data is copied verbatim, base64 and all, so re-encoding can't
        corrupt a value. Caller keys land under a prefixed name; each certificate
        keeps the name the XR referenced it by, since the Gateway's
        certificateRefs name them.

        Keyed by the source Secret's name, not its position in the selector
        results, which the API server doesn't order stably.
        """
        for secret in self.caller_secrets:
            src = secret.get("metadata", {}).get("name", "")
            resource.update(
                self.rsp.desired.resources[f"caller-secret-{src}"],
                _k8s_object(
                    self.pc,
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": f"callers-{src}", "namespace": REMOTE_NAMESPACE},
                        "type": "Opaque",
                        "data": secret.get("data", {}),
                    },
                ),
            )
        for secret in self.tls_secrets:
            src = secret.get("metadata", {}).get("name", "")
            resource.update(
                self.rsp.desired.resources[f"tls-secret-{src}"],
                _k8s_object(
                    self.pc,
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": src, "namespace": REMOTE_NAMESPACE},
                        "type": "kubernetes.io/tls",
                        "data": secret.get("data", {}),
                    },
                ),
            )

    def compose_envoy_proxy(self) -> None:
        """An EnvoyProxy configuring this gateway's proxy pods and its
        usage-record access log.

        Attached to the Gateway rather than the GatewayClass, because the class
        is shared with the cluster gateway, whose per-pod routing has nothing to
        log here. It merges onto the GatewayClass's EnvoyProxy rather than
        replacing it, so this gateway's LoadBalancer Service gets what the
        serving stack configures there: the Service settings the cluster's
        cloud needs, and the externalTrafficPolicy pin.

        spec.proxy sets how the pods shut down and roll out. drainTimeout moves
        with a matching termination grace period, so a long-lived stream never
        outlives its pod: the API server would kill the pod before Envoy
        finished draining it, making a raised drainTimeout inert. maxSurge and
        maxUnavailable go to the Deployment's rollout strategy only when set,
        since an explicit strategy, even one matching Envoy Gateway's default,
        changes nothing today and could pin a default that later beats one they
        improve.

        Every token field reads request metadata rather than a header or the
        response body. The AI Gateway's ext-proc writes the counts there, having
        also asked the backend for usage on streamed responses, which otherwise
        report none. The caller is read from metadata for a different reason:
        the header carrying it is removed before the request reaches a
        third-party backend, so a log reading the header would drop the caller
        from the records that attribute provider spend.

        The envoyService block pins the Service name on every cloud and,
        on UpCloud, carries the per-listener load balancer config the
        class-level EnvoyProxy can't know (see _envoy_service).
        """
        proxy = self.xr.spec.proxy
        drain = proxy.drainTimeout if proxy else None
        grace = _seconds(drain) + _GRACE_MARGIN if drain else None
        patch: dict = copy.deepcopy(_NDOTS_PATCH)
        if grace is not None:
            patch["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] = grace
        deployment: dict = {
            "replicas": _PROXY_REPLICAS,
            "patch": {"type": "StrategicMerge", "value": patch},
        }
        if proxy and (proxy.maxSurge is not None or proxy.maxUnavailable is not None):
            strategy: dict = {"type": "RollingUpdate"}
            if proxy.maxSurge is not None:
                strategy["maxSurge"] = proxy.maxSurge
            if proxy.maxUnavailable is not None:
                strategy["maxUnavailable"] = proxy.maxUnavailable
            deployment["strategy"] = strategy
        resource.update(
            self.rsp.desired.resources["envoy-proxy"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "EnvoyProxy",
                    "metadata": {"name": _GATEWAY_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "mergeType": "StrategicMerge",
                        "provider": {
                            "type": "Kubernetes",
                            "kubernetes": {
                                "envoyService": self._envoy_service(),
                                "envoyDeployment": {
                                    "name": _ENVOY_DEPLOYMENT_NAME,
                                    **deployment,
                                    "pod": {
                                        "topologySpreadConstraints": [
                                            {
                                                "maxSkew": 1,
                                                "topologyKey": key,
                                                "whenUnsatisfiable": "ScheduleAnyway",
                                                "labelSelector": {"matchLabels": _PROXY_POD_LABELS},
                                            }
                                            for key in ("kubernetes.io/hostname", "topology.kubernetes.io/zone")
                                        ]
                                    },
                                },
                                "envoyPDB": {"maxUnavailable": 1},
                            },
                        },
                        "shutdown": {"drainTimeout": drain or _DRAIN_TIMEOUT},
                        "telemetry": {
                            "accessLog": {
                                "settings": [
                                    {
                                        "format": {
                                            "type": "JSON",
                                            "json": _USAGE_RECORD,
                                        },
                                        "sinks": [{"type": "File", "file": {"path": "/dev/stdout"}}],
                                    }
                                ]
                            }
                        },
                    },
                },
            ),
        )

    def compose_envoy_deployment(self) -> None:
        """Observe the Deployment Envoy Gateway runs the Gateway's proxy as, so
        GatewayReady can wait for its pods to run AI Gateway's ext-proc.

        Watched, so provider-kubernetes updates the Object as soon as the
        Deployment changes rather than on its next poll, and the gateway doesn't
        stay ready through a later rollout.
        """
        obj = _k8s_object(
            self.pc,
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": _ENVOY_DEPLOYMENT_NAME, "namespace": _ENVOY_GATEWAY_NAMESPACE},
            },
            ready_when=_ENVOY_DEPLOYMENT_ROLLED_OUT_CEL,
        )
        obj.spec.managementPolicies = ["Observe"]
        obj.spec.watch = True
        resource.update(self.rsp.desired.resources["envoy-deployment"], obj)

    def compose_gateway(self) -> None:
        """The Gateway callers connect to.

        Always an HTTP listener, so a gateway without a certificate still
        answers, which is the getting-started shape and the shape behind someone
        else's edge. An HTTPS listener joins it when the XR carries TLS, and
        inference then binds to it alone so credentials never cross :80 in the
        clear; :80 keeps only /healthz and a redirect (see compose_redirect).

        The HTTPS listener carries every certificate, and Envoy presents
        whichever matches the name the caller asked for.

        Routes are accepted only from the namespaces compose-inference-cluster
        mirrors onto this cluster, selected by the label it stamps on them. Every
        route Modelplane composes carries a team's ModelService into its own such
        namespace; accepting routes from anywhere would let anyone who can create
        an HTTPRoute on this cluster attach to the authenticated front door,
        overriding its SecurityPolicy the way /healthz does.
        """
        resource.update(
            self.rsp.desired.resources["gateway"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.networking.k8s.io/v1",
                    "kind": "Gateway",
                    "metadata": {"name": _GATEWAY_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "gatewayClassName": _GATEWAY_CLASS,
                        "infrastructure": {
                            "parametersRef": {
                                "group": "gateway.envoyproxy.io",
                                "kind": "EnvoyProxy",
                                "name": _GATEWAY_NAME,
                            }
                        },
                        "listeners": self._gateway_listeners(),
                    },
                },
                ready_when=_GATEWAY_READY_CEL,
            ),
        )

    def compose_ai_gateway_anchor(self) -> None:
        """An AIGatewayRoute that keeps AI Gateway's ext-proc on the Gateway's
        proxy pods while no model route exists.

        AI Gateway runs its ext-proc only while an AIGatewayRoute is attached to
        the Gateway, and rolls the proxy's Deployment to add or remove it.
        Without this route, a gateway's first model route and the removal of its
        last would each restart every proxy pod, failing requests until they
        had rolled.

        The route has no backends, and matches a header of its own rather than
        the model header, because AI Gateway lists every exact match on the
        model header in /v1/models.
        """
        listener = _LISTENER_HTTPS if self.xr.spec.tls else _LISTENER_HTTP
        resource.update(
            self.rsp.desired.resources["ai-gateway-anchor"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "aigateway.envoyproxy.io/v1beta1",
                    "kind": "AIGatewayRoute",
                    "metadata": {"name": _AI_GATEWAY_ANCHOR_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "parentRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "Gateway",
                                "name": _GATEWAY_NAME,
                                "namespace": REMOTE_NAMESPACE,
                                "sectionName": listener,
                            }
                        ],
                        "rules": [
                            {
                                "matches": [
                                    {
                                        "headers": [
                                            {
                                                "type": "Exact",
                                                "name": _AI_GATEWAY_ANCHOR_HEADER,
                                                "value": _AI_GATEWAY_ANCHOR_HEADER_VALUE,
                                            }
                                        ]
                                    }
                                ]
                            }
                        ],
                    },
                },
                ready_when=_AI_GATEWAY_ROUTE_ACCEPTED_CEL,
            ),
        )

    def compose_client_pki(self) -> None:
        """Compose the CA whose certificates a cluster gateway trusts.

        A cluster gateway refuses a request that arrives without a client
        certificate this CA signed, which is what lets an InferenceGateway reach
        the engines behind it and stops anything else. The CA is published as a
        ClusterIssuer so compose-model-route can issue a client certificate from
        it into each team's namespace, beside the backends that present it;
        cert-manager on this cluster does the issuing. It's a ClusterIssuer rather
        than a namespaced Issuer because a namespaced one would need the CA's
        private key copied into every team namespace, whereas a ClusterIssuer
        reads it once from the cluster-resource-namespace.
        """
        gateway = _name(self.xr.metadata)
        objects: list[tuple[str, dict, str | None]] = [
            (
                "client-selfsigned-issuer",
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": "Issuer",
                    "metadata": {"name": _SELFSIGNED_ISSUER, "namespace": REMOTE_NAMESPACE},
                    "spec": {"selfSigned": {}},
                },
                None,
            ),
            (
                "client-ca-certificate",
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": "Certificate",
                    "metadata": {"name": _CLIENT_CA_ISSUER, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "isCA": True,
                        # Bounded to the 64-byte X.509 commonName limit; the
                        # gateway name is a cluster-scoped resource name. The CN
                        # is cosmetic, since a cluster gateway trusts this CA by
                        # its certificate rather than its name.
                        "commonName": f"Modelplane InferenceGateway CA {gateway}"[:64],
                        "secretName": _CLIENT_CA_SECRET,
                        "duration": "87600h",
                        "renewBefore": "8760h",
                        "privateKey": {"algorithm": "ECDSA", "size": 256},
                        "issuerRef": {"name": _SELFSIGNED_ISSUER, "kind": "Issuer", "group": "cert-manager.io"},
                    },
                },
                _CERTIFICATE_READY_CEL,
            ),
            (
                "client-ca-issuer",
                {
                    "apiVersion": "cert-manager.io/v1",
                    # Cluster-scoped: compose-model-route issues client certs from
                    # it into team namespaces. cert-manager reads its CA secret
                    # from the cluster-resource-namespace, set to modelplane-system.
                    "kind": "ClusterIssuer",
                    "metadata": {"name": _CLIENT_CA_ISSUER},
                    "spec": {"ca": {"secretName": _CLIENT_CA_SECRET}},
                },
                None,
            ),
            # Republish the CA certificate on its own, so the control plane can
            # read it without reading the private key next to it. A cluster
            # gateway needs this certificate to know an InferenceGateway is
            # calling, and the only route to it is through this gateway's status.
            #
            # cert-manager writes ca.crt and tls.key into one Secret. Observing
            # that Secret would mean provider-kubernetes copying the whole thing
            # into the Object's status, private key included, where anyone who
            # can get objects could read it and mint a client certificate every
            # cluster trusts. A Bundle takes one named key from a Secret and
            # writes it to a ConfigMap, so the key is read once, in-cluster, by a
            # controller already entitled to it.
            (
                "client-ca-bundle",
                {
                    "apiVersion": "trust.cert-manager.io/v1alpha1",
                    "kind": "Bundle",
                    # Cluster-scoped, and it names the ConfigMap it syncs.
                    "metadata": {"name": _CLIENT_CA_BUNDLE},
                    "spec": {
                        "sources": [{"secret": {"name": _CLIENT_CA_SECRET, "key": "ca.crt"}}],
                        "target": {
                            "configMap": {"key": "ca.crt"},
                            # A target syncs to every namespace by default. Only
                            # modelplane-system reads it.
                            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": REMOTE_NAMESPACE}},
                        },
                    },
                },
                _BUNDLE_SYNCED_CEL,
            ),
            # Observed, not managed: trust-manager owns this ConfigMap, and
            # status only needs to read the CA certificate back out of it.
            (
                "client-ca-configmap",
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": _CLIENT_CA_BUNDLE, "namespace": REMOTE_NAMESPACE},
                },
                None,
            ),
        ]
        for key, manifest, cel in objects:
            obj = _k8s_object(self.pc, manifest, ready_when=cel)
            if key == "client-ca-configmap":
                obj.spec.managementPolicies = ["Observe"]
            resource.update(self.rsp.desired.resources[key], obj)

    def observed_client_ca(self) -> str | None:
        """This gateway's client CA certificate, read off the ConfigMap
        trust-manager syncs. A ConfigMap holds it as plain text, so unlike a
        Secret there is nothing to decode."""
        obj = self.req.observed.resources.get("client-ca-configmap")
        if obj is None:
            return None
        d = resource.struct_to_dict(obj.resource)
        data = d.get("status", {}).get("atProvider", {}).get("manifest", {}).get("data", {})
        return data.get("ca.crt") or None

    def compose_cluster_names(self) -> None:
        """Resolve each cluster gateway's internal name to its address, here.

        A ModelService's backends address a cluster gateway by the name
        compose-inference-cluster derives, carried on ModelEndpoint.spec.origin,
        and Envoy resolves that name itself. So this gateway's cluster needs a
        Service of that name pointing at the cluster gateway's address, for every
        cluster this gateway might route to, its own included when that cluster
        serves models too. A platform publishes no DNS for any of them.

        A cluster that hasn't published both an address and its name has no
        gateway to reach yet, so it gets no Service.
        """
        if "clusters" not in self.req.required_resources:
            return
        for c in request.get_required_resources(self.req, "clusters"):
            cluster = icv1alpha1.InferenceCluster.model_validate(c)
            gw = cluster.status.gateway if cluster.status else None
            if not (gw and gw.address and gw.hostname):
                continue
            self.compose_cluster_name(gw.hostname, gw.address)

    def compose_cluster_name(self, hostname: str, address: str) -> None:
        """Compose the Service that resolves one cluster gateway's name.

        The Service's name is the hostname's first label, so its cluster-DNS name
        is the whole hostname; the derivation lives in compose-inference-cluster
        and this only splits the label back off. An address that is an IP is
        served by a headless Service and an EndpointSlice carrying it; a hostname,
        which is how a cloud load balancer names itself, by an ExternalName
        Service. The resolvable name is identical either way, so the Backend that
        points at it, the SNI, and the certificate SAN never branch on this.
        """
        label = hostname.split(".", 1)[0]
        version = _ip_version(address)
        if version is None:
            resource.update(
                self.rsp.desired.resources[f"cluster-name-{label}"],
                _k8s_object(
                    self.pc,
                    {
                        "apiVersion": "v1",
                        "kind": "Service",
                        "metadata": {"name": label, "namespace": REMOTE_NAMESPACE},
                        "spec": {"type": "ExternalName", "externalName": address},
                    },
                ),
            )
            return
        # Selectorless and headless: cluster DNS answers with the endpoint's
        # address directly, so Envoy connects to the load balancer rather than
        # hairpinning through a ClusterIP.
        resource.update(
            self.rsp.desired.resources[f"cluster-name-{label}"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {"name": label, "namespace": REMOTE_NAMESPACE},
                    "spec": {"clusterIP": "None", "ports": [{"name": "https", "port": _CLUSTER_GATEWAY_PORT}]},
                },
            ),
        )
        resource.update(
            self.rsp.desired.resources[f"cluster-name-slice-{label}"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "discovery.k8s.io/v1",
                    "kind": "EndpointSlice",
                    "metadata": {
                        "name": label,
                        "namespace": REMOTE_NAMESPACE,
                        "labels": {"kubernetes.io/service-name": label},
                    },
                    "addressType": f"IPv{version}",
                    "ports": [{"name": "https", "port": _CLUSTER_GATEWAY_PORT}],
                    "endpoints": [{"addresses": [address], "conditions": {"ready": True}}],
                },
            ),
        )
        # The same address again, as the Endpoints this supersedes. kube-dns
        # reads only that API and was never taught the EndpointSlice one, so on
        # a cluster running it - which is every GKE cluster, where it is still
        # the default - the name answers NXDOMAIN with the slice alone. Envoy
        # then resolves no address for the backend and every cross-cluster
        # request is refused with no healthy upstream.
        #
        # Deprecated since 1.33 and still the only thing kube-dns reads. It
        # costs one object; getting it wrong costs every request to the cluster.
        #
        # Mirroring is turned off on it. The endpointslice mirroring controller
        # copies a hand-written Endpoints into an EndpointSlice of its own, and
        # the slice above already is that slice: left on, two controllers write
        # the same address for the same Service and each keeps correcting the
        # other's object.
        resource.update(
            self.rsp.desired.resources[f"cluster-name-endpoints-{label}"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "v1",
                    "kind": "Endpoints",
                    "metadata": {
                        "name": label,
                        "namespace": REMOTE_NAMESPACE,
                        "labels": {"endpointslice.kubernetes.io/skip-mirror": "true"},
                    },
                    "subsets": [
                        {
                            "addresses": [{"ip": address}],
                            "ports": [{"name": "https", "port": _CLUSTER_GATEWAY_PORT}],
                        }
                    ],
                },
            ),
        )

    def compose_caller_auth(self) -> None:
        """A SecurityPolicy authenticating callers against the selected Secrets.

        Each key in a Secret is one caller: the entry's name is the identity,
        which the policy resolves and forwards as a header, and the value is the
        key, which it strips so it travels no further. A caller's key travels in
        Authorization, as "Bearer <key>" the way an OpenAI client does, or in
        x-api-key the way an Anthropic client does. The filter tries them in
        that order and strips both.

        spec.auth.apiKey.header moves the key to a header of the caller's
        choosing, so a caller can carry both a Modelplane key and its own
        provider credential, such as a Claude Code session forwarding its
        claude.ai login in Authorization. Only that header is read and stripped;
        Authorization and x-api-key pass through to backends.

        Composed only when the XR asks for auth. Without it the gateway
        authenticates nobody, which is a deliberate shape for running behind
        something that already has.

        When auth is asked for but no caller Secret has resolved there is nothing
        to match a key against, so the policy denies every request rather than
        leaving the gateway open, and the apiKeyAuth policy replaces it once a
        Secret resolves. Inference routes carry no policy of their own, so this
        gateway-level deny reaches them; /healthz and the :80 redirect carry an
        allow policy each, so a health check and the redirect still answer.
        """
        if not self.xr.spec.auth:
            return
        target = {"group": "gateway.networking.k8s.io", "kind": "Gateway", "name": _GATEWAY_NAME}
        if self.caller_secrets:
            refs = [{"name": f"callers-{s.get('metadata', {}).get('name', '')}"} for s in self.caller_secrets]
            # The headers the caller's key is read from, and stripped. The
            # default two leave no caller credential on a request, which is
            # what a gateway authenticating callers to Modelplane's own
            # backends owes them. A header set on the XR moves the key, so
            # the caller's Authorization and x-api-key stay on the request
            # for a backend the caller authenticates to itself, such as
            # api.anthropic.com on a Claude subscription.
            headers = ["Authorization", "x-api-key"]
            auth = self.xr.spec.auth
            api_key = auth.apiKey if auth else None
            if api_key and api_key.header:
                headers = [api_key.header]
            spec: dict = {
                "targetRefs": [target],
                "apiKeyAuth": {
                    "credentialRefs": refs,
                    "extractFrom": [{"headers": headers}],
                    "forwardClientIDHeader": _CALLER_HEADER,
                    "sanitize": True,
                },
            }
        else:
            spec = {"targetRefs": [target], "authorization": {"defaultAction": "Deny"}}
        resource.update(
            self.rsp.desired.resources["caller-auth"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "SecurityPolicy",
                    "metadata": {"name": _CALLERS_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": spec,
                },
                # Readiness tracks the policy being Accepted, not merely applied.
                # Envoy Gateway rejects the whole policy when two selected
                # Secrets share a key value, and an unresolvable credential ref
                # fails closed with a 500 on every route. Both would otherwise
                # leave the gateway reporting Ready while refusing every caller.
                ready_when=_POLICY_ACCEPTED_CEL,
            ),
        )

    def compose_failover_policy(self) -> None:
        """A BackendTrafficPolicy that retries a failed request, and ejects an
        endpoint that keeps failing.

        A ModelService's priority is stamped as an endpoint locality priority,
        and Envoy moves traffic to the next priority as the one above loses
        healthy endpoints. Nothing health checks an endpoint actively, so
        ejection is what marks one unhealthy; without it a failing endpoint
        keeps its share of traffic.

        numAttemptsPerPriority decides where a retry goes. Each priority gets
        two attempts before retries skip it, and Envoy Gateway always avoids a
        host that already failed, so the first retry tries another endpoint at
        the same priority and the second moves down. One transient failure on
        one replica then doesn't send a request to a paid backup, and a failing
        priority still costs only one extra attempt.

        It targets the Gateway rather than each route because a
        BackendTrafficPolicy can only target a Gateway or a route, never a
        backend, so per-endpoint tuning isn't available either way, and one
        policy per gateway beats one per ModelService.

        Retrying is bounded by the first byte reaching the caller. Past that the
        tokens are sent and a retry would duplicate them, so a backend dying
        mid-stream truncates the response rather than failing over.
        """
        resource.update(
            self.rsp.desired.resources["failover-policy"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "BackendTrafficPolicy",
                    "metadata": {"name": _FAILOVER_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "targetRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "Gateway",
                                "name": _GATEWAY_NAME,
                            }
                        ],
                        "retry": {
                            "numAttemptsPerPriority": 2,
                            "numRetries": 3,
                            "retryOn": {
                                # retriable-status-codes has to be among the
                                # triggers for httpStatusCodes to do anything.
                                # Envoy only consults retriable_status_codes when
                                # retry_on names it, and Envoy Gateway replaces
                                # retry_on wholesale with whatever triggers says,
                                # so listing a status code without this trigger
                                # is silently inert. A provider answering 503 or
                                # 429, the cases this exists for, would not be
                                # retried and would not fail over.
                                "triggers": [
                                    "connect-failure",
                                    "refused-stream",
                                    "reset",
                                    "retriable-status-codes",
                                ],
                                # A 429 is an endpoint out of quota or shedding
                                # load, so retrying it elsewhere is how a full
                                # tier overflows. Envoy never ejects for one,
                                # because ejection only counts 5xx, so the
                                # endpoint stays in rotation.
                                "httpStatusCodes": [429, 503],
                            },
                        },
                        "healthCheck": {
                            "passive": {
                                "baseEjectionTime": "30s",
                                "consecutive5XxErrors": 5,
                                "interval": "5s",
                                "maxEjectionPercent": 100,
                            },
                            # panicThreshold 0 disables panic mode. By default,
                            # once more than half a cluster's endpoints are
                            # unhealthy Envoy ignores health checks and load
                            # balances over all of them, ejected ones included.
                            # The endpoints behind one ModelService are a single
                            # Envoy cluster (not one per InferenceCluster), so
                            # ejecting a whole priority tier usually crosses that
                            # half and would defeat the failover this policy exists
                            # for. Better to refuse a request than serve it to a
                            # backend known dead.
                            "panicThreshold": 0,
                        },
                    },
                },
                ready_when=_POLICY_ACCEPTED_CEL,
            ),
        )

    def compose_client_traffic_policy(self) -> None:
        """A ClientTrafficPolicy that lets a whole request or response body fit
        in the proxy's buffer.

        AI Gateway's ext-proc buffers the whole request body to read the model
        from it, and the whole response body when it isn't streamed. Envoy
        answers 413 once a body outgrows the connection's buffer limit, which
        Envoy Gateway defaults to 32KiB, too small for a long prompt or a
        non-streamed completion. Over HTTP/2 the stream and connection flow
        control windows, 64KiB and 1MiB by Envoy Gateway's default, cap a body
        too, so they're raised as well. The sizes are the ones AI Gateway's
        documentation gives.
        """
        resource.update(
            self.rsp.desired.resources["client-traffic-policy"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "ClientTrafficPolicy",
                    "metadata": {"name": _CLIENT_TRAFFIC_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "targetRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "Gateway",
                                "name": _GATEWAY_NAME,
                            }
                        ],
                        "connection": {"bufferLimit": "50Mi"},
                        "http2": {"initialStreamWindowSize": "16Mi", "initialConnectionWindowSize": "24Mi"},
                    },
                },
                ready_when=_POLICY_ACCEPTED_CEL,
            ),
        )

    def compose_healthz(self) -> None:
        """A /healthz returning 200 while the gateway is live and able to route.

        This is the target a geo-DNS record or a fronting edge checks to decide
        whether this address is in rotation, so it must answer without a
        credential. A Gateway-level SecurityPolicy covers every route on the
        listener, including this one, so the route carries its own policy to
        override it. Allow-all on this route only; inference still authenticates.
        """
        resource.update(
            self.rsp.desired.resources["healthz-filter"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "HTTPRouteFilter",
                    "metadata": {"name": _HEALTHZ_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "directResponse": {
                            "statusCode": 200,
                            "contentType": "application/json",
                            "body": {"type": "Inline", "inline": '{"status":"ok"}'},
                        }
                    },
                },
            ),
        )
        resource.update(
            self.rsp.desired.resources["healthz-route"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.networking.k8s.io/v1",
                    "kind": "HTTPRoute",
                    "metadata": {"name": _HEALTHZ_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "parentRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "Gateway",
                                "name": _GATEWAY_NAME,
                                "sectionName": _LISTENER_HTTP,
                            }
                        ],
                        "rules": [
                            {
                                "matches": [{"path": {"type": "Exact", "value": _HEALTHZ_PATH}}],
                                "filters": [
                                    {
                                        "type": "ExtensionRef",
                                        "extensionRef": {
                                            "group": "gateway.envoyproxy.io",
                                            "kind": "HTTPRouteFilter",
                                            "name": _HEALTHZ_NAME,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                },
            ),
        )
        if not self.xr.spec.auth:
            return
        resource.update(
            self.rsp.desired.resources["healthz-auth"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "SecurityPolicy",
                    "metadata": {"name": f"{_HEALTHZ_NAME}-open", "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "targetRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "HTTPRoute",
                                "name": _HEALTHZ_NAME,
                            }
                        ],
                        "authorization": {"defaultAction": "Allow"},
                    },
                },
                ready_when=_POLICY_ACCEPTED_CEL,
            ),
        )

    def compose_redirect(self) -> None:
        """Redirect everything on :80 to HTTPS, except /healthz.

        Only when the gateway terminates TLS. Inference binds to the HTTPS
        listener alone, so without this a caller reaching :80 would just 404;
        the redirect sends it to :443 instead, and /healthz (an Exact match)
        outranks this catch-all so a health check over plain HTTP still answers.

        The redirect has to happen before authentication, or an unauthenticated
        caller would get a 401 rather than being sent to HTTPS. The caller
        SecurityPolicy targets the whole Gateway, so this route carries an
        allow-all policy to override it, the way /healthz does.
        """
        if not self.xr.spec.tls:
            return
        resource.update(
            self.rsp.desired.resources["redirect-route"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.networking.k8s.io/v1",
                    "kind": "HTTPRoute",
                    "metadata": {"name": _REDIRECT_NAME, "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "parentRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "Gateway",
                                "name": _GATEWAY_NAME,
                                "sectionName": _LISTENER_HTTP,
                            }
                        ],
                        "rules": [
                            {
                                "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                                "filters": [
                                    {
                                        "type": "RequestRedirect",
                                        "requestRedirect": {"scheme": "https", "statusCode": 301},
                                    }
                                ],
                            }
                        ],
                    },
                },
            ),
        )
        if not self.xr.spec.auth:
            return
        resource.update(
            self.rsp.desired.resources["redirect-auth"],
            _k8s_object(
                self.pc,
                {
                    "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                    "kind": "SecurityPolicy",
                    "metadata": {"name": f"{_REDIRECT_NAME}-open", "namespace": REMOTE_NAMESPACE},
                    "spec": {
                        "targetRefs": [
                            {
                                "group": "gateway.networking.k8s.io",
                                "kind": "HTTPRoute",
                                "name": _REDIRECT_NAME,
                            }
                        ],
                        "authorization": {"defaultAction": "Allow"},
                    },
                },
                ready_when=_POLICY_ACCEPTED_CEL,
            ),
        )

    def observed_gateway_address(self) -> str | None:
        """The gateway's address, read back from the composed remote Gateway."""
        obj = self.req.observed.resources.get("gateway")
        if obj is None:
            return None
        d = resource.struct_to_dict(obj.resource)
        addresses = d.get("status", {}).get("atProvider", {}).get("manifest", {}).get("status", {}).get("addresses", [])
        return addresses[0].get("value") if addresses else None

    def write_status(self) -> None:
        """Publish the gateway's address and the URLs callers use.

        The URLs are built from the address, so they're published only for a
        gateway serving plain HTTP. A gateway serving HTTPS is reached on the
        DNS names its certificates cover, which only its owner knows.
        """
        address = self.observed_gateway_address()
        status = v1alpha1.Status()
        if address:
            status.address = address
        ca = self.observed_client_ca()
        if ca:
            status.clientCACertificate = ca
        if address and not self.xr.spec.tls:
            base = f"http://{_url_host(address)}"
            status.endpoints = v1alpha1.Endpoints(
                openAI=f"{base}{_OPENAI_PREFIX}",
                anthropic=f"{base}{_ANTHROPIC_PREFIX}",
            )
        resource.update_status(self.rsp.desired.composite, status)

    def not_ready(self, reason: str, message: str) -> None:
        """Report that the gateway isn't ready, and why.

        Marks the composite not-ready explicitly. A degraded gateway still
        composes a Gateway, which reports ready once it has an address, so the XR
        would otherwise aggregate to ready while its HTTPS listener has no
        certificate or its caller policy denies everyone.
        """
        self.rsp.desired.composite.ready = fnv1.READY_FALSE
        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_GATEWAY_READY,
                status="False",
                reason=reason,
                message=message,
            ),
        )
        response.normal(self.rsp, message)

    def shared_caller_key(self) -> tuple[str, str] | None:
        """The first two callers holding the same key, as <secret>/<caller>.

        Envoy Gateway rejects the whole caller policy when two callers share a
        key. The rejection reaches the gateway's readiness only once
        provider-kubernetes observes the policy again, which for a policy that
        was accepted before is its slow drift poll, so every request would be
        refused for minutes while the gateway reported ready. This finds it as
        soon as the Secret is selected, the way Envoy Gateway does: Secrets in
        order and callers sorted within each, where a repeated caller name is
        skipped before its key is compared.
        """
        callers: set[str] = set()
        keys: dict[str, str] = {}
        for secret in self.caller_secrets:
            name = secret["metadata"]["name"]
            for caller, key in sorted(secret.get("data", {}).items()):
                if caller in callers:
                    continue
                if key in keys:
                    return keys[key], f"{name}/{caller}"
                callers.add(caller)
                keys[key] = f"{name}/{caller}"
        return None

    def derive_conditions(self) -> None:
        """GatewayReady tracks the Gateway being programmed, its caller policy
        being accepted where the XR asks for auth, the anchor route being
        accepted, and every proxy pod running AI Gateway's ext-proc.

        All of them, because the Gateway has an address while a rejected policy
        or a missing ext-proc fails every request with a 500.

        A missing input Secret is reported here too (see resolve_secrets). The
        Gateway's own readiness only tracks having an address, so neither a
        fail-closed auth policy nor an unprogrammed HTTPS listener would
        otherwise show.
        """
        if self.xr.spec.auth and not self.caller_secrets:
            if "caller-secrets" not in self.req.required_resources:
                self.not_ready(CONDITION_REASON_SECRETS_MISSING, "Waiting for caller key Secrets to resolve")
            else:
                self.not_ready(
                    CONDITION_REASON_SECRETS_MISSING,
                    "spec.auth.apiKey.secretSelector matches no Secret, so no caller could authenticate",
                )
            return
        missing_tls = [
            ref.name
            for i, ref in enumerate(self.xr.spec.tls.certificateRefs if self.xr.spec.tls else [])
            if not request.get_required_resources(self.req, f"tls-secret-{i}")
        ]
        if missing_tls:
            self.not_ready(CONDITION_REASON_SECRETS_MISSING, f"Waiting for TLS Secrets: {', '.join(missing_tls)}")
            return
        shared = self.shared_caller_key()
        if shared:
            self.not_ready(
                CONDITION_REASON_AUTH_NOT_ACCEPTED,
                f"Caller {shared[1]} has the same key as {shared[0]}, so Envoy Gateway rejects the caller "
                "authentication policy and every request is refused",
            )
            return
        # What the gateway waits on, in the order it's reported: each composed
        # resource's key, and the reason and message while it isn't ready.
        cluster = self.xr.spec.clusterName
        waits = [
            (
                "gateway",
                CONDITION_REASON_WAITING_FOR_GATEWAY,
                f"Waiting for the Gateway on cluster {cluster} to be programmed",
            ),
        ]
        if self.xr.spec.auth:
            waits.append(
                (
                    "caller-auth",
                    CONDITION_REASON_AUTH_NOT_ACCEPTED,
                    "The gateway's caller authentication policy has not been accepted, so every request is refused",
                )
            )
        waits += [
            (
                "ai-gateway-anchor",
                CONDITION_REASON_WAITING_FOR_AI_GATEWAY_ROUTE,
                f"Waiting for the AI Gateway anchor route on cluster {cluster} to be accepted",
            ),
            (
                "envoy-deployment",
                CONDITION_REASON_WAITING_FOR_ENVOY_DEPLOYMENT,
                f"Waiting for the Envoy Deployment on cluster {cluster} to finish rolling out",
            ),
        ]
        for key, reason, message in waits:
            if resource.get_condition(self.req.observed.resources.get(key), "Ready").status != "True":
                self.not_ready(reason, message)
                return
        response.set_conditions(
            self.rsp,
            resource.Condition(
                typ=CONDITION_TYPE_GATEWAY_READY,
                status="True",
                reason=CONDITION_REASON_GATEWAY_PROGRAMMED,
            ),
        )
