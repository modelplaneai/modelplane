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


"""Tests for compose-model-replica's resolution of a replica's binding."""

import dataclasses

import pytest
from function import placed
from models.ai.modelplane.modelreplica import v1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1


@dataclasses.dataclass
class RemoteNameCase:
    """A test case for placed.remote_name."""

    name: str
    reason: str
    replica_name: str
    uid: str
    want: str


@dataclasses.dataclass
class ResolveCase:
    """A test case for placed.resolve."""

    name: str
    reason: str
    replica: v1alpha1.ModelReplica
    binding: mrbv1alpha1.ModelReplicaBinding
    want: placed.ModelReplica


@dataclasses.dataclass
class ResolveErrorCase:
    """A test case for placed.resolve, which raises."""

    name: str
    reason: str
    replica: v1alpha1.ModelReplica
    binding: mrbv1alpha1.ModelReplicaBinding
    want: str


REMOTE_NAME_CASES = [
    RemoteNameCase(
        name="Placement",
        reason="A replica's remote name is its name and a hash of the UID of the binding that placed it.",
        replica_name="test-replica",
        uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
        want="test-replica-7206d",
    ),
    RemoteNameCase(
        name="Replaced",
        reason="Placed again by a new binding, a replica's remote name differs, so its objects can't collide with the old ones.",
        replica_name="test-replica",
        uid="c4d1a2b7-5e60-4f43-9a2e-1b7d3f6e8a90",
        want="test-replica-cbab8",
    ),
    RemoteNameCase(
        name="LongName",
        reason="A name too long to leave room for the hash is cut to fit within a label's 63 characters.",
        replica_name="a-deployment-with-a-name-so-long-that-the-hash-can-barely-fit-in-it-ab12c",
        uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
        want="a-deployment-with-a-name-so-long-that-the-hash-can-barely-2b432",
    ),
    RemoteNameCase(
        name="CutAtSeparator",
        reason="A name cut where it has a dot or hyphen drops it, so the hash doesn't follow a separator.",
        replica_name="xa.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.x",
        uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778",
        want="xa.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a.a-7a170",
    ),
]


@pytest.mark.parametrize("case", REMOTE_NAME_CASES, ids=lambda case: case.name)
def test_remote_name(case: RemoteNameCase) -> None:
    """A replica's remote objects are named for the placement that made them."""
    assert placed.remote_name(case.replica_name, case.uid) == case.want, case.reason


