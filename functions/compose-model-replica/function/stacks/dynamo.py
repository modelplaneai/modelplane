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

"""Compose one Dynamo graph per ModelReplica; the operator owns its workloads.

Engine and runtime containers are authored together in each member template.
Modelplane supplies placement, device claims and the shared frontend; it does
not interpret images, commands, arguments or health protocols.
"""

import hashlib
import json
import re
from collections.abc import Mapping

from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from models.ai.modelplane.modelreplica import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1

from function import routing
from function.backends import base

FRONTEND = "frontend"
WORKLOAD_KEY = "workload-dynamo"
# Operator Services expose port 8000 and target the frontend container's named http port.
FRONTEND_SERVICE_PORT = 8000

# Keep the managed frontend paired with the published snapshot in compose-serving-stack/stacks/dynamo.py.
FRONTEND_IMAGE = "nvcr.io/nvidia/ai-dynamo/dynamo-frontend-nightly:20261209-8d8c6cf"
RUNTIME_VERSION = "1.9.0"
KAI_QUEUE = "modelplane"

READY_CEL = (
    "has(object.status) && has(object.status.observedGeneration) && "
    "object.status.observedGeneration == object.metadata.generation && "
    "has(object.status.conditions) && "
    'object.status.conditions.exists(c, c.type == "Ready" && c.status == "True")'
)


def _frontend_env(replica: v1alpha1.ModelReplica) -> list[dict]:
    """Forward model credentials and their ordered Kubernetes env dependencies."""
    result: dict[str, dict] = {}
    managed = {"DYN_ROUTER_MODE", "DYN_SYSTEM_PORT"}
    if replica.spec.modelCacheRef:
        managed.add("HF_HUB_CACHE")
    for engine in replica.spec.engines:
        for member in engine.members:
            if member.role == base.ROLE_WORKER:
                continue
            env = [e.model_dump(exclude_none=True) for e in base.engine_container(member).env or []]
            names = {"HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HF_ENDPOINT"}
            names.update(e["name"] for e in env if e.get("valueFrom", {}).get("secretKeyRef"))
            for _ in env:
                dependencies = {
                    name
                    for e in env
                    if e["name"] in names
                    for name in re.findall(r"\$\(([A-Za-z_][A-Za-z_0-9]*)\)", e.get("value", ""))
                }
                if dependencies.issubset(names):
                    break
                names.update(dependencies)
            for entry in env:
                name = entry["name"]
                if name not in names or name in managed:
                    continue
                if name in result and result[name] != entry:
                    raise ValueError("Dynamo model-hub credential settings must agree across serving members")
                result[name] = entry
    return list(result.values())


