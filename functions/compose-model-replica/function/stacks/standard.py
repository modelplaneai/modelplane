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

"""Standard composes per-engine native or LeaderWorkerSet workloads."""

from collections.abc import Mapping

from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from models.ai.modelplane.modelreplica import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1

from function import routing
from function.backends import base, llmd, native

_BACKENDS = {base.NATIVE: native.NativeBackend, base.LLMD: llmd.LLMDBackend}


class StandardStack:
    """Share the InferencePool and endpoint picker across independent engines."""

    def validate(self, replica: v1alpha1.ModelReplica) -> str | None:
        if replica.spec.serving and replica.spec.serving.router == "Dynamo":
            return "serving.router: Dynamo requires a Dynamo cluster"
        if routing.prefill_decode_routing_missing(replica):
            return "PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker"
        return routing.validate_serving_ports(replica)

    def build(self, replica: v1alpha1.ModelReplica, provider_config: str) -> dict[str, k8sobjv1alpha1.Object]:
        if invalid := self.validate(replica):
            raise ValueError(invalid)
        composed = {}
        label = base.serving_label(replica)
        for engine in replica.spec.engines:
            backend = _BACKENDS[base.select_backend(engine, "Standard")]()
            composed.update(backend.build(replica, engine, provider_config, label))
        return composed

    def ready_copies(
        self, _replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, observed: Mapping[str, fnv1.Resource]
    ) -> int:
        return _BACKENDS[base.select_backend(engine, "Standard")]().ready_copies(engine, observed)

    def workload_keys(self, replica: v1alpha1.ModelReplica, _observed: Mapping[str, fnv1.Resource]) -> list[str]:
        return base.workload_keys(replica, "Standard")

    def serving_ready(self, _replica: v1alpha1.ModelReplica, _observed: Mapping[str, fnv1.Resource]) -> bool:
        return True

    def waiting_reason(self, _replica: v1alpha1.ModelReplica, _observed: Mapping[str, fnv1.Resource]) -> str | None:
        return None

    def route(
        self, composed: dict[str, k8sobjv1alpha1.Object], replica: v1alpha1.ModelReplica, provider_config: str
    ) -> dict[str, k8sobjv1alpha1.Object]:
        return routing.apply(composed, replica, provider_config, "Standard")

    def warnings(self, replica: v1alpha1.ModelReplica) -> list[str]:
        if routing.decode_without_sidecar(replica):
            return [
                "The Decode engine's serving pod has no container beside the engine. llm-d's picker sends "
                "prefill through a sidecar in the decode pod, so without one every request skips prefill."
            ]
        return []