RESOLVE_CASES = [
    ResolveCase(
        name="Placed",
        reason=(
            "A replica's members take the pool and DeviceClass their binding names, with the count and selectors of "
            "the nodeSelector request of the same name, and its name becomes the one its remote objects use."
        ),
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                nodeSelector=v1alpha1.NodeSelector(
                                    devices=[
                                        v1alpha1.Device(
                                            name="gpu",
                                            count=2,
                                            selectors=[v1alpha1.Selector(cel='device.driver == "gpu.nvidia.com"')],
                                        ),
                                    ]
                                ),
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[
                            mrbv1alpha1.Member(
                                role="Standalone",
                                deviceRequests=[
                                    mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                ],
                            )
                        ],
                    )
                ],
            ),
        ),
        want=placed.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica-7206d", namespace="ml-team"),
            spec=placed.Spec(
                engines=[
                    placed.Engine(
                        name="main",
                        members=[
                            placed.Member(
                                role="Standalone",
                                nodePoolName="frontier",
                                deviceRequests=[
                                    placed.DeviceRequest(
                                        name="gpu",
                                        deviceClassName="gpu.nvidia.com",
                                        count=2,
                                        selectors=[v1alpha1.Selector(cel='device.driver == "gpu.nvidia.com"')],
                                    )
                                ],
                                nodeSelector=v1alpha1.NodeSelector(
                                    devices=[
                                        v1alpha1.Device(
                                            name="gpu",
                                            count=2,
                                            selectors=[v1alpha1.Selector(cel='device.driver == "gpu.nvidia.com"')],
                                        ),
                                    ]
                                ),
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
    ),
    ResolveCase(
        name="EnginePools",
        reason=(
            "Each engine takes the pool its own entry in the binding names, so two engines of a replica can run on "
            "different pools."
        ),
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="prefill",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    ),
                    v1alpha1.Engine(
                        name="decode",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    ),
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="prefill",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    ),
                    mrbv1alpha1.Engine(
                        name="decode",
                        nodePoolName="budget",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    ),
                ],
            ),
        ),
        want=placed.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica-7206d", namespace="ml-team"),
            spec=placed.Spec(
                engines=[
                    placed.Engine(
                        name="prefill",
                        members=[
                            placed.Member(
                                role="Standalone",
                                nodePoolName="frontier",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    ),
                    placed.Engine(
                        name="decode",
                        members=[
                            placed.Member(
                                role="Standalone",
                                nodePoolName="budget",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    ),
                ],
            ),
        ),
    ),
    ResolveCase(
        name="PriorityClassFixed",
        reason=(
            "A replica's pods take the priority class its placement fixed, though the replica names another by now, "
            "so a deployment that changes class reorders the fleet without restarting a pod."
        ),
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                priorityClassName="dev",
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                priorityClassName="production",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
            ),
        ),
        want=placed.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica-7206d", namespace="ml-team"),
            spec=placed.Spec(
                priorityClassName="production",
                engines=[
                    placed.Engine(
                        name="main",
                        members=[
                            placed.Member(
                                role="Standalone",
                                nodePoolName="frontier",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
    ),
    ResolveCase(
        name="Claimless",
        reason="A member whose binding names no device requests claims no devices, and rides its pool.",
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
            ),
        ),
        want=placed.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica-7206d", namespace="ml-team"),
            spec=placed.Spec(
                engines=[
                    placed.Engine(
                        name="main",
                        members=[
                            placed.Member(
                                role="Standalone",
                                nodePoolName="frontier",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
    ),
]


@pytest.mark.parametrize("case", RESOLVE_CASES, ids=lambda case: case.name)
def test_resolve(case: ResolveCase) -> None:
    """A replica's binding places its members."""
    assert placed.resolve(case.replica, case.binding) == case.want, case.reason


RESOLVE_ERROR_CASES = [
    ResolveErrorCase(
        name="MemberNotPlaced",
        reason="A binding that places no member of the replica's engine in a role the replica has is a mismatch.",
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Leader",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            ),
                            v1alpha1.Member(
                                role="Worker",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            ),
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Leader")],
                    )
                ],
            ),
        ),
        want="the binding doesn't place the Worker member of engine main",
    ),
    ResolveErrorCase(
        name="EngineNotPlaced",
        reason="A binding that places no engine the replica has is a mismatch.",
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="other",
                        nodePoolName="frontier",
                        members=[mrbv1alpha1.Member(role="Standalone")],
                    )
                ],
            ),
        ),
        want="the binding doesn't place the Standalone member of engine main",
    ),
    ResolveErrorCase(
        name="DeviceNotRequested",
        reason="A binding that claims through a device the member's nodeSelector doesn't request is a mismatch.",
        replica=v1alpha1.ModelReplica(
            metadata=metav1.ObjectMeta(name="test-replica", namespace="ml-team"),
            spec=v1alpha1.SpecModel1(
                engines=[
                    v1alpha1.Engine(
                        name="main",
                        members=[
                            v1alpha1.Member(
                                role="Standalone",
                                nodeSelector=v1alpha1.NodeSelector(
                                    devices=[
                                        v1alpha1.Device(
                                            name="cpu",
                                            count=1,
                                            selectors=[v1alpha1.Selector(cel='device.driver == "dra.cpu"')],
                                        ),
                                    ]
                                ),
                                template=v1alpha1.Template(
                                    spec=v1alpha1.Spec(containers=[v1alpha1.Container(name="engine", image="vllm")])
                                ),
                            )
                        ],
                    )
                ],
            ),
        ),
        binding=mrbv1alpha1.ModelReplicaBinding(
            metadata=metav1.ObjectMeta(
                name="test-replica", namespace="ml-team", uid="8845b948-1afb-4b8a-a2f1-ac13dcd09778"
            ),
            spec=mrbv1alpha1.Spec(
                clusterName="cluster-a",
                engines=[
                    mrbv1alpha1.Engine(
                        name="main",
                        nodePoolName="frontier",
                        members=[
                            mrbv1alpha1.Member(
                                role="Standalone",
                                deviceRequests=[
                                    mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                ],
                            )
                        ],
                    )
                ],
            ),
        ),
        want=(
            "the binding claims device gpu for the Standalone member of engine main, which its nodeSelector "
            "doesn't request"
        ),
    ),
]


@pytest.mark.parametrize("case", RESOLVE_ERROR_CASES, ids=lambda case: case.name)
def test_resolve_error(case: ResolveErrorCase) -> None:
    """A binding that doesn't cover its replica is a mismatch."""
    with pytest.raises(placed.MismatchError, match=case.want):
        placed.resolve(case.replica, case.binding)
