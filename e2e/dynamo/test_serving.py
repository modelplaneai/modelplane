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


"""Real Dynamo registration and HTTP serving with CPU Mocker workers."""

import dataclasses
import json

import pytest
from kubernetes import client

from e2e import dynamo, gateway, kube, wait

# Native discovery uses one model/tokenizer identity, so each native backend
# needs its own public tokenizer. The integrated Mocker has a separate alias.
INTEGRATED_MODEL = "microsoft/phi-4"


@dataclasses.dataclass(frozen=True)
class Case:
    """The process behind the Dynamo runtime, and its serving topology."""

    backend: str
    mode: str
    model: str

    @property
    def namespace(self) -> str:
        """The deployment namespace, matching native discovery's model identity."""
        return self.model.split("/", 1)[0]

    @property
    def name(self) -> str:
        """The deployment name, distinct from the other concurrent backends."""
        return self.model.split("/", 1)[1]


CASES = [
    Case(backend="vllm", mode="Unified", model="microsoft/phi-4"),
    Case(backend="sglang", mode="Unified", model="microsoft/phi-4-mini-instruct"),
    Case(backend="mocker", mode="Unified", model="e2e-mocker/integrated"),
    Case(backend="vllm", mode="PrefillDecode", model="microsoft/phi-4"),
    Case(backend="sglang", mode="PrefillDecode", model="microsoft/phi-4-mini-instruct"),
    Case(backend="mocker", mode="PrefillDecode", model="e2e-mocker/integrated"),
]


def deployment(case: Case) -> dict:
    """A complete deployment using the real fake-device allocation path."""
    engines = []
    phases = ("Prefill", "Decode") if case.mode == "PrefillDecode" else (None,)
    for phase in phases:
        if case.backend == "mocker":
            image = dynamo.PLANNER_IMAGE
            command = ["python3", "-m", "dynamo.mocker"]
            args = [
                "--model-path",
                INTEGRATED_MODEL,
                "--model-name",
                "$(MODELPLANE_SERVED_MODEL_NAME)",
                "--speedup-ratio",
                "1000",
                "--num-gpu-blocks-override",
                "4096",
                "--kv-bytes-per-token",
                "16384",
            ]
        else:
            image = dynamo.MOCKER_IMAGE
            command = [f"dynamo-{case.backend}-mocker-server"]
            args = [
                "--listen",
                "0.0.0.0:30001",
                "--model",
                "$(MODELPLANE_SERVED_MODEL_NAME)",
                "--extra-engine-args",
                '{"engine":{"speedup_ratio":1000,"block_size":16}}',
            ]
        if phase:
            args.extend(["--disaggregation-mode", phase.lower()])
        engine = {
            "name": phase.lower() if phase else "main",
            "copies": 1,
            "members": [
                {
                    "role": "Standalone",
                    "nodeSelector": {
                        "devices": [
                            {
                                "name": "gpu",
                                "count": 1,
                                "selectors": [{"cel": 'device.driver == "gpu.example.com"'}],
                            }
                        ]
                    },
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "engine",
                                    "image": image,
                                    "command": command,
                                    "args": args,
                                    "env": [{"name": "DYN_COMPUTE_THREADS", "value": "1"}],
                                    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
                                    **(
                                        {"readinessProbe": {"tcpSocket": {"port": 30001}, "periodSeconds": 5}}
                                        if case.backend != "mocker"
                                        else {}
                                    ),
                                }
                            ]
                        }
                    },
                }
            ],
        }
        # The author owns the native protocol and its runtime, including disaggregation flags.
        if case.backend != "mocker":
            spec = engine["members"][0]["template"]["spec"]
            runtime_args = ["--grpc-endpoint", "127.0.0.1:30001"]
            if phase:
                runtime_args.extend(["--disaggregation-mode", phase.lower()])
            spec["initContainers"] = [
                {
                    "name": "runtime",
                    "image": dynamo.RUNTIME_IMAGE,
                    "command": [f"dynamo-{case.backend}-sidecar"],
                    "args": runtime_args,
                    "restartPolicy": "Always",
                    "env": [{"name": "DYN_COMPUTE_THREADS", "value": "1"}],
                }
            ]
        if phase:
            engine["phase"] = phase
        engines.append(engine)
    return {
        "apiVersion": "modelplane.ai/v1alpha1",
        "kind": "ModelDeployment",
        "metadata": {"name": case.name, "namespace": case.namespace},
        "spec": {
            "replicas": 1,
            "template": {
                "spec": {
                    "clusterSelector": {"matchLabels": {"serving-stack": "dynamo"}},
                    "serving": {"router": "Dynamo", "mode": case.mode},
                    "engines": engines,
                }
            },
        },
    }