def graph_revision(replica: v1alpha1.ModelReplica) -> str:
    """Hash immutable graph topology; authored container changes use ordinary rollouts."""
    engines = [
        {
            "name": engine.name,
            "type": (engine.phase or "worker").lower(),
            "members": [
                {"role": base.member_role(member), "nodes": int(member.worker.nodes) if member.worker else 1}
                for member in sorted(engine.members, key=base.member_role)
            ],
        }
        for engine in sorted(replica.spec.engines, key=lambda e: e.name)
    ]
    shape = {"engines": engines}
    return hashlib.sha256(json.dumps(shape, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:10]


def workload_key(replica: v1alpha1.ModelReplica) -> str:
    """Changing both the Object key and DGD name makes Crossplane delete the previous graph."""
    return f"{WORKLOAD_KEY}-{graph_revision(replica)}"


def graph_name(replica: v1alpha1.ModelReplica) -> str:
    """Leave room for component Services; the operator separately bounds Grove PCS names."""
    # PCSNameForDGD owns Grove's combined-name budget, including role suffixes.
    # https://github.com/ai-dynamo/dynamo/blob/e37f0b91f841e12715e412b375a40842ec6010b6/deploy/operator/internal/dynamo/graph.go#L1441
    return base.dns_1035_label(f"{base._name(replica.metadata)}-{graph_revision(replica)}", "dgd", 46)


def component_name(engine: v1alpha1.Engine) -> str:
    """Fit PCS + component + component-worker into Grove's 45-character budget."""
    return base.dns_1035_label(engine.name, "worker", 15)


def _validate_engine_names(engines: list[v1alpha1.Engine]) -> str | None:
    """Components and their expanded roles share one graph and PodCliqueSet."""
    components: dict[str, str] = {}
    cliques: dict[str, str] = {}
    for engine in engines:
        if engine.name == FRONTEND:
            return "Dynamo reserves engine name frontend for its router component"
        name = component_name(engine).lower()
        if name in components:
            return f"Dynamo component name {name} is shared by engines {components[name]} and {engine.name}"
        components[name] = engine.name

        # The pinned operator expands each gang into these two cliques in the shared PCS.
        # https://github.com/ai-dynamo/dynamo/blob/8d8c6cf864e9e361cbb82e9c879a99119069ee4d/deploy/operator/internal/dynamo/graph.go#L1340
        names = (
            [name] if base.engine_member(engine, base.ROLE_STANDALONE) is not None else [f"{name}-ldr", f"{name}-wkr"]
        )
        for clique in names:
            if clique in cliques:
                return f"Dynamo Grove clique name {clique} is shared by engines {cliques[clique]} and {engine.name}"
            cliques[clique] = engine.name
    return None


def _validate_member(member: v1alpha1.Member) -> str | None:
    """The container names used by the operator and its DRA incompatibility."""
    pod = member.template.spec
    if any(c.name in {"main", "runtime"} for c in pod.containers) or any(
        c.name == "main" for c in pod.initContainers or []
    ):
        return "Dynamo reserves container name main; runtime is an init container"
    if any(c.name == "runtime" and c.restartPolicy != "Always" for c in pod.initContainers or []):
        return "Dynamo runtime init containers require restartPolicy: Always"

    # Native engine ports stay explicit; only the runtime sidecar receives operator defaults.
    engine = base.engine_container(member)
    ports = {port.name for port in engine.ports or []}
    for name, probe in (
        ("readinessProbe", engine.readinessProbe),
        ("livenessProbe", engine.livenessProbe),
        ("startupProbe", engine.startupProbe),
    ):
        if probe is None:
            continue
        for action in (probe.httpGet, probe.tcpSocket):
            if action and isinstance(action.port, str) and action.port not in ports:
                return f"Dynamo engine {name} names undeclared port {action.port}"

    metadata = member.template.metadata
    if metadata and "dynamo.nvidia.com/gpu-power-limit" in (metadata.annotations or {}):
        return "Dynamo gpu-power-limit annotations are incompatible with Modelplane DRA claims"
    return None


def validate(replica: v1alpha1.ModelReplica) -> str | None:
    """Validate the operator's structural contract without inspecting engine launches."""
    serving = replica.spec.serving
    if serving and (serving.router == "EndpointPicker" or serving.endpointPicker is not None):
        return (
            "serving.router: EndpointPicker requires a Standard cluster"
            if serving.router == "EndpointPicker"
            else "Dynamo routing does not accept serving.endpointPicker"
        )

    if error := _validate_engine_names(replica.spec.engines):
        return error
    for engine in replica.spec.engines:
        for member in engine.members:
            if error := _validate_member(member):
                return error
    try:
        _frontend_env(replica)
    except ValueError as err:
        return str(err)
    return None


def _pod_template(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, member: v1alpha1.Member) -> dict:
    authored = base.engine_container(member)
    container = authored.model_dump(exclude_none=True)
    container["name"] = "main"
    resources = base.engine_resources(authored, claim=bool(member.deviceRequests))
    if resources:
        container["resources"] = resources
    volumes, mounts = base.cache_mounts(replica)
    container.update(base.engine_template_fields(authored, mounts))
    env = []
    if member.role != base.ROLE_STANDALONE:
        env = [
            {"name": base.LEADER_ADDRESS_ENV, "value": "$(DYNAMO_LEADER_ADDRESS)"},
            {"name": base.RANK_ENV, "value": "$(DYNAMO_RANK)"},
        ]
    container["env"] = [
        *env,
        *base.cache_env(replica),
        *base.modelexpress_env(replica, "Dynamo"),
        *container.get("env", []),
    ]
    if security := base.modelexpress_security_context(replica, "Dynamo"):
        container["securityContext"] = security
    spec = base.pod_spec(member, container, volumes)
    base.place_pod(spec, replica, engine, member)
    return {"metadata": base.pod_metadata(member, {}, replica=replica, engine=engine), "spec": spec}


def build(replica: v1alpha1.ModelReplica, provider_config: str) -> dict[str, k8sobjv1alpha1.Object]:
    if invalid := validate(replica):
        raise ValueError(invalid)
    assert replica.metadata is not None
    components = []
    volumes, mounts = base.cache_mounts(replica)
    container = {
        "name": "main",
        "image": FRONTEND_IMAGE,
        "command": ["python3", "-m", "dynamo.frontend"],
        "env": [
            *base.cache_env(replica),
            {"name": "DYN_ROUTER_MODE", "value": "kv"},
            *_frontend_env(replica),
        ],
    }
    if mounts:
        container["volumeMounts"] = mounts
    pod = {"containers": [container]}
    if volumes:
        pod["volumes"] = volumes
    components.append(
        {
            "name": FRONTEND,
            "type": "frontend",
            "runtimeVersionOverride": RUNTIME_VERSION,
            "replicas": 1,
            "podTemplate": {"metadata": {"labels": base.fleet_labels(replica, FRONTEND)}, "spec": pod},
        }
    )
    composed = {}
    for engine in replica.spec.engines:
        component = {
            "name": component_name(engine),
            "type": (engine.phase or "worker").lower(),
            "runtimeVersionOverride": RUNTIME_VERSION,
            "replicas": int(engine.copies or 1),
        }
        if standalone := base.engine_member(engine, base.ROLE_STANDALONE):
            component["podTemplate"] = _pod_template(replica, engine, standalone)
        else:
            worker = base.engine_member(engine, base.ROLE_WORKER)
            assert worker is not None
            nodes = int(worker.worker.nodes) if worker.worker else 1
            component["multinode"] = {"nodeCount": nodes + 1}
            component["roles"] = [
                {
                    "name": base.member_role(m),
                    "replicas": nodes if m.role == base.ROLE_WORKER else 1,
                    "podTemplate": _pod_template(replica, engine, m),
                }
                for m in engine.members
            ]
        components.append(component)
        for member in engine.members:
            if member.deviceRequests:
                composed[base.claim_key(engine, member)] = base.resource_claim_template(
                    replica, engine, member, provider_config
                )
    composed[workload_key(replica)] = base.wrap_object(
        provider_config,
        {
            "apiVersion": "nvidia.com/v1beta1",
            "kind": "DynamoGraphDeployment",
            "metadata": {
                "name": graph_name(replica),
                "namespace": base.remote_namespace(replica),
                # The operator supports this annotation independently of the component templates.
                # https://github.com/ai-dynamo/dynamo/blob/e37f0b91f841e12715e412b375a40842ec6010b6/deploy/operator/internal/dynamo/grove_update_strategy.go#L33
                "annotations": {
                    "nvidia.com/grove-update-strategy": "Coherent",
                    "nvidia.com/kai-scheduler-queue": KAI_QUEUE,
                },
            },
            "spec": {"components": components},
        },
        cel_query=READY_CEL,
        watch=True,
    )
    return composed


def ready_copies(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, observed: Mapping[str, fnv1.Resource]) -> int:
    """Use component counters, which count gang copies rather than individual pods."""
    status = base.observed_status(observed, workload_key(replica)) or {}
    component = status.get("components", {}).get(component_name(engine), {})
    return int(component.get("availableReplicas", component.get("readyReplicas")) or 0)


def frontend_ready(replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource]) -> bool:
    status = base.observed_status(observed, workload_key(replica)) or {}
    component = status.get("components", {}).get(FRONTEND, {})
    return int(component.get("readyReplicas", component.get("availableReplicas")) or 0) > 0


