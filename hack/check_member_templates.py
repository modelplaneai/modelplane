#!/usr/bin/env python3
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

"""Check member template admission with Crossplane's Kubernetes CEL validator."""

import ast
import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from function.backends import base

ROOT = Path(__file__).resolve().parents[1]
ENGINE = {"name": "engine", "image": "example.com/engine:1"}
INIT = {"name": "stage", "image": "example.com/stage:1"}
VOLUME_ERROR = "volumes must not use reserved names"
MOUNT_ERROR = "engine volumeMounts must not be at or under a reserved path"
NORMAL_ERROR = "should match"
SOURCE_ERROR = "a volume sets exactly one source"
PORT_ERROR = "may name a port the engine declares"
SERVING_ERROR = "at most one container in a serving pod may declare the serving port"
PROBE_ERROR = "probe sets exactly one of httpGet, tcpSocket and grpc"


def member_spec(xrd: Path) -> dict:
    schema = yaml.safe_load(xrd.read_text())["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
    spec = schema["properties"]["spec"]["properties"]
    if xrd.parent.name == "modeldeployments":
        spec = spec["template"]["properties"]["spec"]["properties"]
    member = spec["engines"]["items"]["properties"]["members"]["items"]["properties"]
    return member["template"]["properties"]["spec"]


def literals(schema: dict, message: str) -> set[str]:
    rule = next(rule["rule"] for rule in schema["x-kubernetes-validations"] if rule["message"].startswith(message))
    match = re.search(r"(\['[^\]]+\])", rule)
    assert match is not None, rule
    return set(ast.literal_eval(match[1]))


def manifest(kind: str, name: str, pod: dict) -> dict:
    member = {"role": "Standalone", "template": {"spec": pod}}
    engines = [{"name": "main", "members": [member]}]
    if kind == "ModelDeployment":
        member["nodeSelector"] = {"devices": [{"name": "gpu", "selectors": [{"cel": "true"}]}]}
        spec = {"replicas": 1, "template": {"spec": {"engines": engines, "modelCacheRef": {"name": "cache"}}}}
    else:
        member["nodePoolName"] = "frontier"
        member["deviceRequests"] = [{"name": "gpu", "deviceClassName": "gpu.nvidia.com"}]
        spec = {"clusterName": "cluster", "engines": engines, "modelCacheRef": {"name": "cache"}}
    return {"apiVersion": "modelplane.ai/v1alpha1", "kind": kind, "metadata": {"name": name}, "spec": spec}


def main() -> None:
    xrds = {
        "ModelDeployment": ROOT / "apis/modeldeployments/definition.yaml",
        "ModelReplica": ROOT / "apis/modelreplicas/definition.yaml",
    }
    volume_names = {base.SHM_VOLUME, base.CACHE_VOLUME}
    mount_paths = {base.SHM_MOUNT_PATH, base.CACHE_MOUNT_PATH}
    for xrd in xrds.values():
        spec = member_spec(xrd)
        assert literals(spec["properties"]["volumes"]["items"], VOLUME_ERROR) == volume_names, xrd
        assert literals(spec, MOUNT_ERROR) == mount_paths, xrd

    cases = {
        "init-mounts-cache": (
            {
                "containers": [
                    {**ENGINE, "volumeMounts": [{"name": base.CACHE_VOLUME, "mountPath": "/cache"}]},
                    {**INIT, "volumeMounts": [{"name": base.SHM_VOLUME, "mountPath": base.SHM_MOUNT_PATH}]},
                ],
                "initContainers": [
                    {
                        **INIT,
                        "name": "copy",
                        "volumeMounts": [{"name": base.CACHE_VOLUME, "mountPath": base.CACHE_MOUNT_PATH}],
                    },
                    {**INIT, "restartPolicy": "Always", "startupProbe": {"tcpSocket": {"port": 9000}}},
                ],
                "volumes": [{"name": "scratch", "emptyDir": {}}],
            },
            None,
        ),
        "init-privileged": (
            {"containers": [ENGINE], "initContainers": [{**INIT, "securityContext": {"privileged": True}}]},
            ("unknownField", "securityContext"),
        ),
        "init-host-port": (
            {
                "containers": [ENGINE],
                "initContainers": [{**INIT, "ports": [{"containerPort": 8000, "hostPort": 8000}]}],
            },
            ("unknownField", "hostPort"),
        ),
        "init-probe-without-restart-policy": (
            {"containers": [ENGINE], "initContainers": [{**INIT, "startupProbe": {"tcpSocket": {"port": 8000}}}]},
            ("cel", "init container probes require restartPolicy Always"),
        ),
    }
    for name in sorted(volume_names):
        cases[f"reserved-volume-{name}"] = (
            {"containers": [ENGINE], "volumes": [{"name": name, "emptyDir": {}}]},
            ("cel", VOLUME_ERROR),
        )
    for path in sorted(mount_paths):
        cases[f"reserved-path-{path.rsplit('/', 1)[1]}"] = (
            {"containers": [{**ENGINE, "volumeMounts": [{"name": "scratch", "mountPath": path}]}]},
            ("cel", MOUNT_ERROR),
        )
    sources = {
        "hostPath": {"path": "/mnt/nvme", "type": "Directory"},
        "persistentVolumeClaim": {"claimName": "weights", "readOnly": True},
    }
    for source, settings in sources.items():
        # A source's settings must survive the API server's pruning: the validator reports any field it would drop.
        cases[f"volume-{source.lower()}-keeps-settings"] = (
            {"containers": [ENGINE], "volumes": [{"name": "data", source: settings}]},
            None,
        )
    cases["volume-unsupported-source"] = (
        {"containers": [ENGINE], "volumes": [{"name": "data", "gitRepo": {"repository": "x"}}]},
        ("unknownField", "gitRepo"),
    )
    cases["volume-two-sources"] = (
        {"containers": [ENGINE], "volumes": [{"name": "data", "emptyDir": {}, "hostPath": {"path": "/x"}}]},
        ("cel", SOURCE_ERROR),
    )
    for path in (base.SHM_MOUNT_PATH + "/x", base.CACHE_MOUNT_PATH + "/sub"):
        cases[f"under-reserved-path-{path.strip('/').replace('/', '-')}"] = (
            {"containers": [{**ENGINE, "volumeMounts": [{"name": "scratch", "mountPath": path}]}]},
            ("cel", MOUNT_ERROR),
        )
    for label, path in (
        ("trailing-slash", base.SHM_MOUNT_PATH + "/"),
        ("dot", base.CACHE_MOUNT_PATH + "/."),
        ("double-slash", "/dev//shm"),
        ("dot-dot", "/mnt/x/../models"),
        ("relative-shm", base.SHM_MOUNT_PATH.lstrip("/")),
        ("relative-cache", base.CACHE_MOUNT_PATH.lstrip("/")),
    ):
        # The mountPath pattern rejects these before the reserved-path rule runs, so a relative or unnormalised path
        # can't reach a reserved one once the kubelet cleans it.
        cases[f"unnormalised-path-{label}"] = (
            {"containers": [{**ENGINE, "volumeMounts": [{"name": "scratch", "mountPath": path}]}]},
            ("schema", NORMAL_ERROR),
        )
    # llm-d's layout: the engine's http port sits elsewhere and a native-sidecar proxy declares the serving port.
    cases["init-sidecar-proxy-admitted"] = (
        {
            "containers": [{**ENGINE, "ports": [{"name": "http", "containerPort": 8001}]}],
            "initContainers": [{**INIT, "restartPolicy": "Always", "ports": [{"containerPort": 8000}]}],
        },
        None,
    )
    cases["init-sidecar-on-serving-port"] = (
        {
            "containers": [{**ENGINE, "ports": [{"name": "http", "containerPort": 8000}]}],
            "initContainers": [{**INIT, "restartPolicy": "Always", "ports": [{"containerPort": 8000}]}],
        },
        ("cel", SERVING_ERROR),
    )
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        cases[f"{probe.lower()}-undeclared-named-port"] = (
            {"containers": [{**ENGINE, probe: {"httpGet": {"port": "metrics", "path": "/health"}}}]},
            ("cel", PORT_ERROR),
        )
        cases[f"{probe.lower()}-typo"] = (
            {"containers": [{**ENGINE, probe: {"httpGet": {"port": 8000, "paht": "/health"}}}]},
            ("unknownField", "paht"),
        )
        cases[f"{probe.lower()}-two-handlers"] = (
            {"containers": [{**ENGINE, probe: {"httpGet": {"port": 8000}, "grpc": {"port": 8000}}}]},
            ("cel", PROBE_ERROR),
        )
        cases[f"{probe.lower()}-no-handler"] = (
            {"containers": [{**ENGINE, probe: {"failureThreshold": 3}}]},
            ("cel", PROBE_ERROR),
        )

    with TemporaryDirectory() as tmp:
        # Only the supplied XRDs are needed. Skip the CLI's built-in schema download.
        (Path(tmp) / "xpkg.crossplane.io/crossplane/crossplane@stable").mkdir(parents=True)
        manifests = Path(tmp) / "cases.yaml"
        manifests.write_text(
            yaml.safe_dump_all(manifest(kind, name, pod) for kind in xrds for name, (pod, _) in cases.items())
        )
        result = subprocess.run(
            [
                "crossplane",
                "resource",
                "validate",
                ",".join(str(xrd) for xrd in xrds.values()),
                str(manifests),
                "--cache-dir",
                tmp,
                "--output",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    assert result.stdout, result.stderr
    resources = json.loads(result.stdout)["resources"]
    got = {(item["kind"], item["name"]): item for item in resources}
    assert got.keys() == {(kind, name) for kind in xrds for name in cases}, result.stdout
    for (kind, name), item in got.items():
        expected_error = cases[name][1]
        if expected_error is None:
            assert item["status"] == "valid", (kind, name, item)
        else:
            error_type, message = expected_error
            assert item["status"] == "invalid", (kind, name, item)
            assert any(e["type"] == error_type and message in e["message"] for e in item["errors"]), (kind, name, item)
    print(f"{len(got)} member template admission cases passed")  # noqa: T201


if __name__ == "__main__":
    main()
