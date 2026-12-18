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

"""A ModelReplica with the placement its ModelReplicaBinding chose.

A ModelReplica says what to run, and its binding says where. The backends need
both at once: each member's pool, and the device requests its pods claim
through. A binding names the DeviceClass of each request, and the member's
nodeSelector keeps its count and selectors, so resolve joins them.

The placed types extend the generated ones, so the backends get one shape that
is already placed, at the cost of resolve rebuilding each model from the
fields of the one it extends.
"""

import hashlib

import pydantic
from models.ai.modelplane.modelreplica import v1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

# Name length limit and hash suffix length for a remote name.
_NAME_MAX = 63
_HASH_LEN = 5


class MismatchError(Exception):
    """A binding's placement doesn't cover the replica it's bound to."""


class DeviceRequest(pydantic.BaseModel):
    """A DRA request a member's pods claim devices through."""

    name: str
    deviceClassName: str
    count: int | None = 1
    selectors: list[v1alpha1.Selector] | None = None


class Member(v1alpha1.Member):
    """A member placed on a pool, claiming devices through deviceRequests if it claims any."""

    nodePoolName: str
    deviceRequests: list[DeviceRequest] | None = None


class Engine(v1alpha1.Engine):
    """An engine whose members are placed."""

    members: list[Member]  # ty: ignore[invalid-attribute-override]  # nothing assigns it, so narrowing it is safe


class Spec(v1alpha1.SpecModel1):
    """A replica's spec, with its engines placed."""

    engines: list[Engine]  # ty: ignore[invalid-attribute-override]  # nothing assigns it, so narrowing it is safe


class ModelReplica(v1alpha1.ModelReplica):
    """A ModelReplica whose remote objects are named for its placement."""

    spec: Spec  # ty: ignore[invalid-mutable-override]  # nothing assigns it, so narrowing it is safe


def binding_uid(binding: mrbv1alpha1.ModelReplicaBinding) -> str:
    """The binding's UID, which identifies the placement it makes, and which the API server always sets."""
    if binding.metadata is None or binding.metadata.uid is None:
        raise ValueError("the binding's metadata.uid is unexpectedly absent")
    return binding.metadata.uid


def remote_name(replica_name: str, uid: str) -> str:
    """The name a replica's remote objects derive theirs from, for the placement made by the binding with uid.

    A replica placed back on a cluster it just left would otherwise name its
    objects as the terminating ones it left behind, and provider-kubernetes
    deletes an object by name, so it could delete the new ones. The name is
    the replica's, cut to leave room for a hash of it and the binding's UID,
    which identifies the placement. The replica reports it as
    status.remoteName, for compose-model-deployment to route the replica's
    ModelEndpoint to.
    """
    h = hashlib.sha256(f"{replica_name}-{uid}".encode()).hexdigest()[:_HASH_LEN]
    prefix = replica_name[: _NAME_MAX - _HASH_LEN - 1].rstrip("-.")
    return f"{prefix}-{h}"


def resolve(replica: v1alpha1.ModelReplica, binding: mrbv1alpha1.ModelReplicaBinding) -> ModelReplica:
    """The replica with its members placed as binding says, and its name made for the placement.

    The replica's pods take the binding's priorityClassName rather than the
    replica's, which can have changed since. Raises MismatchError if the
    binding doesn't place every engine and member of the replica, or claims
    through a device its member doesn't request. A binding is stale for as long
    as the FleetScheduler takes to notice that its replica changed.
    """
    placements = {(e.name, m.role): (e, m) for e in binding.spec.engines for m in e.members}
    engines = []
    for engine in replica.spec.engines:
        members = []
        for member in engine.members:
            got = placements.get((engine.name, member.role))
            if got is None:
                raise MismatchError(f"the binding doesn't place the {member.role} member of engine {engine.name}")
            placed_engine, placed_member = got
            devices = {d.name: d for d in (member.nodeSelector.devices if member.nodeSelector else [])}
            requests = []
            for r in placed_member.deviceRequests or []:
                d = devices.get(r.name)
                if d is None:
                    raise MismatchError(
                        f"the binding claims device {r.name} for the {member.role} member of engine {engine.name}, "
                        "which its nodeSelector doesn't request"
                    )
                requests.append(
                    DeviceRequest(name=r.name, deviceClassName=r.deviceClassName, count=d.count, selectors=d.selectors)
                )
            members.append(
                Member.model_validate(
                    {**dict(member), "nodePoolName": placed_engine.nodePoolName, "deviceRequests": requests or None}
                )
            )
        engines.append(Engine.model_validate({**dict(engine), "members": members}))

    meta = replica.metadata or metav1.ObjectMeta()
    if meta.name is None:
        raise ValueError("metadata.name is unexpectedly absent")
    named = meta.model_copy(update={"name": remote_name(meta.name, binding_uid(binding))})
    spec = Spec.model_validate(
        {**dict(replica.spec), "engines": engines, "priorityClassName": binding.spec.priorityClassName}
    )
    return ModelReplica.model_validate({**dict(replica), "metadata": named, "spec": spec})
