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

"""A node pool's free capacity: how many of its nodes have each set of free devices.

Where the cluster agent reports on a pool, its capacity is the agent's
histogram of the pool's nodes by free devices, plus the nodes the pool can still
grow by with every device free, unless the agent reports the pool can't grow.
Where it doesn't report on the pool, every one of the nodes the pool can have
starts with every device free, and a pod that claims any device takes a whole
node.

A node's free devices count only the DeviceClasses the pool's InferenceClass
declares. The agent counts every DeviceClass a node's devices belong to, such as
one for its NICs, which no replica claims.

The histogram doesn't say which node is which, so placing a pod on a node moves
one node from the bucket for its free devices to the bucket for what it has free
after. A scheduler can take a node it knows by name out of the histogram, and
place pods on it and free devices on it by name. Each placement is recorded, so
a scheduler can undo it.
"""

import dataclasses

from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1

# The devices one pod claims, or one node has, keyed by DeviceClass.
Claim = dict[str, int]

# A node's free devices as sorted (DeviceClass, count) pairs, so nodes with the
# same free devices share a key.
Free = tuple[tuple[str, int], ...]

# The claim discriminator value of an InferenceClass device a pod claims
# through DRA. A Synthetic device is matched, but never claimed.
_CLAIM_DRA = "DRA"


def key(devices: Claim) -> Free:
    """The key of a node with these devices free."""
    return tuple(sorted(devices.items()))


def claimable(device: icv1alpha1.Device) -> bool:
    """Whether a pod claims the device through DRA. A device's claim defaults to DRA."""
    return (device.claim or _CLAIM_DRA) == _CLAIM_DRA


def published_count(value: int | None) -> int:
    """A device or node count a cluster publishes, with None and negative read as 0.

    The XRD puts no minimum on these, and unlike a replica's count, where None
    means 1, a published 0 is meaningful: a pool scaled to zero.
    """
    if value is None or value < 0:
        return 0
    return value


def node_devices(pool: icv1alpha1.SchedulablePool) -> Claim:
    """The claimable devices one of the pool's nodes has, keyed by DeviceClass."""
    full: Claim = {}
    for d in pool.devices or []:
        if claimable(d):
            c = d.deviceClassName or ""
            full[c] = full.get(c, 0) + published_count(d.count)
    return full


@dataclasses.dataclass(frozen=True)
class Move:
    """A pod placed on a node, moving it from one set of free devices to another.

    node names the node where the pool knows it by name. after is None where
    the pod took the node whole.
    """

    before: Free
    after: Free | None
    node: str | None


