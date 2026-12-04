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

One place owns every name a replica's resources are known by, so the
composed ModelReplica, its ModelEndpoint, and the backend workloads all
agree. A replica is identified by its deployment and an index that's unique
within the deployment, so it keeps its names when it moves between clusters,
or waits for one. Two kinds of identifier live here:

* Object names (replica): the metadata.name of a replica's ModelReplica and
  ModelEndpoint - a stable, opaque handle of at most 63 characters. It keeps
  the deployment name's dots, so it's a DNS-1123 subdomain rather than a
  label.
* Desired-resource keys (replica_key/endpoint_key): function-local handles into
  the desired-resources map. Not Kubernetes names, so they need no DNS-safety -
  they only have to be distinct per replica and deterministic from observed
  state.
"""

import hashlib

# Name length limit and hash suffix length for opaque child names, matching
# crossplane's resource.child_name.
_NAME_MAX = 63
_HASH_LEN = 5


def opaque_name(visible: str, *discriminators: str) -> str:
    """A name of at most 63 characters that reads as visible-<hash>.

    Like crossplane's resource.child_name, but the discriminators are folded
    into the hash WITHOUT appearing in the readable prefix. child_name joins all
    of its parts into both the prefix and the hashed value, so it can't hide a
    part; we hash the visible name plus the discriminators together, then keep
    only the visible name in the prefix. Identity lives in labels, not the
    name.

    A truncated prefix drops a trailing '.' as well as a '-', since a
    subdomain can't have a '.' next to a '-'.
    """
    full = "-".join((visible, *discriminators))
    h = hashlib.sha256(full.encode()).hexdigest()[:_HASH_LEN]
    max_prefix = _NAME_MAX - _HASH_LEN - 1
    prefix = visible[:max_prefix].rstrip("-.")
    return f"{prefix}-{h}"


def replica(deployment_name: str, index: int) -> str:
    """The opaque name, of at most 63 characters, for a replica's resources.

    Hashed from (deployment, index) so a deployment's replicas get distinct
    names. The index isn't exposed in the readable prefix - it's a label.
    """
    return opaque_name(deployment_name, str(index))


def replica_key(index: int) -> str:
    """Function-local desired-resource handle for a replica."""
    return f"replica-{index}"


def endpoint_key(index: int) -> str:
    """Function-local desired-resource handle for a replica's ModelEndpoint."""
    return f"endpoint-{index}"
