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


"""Reuse the two-cluster clients; the Dynamo tests own their model lifecycle."""

import collections.abc
import os

import pytest

from e2e import gateway, kube
from e2e.tests.conftest import control_plane, curl_pod, workload

__all__ = ["control_plane", "control_plane_client", "workload"]


@pytest.fixture(scope="session")
def control_plane_client(control_plane: kube.Cluster) -> collections.abc.Iterator[gateway.Client]:
    """Give each pytest worker its own curl pod and namespace lifecycle."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    yield from curl_pod(control_plane, namespace=f"e2e-{worker}")