def graphs(workload: kube.Cluster, case: Case) -> list[dict]:
    """Graphs belonging to this deployment, across its generated namespaces."""
    objects = workload.custom.list_cluster_custom_object(
        "nvidia.com", "v1beta1", "dynamographdeployments", _request_timeout=kube.TIMEOUT_SECONDS
    )
    return [
        g
        for g in objects["items"]
        if any(
            c.get("podTemplate", {}).get("metadata", {}).get("labels", {}).get("modelplane.ai/deployment") == case.name
            for c in g["spec"]["components"]
        )
    ]


def ready(control_plane: kube.Cluster, workload: kube.Cluster, case: Case) -> dict:
    """Require the real operator's observed-generation readiness, then the service route."""
    found = graphs(workload, case)
    assert len(found) == 1, f"expected one graph, found {len(found)}"
    graph = found[0]
    status = graph.get("status", {})
    assert status.get("observedGeneration") == graph["metadata"]["generation"], "operator has not observed the graph"
    assert any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])), status
    assert "backendFramework" not in graph["spec"]
    engines = [c for c in graph["spec"]["components"] if c["type"] != "frontend"]
    assert len(engines) == (2 if case.mode == "PrefillDecode" else 1)
    for engine in engines:
        runtimes = [c for c in engine["podTemplate"]["spec"].get("initContainers", []) if c["name"] == "runtime"]
        assert len(runtimes) == (0 if case.backend == "mocker" else 1)
        if runtimes:
            assert runtimes[0]["command"] == [f"dynamo-{case.backend}-sidecar"]
            assert runtimes[0]["args"][:2] == ["--grpc-endpoint", "127.0.0.1:30001"]
    md = control_plane.modelplane("modeldeployments", case.name, case.namespace)
    assert md is not None
    assert any(
        c["type"] == "ReplicasReady" and c["status"] == "True" for c in md.get("status", {}).get("conditions", [])
    ), md.get("status")
    service = control_plane.modelplane("modelservices", case.name, case.namespace)
    assert service is not None
    assert any(
        c["type"] == "RoutingReady" and c["status"] == "True" for c in service.get("status", {}).get("conditions", [])
    ), service.get("status")
    return service