@dataclasses.dataclass
class Pool:
    """A pool's free capacity: how many of its nodes have each set of free devices.

    nodes counts the nodes the pool doesn't know by name, by their free
    devices. named holds the free devices of each node it knows by name.

    whole_node is set for a pool the cluster agent hasn't reported on. Each of
    its nodes starts with every device free, and a pod that claims any device
    takes a whole node, however few of its devices it claims.
    """

    nodes: dict[Free, int]
    whole_node: bool
    named: dict[str, Free] = dataclasses.field(default_factory=dict)

    def copy(self) -> "Pool":
        """A copy to place pods on without changing this one."""
        return Pool(nodes=dict(self.nodes), whole_node=self.whole_node, named=dict(self.named))

    def name_node(self, node: str, free: Free) -> None:
        """Know a node with free devices free by name, if the histogram has such a node."""
        if self._take(free):
            self.named[node] = free

    def release(self, node: str, devices: Claim) -> None:
        """Free devices on a node the pool knows by name. A node it doesn't know frees nothing."""
        if node not in self.named:
            return
        left = dict(self.named[node])
        for c, n in devices.items():
            if c in left:
                left[c] += n
        self.named[node] = key(left)

    def place(self, pods: list[Claim]) -> list[Move] | None:
        """Place pods, each claiming its devices, or return None, changing nothing, if they don't all fit.

        Returns a Move for each pod that claims something. Pods that claim
        nothing take no capacity, so they always fit. In a whole_node pool any
        free node fits a pod, whatever it claims, even a DeviceClass the pool's
        class no longer declares.

        The cluster's scheduler decides which node a pod binds to, and can't be
        known in advance. This assumes the node with the most of the claimed
        devices free. It places the smallest pods first, so small pods take the
        emptiest nodes, approximating the worst order the cluster's scheduler
        could bind them in. A replica of mixed-size pods placed on a better
        guess could get stuck partly scheduled, holding devices it can't serve
        with. Any pods can share a node, including a gang's, because nothing
        stops the cluster's scheduler binding them to one.
        """
        moves: list[Move] = []
        for claim in sorted(pods, key=lambda c: sum(c.values())):
            if not claim:
                continue
            before = self._most_free(claim)
            if before is None:
                self.undo(moves)
                return None
            if self.whole_node:
                moves.append(self._move(before, None))
                continue
            left = dict(before[0])
            for c, n in claim.items():
                left[c] -= n
            moves.append(self._move(before, key(left)))
        return moves

    def hold(self, node: str, devices: Claim) -> Move | None:
        """Keep as many of devices as are free on a node for a pod that hasn't bound yet.

        Holds them on the node if the pool knows it by name. Otherwise it holds
        them on the node with the most of them free, which is the node such a
        pod would bind to first. Returns None if there's nothing to hold.
        """
        if self.whole_node:
            got = self.place([devices])
            return got[0] if got else None
        if node in self.named:
            before = (self.named[node], node)
        elif self.nodes:
            before = (max(self.nodes, key=lambda f: (sum(dict(f).get(c, 0) for c in devices), f)), "")
        else:
            return None
        left = dict(before[0])
        for c, n in devices.items():
            if c in left:
                left[c] -= min(n, left[c])
        if key(left) == before[0]:
            return None
        return self._move(before, key(left))

    def undo(self, moves: list[Move]) -> None:
        """Undo moves, latest first.

        A pod on a named node gives back what it claimed. A nameless node that's
        since moved on, because something else was placed on it, stays where it
        is.
        """
        for m in reversed(moves):
            if m.node is not None and m.after is not None:
                self.release(m.node, {c: n - dict(m.after).get(c, 0) for c, n in m.before})
                continue
            if m.after is None:
                self.nodes[m.before] = self.nodes.get(m.before, 0) + 1
                continue
            if self._take(m.after):
                self.nodes[m.before] = self.nodes.get(m.before, 0) + 1

    def _most_free(self, claim: Claim) -> tuple[Free, str] | None:
        """The node that fits claim with the most of its devices free, as its free devices and its name.

        The name is "" for a nameless node. Among nodes as free, a nameless one,
        then the last by name. Returns None if no node fits.
        """
        by_free: dict[Free, str] = dict.fromkeys(self.nodes, "")
        for n, f in self.named.items():
            if f not in by_free or (by_free[f] and n > by_free[f]):
                by_free[f] = n
        if not self.whole_node:
            by_free = {f: n for f, n in by_free.items() if all(dict(f).get(c, 0) >= k for c, k in claim.items())}
        if not by_free:
            return None
        best = max(by_free, key=lambda f: (sum(dict(f).get(c, 0) for c in claim), f))
        return best, by_free[best]

    def _move(self, before: tuple[Free, str], after: Free | None) -> Move:
        """Move a node from its free devices before to after, or take it whole if after is None."""
        free, node = before
        if node:
            # A whole_node pool knows no node by name, so after is set.
            self.named[node] = after or ()
        else:
            self._take(free)
            if after is not None:
                self.nodes[after] = self.nodes.get(after, 0) + 1
        return Move(before=free, after=after, node=node or None)

    def _take(self, free: Free) -> bool:
        """Take one nameless node with free devices free out of the histogram, or return False if it has none."""
        if not self.nodes.get(free):
            return False
        self.nodes[free] -= 1
        if self.nodes[free] == 0:
            del self.nodes[free]
        return True


def empty(pool: icv1alpha1.SchedulablePool) -> Pool:
    """A pool's capacity with nothing running on it: every node it can have, with every device free."""
    nodes = published_count(pool.nodes)
    return Pool(nodes={key(node_devices(pool)): nodes} if nodes else {}, whole_node=pool.observedNodes is None)


def available(pool: icv1alpha1.SchedulablePool) -> Pool:
    """A pool's free capacity, before any replica is charged to it.

    Where the cluster agent reports on the pool, its capacity is the agent's
    histogram, plus the nodes the pool can still grow by, each with every
    device its class declares free. A pool whose scale-up the agent reports
    blocked, as when its cloud stocks out, has only the nodes it has. Where the
    agent doesn't report on the pool, it's every node the pool can have, taken
    whole.
    """
    if pool.observedNodes is None:
        return empty(pool)
    full = node_devices(pool)
    capacity = Pool(nodes={}, whole_node=False)
    for bucket in pool.nodesByFreeDevices or []:
        reported = bucket.freeDevices or {}
        f = key({c: reported.get(c, 0) for c in full})
        capacity.nodes[f] = capacity.nodes.get(f, 0) + bucket.nodes
    growth = published_count(pool.nodes) - pool.observedNodes
    if growth > 0 and not pool.scaleUpBlocked:
        capacity.nodes[key(full)] = capacity.nodes.get(key(full), 0) + growth
    return capacity