def waiting_reason(replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource]) -> str | None:
    """Keep the replacement reason until the new graph can serve, even after the old Object disappears."""
    current = workload_key(replica)
    conditions = (replica.status.conditions or []) if replica.status else []
    if any(key.startswith(f"{WORKLOAD_KEY}-") and key != current for key in observed) or any(
        c.type == "ModelServing" and c.status == "False" and c.reason == "ReplacingGraph" for c in conditions
    ):
        return "ReplacingGraph"
    return None


def workload_keys(replica: v1alpha1.ModelReplica, _observed: Mapping[str, fnv1.Resource]) -> list[str]:
    return [workload_key(replica)]


def route(
    composed: dict[str, k8sobjv1alpha1.Object], replica: v1alpha1.ModelReplica, provider_config: str
) -> dict[str, k8sobjv1alpha1.Object]:
    out = dict(composed)
    manifest = routing._http_route(
        replica,
        base._name(replica.metadata),
        backend_ref={
            "group": "",
            "kind": "Service",
            "name": f"{graph_name(replica)}-frontend",
            "port": FRONTEND_SERVICE_PORT,
        },
    )
    out[base.ROUTE_KEY] = base.wrap_object(provider_config, manifest)
    return out


class DynamoStack:
    """Compose and observe the replica as one operator-owned serving graph."""

    validate = staticmethod(validate)
    build = staticmethod(build)
    ready_copies = staticmethod(ready_copies)
    serving_ready = staticmethod(frontend_ready)
    workload_keys = staticmethod(workload_keys)
    waiting_reason = staticmethod(waiting_reason)
    route = staticmethod(route)

    def warnings(self, _replica: v1alpha1.ModelReplica) -> list[str]:
        return []