def exercise_serving(
    control_plane_client: gateway.Client,
    url: str,
    body: dict,
) -> None:
    """Exercise streaming and non-streaming completions through the authored runtime."""

    def completion() -> gateway.Response:
        response = control_plane_client.request(url, gateway.BEARER, body)
        assert response.status == 200, response
        return response

    response = wait.until(completion, timeout=120, what="the completion route to serve", retry=kube.RETRY)
    result = response.json()
    assert result["object"] == "chat.completion", result
    assert result["choices"][0]["finish_reason"] == "length", result
    assert result["usage"]["completion_tokens"] == 8, result

    stream = control_plane_client.request(url, gateway.BEARER, {**body, "stream": True})
    assert stream.status == 200, stream
    assert stream.content_type.startswith("text/event-stream"), stream
    frames = [line.removeprefix("data: ") for line in stream.body.splitlines() if line.startswith("data: ")]
    assert len(frames) > 1, stream
    assert frames[-1] == "[DONE]", stream
    chunks = [json.loads(frame) for frame in frames[:-1]]
    assert any(c.get("choices", [{}])[0].get("finish_reason") == "length" for c in chunks if c.get("choices")), chunks


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=f"{case.backend}-{case.mode}", marks=pytest.mark.xdist_group(case.backend))
        for case in CASES
    ],
)
def test_serving(
    case: Case, control_plane: kube.Cluster, workload: kube.Cluster, control_plane_client: gateway.Client
) -> None:
    """A ModelDeployment serves streaming and non-streaming requests through its generated DGD."""
    try:
        control_plane.core.create_namespace(
            client.V1Namespace(metadata=client.V1ObjectMeta(name=case.namespace)), _request_timeout=kube.TIMEOUT_SECONDS
        )
    except client.ApiException as error:
        if error.status != 409:
            raise
    service = {
        "apiVersion": "modelplane.ai/v1alpha1",
        "kind": "ModelService",
        "metadata": {"name": case.name, "namespace": case.namespace},
        "spec": {
            "endpoints": [
                {
                    "name": "mock",
                    "selector": {
                        "matchLabels": {
                            "modelplane.ai/deployment": case.name,
                        }
                    },
                }
            ]
        },
    }
    control_plane.custom.create_namespaced_custom_object(
        "modelplane.ai", "v1alpha1", case.namespace, "modelservices", service, _request_timeout=kube.TIMEOUT_SECONDS
    )
    try:
        control_plane.custom.create_namespaced_custom_object(
            "modelplane.ai",
            "v1alpha1",
            case.namespace,
            "modeldeployments",
            deployment(case),
            _request_timeout=kube.TIMEOUT_SECONDS,
        )
        routed = wait.until(
            lambda: ready(control_plane, workload, case),
            timeout=25 * 60,
            what=f"{case.backend}/{case.mode} graph and ModelService to serve",
            retry=kube.RETRY,
        )
        ig = control_plane.modelplane("inferencegateways", "local", None)
        assert ig is not None
        url = ig["status"]["endpoints"]["openAI"] + "/chat/completions"
        body = {
            "model": routed["status"]["model"],
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 8,
            "ignore_eos": True,
        }

        exercise_serving(control_plane_client, url, body)

        # Verify that real running engine pods, rather than KWOK, claimed the fake devices.
        graph = graphs(workload, case)[0]
        namespace = graph["metadata"]["namespace"]
        pods = workload.core.list_namespaced_pod(
            namespace, label_selector=f"modelplane.ai/deployment={case.name}", _request_timeout=kube.TIMEOUT_SECONDS
        ).items
        owners = {pod.metadata.uid for pod in pods}
        claims = workload.custom.list_namespaced_custom_object(
            "resource.k8s.io", "v1", namespace, "resourceclaims", _request_timeout=kube.TIMEOUT_SECONDS
        )["items"]
        claims = [c for c in claims if any(o["uid"] in owners for o in c["metadata"].get("ownerReferences", []))]
        assert len(claims) == (2 if case.mode == "PrefillDecode" else 1), claims
        assert all(c.get("status", {}).get("allocation") for c in claims), claims
    finally:
        for plural in ("modelservices", "modeldeployments"):
            try:
                control_plane.custom.delete_namespaced_custom_object(
                    "modelplane.ai",
                    "v1alpha1",
                    case.namespace,
                    plural,
                    case.name,
                    body={"propagationPolicy": "Foreground"},
                    _request_timeout=kube.TIMEOUT_SECONDS,
                )
            except client.ApiException as error:
                if error.status != 404:
                    raise

        def removed() -> None:
            assert control_plane.modelplane("modeldeployments", case.name, case.namespace) is None
            assert control_plane.modelplane("modelservices", case.name, case.namespace) is None
            assert not graphs(workload, case)
            pods = workload.core.list_pod_for_all_namespaces(
                label_selector=f"modelplane.ai/deployment={case.name}", _request_timeout=kube.TIMEOUT_SECONDS
            )
            assert not pods.items, "the graph left running or terminating pods"

        wait.until(removed, timeout=10 * 60, what="the deployment and graph to be deleted", retry=kube.RETRY)
