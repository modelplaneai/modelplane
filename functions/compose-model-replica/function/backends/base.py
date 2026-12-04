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

"""Backend dispatch for compose-model-replica.

A backend turns a ModelReplica + its InferenceCluster into the cluster-level
serving resources. Backends return provider-kubernetes Objects; the dispatcher
(fn.py) applies them to the response.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Protocol

from crossplane.function import resource
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from models.ai.modelplane.modelreplica import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from function import placed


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


class Backend(Protocol):
    """Composes a replica engine's cluster-level serving resources."""

    def build(
        self,
        replica: placed.ModelReplica,
        engine: placed.Engine,
        provider_config: str,
        serving_label: str,
        stack: str,
    ) -> dict[str, k8sobjv1alpha1.Object]: ...

    def ready_copies(self, engine: v1alpha1.Engine, observed: Mapping[str, fnv1.Resource]) -> int:
        """How many copies of the engine are ready, from its observed workload."""
        ...


# Backend identifiers.
NATIVE = "native"
LLMD = "llmd"
GROVE = "grove"

# Member roles.
ROLE_STANDALONE = "Standalone"
ROLE_LEADER = "Leader"
ROLE_WORKER = "Worker"

# The XRDs reserve these volume names and engine mount paths at admission.
SHM_VOLUME = "dshm"
SHM_MOUNT_PATH = "/dev/shm"
CACHE_VOLUME = "model-cache"
CACHE_MOUNT_PATH = "/mnt/models"


def cache_pvc_name(namespace: str, cache_name: str) -> str:
    # MUST stay in sync with compose-model-cache's _pvc_name()
    # (functions/compose-model-cache/function/fn.py) — both sides share
    # resource.child_name("modelcache", namespace, name), so a replica mounts the
    # PVC the cache composes by the same name in the same mirrored namespace.
    return resource.child_name("modelcache", namespace, cache_name)


def cache_mounts(replica: v1alpha1.ModelReplica) -> tuple[list[dict], list[dict]]:
    """Return (volumes, volumeMounts) for the replica's cache, or ([], []).

    The cache is a per-cache PVC qualified by the replica's namespace
    (modelCacheRef carries only a name, and the ModelCache is in the replica's
    own namespace). The PVC is shared across every engine and member of the
    replica.
    """
    ref = replica.spec.modelCacheRef
    if not ref:
        return [], []
    pvc = cache_pvc_name(_namespace(replica.metadata), ref.name)
    # Mounted read-write (NOT readOnly): engines write into the model dir
    # (tokenizer/compile/lock artifacts), and a readOnly mount hard-fails them.
    # The PVC is ReadWriteMany, so every pod in the gang shares one read-write
    # mount; the hydration Job populates it once and serving pods read N times.
    return (
        [{"name": CACHE_VOLUME, "persistentVolumeClaim": {"claimName": pvc}}],
        [{"name": CACHE_VOLUME, "mountPath": CACHE_MOUNT_PATH}],
    )


def cache_env(replica: v1alpha1.ModelReplica) -> list[dict]:
    """Env that makes the cache mount resolvable by the model's own name, or [].

    compose-model-cache stages a HuggingFace source in HuggingFace's own cache
    layout, so pointing HF_HUB_CACHE at the mount lets an engine load by repo id
    against the staged snapshot. The command is then the same cached or not, and
    Modelplane injects no --model of its own (#407). No HF_HUB_OFFLINE: it isn't
    needed to resolve the snapshot, and it breaks an engine that fetches a
    second repo at startup, like kimi-k2's gated tokenizer.

    An engine must name the revision its cache staged. A bare repo id resolves
    at the default branch, so a cache pinned to a commit or tag misses unless
    the engine passes that revision too.

    HF_HUB_CACHE is a cache root, not a pin, so an engine fetching some other
    repo by id writes it to the shared PVC rather than its own filesystem.

    HuggingFace-specific because the source is. A second ModelCache source would
    stage its own layout and gate this on the source.
    """
    if not replica.spec.modelCacheRef:
        return []
    return [{"name": "HF_HUB_CACHE", "value": CACHE_MOUNT_PATH}]


# Well-known name and namespace of the per-cluster shared ModelExpress server
# that compose-serving-stack installs on a Dynamo cluster. One server per
# cluster, serving every team: engine pods run in their team's mirrored
# namespace (remote_namespace), so they reach it by a namespace-qualified name.
# <name>.<namespace>.svc resolves through the pod's DNS search path whatever
# the cluster's domain, which an Existing cluster chooses. A cross-function
# contract (compose-serving-stack owns the server and Service); the two
# functions hard-code the strings independently and must change together.
_MODELEXPRESS_SERVER_SERVICE = "modelexpress-server"
_MODELEXPRESS_NAMESPACE = "default"

# Port the ModelExpress server listens on. Must stay in sync with
# compose-serving-stack's _MODELEXPRESS_PORT.
_MODELEXPRESS_PORT = 8001


