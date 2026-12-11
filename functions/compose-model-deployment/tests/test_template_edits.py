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

"""Template validity and cluster availability must not be conflated."""

import asyncio
import json
from pathlib import Path

import pytest
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from function import fn
from google.protobuf import json_format


@pytest.mark.parametrize(
    "path", sorted((Path(__file__).parent / "testdata" / "template-edits").glob("*.json")), ids=lambda p: p.stem
)
def test_compose(path: Path) -> None:
    """Invalid edits retain accepted specs without retaining removed placements."""
    case = json.loads(path.read_text())
    req = json_format.ParseDict(case["request"], fnv1.RunFunctionRequest())
    want = json_format.ParseDict(case["want"], fnv1.RunFunctionResponse())
    for _ in range(2):
        got = asyncio.run(fn.FunctionRunner().RunFunction(req, None))
        assert got == want, case["reason"]
