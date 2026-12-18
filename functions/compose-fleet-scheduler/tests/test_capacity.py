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

"""Tests for the capacity module.

A pool's nodes are keys of their free devices, such as (("gpu.nvidia.com", 4),)
for a node with four GPUs free. Each test builds the pool it's given afresh, so
the code under test can change it.
"""

import dataclasses

import pytest
from function import capacity
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1


@dataclasses.dataclass
class PlaceCase:
    """A test case for Pool.place."""

    name: str
    reason: str
    nodes: dict[capacity.Free, int]
    named: dict[str, capacity.Free]
    whole_node: bool
    pods: list[capacity.Claim]
    want: tuple[list[capacity.Move] | None, capacity.Pool]


PLACE_CASES = [
    PlaceCase(
        name="MostFreeNode",
        reason="A pod goes to the node with the most of its devices free.",
        nodes={(("gpu.nvidia.com", 4),): 1, (("gpu.nvidia.com", 2),): 1},
        named={},
        whole_node=False,
        pods=[{"gpu.nvidia.com": 1}],
        want=(
            [capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None)],
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 2),): 1, (("gpu.nvidia.com", 3),): 1},
                whole_node=False,
            ),
        ),
    ),
    PlaceCase(
        name="SmallestFirst",
        reason="Pods are placed smallest first, each on the node then most free.",
        nodes={(("gpu.nvidia.com", 4),): 1, (("gpu.nvidia.com", 2),): 1},
        named={},
        whole_node=False,
        pods=[{"gpu.nvidia.com": 2}, {"gpu.nvidia.com": 1}],
        want=(
            [
                capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None),
                capacity.Move(before=(("gpu.nvidia.com", 3),), after=(("gpu.nvidia.com", 1),), node=None),
            ],
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 2),): 1, (("gpu.nvidia.com", 1),): 1},
                whole_node=False,
            ),
        ),
    ),
    PlaceCase(
        name="NoFitChangesNothing",
        reason="When the pods don't all fit, none is placed.",
        nodes={(("gpu.nvidia.com", 1),): 1},
        named={},
        whole_node=False,
        pods=[{"gpu.nvidia.com": 1}, {"gpu.nvidia.com": 1}],
        want=(None, capacity.Pool(nodes={(("gpu.nvidia.com", 1),): 1}, whole_node=False)),
    ),
    PlaceCase(
        name="NamedNode",
        reason="A pod placed on a node the pool knows by name changes what's free on it by name.",
        nodes={(("gpu.nvidia.com", 2),): 1},
        named={"node-1": (("gpu.nvidia.com", 3),)},
        whole_node=False,
        pods=[{"gpu.nvidia.com": 3}],
        want=(
            [capacity.Move(before=(("gpu.nvidia.com", 3),), after=(("gpu.nvidia.com", 0),), node="node-1")],
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 2),): 1},
                whole_node=False,
                named={"node-1": (("gpu.nvidia.com", 0),)},
            ),
        ),
    ),
    PlaceCase(
        name="NamelessBeforeNamed",
        reason="Of two nodes as free, a pod goes to the one the pool doesn't know by name.",
        nodes={(("gpu.nvidia.com", 4),): 1},
        named={"node-1": (("gpu.nvidia.com", 4),)},
        whole_node=False,
        pods=[{"gpu.nvidia.com": 1}],
        want=(
            [capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None)],
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 3),): 1},
                whole_node=False,
                named={"node-1": (("gpu.nvidia.com", 4),)},
            ),
        ),
    ),
    PlaceCase(
        name="WholeNode",
        reason="In a pool the agent doesn't report on, a pod that claims one GPU takes a whole node.",
        nodes={(("gpu.nvidia.com", 4),): 2},
        named={},
        whole_node=True,
        pods=[{"gpu.nvidia.com": 1}],
        want=(
            [capacity.Move(before=(("gpu.nvidia.com", 4),), after=None, node=None)],
            capacity.Pool(nodes={(("gpu.nvidia.com", 4),): 1}, whole_node=True),
        ),
    ),
    # The pool's class has since been renamed, so its nodes no longer declare
    # the class the pod claims.
    PlaceCase(
        name="WholeNodeUndeclaredClass",
        reason="In a pool the agent doesn't report on, a pod takes a whole node even if the node doesn't declare its class.",
        nodes={(("gpu.example.com", 4),): 2},
        named={},
        whole_node=True,
        pods=[{"gpu.nvidia.com": 1}],
        want=(
            [capacity.Move(before=(("gpu.example.com", 4),), after=None, node=None)],
            capacity.Pool(nodes={(("gpu.example.com", 4),): 1}, whole_node=True),
        ),
    ),
    PlaceCase(
        name="ClaimsNothing",
        reason="A pod that claims nothing takes no capacity.",
        nodes={},
        named={},
        whole_node=False,
        pods=[{}],
        want=([], capacity.Pool(nodes={}, whole_node=False)),
    ),
]


