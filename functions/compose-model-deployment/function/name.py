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

"""Derive the identifiers a ModelDeployment uses for its replicas.

A replica is identified by its deployment and an index that's unique within
the deployment, so it keeps its names when it moves between clusters, or waits
for one. Two kinds of identifier live here:

* Object names (replica): the metadata.name of a replica's ModelReplica and
  ModelEndpoint. The ModelReplicaBinding that places it has the same name.
* Desired-resource keys (replica_key/endpoint_key): function-local handles into
  the desired-resources map. Not Kubernetes names, so they need no DNS-safety -
  they only have to be distinct per replica and deterministic from observed
  state.
"""

_REPLICA_KEY_PREFIX = "replica-"


def replica(deployment_name: str, index: int) -> str:
    """The name of a replica's ModelReplica and ModelEndpoint.

    The index follows the last dash, so no two deployments' replicas share a
    name. The ModelDeployment XRD caps a deployment's name so this is at most
    63 characters, the most Crossplane allows a composite resource such as a
    ModelReplica.
    """
    return f"{deployment_name}-{index}"


def replica_key(index: int) -> str:
    """Function-local desired-resource handle for a replica."""
    return f"{_REPLICA_KEY_PREFIX}{index}"


def endpoint_key(index: int) -> str:
    """Function-local desired-resource handle for a replica's ModelEndpoint."""
    return f"endpoint-{index}"


def replica_index(key: str) -> int | None:
    """The index of the replica composed under key, or None if key isn't a replica's."""
    if not key.startswith(_REPLICA_KEY_PREFIX):
        return None
    return int(key.removeprefix(_REPLICA_KEY_PREFIX))
