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

"""Select workload orchestration from the resolved cluster stack."""

from collections.abc import Mapping
from typing import Protocol

from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from models.ai.modelplane.modelreplica import v1alpha1
from models.io.crossplane.m.kubernetes.object import v1alpha1 as k8sobjv1alpha1

from function.stacks.dynamo import DynamoStack
from function.stacks.standard import StandardStack

STANDARD = "Standard"
DYNAMO = "Dynamo"


class Stack(Protocol):
    def validate(self, replica: v1alpha1.ModelReplica) -> str | None: ...
    def build(self, replica: v1alpha1.ModelReplica, provider_config: str) -> dict[str, k8sobjv1alpha1.Object]:
        """Validate the authored contract before composing workloads."""
        ...

    def ready_copies(
        self, replica: v1alpha1.ModelReplica, engine: v1alpha1.Engine, observed: Mapping[str, fnv1.Resource], /
    ) -> int: ...
    def workload_keys(self, replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource], /) -> list[str]: ...
    def serving_ready(self, replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource], /) -> bool: ...
    def waiting_reason(self, replica: v1alpha1.ModelReplica, observed: Mapping[str, fnv1.Resource], /) -> str | None:
        """A stack-specific reason while the replica cannot serve."""
        ...

    def route(
        self, composed: dict[str, k8sobjv1alpha1.Object], replica: v1alpha1.ModelReplica, provider_config: str
    ) -> dict[str, k8sobjv1alpha1.Object]: ...
    def warnings(self, replica: v1alpha1.ModelReplica, /) -> list[str]: ...


_STACKS: dict[str, Stack] = {STANDARD: StandardStack(), DYNAMO: DynamoStack()}


def select(cluster_stack: str) -> Stack:
    return _STACKS[cluster_stack]
