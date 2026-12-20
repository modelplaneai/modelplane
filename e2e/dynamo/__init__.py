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


"""GPU-free Dynamo serving through native Mocker servers and real sidecars."""

import ast
import pathlib

RUNTIME_IMAGE = "nvcr.io/nvidia/ai-dynamo/dynamo-sidecar-nightly:20261209-8d8c6cf"
MOCKER_IMAGE = "modelplane-dynamo-mocker:8d8c6cf"
PLANNER_IMAGE = "nvcr.io/nvidia/ai-dynamo/dynamo-planner-nightly:20261209-8d8c6cf"


def runtime_images() -> list[str]:
    """Read the lowering's image pins without importing its composition function."""
    source = pathlib.Path(__file__).resolve().parents[2] / "functions/compose-model-replica/function/stacks/dynamo.py"
    constants = {
        node.targets[0].id: node.value.value
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }
    return [constants["FRONTEND_IMAGE"], RUNTIME_IMAGE, PLANNER_IMAGE]