def modelexpress_env(replica: v1alpha1.ModelReplica, stack: str) -> list[dict]:
    """ModelExpress P2P env for an engine pod that references a cache on a
    Dynamo cluster, or [] otherwise.

    Gated on Dynamo, where the metadata-only server runs, and on referencing a
    cache, where there are weights to seed from. A scaled Standalone deployment
    is as valid a peer set as a gang, so the native backend injects it too.
    Every variable here is read only by ModelExpress's client, so the bundle is
    inert unless the engine opts in with --load-format modelexpress, which
    Modelplane never injects.

    MODEL_EXPRESS_URL is deprecated in favour of MX_SERVER_ADDRESS but still
    takes precedence when both are set, so both are set. No cache-directory
    variable: ModelExpress falls back to HF_HUB_CACHE, which cache_env sets.

    MX_MODEL_REVISION isolates this cache's P2P source identity, which
    ModelExpress content-addresses from the model name and revision. Two caches
    of the same repo, neither pinning a revision, can hold different commits
    while both engines report none, so a replica could load a peer's other
    weights. The PVC name is stable across a cache's replicas and distinct
    across caches and namespaces; the resolved commit would be better, but only
    the hydration Job sees it. The cost is that identical caches can't share a
    source.

    POD_* identify the publishing pod. The pinned 0.4.1 server ignores them. A
    0.5.0 server owns a ModelMetadata CR by its publishing pod, so Kubernetes
    garbage-collects it, but only for a pod in the server's own namespace;
    owner references can't cross namespaces, and engines run in their team's.
    """
    ref = replica.spec.modelCacheRef
    if not ref or stack != "Dynamo":
        return []
    address = f"{_MODELEXPRESS_SERVER_SERVICE}.{_MODELEXPRESS_NAMESPACE}.svc:{_MODELEXPRESS_PORT}"
    return [
        {"name": "MX_SERVER_ADDRESS", "value": address},
        {"name": "MODEL_EXPRESS_URL", "value": address},
        {"name": "MX_MODEL_REVISION", "value": cache_pvc_name(_namespace(replica.metadata), ref.name)},
        {"name": "MX_P2P_METADATA", "value": "1"},
        {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "POD_UID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}},
        {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
    ]


def modelexpress_security_context(replica: v1alpha1.ModelReplica, stack: str) -> dict | None:
    """IPC_LOCK, which GPUDirect RDMA needs to pin memory, or None unless the
    replica references a cache on a Dynamo cluster.

    Gated like modelexpress_env, but unlike that env this isn't inert. The
    restricted Pod Security Standard permits no added capability except
    NET_BIND_SERVICE, so a workload cluster that labels the serving namespace
    pod-security.kubernetes.io/enforce=restricted rejects every
    cache-referencing engine on a Dynamo cluster, whether it loads through
    ModelExpress or not. Modelplane doesn't set that label on the clusters it
    provisions, but an Existing cluster it's pointed at might carry it.

    TODO(negz): if that bites someone, narrow this to members whose pool
    declares a fabric? An engine with no fabric can't do RDMA, so it has no use
    for the capability.
    """
    ref = replica.spec.modelCacheRef
    if not ref or stack != "Dynamo":
        return None
    return {"capabilities": {"add": ["IPC_LOCK"]}}


# Serving workloads (and their ResourceClaimTemplate) land in a namespace
# mirroring the ModelReplica's own, so a deployment in namespace `ml-team`
# composes into child_name("mp", "ml-team") on the serving cluster and can't
# collide with another team's. compose-inference-cluster composes the namespace
# itself, once per team on the cluster; the name is a cross-function contract
# with it.
_NS_PREFIX = "mp"


def remote_namespace(replica: v1alpha1.ModelReplica) -> str:
    """The namespace on the serving cluster this replica's objects land in."""
    return resource.child_name(_NS_PREFIX, _namespace(replica.metadata))


# Port a serving pod receives requests on when serving.port is unset. The
# InferencePool sends to it, and an engine with no http port of its own serves
# there.
DEFAULT_SERVING_PORT = 8000

# The name given to the engine's port. Named because the collector's engine
# scrape job selects on it: matching by number instead would find a sidecar's
# port, such as the disaggregation sidecar on a decode pod, rather than the
# engine behind it. The collector also matches the engine container by name, so
# another container that names a port http isn't scraped.
ENGINE_PORT_NAME = "http"

# Pod label carrying the serving identity (the replica name). The replica's one
# shared Service selects on it, so every engine's serving pods carry it - a
# Standalone pod, or a gang's leader (a LeaderWorkerSet leader or a Grove leader
# clique's pod, depending on the cluster's stack). A multi-node gang's workers do
# NOT (they don't serve the OpenAI API), so the Service never routes to them.
LABEL_SERVING = "modelplane.ai/serving"

# Pod label scoping a workload's own pods, used as a Deployment's selector. It's
# per-engine (the workload name) so two Standalone engines of one replica - which
# share the serving label for the Service - don't end up with overlapping
# Deployment selectors fighting over each other's pods.
LABEL_WORKLOAD = "modelplane.ai/workload"

# Pod labels carrying the identity every metric off this pod is attributed to.
# The collector reads them off the pod during service discovery and stamps them
# on each series, so a MetricMapping needs no labels of its own and a series
# merged across replicas keeps the identity all of them share. A replica's
# ReplicaObservation also selects its pods by deployment, replica and placement
# (see observation.compose), so renaming those breaks the scheduler's accounting.
LABEL_DEPLOYMENT = "modelplane.ai/deployment"
LABEL_REPLICA = "modelplane.ai/replica"
LABEL_ENGINE = "modelplane.ai/engine"
LABEL_ROLE = "modelplane.ai/role"
LABEL_PHASE = "modelplane.ai/phase"

# Pod label carrying the replica's remote name, which is derived from the
# placement it was made for. A replica placed back on a cluster it just left has
# the same deployment and replica index as the pods it left terminating there,
# so only this tells the two placements' pods apart.
LABEL_PLACEMENT = "modelplane.ai/placement"


# Set on the ModelReplica by the ModelDeployment that composed it.
LABEL_REPLICA_INDEX = "modelplane.ai/replica-index"


def telemetry_labels(
    replica: v1alpha1.ModelReplica,
    engine: v1alpha1.Engine,
    member: v1alpha1.Member,
) -> dict[str, str]:
    """What a metric off this pod is attributed to.

    The deployment comes off the replica, which the composite already labels
    with it. There is no model here on purpose: a ModelReplica doesn't know
    which ModelService fronts it, and a model name carries a slash, which a
    label value can't.
    """
    labels: dict[str, str] = {}
    own = (replica.metadata.labels if replica.metadata else None) or {}
    if name := own.get(LABEL_DEPLOYMENT):
        labels[LABEL_DEPLOYMENT] = name
    # Which replica of that deployment. Two replicas reporting the same metric
    # need something to tell them apart or they are one series downstream and
    # one of them is simply lost. The index rather than the pod: it is bounded
    # by the replica count, and it survives a restart and a rolling update,
    # where a pod name is minted afresh each time.
    if index := own.get(LABEL_REPLICA_INDEX):
        labels[LABEL_REPLICA] = index
    if engine.name:
        labels[LABEL_ENGINE] = engine.name
    if member.role:
        labels[LABEL_ROLE] = member.role
    # A disaggregated request runs on both a prefill and a decode engine, and
    # each counts it, so a deployment's requests and tokens summed over both are
    # twice what callers sent. The phase lets a query count each request
    # once. Absent on a unified engine, which handles a request alone.
    if engine.phase:
        labels[LABEL_PHASE] = engine.phase
    return labels


def fleet_labels(replica: v1alpha1.ModelReplica, role: str) -> dict[str, str]:
    """What a metric off a non-serving pod of this replica is attributed to.

    The picker is one of these: it belongs to a replica of a deployment and
    carries no engine, because it serves no model. Same labels as a serving
    pod otherwise, so the collector reads it off the pod with the rules it
    already has and a series off the picker joins the deployment's.
    """
    labels: dict[str, str] = {LABEL_ROLE: role}
    own = (replica.metadata.labels if replica.metadata else None) or {}
    if name := own.get(LABEL_DEPLOYMENT):
        labels[LABEL_DEPLOYMENT] = name
    if index := own.get(LABEL_REPLICA_INDEX):
        labels[LABEL_REPLICA] = index
    return labels


def pod_metadata(
    member: v1alpha1.Member,
    labels: dict[str, str] | None = None,
    *,
    replica: v1alpha1.ModelReplica,
    engine: v1alpha1.Engine,
) -> dict:
    """Pod template metadata for a member: its template.metadata plus managed labels.

    The member's template.metadata.labels and .annotations propagate to the pod
    template a backend composes, merged with the managed labels the backend
    passes. The XRDs reject member labels in the reserved modelplane.ai/
    namespace at admission, so a user label can never collide with the managed
    ones (or stamp the serving label onto a worker, routing traffic to a pod
    that doesn't serve the OpenAI API). Returns {} when there is nothing to
    set, so a caller can omit metadata entirely.
    """
    user = member.template.metadata
    merged = dict((user.labels if user else None) or {})
    merged.update(telemetry_labels(replica, engine, member))
    merged[LABEL_PLACEMENT] = _name(replica.metadata)
    merged.update(labels or {})
    meta: dict = {}
    if merged:
        meta["labels"] = merged
    if user and user.annotations:
        meta["annotations"] = dict(user.annotations)
    return meta


# Backend-neutral aliases for the orchestrator's own gang-coordination vars, so
# a member's command doesn't name LWS or Grove directly. Rank is LWS-only;
# Grove has no equivalent yet (see grove_leader_address_env).
LEADER_ADDRESS_ENV = "MODELPLANE_LEADER_ADDRESS"
RANK_ENV = "MODELPLANE_RANK"
_LWS_LEADER_ADDRESS_ENV = "LWS_LEADER_ADDRESS"
_LWS_WORKER_INDEX_ENV = "LWS_WORKER_INDEX"


def leader_address_env() -> dict:
    """The MODELPLANE_LEADER_ADDRESS env entry for the LWS backend.

    Aliases LWS_LEADER_ADDRESS (injected by LeaderWorkerSet into every gang pod)
    via dependent env expansion. Place it ahead of the user's env entries so
    they can reference $(MODELPLANE_LEADER_ADDRESS) - expansion is
    left-to-right. (In the running pod it isn't literally first: LWS prepends
    its own LWS_* vars ahead of the container's env, which is also what makes
    the $(LWS_LEADER_ADDRESS) reference here resolve.)
    """
    return {"name": LEADER_ADDRESS_ENV, "value": f"$({_LWS_LEADER_ADDRESS_ENV})"}


def rank_env() -> dict:
    """The MODELPLANE_RANK env entry for the LWS backend.

    Aliases LWS_WORKER_INDEX, which LeaderWorkerSet injects into every gang pod
    - 0 on the leader, 1..size-1 on the followers - so one alias serves both
    the leader and the worker templates. The same ordering caveat as
    leader_address_env applies.
    """
    return {"name": RANK_ENV, "value": f"$({_LWS_WORKER_INDEX_ENV})"}


_GROVE_PCSG_NAME_ENV = "GROVE_PCSG_NAME"
_GROVE_PCSG_INDEX_ENV = "GROVE_PCSG_INDEX"
_GROVE_HEADLESS_SERVICE_ENV = "GROVE_HEADLESS_SERVICE"


def grove_leader_address_env() -> dict:
    """The MODELPLANE_LEADER_ADDRESS env entry for the Grove backend.

    Concatenating the PCSG name and index reproduces Grove's own PodClique name,
    and the leader clique holds one pod, so this resolves to the leader of *this
    gang*. The PCS-scoped vars are identical across gangs and would point every
    engine.copies at gang 0's leader.

    Needs Grove to inject its vars before template env for the expansion to see
    them (grove#753, first released in v0.1.0-alpha.12-rc2, which the serving
    stack pins).
    """
    leader_pod = f"$({_GROVE_PCSG_NAME_ENV})-$({_GROVE_PCSG_INDEX_ENV})-{GROVE_LEADER_CLIQUE}-0"
    address = leader_pod + f".$({_GROVE_HEADLESS_SERVICE_ENV})"
    return {"name": LEADER_ADDRESS_ENV, "value": address}


# Clique names are immutable and must be unique within a PodCliqueSet, so they're
# fixed rather than derived from the member role. Both cliques sit in one scaling
# group, so engine.copies scales the leader+worker pair as a unit.
GROVE_LEADER_CLIQUE = "leader"
GROVE_WORKER_CLIQUE = "worker"
GROVE_PCSG = "gang"

# The scheduler every Grove-composed PodCliqueSet's pods name, and the KAI
# queue they're labelled into (see compose-serving-stack's compose_kai_queues).
GROVE_SCHEDULER_NAME = "kai-scheduler"
GROVE_QUEUE_LABEL = "kai.scheduler/queue"
GROVE_QUEUE = "modelplane"

# KAI never reads a PriorityClass's preemptionPolicy. It preempts a gang for a
# higher-priority gang in the same queue unless the gang is non-preemptible,
# and takes one below priority 100 as preemptible unless told otherwise. Every
# Modelplane gang shares one queue, and which replicas stop is the fleet's
# decision, so every gang is labelled non-preemptible. Grove's KAI backend,
# which builds each gang's PodGroup in place of KAI's pod grouper, ignores the
# label before ai-dynamo/grove#992, so compose-serving-stack also turns off
# KAI's preempt, reclaim and consolidation actions. Its stale gang eviction
# stays on.
GROVE_PREEMPTIBILITY_LABEL = "kai.scheduler/preemptibility"
GROVE_NON_PREEMPTIBLE = "non-preemptible"


# Response resource keys. A replica's HTTPRoute keeps a stable key; each engine's
# workload gets a key scoped by its backend and engine, and each member's claim
# a member-scoped one (the engine name plus the member role) so a multi-engine
# replica's resources don't collide in the response map.
ROUTE_KEY = "model-route"
_WORKLOAD_KEY = "workload"
_SCALING_GROUP_KEY = "scaling-group"
_CLAIM_KEY = "resource-claim"

# HTTPRoute request timeout for model traffic. "0s" disables it (Gateway API
# semantics). Without an explicit timeout the gateway applies its own default
# (Envoy's is 15s), which severs token streaming mid-generation — any response
# longer than that dies with an incomplete-body error. LLM generation time is
# unbounded by design (it scales with output length), so we disable the
# request timeout and rely on the gateway's stream-idle timeout to reap
# genuinely stuck connections.
REQUEST_TIMEOUT = "0s"


def workload_key(engine: v1alpha1.Engine, backend: str) -> str:
    """Response key for an engine's workload (Deployment, LeaderWorkerSet, or PodCliqueSet).

    Each backend composes one kind of workload, so the key changes when the
    engine's kind does. provider-kubernetes reads and deletes only the resource
    an Object's manifest names, so an Object whose manifest changed kind would
    leave the old workload running, still holding its devices. Under a new key
    Crossplane deletes the old Object, which deletes the old workload.
    """
    return f"{_WORKLOAD_KEY}-{backend}-{engine.name}"


def engine_workload_key(engine: v1alpha1.Engine, stack: str) -> str:
    """workload_key of an engine under the cluster's stack.

    Each backend composes its engines' workloads under its own key, and the
    stack picks the backend, so one call settles the key instead of every
    caller repeating select_backend.
    """
    return workload_key(engine, select_backend(engine, stack))


def scaling_group_key(engine: v1alpha1.Engine) -> str:
    """Response key for the observed Grove PodCliqueScalingGroup of an engine."""
    return f"{_SCALING_GROUP_KEY}-{engine.name}"


def member_role(member: v1alpha1.Member) -> str:
    """A member's role, lowercased, defaulting to standalone.

    The discriminator for a member's claim key and ResourceClaimTemplate name.
    Unique per member only while the XRD caps an engine at one member per role
    (members maxItems: 2); if multiple Workers ever become valid this needs a
    finer discriminator.
    """
    return (member.role or ROLE_STANDALONE).lower()


def claim_key(engine: v1alpha1.Engine, member: placed.Member) -> str:
    """Response key for a member's ResourceClaimTemplate.

    One per member that claims devices: a member's pods all claim the same
    devices through the same template (a template stamps a fresh claim per
    pod), but an engine's members may claim different devices, or none. The
    member role tells an engine's members apart - an engine has at most one
    member per role.

    The key ends in the hash of the template's spec, as the template's name
    does. A template's spec is immutable, so changing it needs a new template.
    Under a new key Crossplane deletes the old template's Object, where a
    renamed manifest under the same key would leave the old template behind.
    """
    return f"{_CLAIM_KEY}-{engine.name}-{member_role(member)}-{_claim_spec_hash(member)}"


def is_claim_key(key: str) -> bool:
    """Whether key is a member's ResourceClaimTemplate response key; see claim_key."""
    return key.startswith(f"{_CLAIM_KEY}-")


def workload_keys(replica: v1alpha1.ModelReplica, stack: str) -> list[str]:
    """Response keys of every engine's workload, in engine order."""
    return [engine_workload_key(g, stack) for g in replica.spec.engines]


# DRA API the ResourceClaimTemplate targets. The manifest is a raw dict wrapped
# in a provider-kubernetes Object, so no generated model is needed.
_DRA_API_VERSION = "resource.k8s.io/v1"

# Name of the pod-level claim that references the per-replica
# ResourceClaimTemplate, and the suffix of the template's own name. Containers
# reference individual requests within the claim.
_POD_CLAIM_NAME = "devices"

# CEL readiness query matching a Deployment's or LeaderWorkerSet's Available=True
# condition. Both publish this condition but neither publishes a Ready
# condition, so provider-kubernetes' DeriveFromObject policy (which only checks a
# Ready condition) can never mark them ready. The has() guards keep the query
# false (not erroring) before the workload first writes its status.
AVAILABLE_CEL = (
    "has(object.status) && has(object.status.conditions) && "
    'object.status.conditions.exists(c, c.type == "Available" && c.status == "True")'
)

# CEL readiness query for an engine's LeaderWorkerSet with every copy ready.
# lws sets Available only once every group is ready and runs the current
# template. The readyReplicas clause catches a scale-up lws hasn't processed
# yet, while Available still describes the old count. lws publishes no
# observedGeneration, so a status read back before lws processes a template
# change can still pass for a moment.
LWS_ALL_COPIES_READY_CEL = (
    AVAILABLE_CEL + " && has(object.status.readyReplicas) && object.status.readyReplicas >= object.spec.replicas"
)

# CEL readiness query for an engine's Deployment with every copy ready and
# running the current spec. Available alone isn't enough: a Deployment stays
# Available with up to its maxUnavailable (25% by default) of copies down. A
# ready pod per copy isn't enough either, because readyReplicas also counts
# the previous ReplicaSet's pods while a rollout replaces them. So the query
# also requires the Deployment controller to have processed the current spec,
# every copy to be updated, and no pod from an older ReplicaSet to remain.
DEPLOYMENT_ALL_COPIES_READY_CEL = (
    AVAILABLE_CEL + " && has(object.status.readyReplicas) && object.status.readyReplicas >= object.spec.replicas"
    " && has(object.status.observedGeneration)"
    " && object.status.observedGeneration == object.metadata.generation"
    " && has(object.status.updatedReplicas) && object.status.updatedReplicas >= object.spec.replicas"
    " && has(object.status.replicas) && object.status.replicas == object.status.updatedReplicas"
)

# Grove publishes no Ready or Available condition on a PodCliqueSet, so
# readiness comes from its replica counters: a replica counts as available once
# every clique and scaling group is at or above minAvailable. observedGeneration
# guards against a count left over from before the last spec change.
# status.podGangStatuses looks useful here but Grove never populates it.
#
# The scaling group's minAvailable is 1, so this is true once one copy of the
# engine is up. GROVE_ALL_COPIES_READY_CEL counts every copy.
GROVE_AVAILABLE_CEL = (
    "has(object.status) && has(object.status.observedGeneration) && "
    "object.status.observedGeneration == object.metadata.generation && "
    "object.spec.replicas > 0 && has(object.status.availableReplicas) && "
    "object.status.availableReplicas >= object.spec.replicas"
)

# CEL readiness query for a Grove PodCliqueScalingGroup with every copy
# available and running the current template. Its availableReplicas counts the
# copies whose cliques are all at or above their minAvailable, whatever template
# they run, so the old copies keep it full after a spec change until the
# rolling update deletes one. updatedReplicas counts only the available copies
# whose cliques run the current template. Unlike the PodCliqueSet's query it
# needs no observedGeneration guard: Grove recounts the group from its cliques
# on every reconcile, and a spec change to the set doesn't bump the group's
# generation.
GROVE_ALL_COPIES_READY_CEL = (
    "has(object.status) && has(object.status.availableReplicas) && "
    "object.status.availableReplicas >= object.spec.replicas && "
    "has(object.status.updatedReplicas) && object.status.updatedReplicas >= object.spec.replicas"
)


def wrap_object(
    provider_config: str,
    manifest: dict,
    *,
    cel_query: str | None = None,
    watch: bool = False,
    observe_only: bool = False,
) -> k8sobjv1alpha1.Object:
    """Wrap a raw manifest in a provider-kubernetes Object for a remote cluster.

    Readiness defaults to SuccessfulCreate: the Object is ready once applied.
    That's right for resources with no meaningful runtime readiness (a Service,
    an HTTPRoute, or a ResourceClaimTemplate that's never reconciled). Pass
    cel_query for a workload whose readiness must reflect its observed status -
    it selects the DeriveFromCelQuery policy with that query (see LWS_ALL_COPIES_READY_CEL).
    Pass watch to have provider-kubernetes update the Object as soon as the
    resource changes, rather than on its next poll or resync. Pass observe_only
    for a resource something else creates, which the Object only reads.
    """
    readiness = (
        k8sobjv1alpha1.Readiness(policy="DeriveFromCelQuery", celQuery=cel_query)
        if cel_query is not None
        else k8sobjv1alpha1.Readiness(policy="SuccessfulCreate")
    )
    spec = k8sobjv1alpha1.Spec(
        providerConfigRef=k8sobjv1alpha1.ProviderConfigRef(
            kind="ClusterProviderConfig",
            name=provider_config,
        ),
        readiness=readiness,
        forProvider=k8sobjv1alpha1.ForProvider(manifest=manifest),
    )
    if watch:
        spec.watch = True
    if observe_only:
        spec.managementPolicies = ["Observe"]
    return k8sobjv1alpha1.Object(spec=spec)


def observed_status(observed: Mapping[str, fnv1.Resource], key: str) -> dict | None:
    """The status of the remote resource an observed Object reads, or None
    until provider-kubernetes has observed it."""
    found = observed.get(key)
    if not found:
        return None
    obj = k8sobjv1alpha1.Object.model_validate(resource.struct_to_dict(found.resource))
    if not (obj.status and obj.status.atProvider and obj.status.atProvider.manifest):
        return None
    status = obj.status.atProvider.manifest.get("status")
    return status if isinstance(status, dict) else {}


def ready_replicas(key: str, observed: Mapping[str, fnv1.Resource]) -> int:
    """An engine's ready copies from its Deployment's ready pods or its
    LeaderWorkerSet's ready groups, observed under key. Both leave
    readyReplicas out at 0."""
    status = observed_status(observed, key) or {}
    return int(status.get("readyReplicas") or 0)


def serving_label(replica: v1alpha1.ModelReplica) -> str:
    """The serving label value a replica's serving pods share.

    The replica name, so the shared Service selects every engine's leader and
    Standalone pods.
    """
    return _name(replica.metadata)


def engine_container(member: v1alpha1.Member) -> v1alpha1.Container:
    """Return a member's container named 'engine'. The XRD's CEL validation
    guarantees exactly one exists per member, so this always succeeds.
    """
    return next(c for c in member.template.spec.containers if c.name == "engine")


def sidecar_containers(member: v1alpha1.Member) -> list[dict]:
    """A member's containers other than 'engine', as the user wrote them.

    Modelplane decorates only the engine container (claims, env, mounts, probe),
    so these pass through untouched. Each member has its own template, so the
    user chooses which pods of a gang run them.
    """
    return [c.model_dump(exclude_none=True) for c in member.template.spec.containers if c.name != "engine"]


def pod_spec(member: v1alpha1.Member, engine: dict, cache_volumes: list[dict]) -> dict:
    """Build the pod fields shared by the workload backends."""
    template = member.template.spec
    spec = {
        "containers": [engine, *sidecar_containers(member)],
        "volumes": [
            {"name": SHM_VOLUME, "emptyDir": {"medium": "Memory"}},
            *cache_volumes,
            *(volume.model_dump(exclude_none=True) for volume in template.volumes or []),
        ],
    }
    if template.initContainers:
        spec["initContainers"] = [container.model_dump(exclude_none=True) for container in template.initContainers]
    if template.imagePullSecrets:
        spec["imagePullSecrets"] = [secret.model_dump(exclude_none=True) for secret in template.imagePullSecrets]
    return spec


def engine_template_fields(container: v1alpha1.Container, cache_mounts: list[dict]) -> dict:
    """Merge the engine's mounts and pass through its startup and liveness probes."""
    return {
        "volumeMounts": [
            # vLLM tensor parallelism and NIXL KV transfer need a large /dev/shm.
            {"name": SHM_VOLUME, "mountPath": SHM_MOUNT_PATH},
            *cache_mounts,
            *(mount.model_dump(exclude_none=True) for mount in container.volumeMounts or []),
        ],
        **container.model_dump(include={"livenessProbe", "startupProbe"}, exclude_none=True),
    }


def serving_port(replica: v1alpha1.ModelReplica) -> int:
    """The port the replica's serving pods receive requests on.

    The InferencePool sends every request there, so it's one port for every
    engine of the replica.
    """
    serving = replica.spec.serving
    if serving and serving.port:
        return serving.port
    return DEFAULT_SERVING_PORT


def engine_ports(container: v1alpha1.Container, pool_port: int) -> list[dict]:
    """A serving engine container's ports, always including the http port.

    The engine serves on the pool port unless another container takes it. In
    that case the XRD requires the engine to declare a separate http port.
    """
    ports = declared_ports(container)
    if any(p.get("name") == ENGINE_PORT_NAME for p in ports):
        return ports
    # An engine that declares the serving port without a name serves its API
    # there, so that port is the http port. The XRD rejects any other name for it.
    for p in ports:
        if p["containerPort"] == pool_port:
            p["name"] = ENGINE_PORT_NAME
            return ports
    ports.insert(0, {"name": ENGINE_PORT_NAME, "containerPort": pool_port})
    return ports


def declared_ports(container: v1alpha1.Container) -> list[dict]:
    """A container's ports as the user wrote them, for a pod that doesn't serve."""
    return [p.model_dump(exclude_none=True) for p in container.ports or []]


def engine_readiness_probe(container: v1alpha1.Container, pool_port: int) -> dict:
    """The readiness probe for a serving engine container.

    Use the engine's probe if set. Otherwise send GET /health to its http port.
    """
    if container.readinessProbe:
        return container.readinessProbe.model_dump(exclude_none=True)
    http = next(p["containerPort"] for p in engine_ports(container, pool_port) if p.get("name") == ENGINE_PORT_NAME)
    return {
        "httpGet": {"path": "/health", "port": http},
        "initialDelaySeconds": 30,
        "periodSeconds": 10,
        # Kubernetes defaults the probe timeout to 1s. Some engines' /health
        # isn't instant - SGLang's sits right at ~1s - so a 1s timeout flaps the
        # probe and the pod never goes Ready. 5s gives a slow /health room
        # without masking a real hang.
        "timeoutSeconds": 5,
    }


def engine_member(engine: placed.Engine, role: str) -> placed.Member | None:
    """The engine's member with this role, or None.

    An engine has at most one member of each role (a single Standalone, or one
    Leader and one Worker), so the first match is the only match.
    """
    return next((m for m in engine.members if (m.role or ROLE_STANDALONE) == role), None)


def select_backend(engine: v1alpha1.Engine, stack: str) -> str:
    """Pick the serving path for an engine from its member roles.

    A single Standalone member is a self-contained pod, served natively as a
    Deployment. A Leader plus Worker gang coordinates across nodes, served by
    the cluster's chosen stack: Standard (a LeaderWorkerSet, the LLMD backend)
    or Dynamo (a Grove PodCliqueSet).
    """
    if any((m.role or ROLE_STANDALONE) == ROLE_STANDALONE for m in engine.members):
        return NATIVE
    return GROVE if stack == "Dynamo" else LLMD


def engine_name(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine) -> str:
    """The base name for an engine's composed workload and claim resources.

    Every engine's resources are qualified by the engine name: per-replica so
    co-located replicas of one deployment don't collide on the remote cluster,
    and per-engine so a multi-engine replica's workloads don't collide with each
    other. Names the native Deployment. The llm-d LeaderWorkerSet and the Grove
    gang use lws_name and grove_pcs_name instead, which budget for their own
    name rules.
    """
    return resource.child_name(_name(replica.metadata), engine.name)


_DNS_1035_LABEL = re.compile(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?")


def dns_1035_label(candidate: str, prefix: str, max_length: int = 63) -> str:
    """candidate if it's a DNS-1035 label of at most max_length characters, else
    a name derived from it that is.

    A DNS-1035 label is lowercase alphanumerics and '-', starting with a
    letter, and names a Service. A replica's name is a DNS-1123 subdomain, so a
    name built from it may run long, contain dots, or start with a digit. Such a
    name is hashed behind the prefix, which keeps it starting with a letter. The
    hash covers the raw name and dots are replaced afterwards, so names
    differing only in '.' versus '-' stay distinct. A truncated name drops a
    trailing '.' along with any '-', so replacing it can't leave '--' before
    the hash. A name that's already valid is returned unchanged, so nothing
    composed under it is renamed.
    """
    if len(candidate) <= max_length and _DNS_1035_LABEL.fullmatch(candidate):
        return candidate
    full = f"{prefix}-{candidate}"
    h = hashlib.sha256(full.encode()).hexdigest()[:5]
    return f"{full[: max_length - len(h) - 1].rstrip('-.')}-{h}".replace(".", "-")


# A LeaderWorkerSet names its headless Service after itself, so LWS's webhook
# rejects a name that isn't a DNS-1035 label. It also names its StatefulSets
# after itself, {lws} for the leaders and {lws}-{group} for each group's
# workers, and Kubernetes can't create a StatefulSet's pods once its name
# passes 52 characters (kubernetes/kubernetes#64023). The XRD allows an engine
# 64 copies, so the last group is at most 63.
_LWS_NAME_MAX = 52 - len("-63")


def lws_name(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine) -> str:
    """The LeaderWorkerSet name for a gang engine.

    engine_name where LWS can use it with the most copies an engine can have,
    rather than the copies this one has, so scaling an engine never renames
    its LeaderWorkerSet.
    """
    return dns_1035_label(engine_name(replica, engine), "lws", _LWS_NAME_MAX)


# Grove rejects a PodCliqueSet whose resource names sum past 45 characters:
# len(pcs) + len(pcsg) + len(pclq). With "gang" and "worker" that leaves 35 for
# the PodCliqueSet name. This reserves more than it has to, since the composed
# pod name carries replica indices and Grove's own random suffix on top, and
# it's tighter than the 63-character budget engine_name() uses.
_GROVE_PCS_NAME_MAX = 24


def grove_pcs_name(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine) -> str:
    """The PodCliqueSet name for a gang engine.

    Same shape as resource.child_name (a deterministic hash suffix keeps two
    truncated-to-the-same-prefix names from colliding), but truncated to
    Grove's tighter name budget rather than the general 63-character limit.

    Dots are replaced after hashing, since Grove names the gang's headless
    Service after the PodCliqueSet and a Service name can't contain one. A
    truncated prefix drops a trailing '.' along with any '-', so replacing it
    can't leave '--' before the hash. A leading digit is left alone:
    Kubernetes accepts one in a Service name from 1.36, so a PodCliqueSet named
    that way may be running there, and renaming it would orphan it.
    """
    full = f"{_name(replica.metadata)}-{engine.name}"
    h = hashlib.sha256(full.encode()).hexdigest()[:5]
    prefix = full[: _GROVE_PCS_NAME_MAX - len(h) - 1].rstrip("-.")
    return f"{prefix}-{h}".replace(".", "-")


def claim_template_name(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, member: placed.Member) -> str:
    """ResourceClaimTemplate name for a member.

    Per-replica, per-engine, per-member-role: derived from the same parts as
    engine_name (flat, not nested through engine_name's already-hashed result)
    so concurrent replicas of the same deployment on one cluster stay distinct.
    One template serves every pod of the member - a template stamps a fresh
    claim per pod - but an engine's members may claim different devices, so
    each claiming member gets its own. The name also carries a hash of the
    template's spec, so changing it composes a new template; see claim_key.
    """
    return resource.child_name(
        _name(replica.metadata), engine.name, member_role(member), _POD_CLAIM_NAME, _claim_spec_hash(member)
    )


def _claim_spec(member: placed.Member) -> dict:
    """The ResourceClaimTemplate spec for a claiming member's device requests.

    Each resolved device request (the DeviceClass the member's binding names,
    with the count and CEL selectors of its nodeSelector) becomes one
    DeviceRequest carrying them verbatim, and a CPU request carries the
    engine's cpu request as its capacity.
    """
    # Callers (the backends) gate on `if member.deviceRequests`, so it's only
    # reached for a member that claims devices.
    assert member.deviceRequests is not None
    device_requests = []
    for r in member.deviceRequests:
        exactly: dict = {"deviceClassName": r.deviceClassName, "count": int(r.count or 1)}
        selectors = [{"cel": {"expression": s.cel}} for s in (r.selectors or []) if s.cel]
        if selectors:
            exactly["selectors"] = selectors
        if r.deviceClassName == _CPU_DEVICE_CLASS:
            # dra-driver-cpu's grouped device holds its cores as consumable
            # capacity, and a claim with no capacity request consumes the
            # whole device - which the driver refuses while the node's
            # shared containers (every DaemonSet) need somewhere to run.
            # So a CPU claim asks for an explicit share: the engine
            # container's own cpu request, the number the driver's
            # contract already requires there (the kubelet accounts CPUs
            # only from requests until KEP-5517). One number, stated
            # once, sizes the cgroup accounting and the cpuset alike;
            # invalid_cpu_claim gates on it being present.
            container = engine_container(member)
            assert container.resources is not None and container.resources.requests is not None
            exactly["capacity"] = {"requests": {_CPU_CAPACITY: str(container.resources.requests["cpu"])}}
        device_requests.append({"name": r.name, "exactly": exactly})
    return {"devices": {"requests": device_requests}}


def _claim_spec_hash(member: placed.Member) -> str:
    """A short hash of a claiming member's ResourceClaimTemplate spec; see claim_key."""
    encoded = json.dumps(_claim_spec(member), sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()[:5]


def engine_resources(container: v1alpha1.Container, *, claim: bool) -> dict:
    """The engine container's resources: the user's requests and limits, and its device claim.

    GPUs bind only via DRA: the engine references the pod-level claim backed by
    the member's ResourceClaimTemplate and never sets a device-plugin
    extended-resource limit. Only a member with device requests claims; a
    claimless member's pod has no pod-level claim to reference.

    We emit one container claim entry referencing the pod-level claim, with no
    `request` field, so the entire claim (all of its device requests) is made
    available to the engine. A per-request entry would need a unique `name` per
    entry - resources.claims is a list-map keyed on `name` alone - and the engine
    uses every device anyway, so referencing the whole claim is both correct and
    simplest.
    """
    resources = container.resources.model_dump(exclude_none=True) if container.resources else {}
    if claim:
        resources["claims"] = [{"name": _POD_CLAIM_NAME}]
    return resources


# The DeviceClass dra-driver-cpu registers, and the qualified name its
# grouped devices hold their cores under. A member claiming through this
# class sizes its claim from the engine's cpu request (see
# resource_claim_template); the names are the driver's contract, kept in
# sync with the dra-driver-cpu pin in compose-serving-stack's
# stacks/common.py.
_CPU_DEVICE_CLASS = "dra.cpu"
_CPU_CAPACITY = "dra.cpu/cpu"


def invalid_cpu_claim(replica: placed.ModelReplica) -> str | None:
    """Explain why a member's dra.cpu claim can't be sized, or None if every one can.

    A CPU claim takes the engine container's cpu request from one device
    (see resource_claim_template), so the function stops on a claim it
    can't size that way rather than compose one the driver refuses or
    that over-claims. Without a request the claim would take the whole
    device, which leaves the node's shared containers nowhere to run.
    Across more than one device, each would take the full request.
    """
    for engine in replica.spec.engines:
        for member in engine.members:
            cpu = [r for r in (member.deviceRequests or []) if r.deviceClassName == _CPU_DEVICE_CLASS]
            if not cpu:
                continue
            name = f"{engine.name}/{member_role(member)}"
            if sum(int(r.count or 1) for r in cpu) > 1:
                return (
                    f"{name} claims more than one dra.cpu device, but a dra.cpu claim takes the engine "
                    "container's cpu request from a single device: claim one"
                )
            container = engine_container(member)
            requests = (container.resources.requests if container.resources else None) or {}
            if "cpu" not in requests:
                return (
                    f"a dra.cpu claim is sized from the engine container's cpu request, and {name} sets none: "
                    "set resources requests and limits cpu to the cores the claim should take, below the "
                    "device's total so the node's shared containers keep a core"
                )
    return None


# Taints inference node pools carry so unrelated pods don't land on them, one
# per device stack: the cluster compositions taint NVIDIA GPU pools
# nvidia.com/gpu and CPU pools modelplane.ai/cpu, and BYO AMD pools carry
# amd.com/gpu. A pod that claims a device must tolerate its pool's taint to
# schedule there, and with devices bound via DRA (not a device plugin's
# extended resource) nothing injects the toleration for us - the
# ExtendedResourceToleration admission controller only acts on nvidia.com/gpu
# resource requests, which DRA pods don't make. Every engine pod tolerates the
# whole list: tolerating a taint its pool never carries is harmless, and the
# pool nodeSelector is what places the pod, so the accelerator needn't thread
# through placement. compose-serving-stack passes the cluster agent the same
# taints as its toleratedTaints.
_POOL_TOLERATIONS = [
    {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
    {"key": "amd.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
    {"key": "modelplane.ai/cpu", "operator": "Exists", "effect": "NoSchedule"},
]

# Node label identifying the pool a node belongs to. Every cluster function that
# provisions nodes stamps it on each pool it provisions; the FleetScheduler
# places a replica's engines on pools by name, and we steer the pod onto that
# pool by selecting this label. For BYO (Existing) clusters Modelplane doesn't
# provision the nodes, so the operator must label their pool's nodes with this
# key for the pod to schedule (documented on the InferenceClass XRD).
_LABEL_POOL = "modelplane.ai/pool"

# compose-serving-stack composes a Kubernetes PriorityClass named with this
# prefix for every ModelPriorityClass, and one named without it for replicas
# with none, on every cluster, so the two functions must change together.
_PRIORITY_CLASS_PREFIX = "modelplane-"
_DEFAULT_PRIORITY_CLASS = "modelplane"


def priority_class_name(replica: v1alpha1.ModelReplica) -> str:
    """The Kubernetes PriorityClass a replica's engine pods name.

    A replica with no priority class has priority 0 in the fleet's plan. It
    names a PriorityClass valued 0 so a cluster ranks it the same way, rather
    than by the cluster's default: a global default PriorityClass, or 50 on
    KAI.
    """
    if replica.spec.priorityClassName:
        return _PRIORITY_CLASS_PREFIX + replica.spec.priorityClassName
    return _DEFAULT_PRIORITY_CLASS


def place_pod(pod_spec: dict, replica: placed.ModelReplica, engine: placed.Engine, member: placed.Member) -> None:
    """Constrain a member's serving pod to the placement its replica's binding chose.

    Pins the pod to the node pool its engine is placed on, wires it to claim
    its devices via DRA through the member's claim, and tolerates every
    inference pool taint. Every pod of one member shares this - a native
    Deployment pod, a LeaderWorkerSet leader or worker pod, or a Grove leader
    or worker clique pod.

    The pool nodeSelector is what makes the FleetScheduler's pool choice real:
    the scheduler matched a pool and its binding names one for each engine,
    but DRA would otherwise place the pod on any pool whose devices satisfy
    the claim. Without the pin the fleet's per-pool capacity accounting
    drifts from where pods actually run, and a claim: Synthetic device
    (matched for placement but never claimed) isn't enforced at all, since
    pool selection is its only enforcement.

    A claiming member's pods reference its ResourceClaimTemplate; a
    template-backed claim (not a shared ResourceClaim) gives each pod its own
    claim. A claimless member - one with no deviceRequests, like a
    coordinator-only leader - gets no claim at all: only the pool pin places
    its pods, packed onto the gang's nodes by the cluster's scheduler. It still
    tolerates the pool taints, since the pool it rides along on carries one.

    Every pod names its replica's PriorityClass, so the cluster binds the pods
    of more important replicas first when devices free up.
    """
    pod_spec["nodeSelector"] = {_LABEL_POOL: member.nodePoolName}
    pod_spec["priorityClassName"] = priority_class_name(replica)
    if member.deviceRequests:
        pod_spec["resourceClaims"] = [
            {"name": _POD_CLAIM_NAME, "resourceClaimTemplateName": claim_template_name(replica, engine, member)}
        ]
    pod_spec.setdefault("tolerations", []).extend(_POOL_TOLERATIONS)


def resource_claim_template(
    replica: placed.ModelReplica, engine: placed.Engine, member: placed.Member, provider_config: str
) -> k8sobjv1alpha1.Object:
    """Compose a DRA ResourceClaimTemplate Object for a member.

    Only called for a member with device requests; a claimless member composes
    no template. One template serves every pod of the member, and DRA stamps a
    fresh claim per pod.
    """
    return wrap_object(
        provider_config,
        {
            "apiVersion": _DRA_API_VERSION,
            "kind": "ResourceClaimTemplate",
            "metadata": {"name": claim_template_name(replica, engine, member), "namespace": remote_namespace(replica)},
            "spec": {"spec": _claim_spec(member)},
        },
    )