@pytest.mark.parametrize("case", PLACE_CASES, ids=lambda case: case.name)
def test_place(case: PlaceCase) -> None:
    """Pool.place places every pod or none, and returns how it moved each node."""
    pool = capacity.Pool(nodes=dict(case.nodes), whole_node=case.whole_node, named=dict(case.named))
    got = pool.place(case.pods)
    assert (got, pool) == case.want, case.reason


@dataclasses.dataclass
class HoldCase:
    """A test case for Pool.hold."""

    name: str
    reason: str
    nodes: dict[capacity.Free, int]
    named: dict[str, capacity.Free]
    whole_node: bool
    node: str
    devices: capacity.Claim
    want: tuple[capacity.Move | None, capacity.Pool]


HOLD_CASES = [
    HoldCase(
        name="NamedNode",
        reason="A hold on a node the pool knows by name keeps as much of what it asks for as is free there.",
        nodes={(("gpu.nvidia.com", 4),): 1},
        named={"node-1": (("gpu.nvidia.com", 3),)},
        whole_node=False,
        node="node-1",
        devices={"gpu.nvidia.com": 4},
        want=(
            capacity.Move(before=(("gpu.nvidia.com", 3),), after=(("gpu.nvidia.com", 0),), node="node-1"),
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 4),): 1},
                whole_node=False,
                named={"node-1": (("gpu.nvidia.com", 0),)},
            ),
        ),
    ),
    HoldCase(
        name="NamelessMostFree",
        reason="A hold on a node the pool doesn't know by name keeps room on the nameless node with the most free.",
        nodes={(("gpu.nvidia.com", 3),): 1, (("gpu.nvidia.com", 1),): 1},
        named={"node-2": (("gpu.nvidia.com", 4),)},
        whole_node=False,
        node="node-1",
        devices={"gpu.nvidia.com": 4},
        want=(
            capacity.Move(before=(("gpu.nvidia.com", 3),), after=(("gpu.nvidia.com", 0),), node=None),
            capacity.Pool(
                nodes={(("gpu.nvidia.com", 1),): 1, (("gpu.nvidia.com", 0),): 1},
                whole_node=False,
                named={"node-2": (("gpu.nvidia.com", 4),)},
            ),
        ),
    ),
    HoldCase(
        name="NothingFree",
        reason="A hold on a node with none of its devices free keeps nothing.",
        nodes={},
        named={"node-1": (("gpu.nvidia.com", 0),)},
        whole_node=False,
        node="node-1",
        devices={"gpu.nvidia.com": 2},
        want=(None, capacity.Pool(nodes={}, whole_node=False, named={"node-1": (("gpu.nvidia.com", 0),)})),
    ),
    HoldCase(
        name="WholeNodePool",
        reason="A hold in a pool the agent doesn't report on keeps a whole node.",
        nodes={(("gpu.nvidia.com", 4),): 1},
        named={},
        whole_node=True,
        node="node-1",
        devices={"gpu.nvidia.com": 1},
        want=(
            capacity.Move(before=(("gpu.nvidia.com", 4),), after=None, node=None),
            capacity.Pool(nodes={}, whole_node=True),
        ),
    ),
    HoldCase(
        name="WholeNodeUndeclaredClass",
        reason="A hold in a pool the agent doesn't report on keeps a whole node even if the node doesn't declare its class.",
        nodes={(("gpu.example.com", 4),): 1},
        named={},
        whole_node=True,
        node="node-1",
        devices={"gpu.nvidia.com": 1},
        want=(
            capacity.Move(before=(("gpu.example.com", 4),), after=None, node=None),
            capacity.Pool(nodes={}, whole_node=True),
        ),
    ),
]


@pytest.mark.parametrize("case", HOLD_CASES, ids=lambda case: case.name)
def test_hold(case: HoldCase) -> None:
    """Pool.hold keeps what devices it can for a pod yet to bind."""
    pool = capacity.Pool(nodes=dict(case.nodes), whole_node=case.whole_node, named=dict(case.named))
    got = pool.hold(case.node, case.devices)
    assert (got, pool) == case.want, case.reason


@dataclasses.dataclass
class UndoCase:
    """A test case for Pool.undo."""

    name: str
    reason: str
    nodes: dict[capacity.Free, int]
    named: dict[str, capacity.Free]
    moves: list[capacity.Move]
    want: capacity.Pool


