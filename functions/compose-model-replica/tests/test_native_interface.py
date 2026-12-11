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

"""Native protocol detection is shared by placement and graph lowering."""

import dataclasses
import json
from pathlib import Path

import pytest
from function import native_interface


@pytest.mark.parametrize(
    "path", sorted((Path(__file__).parent / "testdata" / "native-interface").glob("*.json")), ids=lambda p: p.stem
)
def test_inspect(path: Path) -> None:
    """Infer the runtime contract without mutating native launches or confusing setup flags."""
    case = json.loads(path.read_text())
    interface = native_interface.inspect(case["container"])
    got = {
        "interface": dataclasses.asdict(interface),
        "runtime_args": native_interface.runtime_args(interface, case["phase"]),
        "system_port": native_interface.system_port({"containers": [case["container"]]}, interface),
    }
    assert got == case["want"], case["reason"]
