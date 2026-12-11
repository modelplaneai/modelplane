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

Native engines retain their launches, probes, placement and device claims.
Modelplane recognizes their backend and native gRPC listener, then injects
the matching runtime sidecar and a frontend paired with the operator snapshot.
"""

import hashlib
import json
from collections.abc import Mapping

from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from models.ai.modelplane.modelreplica import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1

from function import native_interface, routing
from function.backends import base

FRONTEND = "frontend"
WORKLOAD_KEY = "workload-dynamo"
# Operator Services expose port 8000 and target the frontend container's named http port.
FRONTEND_SERVICE_PORT = 8000

# Keep the managed frontend paired with the published snapshot in compose-serving-stack/stacks/dynamo.py.
FRONTEND_IMAGE = "nvcr.io/nvidia/ai-dynamo/dynamo-frontend-nightly:20261209-8d8c6cf"
FRONTEND_RUNTIME_VERSION = "1.9.0"
RUNTIME_IMAGE = "nvcr.io/nvidia/ai-dynamo/dynamo-sidecar-nightly:20261209-8d8c6cf"
KAI_QUEUE = "modelplane"

READY_CEL = (
    "has(object.status) && has(object.status.observedGeneration) && "
    "object.status.observedGeneration == object.metadata.generation && "
    "has(object.status.conditions) && "
    'object.status.conditions.exists(c, c.type == "Ready" && c.status == "True")'
)


def backend_framework(engine: v1alpha1.Engine) -> str:
    """Recognize native launchers first, then engine image names; never inspect application sidecars."""
    backends: set[str] = set()
    for member in engine.members:
        if member.role == base.ROLE_WORKER:
            continue
        detected = native_interface.backend(base.engine_container(member).model_dump(exclude_none=True))
        if detected is None:
            raise ValueError(
                f"Cannot identify one native vLLM, SGLang or TensorRT-LLM backend for engine {engine.name}; "
                "use a recognizable native server command or engine image"
            )
        backends.add(detected)
    if len(backends) != 1:
        raise ValueError(f"Engine {engine.name} must use one native backend across its serving members")
    return next(iter(backends))


def _graph_backend(replica: v1alpha1.ModelReplica) -> str:
    backends = {backend_framework(engine) for engine in replica.spec.engines}
    if len(backends) != 1:
        raise ValueError("A Dynamo graph requires one native engine backend across its components")
    return next(iter(backends))


def _grpc_port(member: v1alpha1.Member) -> int | None:
    return native_interface.inspect(base.engine_container(member).model_dump(exclude_none=True)).grpc_port


def _model_env(
    member: v1alpha1.Member, *, include_mounts: bool = False, arguments: list[str] | None = None
) -> list[dict]:
    return native_interface.model_env(
        base.engine_container(member).model_dump(exclude_none=True), include_mounts=include_mounts, arguments=arguments
    )


def _frontend_env(replica: v1alpha1.ModelReplica) -> list[dict]:
    return native_interface.frontend_env(replica.spec.model_dump(exclude_none=True))


def _runtime(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, member: v1alpha1.Member) -> dict | None:
    authored = base.engine_container(member)

    # Only TRT Workers declaring OpenEngine need a telemetry relay; TP followers remain compute-only.
    if not native_interface.needs_runtime(member.model_dump(exclude_none=True)):
        return None
    interface = native_interface.inspect(authored.model_dump(exclude_none=True))
    port = interface.grpc_port
    if port is None:
        raise ValueError(
            f"Dynamo member {engine.name}/{base.member_role(member)} must enable native gRPC "
            "and declare its grpc port, gRPC readiness probe or --grpc-port"
        )
    system_port = native_interface.system_port(member.template.spec.model_dump(exclude_none=True), interface)
    args = native_interface.runtime_args(interface, engine.phase)
    container = {
        "name": "runtime",
        "image": RUNTIME_IMAGE,
        "command": [f"dynamo-{interface.backend}-sidecar"],
        "args": args,
        "restartPolicy": "Always",
        "ports": [{"name": "system", "containerPort": system_port}],
        "env": [
            {"name": "DYN_SYSTEM_PORT", "value": str(system_port)},
            *_model_env(member, include_mounts=True, arguments=args),
        ],
    }
    if authored.volumeMounts:
        container["volumeMounts"] = [mount.model_dump(exclude_none=True) for mount in authored.volumeMounts]
    _, mounts = base.cache_mounts(replica)
    if mounts:
        _cache_container(container, replica, mounts)
    return container


def graph_revision(replica: v1alpha1.ModelReplica) -> str:
    """Hash immutable graph shape, backend and routing topology, not mutable launch settings."""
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
    shape = {
        "backendFramework": _graph_backend(replica),
        "engines": engines,
    }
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


def validate(replica: v1alpha1.ModelReplica) -> str | None:
    """Validate the same native contract used before placement and retention."""
    return native_interface.validate_dynamo(replica.spec.model_dump(exclude_none=True))


def _cache_container(container: dict, replica: v1alpha1.ModelReplica, mounts: list[dict]) -> None:
    """Share cached model metadata with runtime consumers, preserving authored mounts."""
    authored = container.get("volumeMounts", [])
    paths = {mount["mountPath"] for mount in authored}
    if mounts or authored:
        container["volumeMounts"] = [*(mount for mount in mounts if mount["mountPath"] not in paths), *authored]
    container["env"] = [*base.cache_env(replica), *container.get("env", [])]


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
    runtime = _runtime(replica, engine, member)
    serving = member.role != base.ROLE_WORKER or runtime is not None
    if serving and not authored.readinessProbe:
        port = _grpc_port(member)
        if backend_framework(engine) == "sglang":
            # SGLang exposes its own HealthCheck RPC rather than grpc.health.v1.Health.
            container["readinessProbe"] = {
                "exec": {
                    "command": [
                        "python3",
                        "-c",
                        f"import grpc; r=grpc.insecure_channel('127.0.0.1:{port}').unary_unary("
                        "'/sglang.api.v1.SglangService/HealthCheck')(b'', timeout=3); "
                        "raise SystemExit(0 if r == b'\\x08\\x01' else 1)",
                    ]
                },
                "timeoutSeconds": 5,
                "periodSeconds": 5,
            }
        elif backend_framework(engine) == "trtllm":
            # OpenEngine uses Control.Health with READY=2 rather than the standard gRPC health service.
            container["readinessProbe"] = {
                "exec": {
                    "command": [
                        "python3",
                        "-c",
                        "import grpc; from google.protobuf.wrappers_pb2 import Int32Value; "
                        f"r=grpc.insecure_channel('127.0.0.1:{port}').unary_unary("
                        "'/openengine.v1.Control/Health')(b'', timeout=3); "
                        "raise SystemExit(Int32Value.FromString(r).value != 2)",
                    ]
                },
                "periodSeconds": 10,
                "timeoutSeconds": 10,
            }
        else:
            container["readinessProbe"] = {"grpc": {"port": port}}
    spec = base.pod_spec(member, container, volumes)
    if runtime:
        spec.setdefault("initContainers", []).append(runtime)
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
            {"name": "DYN_ROUTER_MODE", "value": "kv"},
            *(entry for entry in _frontend_env(replica) if entry["name"] != "DYN_ROUTER_MODE"),
        ],
    }
    _cache_container(container, replica, mounts)
    pod = {"containers": [container]}
    if volumes:
        pod["volumes"] = volumes
    components.append(
        {
            "name": FRONTEND,
            "type": "frontend",
            "runtimeVersionOverride": FRONTEND_RUNTIME_VERSION,
            "replicas": 1,
            "podTemplate": {"metadata": {"labels": base.fleet_labels(replica, FRONTEND)}, "spec": pod},
        }
    )
    composed = {}
    for engine in replica.spec.engines:
        component = {
            "name": component_name(engine),
            "type": (engine.phase or "worker").lower(),
            "runtimeVersionOverride": FRONTEND_RUNTIME_VERSION,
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
            "spec": {
                "backendFramework": _graph_backend(replica),
                "components": components,
            },
        },
        cel_query=READY_CEL,
        watch=True,
    )
    return composed


def _observation_key(replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource]) -> str:
    """An invalid backend edit leaves the previous graph running and must retain its availability."""
    try:
        return workload_key(replica)
    except ValueError:
        previous = [key for key in observed if key.startswith(f"{WORKLOAD_KEY}-")]
        # Multiple replacement graphs do not establish which one the retained route reaches.
        return previous[0] if len(previous) == 1 else WORKLOAD_KEY


def ready_copies(replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, observed: Mapping[str, fnv1.Resource]) -> int:
    """Use component counters, which count gang copies rather than individual pods."""
    status = base.observed_status(observed, _observation_key(replica, observed)) or {}
    component = status.get("components", {}).get(component_name(engine), {})
    return int(component.get("availableReplicas", component.get("readyReplicas")) or 0)


def frontend_ready(replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource]) -> bool:
    status = base.observed_status(observed, _observation_key(replica, observed)) or {}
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


def workload_keys(replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource]) -> list[str]:
    return [_observation_key(replica, observed)]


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