UNDO_CASES = [
    UndoCase(
        name="NamedNode",
        reason="Undoing a move on a node the pool knows by name gives back what it took.",
        nodes={},
        named={"node-1": (("gpu.nvidia.com", 1),)},
        moves=[capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 1),), node="node-1")],
        want=capacity.Pool(nodes={}, whole_node=False, named={"node-1": (("gpu.nvidia.com", 4),)}),
    ),
    UndoCase(
        name="NamelessNode",
        reason="Undoing a move on a nameless node moves a node back.",
        nodes={(("gpu.nvidia.com", 3),): 1},
        named={},
        moves=[capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None)],
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 4),): 1}, whole_node=False),
    ),
    UndoCase(
        name="MovedOn",
        reason="A nameless node something else has since moved on stays where it is.",
        nodes={(("gpu.nvidia.com", 2),): 1},
        named={},
        moves=[capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None)],
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 2),): 1}, whole_node=False),
    ),
    UndoCase(
        name="LatestFirst",
        reason="Moves are undone latest first, so a node moved twice goes back to where it started.",
        nodes={(("gpu.nvidia.com", 1),): 1},
        named={},
        moves=[
            capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 3),), node=None),
            capacity.Move(before=(("gpu.nvidia.com", 3),), after=(("gpu.nvidia.com", 1),), node=None),
        ],
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 4),): 1}, whole_node=False),
    ),
    UndoCase(
        name="WholeNode",
        reason="Undoing a pod that took a whole node gives the node back.",
        nodes={},
        named={},
        moves=[capacity.Move(before=(("gpu.nvidia.com", 4),), after=None, node=None)],
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 4),): 1}, whole_node=False),
    ),
    UndoCase(
        name="UnknownNode",
        reason="Undoing a move on a node the pool doesn't know by name frees nothing.",
        nodes={},
        named={"node-2": (("gpu.nvidia.com", 1),)},
        moves=[capacity.Move(before=(("gpu.nvidia.com", 4),), after=(("gpu.nvidia.com", 1),), node="node-1")],
        want=capacity.Pool(nodes={}, whole_node=False, named={"node-2": (("gpu.nvidia.com", 1),)}),
    ),
]


@pytest.mark.parametrize("case", UNDO_CASES, ids=lambda case: case.name)
def test_undo(case: UndoCase) -> None:
    """Pool.undo gives back what moves took."""
    pool = capacity.Pool(nodes=dict(case.nodes), whole_node=False, named=dict(case.named))
    pool.undo(case.moves)
    assert pool == case.want, case.reason


@dataclasses.dataclass
class AvailableCase:
    """A test case for available."""

    name: str
    reason: str
    pool: icv1alpha1.SchedulablePool
    want: capacity.Pool


AVAILABLE_CASES = [
    AvailableCase(
        name="Unobserved",
        reason="A pool the agent doesn't report on has every node it can have, taken whole.",
        pool=icv1alpha1.SchedulablePool(
            name="gpu",
            nodes=2,
            devices=[
                icv1alpha1.Device(
                    name="gpu", claim="DRA", driver="gpu.nvidia.com", deviceClassName="gpu.nvidia.com", count=4
                )
            ],
        ),
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 4),): 2}, whole_node=True),
    ),
    AvailableCase(
        name="Grows",
        reason="A pool the agent reports on has the nodes its histogram counts, and every node it can still grow by.",
        pool=icv1alpha1.SchedulablePool(
            name="gpu",
            nodes=3,
            observedNodes=1,
            nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
            devices=[
                icv1alpha1.Device(
                    name="gpu", claim="DRA", driver="gpu.nvidia.com", deviceClassName="gpu.nvidia.com", count=4
                )
            ],
        ),
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 1),): 1, (("gpu.nvidia.com", 4),): 2}, whole_node=False),
    ),
    AvailableCase(
        name="ScaleUpBlocked",
        reason="A pool whose scale-up the agent reports blocked has only the nodes it has.",
        pool=icv1alpha1.SchedulablePool(
            name="gpu",
            nodes=3,
            observedNodes=1,
            scaleUpBlocked=True,
            nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
            devices=[
                icv1alpha1.Device(
                    name="gpu", claim="DRA", driver="gpu.nvidia.com", deviceClassName="gpu.nvidia.com", count=4
                )
            ],
        ),
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 1),): 1}, whole_node=False),
    ),
    # The agent counts free devices of every DeviceClass a node's devices
    # belong to, such as one for its NICs. A Synthetic device is never claimed.
    AvailableCase(
        name="DeclaredClassesOnly",
        reason="A node's free devices count only the DeviceClasses the pool's class declares for pods to claim.",
        pool=icv1alpha1.SchedulablePool(
            name="gpu",
            nodes=2,
            observedNodes=2,
            nodesByFreeDevices=[
                icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1, "nic.example.com": 2}, nodes=1),
                icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1, "nic.example.com": 0}, nodes=1),
            ],
            devices=[
                icv1alpha1.Device(
                    name="gpu", claim="DRA", driver="gpu.nvidia.com", deviceClassName="gpu.nvidia.com", count=4
                ),
                icv1alpha1.Device(name="nic", claim="Synthetic", driver="nic.example.com", count=2),
            ],
        ),
        want=capacity.Pool(nodes={(("gpu.nvidia.com", 1),): 2}, whole_node=False),
    ),
]


@pytest.mark.parametrize("case", AVAILABLE_CASES, ids=lambda case: case.name)
def test_available(case: AvailableCase) -> None:
    """available counts a pool's free capacity before any replica is charged to it."""
    assert capacity.available(case.pool) == case.want, case.reason
