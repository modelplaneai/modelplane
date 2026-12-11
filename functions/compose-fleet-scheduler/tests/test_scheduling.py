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

"""Tests for the scheduling module.

Unit tests for the plan. These construct Pydantic models directly and call
plan() to exercise the core logic without the protobuf/gRPC ceremony of the fn
tests.

Pool selection is driven by nodeSelector device requests (DRA CEL matched
against a pool's devices) plus the pool's free capacity. Per-node GPU count is
expressed as a device request's count, not derived from topology. A pool with
no observedNodes is one the cluster agent doesn't report on, so its capacity is
counted in whole nodes.

Unless a case says otherwise, a replica was created at 09:00 and, if it has a
binding, was placed then, and the plan runs at 09:05. A replica created at no
time is one whose creation time is unknown. A binding's UID is its replica's
name and the time it was placed, and a replica's status reports on the
placement whose UID it carries. The classes are production at 1000, standard at
500 and dev at 100, and a replica that names none has priority 0.
"""

import dataclasses
import datetime
import itertools
from typing import Literal

import pytest
from function import metadata, scheduling
from models.ai.modelplane.fleetscheduler import v1alpha1 as fsv1alpha1
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modelpriorityclass import v1alpha1 as mpcv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.ai.modelplane.modelreplicabinding import v1alpha1 as mrbv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

# The selectors the cases' device requests use. They're named because which one
# a case uses is often what it tests, such as _MEM_200 against _MEM_LT_200, and
# an 80-character literal would bury that.
_MEM_141 = 'device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("141Gi")) >= 0'
_MEM_200 = 'device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("200Gi")) >= 0'
_MEM_LT_200 = 'device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("200Gi")) < 0'
_IB = 'device.attributes["nic.nvidia.com"].linkType == "infiniband"'
_MEM_20 = 'device.capacity["gpu.nvidia.com"].memory.compareTo(quantity("20Gi")) >= 0'
_EFA = 'device.driver == "dra.net"'

_Role = Literal["Standalone", "Leader", "Worker"]


@dataclasses.dataclass
class Case:
    """A test case for scheduling.plan."""

    name: str
    reason: str
    clusters: list[icv1alpha1.InferenceCluster]
    replicas: list[mrv1alpha1.ModelReplica]
    bindings: list[mrbv1alpha1.ModelReplicaBinding]
    deleting: dict[tuple[str, str], datetime.datetime]
    avoid: dict[tuple[str, str], fsv1alpha1.AvoidCluster]
    classes: dict[str, mpcv1alpha1.Spec]
    policy: scheduling.Policy
    now: datetime.datetime
    want: list[scheduling.Decision]


def _gpu_device(*, name: str, claim: Literal["DRA", "Synthetic"], count: int, memory: str) -> icv1alpha1.Device:
    """A gpu.nvidia.com GPU in a pool. Only a DRA device has a device class to claim it by."""
    return icv1alpha1.Device(
        name=name,
        claim=claim,
        driver="gpu.nvidia.com",
        deviceClassName="gpu.nvidia.com" if claim == "DRA" else None,
        count=count,
        capacity={"memory": icv1alpha1.Capacity(value=memory)},
    )


def _nic_device(*, link_type: str) -> icv1alpha1.Device:
    """A Synthetic NIC in a pool, which a nodeSelector can match but nothing claims."""
    return icv1alpha1.Device(
        name="nic",
        claim="Synthetic",
        driver="nic.nvidia.com",
        count=1,
        attributes={"linkType": icv1alpha1.Attributes(string=link_type)},
    )


def _cluster(
    *,
    name: str,
    labels: dict[str, str] | None,
    gateway_hostname: str | None,
    ready: bool,
    cache_storage: bool,
    pools: list[icv1alpha1.SchedulablePool],
    taints: list[icv1alpha1.Taint] | None,
) -> icv1alpha1.InferenceCluster:
    """An InferenceCluster with the given labels, readiness, gateway hostname, cache storage, pools and taints."""
    return icv1alpha1.InferenceCluster(
        metadata=metav1.ObjectMeta(name=name, labels=labels),
        spec=icv1alpha1.Spec(
            cluster=icv1alpha1.Cluster(
                source="Existing",
                existing=icv1alpha1.Existing(secretRef=icv1alpha1.SecretRef(name="k")),
            ),
            taints=taints,
        ),
        status=icv1alpha1.Status(
            conditions=[
                icv1alpha1.Condition(
                    type="Ready",
                    status="True" if ready else "False",
                    reason="Available" if ready else "Unavailable",
                    lastTransitionTime=datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC),
                ),
            ],
            # The plan needs a hostname, not just an address, because an
            # InferenceGateway addresses a cluster by name.
            gateway=icv1alpha1.Gateway(address="10.0.0.1", hostname=gateway_hostname),
            cache=icv1alpha1.CacheModel(storageClassName="rwx") if cache_storage else None,
            providerConfigRef=icv1alpha1.ProviderConfigRef(name=name),
            schedulablePools=pools,
        ),
    )


def _member(
    *,
    role: _Role,
    worker_nodes: int | None,
    devices: list[mrv1alpha1.Device] | None,
) -> mrv1alpha1.Member:
    """A ModelReplica member running vLLM, which claims nothing if devices is None."""
    return mrv1alpha1.Member(
        role=role,
        worker=mrv1alpha1.Worker(nodes=worker_nodes) if worker_nodes is not None else None,
        nodeSelector=mrv1alpha1.NodeSelector(devices=devices) if devices is not None else None,
        template=mrv1alpha1.Template(
            spec=mrv1alpha1.Spec(containers=[mrv1alpha1.Container(name="engine", image="vllm/vllm-openai:latest")]),
        ),
    )


def _replica(
    *,
    name: str,
    namespace: str,
    deployment: str,
    priority_class: str | None,
    created: datetime.datetime | None,
    tolerations: list[mrv1alpha1.Toleration] | None,
    copies: int,
    members: list[mrv1alpha1.Member],
    binding_uid: str | None,
    conditions: list[mrv1alpha1.Condition] | None,
    pools: list[mrv1alpha1.Pool] | None,
) -> mrv1alpha1.ModelReplica:
    """A ModelReplica of deployment, whose one engine, main, has members.

    It has a status only if it has conditions or pools, which the cluster agent
    reports about the placement whose binding has binding_uid.
    """
    return mrv1alpha1.ModelReplica(
        metadata=metav1.ObjectMeta(
            name=name,
            namespace=namespace,
            labels={"modelplane.ai/deployment": deployment},
            creationTimestamp=created,
        ),
        spec=mrv1alpha1.SpecModel1(
            priorityClassName=priority_class,
            tolerations=tolerations,
            engines=[mrv1alpha1.Engine(name="main", copies=copies, members=members)],
        ),
        status=(
            mrv1alpha1.Status(bindingUID=binding_uid, conditions=conditions, pools=pools)
            if conditions or pools
            else None
        ),
    )


def _spec(
    *,
    cluster: str,
    priority_class: str | None,
    preemption: mrbv1alpha1.Preemption | None,
    drain: mrbv1alpha1.Drain | None,
    pool: str,
    members: list[mrbv1alpha1.Member],
) -> mrbv1alpha1.Spec:
    """A binding's spec, placing a replica whose one engine, main, has members on pool."""
    return mrbv1alpha1.Spec(
        clusterName=cluster,
        priorityClassName=priority_class,
        engines=[mrbv1alpha1.Engine(name="main", nodePoolName=pool, members=members)],
        preemption=preemption,
        drain=drain,
    )


def _binding(
    *, name: str, namespace: str, uid: str, created: datetime.datetime, spec: mrbv1alpha1.Spec
) -> mrbv1alpha1.ModelReplicaBinding:
    """The binding that places the replica namespace/name, as the scheduler composed it."""
    return mrbv1alpha1.ModelReplicaBinding(
        metadata=metav1.ObjectMeta(name=name, namespace=namespace, uid=uid, creationTimestamp=created),
        spec=spec,
    )


def _pods_scheduled(*, scheduled: bool, at: datetime.datetime) -> mrv1alpha1.Condition:
    """A replica's ModelPodsScheduled condition, last changed at at."""
    return mrv1alpha1.Condition(
        type="ModelPodsScheduled",
        status="True" if scheduled else "False",
        reason="AllPodsScheduled" if scheduled else "Unschedulable",
        lastTransitionTime=at,
    )


def _serving(*, at: datetime.datetime) -> mrv1alpha1.Condition:
    """A replica's ModelServing condition, True since at."""
    return mrv1alpha1.Condition(type="ModelServing", status="True", reason="Serving", lastTransitionTime=at)


def _ready_cluster(*, name: str, pools: list[icv1alpha1.SchedulablePool]) -> icv1alpha1.InferenceCluster:
    """A Ready, untainted, unlabelled InferenceCluster with a gateway hostname and no cache storage."""
    return _cluster(
        name=name,
        labels=None,
        gateway_hostname=f"{name}.clusters.example.com",
        ready=True,
        cache_storage=False,
        pools=pools,
        taints=None,
    )


def _gpu_replica(
    *,
    name: str,
    namespace: str,
    deployment: str,
    priority_class: str | None,
    created: datetime.datetime | None,
    gpus: int,
    selector: str,
) -> mrv1alpha1.ModelReplica:
    """A _reported_gpu_replica that nothing has been reported about, so it has no status."""
    return _reported_gpu_replica(
        name=name,
        namespace=namespace,
        deployment=deployment,
        priority_class=priority_class,
        created=created,
        gpus=gpus,
        selector=selector,
        binding_uid=None,
        conditions=None,
        pools=None,
    )


def _scheduled_gpu_replica(
    *,
    name: str,
    namespace: str,
    deployment: str,
    priority_class: str | None,
    created: datetime.datetime | None,
    gpus: int,
    selector: str,
    binding_uid: str | None,
    pool: str,
    node: str,
    allocated_at: datetime.datetime,
    scheduled_at: datetime.datetime,
) -> mrv1alpha1.ModelReplica:
    """A _reported_gpu_replica whose pod is scheduled, with its gpus GPUs allocated on pool's node."""
    return _reported_gpu_replica(
        name=name,
        namespace=namespace,
        deployment=deployment,
        priority_class=priority_class,
        created=created,
        gpus=gpus,
        selector=selector,
        binding_uid=binding_uid,
        conditions=[_pods_scheduled(scheduled=True, at=scheduled_at)],
        pools=[
            mrv1alpha1.Pool(
                name=pool,
                lastAllocationTime=allocated_at,
                nodes=[mrv1alpha1.Node(name=node, devices={"gpu.nvidia.com": gpus})],
            )
        ],
    )


def _reported_gpu_replica(
    *,
    name: str,
    namespace: str,
    deployment: str,
    priority_class: str | None,
    created: datetime.datetime | None,
    gpus: int,
    selector: str,
    binding_uid: str | None,
    conditions: list[mrv1alpha1.Condition] | None,
    pools: list[mrv1alpha1.Pool] | None,
) -> mrv1alpha1.ModelReplica:
    """A _replica with no tolerations, and one copy of one Standalone member asking for gpus GPUs matching selector."""
    return _replica(
        name=name,
        namespace=namespace,
        deployment=deployment,
        priority_class=priority_class,
        created=created,
        tolerations=None,
        copies=1,
        members=[
            _member(
                role="Standalone",
                worker_nodes=None,
                devices=[mrv1alpha1.Device(name="gpu", count=gpus, selectors=[mrv1alpha1.Selector(cel=selector)])],
            )
        ],
        binding_uid=binding_uid,
        conditions=conditions,
        pools=pools,
    )


def _gpu_spec(
    *,
    cluster: str,
    priority_class: str | None,
    preemption: mrbv1alpha1.Preemption | None,
    drain: mrbv1alpha1.Drain | None,
    pool: str,
) -> mrbv1alpha1.Spec:
    """A _spec placing a replica of one Standalone member, which claims gpu.nvidia.com GPUs through a request named gpu."""
    return _spec(
        cluster=cluster,
        priority_class=priority_class,
        preemption=preemption,
        drain=drain,
        pool=pool,
        members=[
            mrbv1alpha1.Member(
                role="Standalone",
                deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
            )
        ],
    )


PLAN_CASES = [
    # Placement: keeping replicas, spread, scale and capacity. Every member requests one
    # GPU matching _MEM_141, which every pool's 141Gi GPU satisfies, so these
    # cases focus on placement rather than pool matching.
    Case(
        name="NoClusters",
        reason="With no clusters, a replica waits for one that could run it.",
        clusters=[],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="OneReadyCluster",
        reason="A new replica lands on the one ready cluster.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="ClusterNotReady",
        reason="A cluster that isn't Ready gets no new replica.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=False,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=None,
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="NoGatewayHostname",
        reason="A cluster without a gateway hostname gets no new replica.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname=None,
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=None,
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="TooFewNodes",
        reason="A Leader and a three-node Worker need four nodes, so a two-node pool hosts no replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=3,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="DegradedClusterRetained",
        reason="A replica stays on a cluster that isn't Ready and has no gateway hostname.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname=None,
                ready=False,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=None,
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="ClusterDeleted",
        reason="A replica whose cluster no longer exists loses its binding and waits a pass, Unbinding, before another cluster with room gets a new one.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="Unbinding"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="ScaleUp",
        reason="Scaling from one replica to two places the new one on the cluster that has none.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ScaleUpNoCapacity",
        reason="When a kept replica fills the only one-node pool, a new replica waits for room.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-1", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PackOneCluster",
        reason="With one cluster to place on, two replicas pack onto it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="SpreadTwoClusters",
        reason="Two replicas spread one to each of two clusters, though either cluster could hold both.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="SpreadThenPack",
        reason="Three replicas spread across two clusters, then the third lands on cluster-a, the lower name at equal load.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-2",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-2",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="OneNodePoolFills",
        reason="Three replicas spread one to each cluster, filling cluster-b's one-node pool, and the third lands on cluster-a, which the name tiebreak picks whether or not cluster-b is full.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-2",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-2",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="SpreadToEmpty",
        reason="A new replica goes to empty cluster-b rather than doubling up on cluster-a, which already hosts one.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # The existing replica was created with a 1-node Worker, and is kept
    # because no nodeSelector change rolls it. The replica carries its
    # current shape, a 3-node Worker, which its pods are about to grow to.
    # Charging the two nodes it was placed with would place a second replica
    # onto the nodes the first is about to need.
    Case(
        name="RetainedNodeCost",
        reason="A kept replica costs the four nodes its deployment's current template asks for, so a second replica doesn't fit the six-node pool.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=6, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=3,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
            _replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=3,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-1", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="RetainColocated",
        reason="Two existing replicas on cluster-a stay there together, though a fresh placement would spread one to cluster-b.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            ),
            _binding(
                name="my-model-1",
                namespace="ml-team",
                uid="my-model-1-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="AlphabeticalPlacement",
        reason="New replicas go to clusters in name order, whatever order the clusters arrive in.",
        clusters=[
            _ready_cluster(
                name="cluster-c",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="OtherDeploymentCapacity",
        reason="Another deployment's replica fills the only node, leaving no room for a new replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="OwnReplicaFillsPool",
        reason="An existing replica whose own pods fill cluster-a's one-node pool, by the agent's count, stays there, though a fresh placement would find no room there and go to cluster-b.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
                binding_uid="my-model-0-0900",
                pool="default",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # other-model's pods are pinned to a node label no node carries, so
    # they're unschedulable and occupy nothing. Charging the unattributable
    # replica would wrongly report the cluster full. my-model-0 has waited
    # longer, so it's placed first.
    Case(
        name="OtherDeletedPool",
        reason="Another deployment's replica pinned to a pool the cluster no longer publishes uses no node, so an older waiting replica takes the free one and it waits.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=1,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gone"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="other-model-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    # nodeSelector device-request matching and pool pinning.
    Case(
        name="RequestMatches",
        reason="A device request that matches a pool's GPU places the replica in that pool.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="RequestMismatch",
        reason="A request for a 200Gi GPU matches no 141Gi GPU, so nothing is placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_200,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="CountNotCovered",
        reason="A request for 8 GPUs doesn't fit a device with only 4, so nothing is placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=8,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    # `d.count or 1` would read a published 0 as 1, and place a replica whose
    # ResourceClaim no device could satisfy. The status schema permits 0 even
    # though an InferenceClass device count is floored at 1.
    Case(
        name="ZeroDeviceCount",
        reason="A device published with count 0 satisfies no request, so nothing is placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=0, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="ZeroNodeCount",
        reason="A pool with a matching GPU but no nodes, say one autoscaled to zero, hosts no replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=0,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="SyntheticNICUnclaimed",
        reason="A synthetic NIC counts toward matching a pool but, unlike the DRA GPU, isn't among the resolved requests.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="MissingNIC",
        reason="A pool without the NIC a request selects hosts no replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    # DRA allocates distinct devices per request.
    Case(
        name="OneDeviceTwoRequests",
        reason="Two requests can't both claim one GPU device of count 1, so the pool doesn't match.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu-a", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="gpu-b", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    # Capacity is consumed across requests. Checking each request against the
    # full device count on its own would let these two share 8 GPUs.
    Case(
        name="RequestsExceedCount",
        reason="Two requests for 5 GPUs each need 10, more than the device's 8, so the pool doesn't match.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu-a", count=5, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="gpu-b", count=5, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="RequestsShareDevice",
        reason="Two requests for 4 GPUs each fit a device of 8, and both resolve.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu-a", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="gpu-b", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="frontier",
                    members=[
                        mrbv1alpha1.Member(
                            role="Standalone",
                            deviceRequests=[
                                mrbv1alpha1.DeviceRequest(name="gpu-a", deviceClassName="gpu.nvidia.com"),
                                mrbv1alpha1.DeviceRequest(name="gpu-b", deviceClassName="gpu.nvidia.com"),
                            ],
                        )
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="NICPicksPool",
        reason="Of two pools with a GPU, only the one with an infiniband NIC matches, so it's picked though it's listed second.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="dev",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="gpudirect-tcpx"),
                        ],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # The replica's serving workload would have no ResourceClaim to bind GPUs
    # through.
    Case(
        name="SyntheticOnly",
        reason="A request that matches only a synthetic NIC leaves nothing to claim, so nothing is placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    # A claimable GPU keeps both pools viable hosts; the synthetic
    # NIC's link type is the drifting discriminator.
    Case(
        name="SelectorDrift",
        reason="A replica pinned to a pool its selector no longer matches is re-placed onto the pool that matches.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="gpudirect-tcpx"),
                        ],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="a"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="b"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="PinStillMatches",
        reason="A replica stays on pool b while that pool still matches, though a fresh placement would take pool a, the first of two that match.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="b"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="b"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="NoPoolMatches",
        reason="A replica whose cluster has no pool its selector matches any more drains with reason ClusterUnsuitable.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="gpudirect-tcpx"),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="a"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="a",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="UnpublishedPool",
        reason="A replica pinned to a pool the cluster no longer publishes is re-placed onto one that matches.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # my-model-1 is pinned to the pool gone, which the cluster doesn't
    # publish, so it never held one of frontier's nodes. The ledger would
    # ignore it even if it charged replicas going back to waiting, so this
    # can't show that one frees its node for the next.
    Case(
        name="RefillBesideRetained",
        reason="A replica whose pool the cluster no longer publishes is placed again on frontier, taking the node the kept replica leaves free in the two-node pool.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"),
            ),
            _binding(
                name="my-model-1",
                namespace="ml-team",
                uid="my-model-1-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gone"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="frontier"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # my-model-1's template now asks for a GPU of at least 141Gi, which
    # cluster-b's pool old, where its binding pins it, no longer has, but
    # cluster-b's pool new has. my-model-0 already runs on new. Both bindings
    # record class dev, from before the deployment named standard.
    Case(
        name="PlacedAgainKeepsBinding",
        reason="A replica whose pool no longer suits it is placed again on its binding's cluster before one hosting fewer of its deployment's replicas, keeping its binding's class, and the UID and creation time its timeout counts from.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="new",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="old",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="80Gi")],
                    ),
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
                binding_uid="my-model-0-0900",
                pool="new",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
                binding_uid="my-model-1-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="new"),
            ),
            _binding(
                name="my-model-1",
                namespace="ml-team",
                uid="my-model-1-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="old"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="new"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="new"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 17, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="CountPerPool",
        reason="A request for 8 GPUs pins to pool b, which has 8, rather than counting pool a's 4 toward a cluster-wide sum.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=8,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="b"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # Per-member placement: single-pool engines, rejection when no pool fits,
    # and claimless ride-along members.
    Case(
        name="OnePoolAllMembers",
        reason="A leader that matches both pools and a worker that matches only big both go on big.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="small", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="big", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="200Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_200)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="big",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # The scheduler never splits an engine across pools, because it can't tell
    # whether big and small share a fabric (#149).
    Case(
        name="NoSinglePool",
        reason="A leader that fits only big and a worker that fits only small leave the replica unplaced.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="small", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="big", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="200Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_200)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_LT_200)])
                        ],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="GangTooBig",
        reason="A two-node gang whose only matching pool has one node goes unplaced.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="small", nodes=8, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="40Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="big", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="GangToOtherCluster",
        reason="A two-node gang too big for cluster-a's matching pool lands whole on cluster-b.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="small", nodes=8, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="40Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="big", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="big", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-b",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="big",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # The whole engine could land on pool a, where the worker claims, but
    # that would run the leader without the GPU it asked for.
    Case(
        name="ClaimableElsewhere",
        reason="A leader that matches only a synthetic device in pool a goes with its gang to pool b, where it can claim a GPU.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _gpu_device(name="syn", claim="Synthetic", count=1, memory="200Gi"),
                        ],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="200Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_200)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="b",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # A selector that matches only a synthetic device on every pool is
    # deliberate: it pins without claiming.
    Case(
        name="SyntheticEverywhere",
        reason="A leader that matches only the pool's synthetic NIC places claimless alongside its claiming worker.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=2,
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi"),
                            _nic_device(link_type="infiniband"),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="nic", count=1, selectors=[mrv1alpha1.Selector(cel=_IB)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="frontier",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="MemberMatchesNowhere",
        reason="A worker that matches no pool leaves the whole replica unplaced.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_200)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="ClaimlessLeader",
        reason="A leader with no nodeSelector follows the worker's pool without taking capacity, so the gang fits a one-node pool.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=1,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(role="Leader", worker_nodes=None, devices=None),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="frontier",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="RetainedClaimless",
        reason="A replica pinned to frontier, claimless leader and worker alike, stays there, though a fresh placement would take pool a, the cluster's first.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                    icv1alpha1.SchedulablePool(
                        name="frontier",
                        nodes=1,
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")],
                    ),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(role="Leader", worker_nodes=None, devices=None),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="frontier",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="frontier",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # other-model's claimless leader shares its worker's node. Charging the
    # claimless leader a node would wrongly report insufficient capacity.
    Case(
        name="OtherClaimless",
        reason="Another deployment's claimless leader uses no node, leaving one of two free for a new replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(role="Leader", worker_nodes=None, devices=None),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(role="Leader", deviceRequests=None),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ShapeChange",
        reason="A replica placed as one Standalone member is re-placed when the deployment grows a Worker.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # Taints on InferenceClusters gate placement; a matching toleration on the
    # ModelDeployment overrides them. NoSchedule keeps new replicas off a
    # cluster but leaves existing ones; NoExecute additionally drains the
    # existing ones before they leave.
    Case(
        name="NoScheduleTaint",
        reason="A NoSchedule taint keeps a new replica off cluster-a, so it lands on cluster-b.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule")],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="NoScheduleRetains",
        reason="A NoSchedule taint leaves an existing replica on its cluster.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule")],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="TolerationAllows",
        reason="A toleration for a cluster's taint lets a new replica land there.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule")],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/maintenance", operator="Exists")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="NoExecuteDrains",
        reason="A NoExecute taint the replica doesn't tolerate drains it with reason ClusterUnsuitable before it leaves cluster-a.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="default",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="NoExecuteTolerated",
        reason="A toleration for cluster-b's NoExecute taint leaves the replica on cluster-b, though a fresh placement would take cluster-a, the first by name.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _cluster(
                name="cluster-b",
                labels=None,
                gateway_hostname="cluster-b.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            ),
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/decommission", operator="Exists")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # The deploy function surfaces the shortfall.
    Case(
        name="NoExecuteNowhere",
        reason="A NoExecute taint drains the only replica, even though no other cluster could run it.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="default",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    # old-0's two copies each run a two-node Worker that claims two GPUs a
    # node. The agent saw them allocated after it last observed the pool, so
    # the histogram doesn't count them yet.
    Case(
        name="UnsuitableChargedAsPlaced",
        reason="A replica draining from a cluster that no longer suits it is charged every pod of every copy its spec asks for, each claiming as many GPUs as it asks, so a replica that tolerates the taint finds no node with three free.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=3,
                        observedNodes=3,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=3)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            )
        ],
        replicas=[
            _replica(
                name="old-0",
                namespace="ml-team",
                deployment="old",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Worker",
                        worker_nodes=2,
                        devices=[mrv1alpha1.Device(name="gpu", count=2, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="old-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 50, tzinfo=datetime.UTC),
                        nodes=[
                            mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4}),
                            mrv1alpha1.Node(name="node-2", devices={"gpu.nvidia.com": 4}),
                        ],
                    )
                ],
            ),
            _replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/decommission", operator="Exists")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=3, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="old-0",
                namespace="ml-team",
                uid="old-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=None,
                    pool="gpu",
                    members=[
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        )
                    ],
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="old-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                    members=[
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        )
                    ],
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="old-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="WrongEffect",
        reason="A NoSchedule toleration doesn't cover a NoExecute taint with the same key, so the replica drains.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=[
                    mrv1alpha1.Toleration(key="modelplane.ai/decommission", operator="Exists", effect="NoSchedule")
                ],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="default",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="SecondTaint",
        reason="Tolerating one of a cluster's two taints isn't enough, so a new replica lands on cluster-b.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[
                    icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule"),
                    icv1alpha1.Taint(key="modelplane.ai/reserved", effect="NoSchedule"),
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/maintenance", operator="Exists")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="EqualValueMatches",
        reason="An Equal toleration whose key and value match the taint's lets a new replica land.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule")],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/maintenance", operator="Equal", value="on")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="EqualValueDiffers",
        reason="An Equal toleration whose value differs from the taint's keeps a new replica off.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule")],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=[mrv1alpha1.Toleration(key="modelplane.ai/maintenance", operator="Equal", value="off")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="KeylessExists",
        reason="An Exists toleration with no key tolerates both of a cluster's taints.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
                taints=[
                    icv1alpha1.Taint(key="modelplane.ai/maintenance", value="on", effect="NoSchedule"),
                    icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute"),
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=[mrv1alpha1.Toleration(operator="Exists")],
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # Pools the cluster agent reports on. The scheduler fits each pod against
    # the agent's histogram of the pool's nodes by free devices, rather than
    # charging it a whole node.
    #
    # gpu-l4x4-a is a pool of one g6.12xlarge node, four L4s, three of them
    # allocated, as the agent reported it.
    Case(
        name="ObservedPoolFits",
        reason="A replica claiming one GPU fits a node of an observed pool with one GPU free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu-l4x4-a",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="ObservedPoolTooFew",
        reason="A replica claiming two GPUs doesn't fit an observed pool whose only node has one GPU free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu-l4x4-a",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=2,
                selector=_MEM_20,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            )
        ],
    ),
    Case(
        name="ObservedPoolSharesNode",
        reason="Four replicas claiming one GPU each share an observed pool's one node with four GPUs free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu-l4x4-a",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-2",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-3",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-2",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-3",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="ObservedPoolGrows",
        reason="An observed pool that can grow by two nodes fits two replicas claiming a whole node each, but not a third.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu-l4x4-a",
                        nodes=3,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-2",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu-l4x4-a"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-2",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-2", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ObservedPoolUnscheduledReplica",
        reason="Another deployment's replica whose pods haven't scheduled is charged against an observed pool, because its histogram can't count them yet.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 8}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=8,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # other-model's replica holds four of the node's eight GPUs. They were the
    # last the agent saw allocated on the pool when it last observed it, so the
    # histogram counts them.
    Case(
        name="ObservedPoolSettledReplica",
        reason="Another deployment's replica whose claims the agent saw allocated no later than it last observed the pool isn't charged against it, because its histogram counts them.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="default", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="UnobservedReplicaCharged",
        reason="Another deployment's replica whose claims the agent saw allocated after it last observed the pool is still charged against it, because its histogram doesn't count them yet.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="default", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 59, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="DevicesOnDifferentNodes",
        reason="A replica claiming GPUs and EFA adapters doesn't fit an observed pool whose free GPUs and free adapters are on different nodes.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=2,
                        observedNodes=2,
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(
                                freeDevices={"efa.networking.k8s.aws": 0, "gpu.nvidia.com": 8}, nodes=1
                            ),
                            icv1alpha1.NodesByFreeDevice(
                                freeDevices={"efa.networking.k8s.aws": 16, "gpu.nvidia.com": 0}, nodes=1
                            ),
                        ],
                        devices=[
                            _gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi"),
                            icv1alpha1.Device(
                                name="efa",
                                claim="DRA",
                                driver="dra.net",
                                deviceClassName="efa.networking.k8s.aws",
                                count=16,
                            ),
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_141)]),
                            mrv1alpha1.Device(name="efa", count=8, selectors=[mrv1alpha1.Selector(cel=_EFA)]),
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            )
        ],
    ),
    # The agent saw other-model's claims allocated before it last observed the
    # pool, but one of its pods hasn't scheduled.
    Case(
        name="UnscheduledReplicaCharged",
        reason="Another deployment's replica whose pods haven't all scheduled is still charged against an observed pool.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 59, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="default", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 16, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="NoPoolTimeCharged",
        reason="Another deployment's replica the agent hasn't seen holding devices on an observed pool is still charged against it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 59, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="other", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="GangSharesNode",
        reason="A gang whose leader and worker claim one GPU each fits an observed pool of one node with four free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            )
        ],
    ),
    # other-model's gang hasn't scheduled, so the histogram doesn't count it.
    # Its leader and worker each take two of the GPUs free on the node with
    # eight, leaving neither node with six free for the new replica.
    Case(
        name="GangChargedSharedNode",
        reason="Another deployment's gang is charged against an observed pool with its pods sharing a node.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 8}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Leader",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=2, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                    _member(
                        role="Worker",
                        worker_nodes=1,
                        devices=[mrv1alpha1.Device(name="gpu", count=2, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    ),
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=6,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=None,
                    pool="default",
                    members=[
                        mrbv1alpha1.Member(
                            role="Leader",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # Standalone copies may share a node, but the node needs room for both.
    Case(
        name="TwoCopiesDontFit",
        reason="Two copies of an engine claiming four GPUs each don't fit an observed pool of one node with four free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    # other-model's two copies haven't scheduled, so the histogram doesn't count
    # them. They take all four GPUs between them.
    Case(
        name="CopiesCharged",
        reason="Another deployment's replica is charged against an observed pool for every copy of its engine.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=2, selectors=[mrv1alpha1.Selector(cel=_MEM_141)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # other-model's claims are the first allocated on the pool, and the agent
    # hasn't observed the pool since.
    Case(
        name="PoolWithoutTimeCharged",
        reason="Another deployment's scheduled replica is still charged against an observed pool that publishes no allocation time.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="default", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=4,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # Pools the cluster agent doesn't report on count whole nodes whether or not
    # a replica's pods have scheduled, because nothing else counts them.
    Case(
        name="WholeNodeSettledReplica",
        reason="Another deployment's replica whose pods have all scheduled still takes a whole node of a pool the agent doesn't report on.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
                binding_uid="other-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="default", lastAllocationTime=datetime.datetime(2026, 10, 1, 11, 58, tzinfo=datetime.UTC)
                    )
                ],
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # other-model's replica was stamped when the pool's class declared eight
    # GPUs a node. It now declares four, and other-model asks for four, but
    # the replica's pods still run with eight until other-model writes it.
    Case(
        name="WholeNodeStaleClaim",
        reason="Another deployment's replica claiming more GPUs than its pool's class now declares still takes a whole node of a pool the agent doesn't report on.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="other-model-0",
                namespace="ml-team",
                deployment="other-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[
            _binding(
                name="other-model-0",
                namespace="ml-team",
                uid="other-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # cluster-a's pool, which the agent doesn't report on, now declares 16Gi
    # GPUs of the DeviceClass gpu.example.com. my-model-0's binding claims
    # gpu.nvidia.com, which its nodes no longer declare.
    Case(
        name="WholeNodeUndeclaredClass",
        reason=(
            "A replica placed on a pool the agent doesn't report on, whose class no longer declares the DeviceClass "
            "its binding claims, drains as ClusterUnsuitable."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        devices=[
                            icv1alpha1.Device(
                                name="gpu",
                                claim="DRA",
                                driver="gpu.nvidia.com",
                                deviceClassName="gpu.example.com",
                                count=4,
                                capacity={"memory": icv1alpha1.Capacity(value="16Gi")},
                            )
                        ],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    # The plan: its order, and which replicas it keeps.
    Case(
        name="InputOrder",
        reason="The plan sorts its inputs, so replicas and clusters given in reverse order are taken oldest first and spread from the first cluster by name.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PriorityFirst",
        reason="A newer replica of higher priority takes the only node, and an older one of lower priority waits behind it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="OldestFirst",
        reason="Of two replicas of the same priority, the one created first takes the only node.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="a-model-0",
                namespace="ml-team",
                deployment="a-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="b-model-0",
                namespace="ml-team",
                deployment="b-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="b-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="a-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="a-model-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="NamespaceBreaksTie",
        reason="Of two replicas of the same priority created at once, the one whose namespace sorts first takes the only node, whatever its name.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="a-model-0",
                namespace="ml-team",
                deployment="a-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="z-model-0",
                    namespace="a-team",
                    labels={"modelplane.ai/deployment": "z-model"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ]
                ),
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"a-team", "ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="a-team",
                name="z-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="a-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="a-model-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="CreatedLast",
        reason="A replica with no creation time comes after every replica of its priority, even one created moments ago, but before those of lower priority.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-1",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="other-0",
                namespace="ml-team",
                deployment="other",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="other-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="prod-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-1", reason="Queued"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="SelectorStopsMatching",
        reason="A replica whose cluster's labels no longer match its clusterSelector drains before it leaves.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels={"region": "eu"},
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
            _cluster(
                name="cluster-b",
                labels={"region": "us"},
                gateway_hostname="cluster-b.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
        ],
        replicas=[
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="my-model-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "my-model"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    clusterSelector=mrv1alpha1.ClusterSelector(matchLabels={"region": "us"}),
                    modelCacheRef=None,
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName=None,
                    engines=[
                        mrbv1alpha1.Engine(
                            name="main",
                            nodePoolName="gpu",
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
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    engines=[
                        mrbv1alpha1.Engine(
                            name="main",
                            nodePoolName="gpu",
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
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="NoClusterMatchesSelector",
        reason="A replica whose clusterSelector matches no cluster waits for one, though a cluster has room.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels={"region": "eu"},
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
                taints=None,
            )
        ],
        replicas=[
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="my-model-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "my-model"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    clusterSelector=mrv1alpha1.ClusterSelector(matchLabels={"region": "us"}),
                    modelCacheRef=None,
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="NoMatchingCluster"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="CacheStorageGone",
        reason="A replica that references a ModelCache drains from a cluster that no longer has cache storage.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
            _cluster(
                name="cluster-b",
                labels=None,
                gateway_hostname="cluster-b.clusters.example.com",
                ready=True,
                cache_storage=True,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
        ],
        replicas=[
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="my-model-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "my-model"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    clusterSelector=None,
                    modelCacheRef=mrv1alpha1.ModelCacheRef(name="qwen"),
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName=None,
                    engines=[
                        mrbv1alpha1.Engine(
                            name="main",
                            nodePoolName="gpu",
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
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    engines=[
                        mrbv1alpha1.Engine(
                            name="main",
                            nodePoolName="gpu",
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
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="SpreadPerDeployment",
        reason="Spread counts only a replica's own deployment's replicas, so a new replica goes to cluster-a, the first by name, though another deployment's replica is there.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="other-0",
                namespace="ml-team",
                deployment="other",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="other-0",
                namespace="ml-team",
                uid="other-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # Waiting, and why.
    Case(
        name="RestOfDeploymentWaits",
        reason="Once a replica fits nowhere, the rest of its deployment's replicas wait for the same reason, and a smaller replica after them is still placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="big-0",
                namespace="ml-team",
                deployment="big",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="big-1",
                namespace="ml-team",
                deployment="big",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="small-0",
                namespace="ml-team",
                deployment="small",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="big-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="big-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="big-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="big-1", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="small-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # Preemption.
    # dev's four replicas fill cluster-a's one node, and every one has bound,
    # so the agent's histogram accounts for them.
    Case(
        name="PreemptMostRecent",
        reason="A replica that fits nowhere preempts the most recently placed of four lower-priority replicas filling the node, and holds the GPU it frees.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptLowestPriority",
        reason="A replica preempts the lowest-priority replica that makes room, though another of higher priority was placed more recently.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="mid-0-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=2,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="low-0", bindingUID="low-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptSparesVictim",
        reason="A replica that needs three GPUs takes the most recent one-GPU replica and then a three-GPU one, then spares the first, which it doesn't need.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=3,
                selector=_MEM_20,
                binding_uid="low-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-1",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="low-1-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=3,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-1",
                namespace="ml-team",
                uid="low-1-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="low-0", bindingUID="low-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 3})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptFewestVictims",
        reason="Of two clusters where preemption makes room, a replica preempts on the one that needs fewer victims of the same priority.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="low-0-0900",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-1",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="low-1-0901",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-2",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="low-2-0902",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-3",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="low-3-0903",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-4",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-4-0900",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-5",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-5-0901",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=2,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-1",
                namespace="ml-team",
                uid="low-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-2",
                namespace="ml-team",
                uid="low-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-3",
                namespace="ml-team",
                uid="low-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-4",
                namespace="ml-team",
                uid="low-4-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-5",
                namespace="ml-team",
                uid="low-5-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-b",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="low-5", bindingUID="low-5-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-b", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-4",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-5",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptLowerPriorityCluster",
        reason="A replica preempts two replicas of the lowest priority on cluster-b rather than one of higher priority on cluster-a.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="mid-0-0900",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-0-0900",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-1",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-1-0901",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-1",
                namespace="ml-team",
                uid="low-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-b",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[
                            mrbv1alpha1.Victim(namespace="ml-team", name="low-0", bindingUID="low-0-0900"),
                            mrbv1alpha1.Victim(namespace="ml-team", name="low-1", bindingUID="low-1-0901"),
                        ],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-b", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-1",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # prod-0 runs two copies of one GPU each. node-1 has one GPU free, so
    # prod-0 preempts dev-2 for its second, and takes the free one now.
    Case(
        name="PreemptorTakesFreeRoom",
        reason="A replica placed by preempting takes the free GPU it will bind to while its victim drains, so a later replica must preempt too.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
            _gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-2", bindingUID="dev-2-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-1", bindingUID="dev-1-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="NoPreemptingEqualPriority",
        reason="A replica can't preempt replicas of its own priority, so it waits for room.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    # dev-3 was placed on the node's last free GPU, but the agent hasn't
    # seen its pods bind, so the plan charges it to the histogram itself.
    Case(
        name="PreemptUnboundVictim",
        reason="A replica preempts a lower-priority replica whose pods haven't bound by undoing what the plan charged it, since the histogram doesn't count it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0904",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0904",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0904")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 19, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="UnsettledVictimFreedOnce",
        reason="Preempting a replica the histogram doesn't count yet frees only what the plan charged it, not also the devices it reports on its node, so a preemptor needing two free nodes waits.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 35, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptWholeNode",
        reason="A replica preempts a lower-priority replica on a pool the agent doesn't report on by undoing the whole node the plan charged it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=None,
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="CordonedNodeNoCredit",
        reason="Preempting the replicas on a node the histogram doesn't count, as when it's cordoned, frees nothing, so a replica waits.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="DrainingNotCandidate",
        reason="A draining replica isn't preempted again, so a second preemptor takes the next most recent replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-1",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="prod-1",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-2", bindingUID="dev-2-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-1", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="Draining",
        reason="A preempted replica keeps its placement and the time it began draining while its preemptor's pods wait to bind.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # PreemptMostRecent's next pass, now that prod-0's binding exists. Only
    # the replicas on node-1's one GPU matter.
    Case(
        name="VictimDrainsNextPass",
        reason=(
            "The pass after a preemption drains the victim its preemptor's binding names, until the drain period after "
            "that binding was created."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # VictimDrainsNextPass, but prod-0's deployment scaled down and Crossplane
    # began deleting it at 09:04:33.
    Case(
        name="DeletingPreemptorReleases",
        reason=(
            "A preemptor that's being deleted stops preempting, so its victim keeps its placement rather than draining."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="prod-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "prod"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                    deletionTimestamp=datetime.datetime(2026, 12, 2, 9, 4, 33, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    priorityClassName="production",
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
                status=mrv1alpha1.Status(
                    bindingUID="prod-0-090430",
                    conditions=[
                        _pods_scheduled(
                            scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC)
                        )
                    ],
                ),
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # VictimDrainsNextPass, read from a cache that hasn't seen the last pass
    # drain dev-3.
    Case(
        name="StaleVictimSameUntil",
        reason=(
            "A pass that reads a victim's binding as it was before the last pass drained it drains it until the same "
            "time, since that comes from when its preemptor's binding was created."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, 10, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # prod-0 preempted dev-3 at 09:00:30, and every write that would have
    # drained dev-3 since then failed.
    Case(
        name="LateDrainNotSkipped",
        reason=(
            "A victim whose drain a pass first records after it was due to end keeps its binding that pass, so its "
            "endpoint is withdrawn before its binding goes, and the plan runs again at once."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090030",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 0, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090030",
                created=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 16, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 1, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 1, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # VictimDrainsNextPass, but the cache returns dev-3's binding as an earlier
    # pass left it, draining for a preemptor that has since bound elsewhere.
    Case(
        name="StaleOldDrainReplaced",
        reason=(
            "A victim read with the drain an earlier preemption left on it, long over, drains until the drain period "
            "after its new preemptor's binding was created, rather than being deleted at once."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # VictimDrainsNextPass, but research has left the scheduler's selector.
    Case(
        name="UnselectedVictimDrainRestarts",
        reason=(
            "A victim whose namespace leaves the scheduler's selector drains as NotSelected for the drain period from "
            "now, rather than until its preemption's drain ends, though its preemptor still names it."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="research",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="research",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="research", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="research", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="research",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="NotSelected", until=datetime.datetime(2026, 12, 2, 9, 5, 35, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="research", name="dev-3", reason="NotSelected"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 35, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # VictimDrainsNextPass, but dev-3's template now asks for a GPU only
    # gpu-b, another of cluster-a's pools, has.
    Case(
        name="VictimTemplateChangedDrains",
        reason=(
            "A draining victim whose template now fits only another of its cluster's pools finishes draining where its "
            "binding pins it, rather than being placed again without a drain while its preemptor still names it."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="gpu-b", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    ),
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="DrainEnds",
        reason="A preempted replica whose drain has ended loses its binding, and waits a pass, Unbinding, before another cluster with room gets a new one.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 3, 50, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090350",
                created=datetime.datetime(2026, 12, 2, 9, 3, 50, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 19, 50, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="Unbinding"),
                deadline=None,
            ),
        ],
    ),
    # Since prod-0 preempted dev-3, another replica has left node-1, and
    # dev-3's pods never bound, so the histogram has two GPUs free. prod-0
    # takes one.
    Case(
        name="DrainEndsNotBack",
        reason="A replica whose drain has ended can't be placed again on the cluster it's leaving, where its pods would stay, though the plan sees room there.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 3, 50, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090350",
                created=datetime.datetime(2026, 12, 2, 9, 3, 50, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 19, 50, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-3", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    # my-model scaled to zero and back to one at 09:04, before a pass saw its
    # old replica go, so the new my-model-0 finds its predecessor's binding.
    Case(
        name="PredecessorBindingDropped",
        reason=(
            "A binding created before its replica placed a predecessor of the same name, so it goes, and the replica "
            "waits, Unbinding, rather than inherit it."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="Unbinding"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="PreemptorGone",
        reason="A preempted replica whose preemptor is gone stops draining and keeps its placement.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="PreemptorBound",
        reason="Once a preemptor's pods have all bound its holds lapse, and its victim stops draining and keeps its placement.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="TwoPreemptorsOneBound",
        reason="Of two preemptors placed on one cluster in one pass, the one whose pods have all bound lets its victim stop draining, while the other's victim keeps draining.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-1",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-1-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-2-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="dev-3",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-3-0903",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 3, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-1",
                namespace="ml-team",
                uid="dev-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="dev-2",
                namespace="ml-team",
                uid="dev-2-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="dev-3",
                namespace="ml-team",
                uid="dev-3-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-3", bindingUID="dev-3-0903")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-2", bindingUID="dev-2-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-2", bindingUID="dev-2-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-1",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-2", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-3",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="TwoPreemptorsHoldRoom",
        reason="Of two preemptors placed on one cluster in one pass, each holds what it needs beyond its own victims' devices, not the other's, so a waiting replica can't take the free GPU the second needs.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="u-0",
                namespace="ml-team",
                deployment="u",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="u-0-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="u-0",
                namespace="ml-team",
                uid="u-0-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="u-0", bindingUID="u-0-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="u-0", bindingUID="u-0-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="u-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="u-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    # Correction.
    Case(
        name="CorrectionPending",
        reason="A replica whose pods haven't all bound on a pool the agent reports on keeps its place, with a deadline fifteen minutes after its condition last changed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 16, tzinfo=datetime.UTC),
            )
        ],
    ),
    # my-model-0 runs two copies of its engine. At 09:00 one copy's node went,
    # and the pool can't grow to replace it, so that copy's pod is Pending,
    # while the other copy still serves.
    Case(
        name="ServingNeverTimesOut",
        reason=(
            "A replica that reports serving keeps its placement, with no deadline, though its pods haven't all bound "
            "for longer than the placement timeout."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=1,
                        scaleUpBlocked=True,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="my-model-0-0800",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC)),
                    _serving(at=datetime.datetime(2026, 12, 2, 8, 5, tzinfo=datetime.UTC)),
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})],
                    )
                ],
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0800",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # disagg-0 serves from a prefill engine on pool a and a decode engine of
    # two copies on pool b. At 09:00 one decode copy's node went, and pool b
    # can't grow, so that copy's pod is Pending. dev-0 is on a-2, and a-3 is
    # free.
    Case(
        name="ServingUnboundBeforeTimeout",
        reason=(
            "Until its placement timeout, a serving replica whose pods haven't all bound is charged as placed, so its "
            "bound prefill pod takes the free node again and a more important replica preempts to fit, and the pass "
            "runs again at the timeout."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=3,
                        observedNodes=3,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=2),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b",
                        nodes=1,
                        observedNodes=1,
                        scaleUpBlocked=True,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    ),
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="disagg-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "disagg"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    priorityClassName="standard",
                    engines=[
                        mrv1alpha1.Engine(
                            name="prefill",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                        mrv1alpha1.Engine(
                            name="decode",
                            copies=2,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
                status=mrv1alpha1.Status(
                    bindingUID="disagg-0-0800",
                    conditions=[
                        _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC)),
                        _serving(at=datetime.datetime(2026, 12, 2, 8, 5, tzinfo=datetime.UTC)),
                    ],
                    pools=[
                        mrv1alpha1.Pool(
                            name="a",
                            lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                            nodes=[mrv1alpha1.Node(name="a-1", devices={"gpu.nvidia.com": 1})],
                        ),
                        mrv1alpha1.Pool(
                            name="b",
                            lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                            nodes=[mrv1alpha1.Node(name="b-1", devices={"gpu.nvidia.com": 1})],
                        ),
                    ],
                ),
            ),
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 8, 30, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0830",
                pool="a",
                node="a-2",
                allocated_at=datetime.datetime(2026, 12, 2, 8, 30, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 8, 30, 20, tzinfo=datetime.UTC),
            ),
        ],
        bindings=[
            _binding(
                name="disagg-0",
                namespace="ml-team",
                uid="disagg-0-0800",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                spec=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName="standard",
                    engines=[
                        mrbv1alpha1.Engine(
                            name="prefill",
                            nodePoolName="a",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                        mrbv1alpha1.Engine(
                            name="decode",
                            nodePoolName="b",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
            ),
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0830",
                created=datetime.datetime(2026, 12, 2, 8, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="a"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0830")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="a", nodes=[mrbv1alpha1.Node(name="a-2", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="a",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="disagg-0",
                binding=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName="standard",
                    engines=[
                        mrbv1alpha1.Engine(
                            name="prefill",
                            nodePoolName="a",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                        mrbv1alpha1.Engine(
                            name="decode",
                            nodePoolName="b",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="a"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ServingUnboundAfterTimeout",
        reason=(
            "Once its placement timeout has passed, a serving replica whose pods haven't all bound is taken as the agent "
            "reports it, so a more important replica fits the free node without preempting, and the serving replica "
            "has no deadline."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="a",
                        nodes=3,
                        observedNodes=3,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=2),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    ),
                    icv1alpha1.SchedulablePool(
                        name="b",
                        nodes=1,
                        observedNodes=1,
                        scaleUpBlocked=True,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    ),
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="disagg-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "disagg"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    priorityClassName="standard",
                    engines=[
                        mrv1alpha1.Engine(
                            name="prefill",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                        mrv1alpha1.Engine(
                            name="decode",
                            copies=2,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
                status=mrv1alpha1.Status(
                    bindingUID="disagg-0-0800",
                    conditions=[
                        _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC)),
                        _serving(at=datetime.datetime(2026, 12, 2, 8, 5, tzinfo=datetime.UTC)),
                    ],
                    pools=[
                        mrv1alpha1.Pool(
                            name="a",
                            lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                            nodes=[mrv1alpha1.Node(name="a-1", devices={"gpu.nvidia.com": 1})],
                        ),
                        mrv1alpha1.Pool(
                            name="b",
                            lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                            nodes=[mrv1alpha1.Node(name="b-1", devices={"gpu.nvidia.com": 1})],
                        ),
                    ],
                ),
            ),
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 8, 30, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0830",
                pool="a",
                node="a-2",
                allocated_at=datetime.datetime(2026, 12, 2, 8, 30, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 8, 30, 20, tzinfo=datetime.UTC),
            ),
        ],
        bindings=[
            _binding(
                name="disagg-0",
                namespace="ml-team",
                uid="disagg-0-0800",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                spec=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName="standard",
                    engines=[
                        mrbv1alpha1.Engine(
                            name="prefill",
                            nodePoolName="a",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                        mrbv1alpha1.Engine(
                            name="decode",
                            nodePoolName="b",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
            ),
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0830",
                created=datetime.datetime(2026, 12, 2, 8, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="a"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=None,
                    drain=None,
                    pool="a",
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="disagg-0",
                binding=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName="standard",
                    engines=[
                        mrbv1alpha1.Engine(
                            name="prefill",
                            nodePoolName="a",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                        mrbv1alpha1.Engine(
                            name="decode",
                            nodePoolName="b",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="a"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # my-model-0 runs two copies of its engine. At 09:00 one copy's node went,
    # and the pool can't grow to replace it, so that copy's pod is Pending,
    # while the other copy still serves on node-1.
    Case(
        name="ServingUnboundPreempted",
        reason=(
            "A more important replica preempts a serving replica past its placement timeout for the devices the agent "
            "reports it holds, though its pods haven't all bound."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        scaleUpBlocked=True,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="my-model-0-0800",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC)),
                    _serving(at=datetime.datetime(2026, 12, 2, 8, 5, tzinfo=datetime.UTC)),
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 0, 20, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})],
                    )
                ],
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0800",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[
                            mrbv1alpha1.Victim(namespace="ml-team", name="my-model-0", bindingUID="my-model-0-0800")
                        ],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # prod-0 preempted dev-0, which has gone, to take node-2. One of its two
    # copies bound on node-1 and serves, but node-2 has since been taken by a
    # pod the scheduler doesn't place, so the other copy's pod is Pending.
    Case(
        name="ServingPreemptorStopsPreempting",
        reason=(
            "A preemptor that serves past its placement timeout, though its pods haven't all bound, stops preempting, "
            "so its binding drops its victims and holds."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        scaleUpBlocked=True,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=2)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="prod-0-0800",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 8, 2, tzinfo=datetime.UTC)),
                    _serving(at=datetime.datetime(2026, 12, 2, 8, 3, tzinfo=datetime.UTC)),
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 8, 2, 20, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})],
                    )
                ],
            ),
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0800",
                created=datetime.datetime(2026, 12, 2, 8, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0700")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-2", devices={"gpu.nvidia.com": 1})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="CorrectionClockRestarts",
        reason="A replica whose ModelPodsScheduled condition changed after it was placed, as when a pod loses its node, keeps its place for fifteen minutes from the change.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 10, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 16, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 25, tzinfo=datetime.UTC),
            )
        ],
    ),
    # Crossplane hit a fatal error running my-model-0's function at 09:10, so
    # it marked the ModelPodsScheduled condition the function didn't return
    # Unknown, keeping when it last changed.
    Case(
        name="UnknownPodsScheduledKept",
        reason=(
            "A placement whose ModelPodsScheduled condition is Unknown says nothing about its pods, so it doesn't "
            "time out, though the condition last changed longer ago than the placement timeout."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    mrv1alpha1.Condition(
                        type="ModelPodsScheduled",
                        status="Unknown",
                        reason="FatalError",
                        message="A fatal error occurred before the status of this condition could be determined.",
                        lastTransitionTime=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
                    )
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 1})],
                    )
                ],
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="Corrected",
        reason="A replica whose pods haven't all bound for fifteen minutes loses its binding and waits a pass, Unbinding, before another cluster with room gets a new one.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            ),
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 16, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team",
                    name="my-model-0",
                    reason="Unbinding",
                    avoidCluster=fsv1alpha1.AvoidCluster(
                        name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 31, tzinfo=datetime.UTC)
                    ),
                ),
                deadline=datetime.datetime(2026, 12, 2, 9, 31, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="CorrectedNotBack",
        reason="A corrected replica isn't placed again on the cluster it's leaving, though the plan sees room there once it stops charging it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 16, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team",
                    name="my-model-0",
                    reason="InsufficientCapacity",
                    avoidCluster=fsv1alpha1.AvoidCluster(
                        name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 31, tzinfo=datetime.UTC)
                    ),
                ),
                deadline=datetime.datetime(2026, 12, 2, 9, 31, tzinfo=datetime.UTC),
            )
        ],
    ),
    # my-model-0's placement on cluster-a timed out at 09:05, and its old
    # binding has since gone.
    Case(
        name="AvoidsCluster",
        reason=(
            "A replica isn't placed again on a cluster where its placement timed out until the time the scheduler's "
            "status says, though that cluster comes first, and once placed it no longer needs to avoid it."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={
            ("ml-team", "my-model-0"): fsv1alpha1.AvoidCluster(
                name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC)
            )
        },
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="AvoidExpired",
        reason=("Once the time a replica avoids a cluster until has passed, the replica may be placed there again."),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={
            ("ml-team", "my-model-0"): fsv1alpha1.AvoidCluster(
                name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC)
            )
        },
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="AvoidOnlyCluster",
        reason=(
            "A replica that avoids the only cluster with room waits, still avoiding it, until the plan runs again when "
            "it may use it, and the rest of its deployment is placed there."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_141,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={
            ("ml-team", "my-model-0"): fsv1alpha1.AvoidCluster(
                name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC)
            )
        },
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team",
                    name="my-model-0",
                    reason="InsufficientCapacity",
                    avoidCluster=fsv1alpha1.AvoidCluster(
                        name="cluster-a", until=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC)
                    ),
                ),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="default"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="NoCorrectionUnobserved",
        reason="A replica on a pool the agent doesn't report on is never corrected, however long its pods take.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="my-model-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 10, 0, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    # other-0 moved to cluster-a at 09:03, and its function hasn't run
    # since, so its status still describes the cluster it left.
    Case(
        name="StalePodsScheduled",
        reason="What the agent reports about a replica's placement before the one its binding records says nothing of its pods there, so it's charged and its correction clock starts when it was placed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="other-0",
                namespace="ml-team",
                deployment="other",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="other-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="other-0",
                namespace="ml-team",
                uid="other-0-0903",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 18, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    # A replica's engines, placed together.
    # A disaggregated deployment's phases are two engines. Each must fit on
    # its own, but they can share a node.
    Case(
        name="PrefillDecodeShareNode",
        reason="Prefill and decode engines claiming four GPUs each share an observed pool's one node with eight GPUs free.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 8}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="my-model-0", namespace="ml-team", labels={"modelplane.ai/deployment": "my-model"}
                ),
                spec=mrv1alpha1.SpecModel1(
                    engines=[
                        mrv1alpha1.Engine(
                            name="prefill",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                        mrv1alpha1.Engine(
                            name="decode",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                    ]
                ),
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=mrbv1alpha1.Spec(
                    clusterName="cluster-a",
                    priorityClassName=None,
                    engines=[
                        mrbv1alpha1.Engine(
                            name="prefill",
                            nodePoolName="gpu",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                        mrbv1alpha1.Engine(
                            name="decode",
                            nodePoolName="gpu",
                            members=[
                                mrbv1alpha1.Member(
                                    role="Standalone",
                                    deviceRequests=[
                                        mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")
                                    ],
                                )
                            ],
                        ),
                    ],
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="SmallestEngineFirst",
        reason="A replica's engines are placed smallest pod first, so a one-GPU decode takes the node with four GPUs free and the four-GPU prefill declared before it doesn't fit.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="my-model-0", namespace="ml-team", labels={"modelplane.ai/deployment": "my-model"}
                ),
                spec=mrv1alpha1.SpecModel1(
                    engines=[
                        mrv1alpha1.Engine(
                            name="prefill",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                        mrv1alpha1.Engine(
                            name="decode",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        ),
                    ]
                ),
            )
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            )
        ],
    ),
    # prod-0 needs all four GPUs of one node. Preempting v-0 frees node-1's
    # fourth, and d-0 would fit in the three free there.
    Case(
        name="HoldKeepsRoom",
        reason="A preemptor holds the free GPUs on its victim's node as well as the victim's, so a waiting replica can't take them and leave it unable to bind.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="w-0",
                namespace="ml-team",
                deployment="w",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="w-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="w-0",
                namespace="ml-team",
                uid="w-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="w-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ShuffledInputs",
        reason="The plan sorts its inputs, so the cases of HoldKeepsRoom given in another order are planned the same way.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _scheduled_gpu_replica(
                name="w-0",
                namespace="ml-team",
                deployment="w",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="w-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
        ],
        bindings=[
            _binding(
                name="w-0",
                namespace="ml-team",
                uid="w-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="w-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ShuffledPreemptors",
        reason="The plan sorts its inputs, so the replicas and bindings of TwoPreemptorsHoldRoom given in reverse are planned the same way.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="u-0",
                namespace="ml-team",
                deployment="u",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="u-0-0902",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 2, 40, tzinfo=datetime.UTC),
            ),
        ],
        bindings=[
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="u-0", bindingUID="u-0-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="u-0",
                namespace="ml-team",
                uid="u-0-0902",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="u-0", bindingUID="u-0-0902")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="u-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="u-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="HoldKeepsRoomLater",
        reason="A preemptor's hold keeps the room on its victim's node on every pass until its pods bind, so a waiting replica still can't take it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="w-0",
                namespace="ml-team",
                deployment="w",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="w-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="w-0",
                namespace="ml-team",
                uid="w-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="w-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    # v-0 went back to waiting at 09:05:30, and its pod is still terminating on
    # node-1, so the histogram still counts its GPU. It reports on its old
    # placement, which the plan ignores.
    Case(
        name="VictimDoesNotReturn",
        reason="A victim whose drain has ended can't be placed back on the node its pods are leaving, which the preemptor holds though no placed replica reports on it.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="w-0",
                namespace="ml-team",
                deployment="w",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="w-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="w-0",
                namespace="ml-team",
                uid="w-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-gone")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-gone")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="w-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="StockoutPreempts",
        reason="A replica preempts rather than waits for a node its pool can't add, because the agent reports the pool's scale-up blocked.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        scaleUpBlocked=True,
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="UndeclaredClassIgnored",
        reason="A replica preempts on a node whose free devices the agent reports with a DeviceClass the pool's InferenceClass doesn't declare, which the plan ignores.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(
                                freeDevices={"gpu.nvidia.com": 0, "compute-domain.nvidia.com": 1}, nodes=1
                            )
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ClassNotFound",
        reason="A replica naming a ModelPriorityClass that doesn't exist isn't placed, while a placed one keeps its placement.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="batch-0",
                namespace="ml-team",
                deployment="batch",
                priority_class="batch",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="batch-1",
                namespace="ml-team",
                deployment="batch",
                priority_class="batch",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="batch-0",
                namespace="ml-team",
                uid="batch-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="batch-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="batch-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="batch-1", reason="PriorityClassNotFound"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ClassValueOrders",
        reason="The plan orders replicas by their classes' values as it's given them, so a dev replica valued above production takes the only node first.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=50),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ClassChangeKept",
        reason="A placed replica whose deployment switched classes keeps the class its placement records, so its pods keep theirs.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="NamespaceNotSelected",
        reason="The scheduler binds no replica in a namespace it doesn't select, and drains one it placed there before letting its binding go.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=4, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="serving-0",
                namespace="research",
                deployment="serving",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="serving-1",
                namespace="research",
                deployment="serving",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="waiting-0",
                namespace="research",
                deployment="waiting",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="ml-0",
                namespace="ml-team",
                deployment="ml",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="serving-0",
                namespace="research",
                uid="serving-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="serving-1",
                namespace="research",
                uid="serving-1-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="NotSelected", until=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="research",
                name="serving-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="NotSelected", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="research", name="serving-0", reason="NotSelected"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="ml-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="ClusterNotSelected",
        reason="The scheduler places replicas only on the clusters it selects, and drains one placed on a cluster it no longer selects.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels={"region": "eu"},
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
            _cluster(
                name="cluster-b",
                labels={"region": "us"},
                gateway_hostname="cluster-b.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="my-model-1",
                namespace="ml-team",
                deployment="my-model",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={"region": "us"},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-1",
                binding=_gpu_spec(
                    cluster="cluster-b", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="SchedulerSelectsUS",
        reason="Of two schedulers with disjoint selectors, the one selecting us-team and the us clusters binds only us-team's replica, onto cluster-us.",
        clusters=[
            _cluster(
                name="cluster-eu",
                labels={"region": "eu"},
                gateway_hostname="cluster-eu.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
            _cluster(
                name="cluster-us",
                labels={"region": "us"},
                gateway_hostname="cluster-us.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
        ],
        replicas=[
            _gpu_replica(
                name="eu-0",
                namespace="eu-team",
                deployment="eu",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="eu-1",
                namespace="eu-team",
                deployment="eu",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="us-0",
                namespace="us-team",
                deployment="us",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={"region": "us"},
            namespaces={"us-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="us-team",
                name="us-0",
                binding=_gpu_spec(
                    cluster="cluster-us", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="SchedulerSelectsEU",
        reason="Of two schedulers with disjoint selectors, the one selecting eu-team and the eu clusters binds only eu-team's replicas, and the second waits for cluster-eu.",
        clusters=[
            _cluster(
                name="cluster-eu",
                labels={"region": "eu"},
                gateway_hostname="cluster-eu.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
            _cluster(
                name="cluster-us",
                labels={"region": "us"},
                gateway_hostname="cluster-us.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=None,
            ),
        ],
        replicas=[
            _gpu_replica(
                name="eu-0",
                namespace="eu-team",
                deployment="eu",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="eu-1",
                namespace="eu-team",
                deployment="eu",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="us-0",
                namespace="us-team",
                deployment="us",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={"region": "eu"},
            namespaces={"eu-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="eu-team",
                name="eu-0",
                binding=_gpu_spec(
                    cluster="cluster-eu", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="eu-team",
                name="eu-1",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="eu-team", name="eu-1", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="UnsuitableDrainEnds",
        reason="A replica draining from a cluster that no longer suits it loses its binding when its drain ends, and waits a pass, Unbinding, before another cluster gets a new one.",
        clusters=[
            _cluster(
                name="cluster-a",
                labels=None,
                gateway_hostname="cluster-a.clusters.example.com",
                ready=True,
                cache_storage=False,
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
                taints=[icv1alpha1.Taint(key="modelplane.ai/decommission", effect="NoExecute")],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="Unbinding"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="SuitableAgain",
        reason="A replica draining from a cluster that suits it again, because its taint went, stops draining and keeps its placement.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            )
        ],
        bindings=[
            _binding(
                name="my-model-0",
                namespace="ml-team",
                uid="my-model-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class=None,
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class=None, preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="UnreportedPlacement",
        reason="What the agent reports about a replica with no bindingUID in its status is about no placement, so the replica is charged and its placement times out as if unreported.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="other-0",
                namespace="ml-team",
                deployment="other",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid=None,
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=3,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="other-0",
                namespace="ml-team",
                uid="other-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="other-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(
                    namespace="ml-team", name="my-model-0", reason="InsufficientCapacity"
                ),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="HoldLeavesRest",
        reason="A preemptor holds only what it needs on its victim's node, beyond the victim's GPUs, so a waiting replica takes the GPU left over.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 6}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="v-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=7,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 7})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # cluster-a has two nodes of two GPUs. dev-0 has one of node-1's, and
    # o-0 one of node-2's. prod-0 needs two GPUs on one node, so preempts
    # dev-0. cluster-b has one node with one GPU free.
    Case(
        name="VictimLeavesSpread",
        reason="A deployment's replica that a preemption takes as its victim no longer counts toward the deployment's spread, so the deployment's next replica goes to the victim's cluster, the first by name, rather than the other.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=2)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=2, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="o-0",
                namespace="ml-team",
                deployment="o",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="o-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="o-0",
                namespace="ml-team",
                uid="o-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="o-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # VictimLeavesSpread's next pass, now that prod-0's binding exists.
    Case(
        name="DrainingLeavesSpread",
        reason="A draining replica doesn't count toward its deployment's spread, so the deployment's next replica goes to the draining replica's cluster, the first by name, rather than the other.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=2,
                        observedNodes=2,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=2)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=2, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 1}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="o-0",
                namespace="ml-team",
                deployment="o",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="o-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="prod-0-0905",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 5, 2, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="dev-2",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="o-0",
                namespace="ml-team",
                uid="o-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0905",
                created=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 21, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="o-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-2",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 5, tzinfo=datetime.UTC),
            ),
        ],
    ),
    # prod-0 preempted v-0 on node-1, an eight-GPU node, holding six GPUs
    # for its two copies of three. One copy has bound on node-1, beside
    # v-0's two GPUs and o-0's one, and the other waits for v-0 to go, so one
    # GPU is spare.
    Case(
        name="HoldLessOwnPods",
        reason="A preemptor's hold keeps only what its pods still need beyond those of its own that have bound on the node, so a waiting replica takes the GPU left over.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 4, 45, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=8, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="v-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="o-0",
                namespace="ml-team",
                deployment="o",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="o-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 25, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                tolerations=None,
                copies=2,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[mrv1alpha1.Device(name="gpu", count=3, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 32, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 4, 40, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 3})],
                    )
                ],
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="o-0",
                namespace="ml-team",
                uid="o-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 6})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 6})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="o-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="PreemptorFitsElsewhere",
        reason="A preemptor whose pod now fits on a node that freed up will bind there, so the plan charges it there rather than keep its hold, and a waiting replica can't take that node.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=3,
                        observedNodes=3,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 3}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1),
                            icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1),
                        ],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="w-0",
                namespace="ml-team",
                deployment="w",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="w-0-0900",
                pool="gpu",
                node="node-2",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="d-0",
                namespace="ml-team",
                deployment="d",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 2, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="w-0",
                namespace="ml-team",
                uid="w-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="v-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="w-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="d-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="d-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
        ],
    ),
    # prod-0 can't bind until v-0 drains, which takes longer than the
    # scheduler's placement timeout.
    Case(
        name="PreemptorWaitsForDrain",
        reason="A replica that preempts starts its placement timeout when its victims' drain ends, so a timeout shorter than the drain doesn't expire before its pods could bind.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(seconds=60),
            drain=datetime.timedelta(seconds=120),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-0901")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # v-0 finished draining at 09:07 and is gone. Its pods are still
    # terminating, so prod-0's pods are still Pending at 09:07:30.
    Case(
        name="TimeoutStartsAfterDrain",
        reason="A preemptor whose placement is older than the timeout stays placed while its timeout, which started when its victims' drain ended, hasn't passed.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="prod-0-0905",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 5, 10, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0905",
                created=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-gone")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(seconds=60),
            drain=datetime.timedelta(seconds=120),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 7, 30, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="v-0", bindingUID="v-0-gone")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 8, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="NeverPreempts",
        reason="A replica whose class's preemptionPolicy is Never waits rather than preempt the lower-priority replica using the room it needs.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000, preemptionPolicy="Never"),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="NeverQueuesFirst",
        reason="A replica whose class's preemptionPolicy is Never still takes free room ahead of an older, lower-priority replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000, preemptionPolicy="Never"),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    Case(
        name="DeletingNotPlaced",
        reason="A waiting replica being deleted isn't placed, and loses its binding, leaving the room to the next replica.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="prod-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "prod"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                    deletionTimestamp=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    priorityClassName="production",
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="DeletingDoesNotPreempt",
        reason="A waiting replica being deleted doesn't preempt the lower-priority replica using the room it needs.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="v-0",
                namespace="ml-team",
                deployment="v",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="v-0-0901",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            mrv1alpha1.ModelReplica(
                metadata=metav1.ObjectMeta(
                    name="prod-0",
                    namespace="ml-team",
                    labels={"modelplane.ai/deployment": "prod"},
                    creationTimestamp=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                    deletionTimestamp=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC),
                ),
                spec=mrv1alpha1.SpecModel1(
                    priorityClassName="production",
                    engines=[
                        mrv1alpha1.Engine(
                            name="main",
                            copies=1,
                            members=[
                                _member(
                                    role="Standalone",
                                    worker_nodes=None,
                                    devices=[
                                        mrv1alpha1.Device(
                                            name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel=_MEM_20)]
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                ),
            ),
        ],
        bindings=[
            _binding(
                name="v-0",
                namespace="ml-team",
                uid="v-0-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="v-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            )
        ],
    ),
    Case(
        name="SelectorDoesNotCompile",
        reason="A waiting replica whose nodeSelector doesn't compile waits with reason ReplicaInvalid.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _replica(
                name="bad-0",
                namespace="ml-team",
                deployment="bad",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(
                                name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel="device.driver ==")]
                            )
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="bad-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="bad-0", reason="ReplicaInvalid"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="PlacedBadSelectorKept",
        reason="A placed replica whose nodeSelector no longer compiles stays on the pool its binding pins it to while the pool exists, rather than draining, and times out like any other.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _replica(
                name="bad-0",
                namespace="ml-team",
                deployment="bad",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=1,
                members=[
                    _member(
                        role="Standalone",
                        worker_nodes=None,
                        devices=[
                            mrv1alpha1.Device(
                                name="gpu", count=4, selectors=[mrv1alpha1.Selector(cel="device.driver ==")]
                            )
                        ],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="bad-0",
                namespace="ml-team",
                uid="bad-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="bad-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 15, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="BadSelectorPoolGone",
        reason="A placed replica whose nodeSelector no longer compiles drains when the pool its binding pins it to is gone, since a missing pool suits nothing.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="bad-0",
                namespace="ml-team",
                deployment="bad",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector="device.driver ==",
            ),
        ],
        bindings=[
            _binding(
                name="bad-0",
                namespace="ml-team",
                uid="bad-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="old-gpu"),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="bad-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="old-gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="bad-0", reason="ClusterUnsuitable"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="BadSelectorPoolDrained",
        reason="A placed replica whose nodeSelector no longer compiles, once it has drained from a pool that's gone, waits because it can run nowhere.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _gpu_replica(
                name="bad-0",
                namespace="ml-team",
                deployment="bad",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector="device.driver ==",
            ),
        ],
        bindings=[
            _binding(
                name="bad-0",
                namespace="ml-team",
                uid="bad-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="ClusterUnsuitable", until=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC)
                    ),
                    pool="old-gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="bad-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="bad-0", reason="ReplicaInvalid"),
                deadline=None,
            )
        ],
    ),
    Case(
        name="HoldTooLarge",
        reason="A preemption that would hold 65 nodes in one pool, one more than its binding can record, doesn't happen, so the preemptor waits and its victim keeps running.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=65,
                        observedNodes=65,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=65)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                tolerations=None,
                copies=5,
                members=[
                    _member(
                        role="Worker",
                        worker_nodes=13,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid="low-0-0900",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC))
                ],
                pools=[
                    mrv1alpha1.Pool(
                        name="gpu",
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                        nodes=[mrv1alpha1.Node(name=f"node-{i:03}", devices={"gpu.nvidia.com": 1}) for i in range(65)],
                    )
                ],
            ),
            _replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                tolerations=None,
                copies=5,
                members=[
                    _member(
                        role="Worker",
                        worker_nodes=13,
                        devices=[mrv1alpha1.Device(name="gpu", count=1, selectors=[mrv1alpha1.Selector(cel=_MEM_20)])],
                    )
                ],
                binding_uid=None,
                conditions=None,
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=None,
                    pool="gpu",
                    members=[
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        )
                    ],
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=None,
                    pool="gpu",
                    members=[
                        mrbv1alpha1.Member(
                            role="Worker",
                            deviceRequests=[mrbv1alpha1.DeviceRequest(name="gpu", deviceClassName="gpu.nvidia.com")],
                        )
                    ],
                ),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # cluster-a is gone. cluster-b has room for one replica.
    Case(
        name="LeavingKeepsRoom",
        reason="A replica that loses its binding waits a pass, but keeps the room it would take from a lower-priority replica.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Unbinding"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Queued"),
                deadline=None,
            ),
        ],
    ),
    # cluster-a is gone, and dev-0 fills cluster-b.
    Case(
        name="LeavingDoesNotPreempt",
        reason="A replica that still has a binding doesn't preempt, because a preemptor needs a binding of its own.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # mid-0 preempted dev-0 at 09:04:30 and holds node-1 for its pod, which
    # needs all four GPUs. prod-0 needs two.
    Case(
        name="PreemptorPreempted",
        reason=(
            "The pass that preempts a preemptor leaves its binding as it is, so it still preempts, and the replica it "
            "preempted keeps draining."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="mid-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="mid-0", bindingUID="mid-0-090430")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 20, 30, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="dev-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            ),
        ],
    ),
    Case(
        name="PreemptedPreemptorReleases",
        reason=(
            "The pass after a preemptor is preempted in turn drains it, so it stops preempting, and the replica it "
            "preempted stops draining and keeps its placement."
        ),
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="mid-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="prod-0-0905",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 5, 2, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0905",
                created=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="mid-0", bindingUID="mid-0-090430")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="mid-0", bindingUID="mid-0-090430")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 2})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 21, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="mid-0", reason="Preempted"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # cluster-a is gone, and dev-0 fills cluster-b. Nothing reports on dev-0,
    # so preempting it frees no named node, and prod-1 records no room.
    Case(
        name="SiblingStillPreempts",
        reason="A replica that can't preempt because it still has a binding doesn't stop the rest of its deployment preempting.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="prod-1",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
            ),
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="prod-1",
                binding=_gpu_spec(
                    cluster="cluster-b",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=None,
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-1", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # prod-0 preempted dev-0 at 09:04:30, holding no room because the agent
    # doesn't report on the pool. Its pods have since bound.
    Case(
        name="PoollessPreemptorBound",
        reason="A replica preempted by a preemptor whose binding records no room keeps its placement once that preemptor's pods bind.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
            ),
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="prod-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=True, at=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=None,
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # prod-0 preempted dev-0 at 09:03:30, holding no room, and dev-0 has since
    # gone. With a one minute timeout from its placement, prod-0 would have
    # timed out at 09:04:35.
    Case(
        name="PoollessPreemptorTimeout",
        reason="A preemptor whose binding records no room keeps a preemptor's timeout once it's older than the drain period.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 4}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _reported_gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 3, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="prod-0-090330",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 3, 35, tzinfo=datetime.UTC))
                ],
                pools=None,
            )
        ],
        bindings=[
            _binding(
                name="prod-0",
                namespace="ml-team",
                uid="prod-0-090330",
                created=datetime.datetime(2026, 12, 2, 9, 3, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-gone")],
                        holds=None,
                    ),
                    drain=None,
                    pool="gpu",
                ),
            )
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(seconds=60),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-gone")],
                        holds=None,
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="BindingTerminating",
        reason="A replica whose binding is being deleted waits, Unbinding, until it's gone, though a cluster has room.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="default", nodes=2, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="141Gi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="my-model-0",
                namespace="ml-team",
                deployment="my-model",
                priority_class=None,
                created=None,
                gpus=1,
                selector=_MEM_141,
            )
        ],
        bindings=[],
        deleting={("ml-team", "my-model-0"): datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC)},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="my-model-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="my-model-0", reason="Unbinding"),
                deadline=datetime.datetime(2026, 12, 2, 9, 19, 50, tzinfo=datetime.UTC),
            )
        ],
    ),
    Case(
        name="TooManyVictims",
        reason="A preempting replica passes over a cluster where it would need more victims than its binding can record, and preempts on another.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 0}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            ),
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="mid-0",
                namespace="ml-team",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="mid-0-0900",
                pool="gpu",
                node="node-a",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-0",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-0-0900",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _scheduled_gpu_replica(
                name="low-1",
                namespace="ml-team",
                deployment="low",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="low-1-0901",
                pool="gpu",
                node="node-b",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 1, 40, tzinfo=datetime.UTC),
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=None,
                gpus=4,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="mid-0",
                namespace="ml-team",
                uid="mid-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-0",
                namespace="ml-team",
                uid="low-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
            _binding(
                name="low-1",
                namespace="ml-team",
                uid="low-1-0901",
                created=datetime.datetime(2026, 12, 2, 9, 1, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=1, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="production",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="mid-0", bindingUID="mid-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-a", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Preempting"),
                deadline=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="standard", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="low-1",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    Case(
        name="TerminatingDoesNotPreempt",
        reason="A replica whose binding is being deleted doesn't preempt, because a preemptor needs a binding of its own.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
            )
        ],
        deleting={("ml-team", "prod-0"): datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC)},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="InsufficientCapacity"),
                deadline=datetime.datetime(2026, 12, 2, 9, 19, 50, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # PreemptorPreempted, but research has left the scheduler's
    # namespaceSelector, so mid-0 drains, NotSelected, rather than preempted.
    Case(
        name="DrainingPreemptorHoldsNothing",
        reason="A preemptor that drains holds no room any more, so a waiting replica can take what it held.",
        clusters=[
            _ready_cluster(
                name="cluster-a",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu",
                        nodes=1,
                        observedNodes=1,
                        lastAllocationTime=datetime.datetime(2026, 12, 2, 9, 0, 30, tzinfo=datetime.UTC),
                        nodesByFreeDevices=[icv1alpha1.NodesByFreeDevice(freeDevices={"gpu.nvidia.com": 2}, nodes=1)],
                        devices=[_gpu_device(name="gpu", claim="DRA", count=4, memory="23034Mi")],
                    )
                ],
            )
        ],
        replicas=[
            _scheduled_gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
                binding_uid="dev-0-0900",
                pool="gpu",
                node="node-1",
                allocated_at=datetime.datetime(2026, 12, 2, 9, 0, 20, tzinfo=datetime.UTC),
                scheduled_at=datetime.datetime(2026, 12, 2, 9, 0, 40, tzinfo=datetime.UTC),
            ),
            _reported_gpu_replica(
                name="mid-0",
                namespace="research",
                deployment="mid",
                priority_class="standard",
                created=datetime.datetime(2026, 12, 2, 9, 4, tzinfo=datetime.UTC),
                gpus=4,
                selector=_MEM_20,
                binding_uid="mid-0-090430",
                conditions=[
                    _pods_scheduled(scheduled=False, at=datetime.datetime(2026, 12, 2, 9, 4, 35, tzinfo=datetime.UTC))
                ],
                pools=None,
            ),
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 4, 50, tzinfo=datetime.UTC),
                gpus=2,
                selector=_MEM_20,
            ),
        ],
        bindings=[
            _binding(
                name="dev-0",
                namespace="ml-team",
                uid="dev-0-0900",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="dev",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="Preempted", until=datetime.datetime(2026, 12, 2, 9, 5, 30, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
            ),
            _binding(
                name="mid-0",
                namespace="research",
                uid="mid-0-090430",
                created=datetime.datetime(2026, 12, 2, 9, 4, 30, tzinfo=datetime.UTC),
                spec=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=mrbv1alpha1.Preemption(
                        victims=[mrbv1alpha1.Victim(namespace="ml-team", name="dev-0", bindingUID="dev-0-0900")],
                        holds=[
                            mrbv1alpha1.Hold(
                                pool="gpu", nodes=[mrbv1alpha1.Node(name="node-1", devices={"gpu.nvidia.com": 4})]
                            )
                        ],
                    ),
                    drain=None,
                    pool="gpu",
                ),
            ),
        ],
        deleting={},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=_gpu_spec(
                    cluster="cluster-a", priority_class="production", preemption=None, drain=None, pool="gpu"
                ),
                unsettled=None,
                deadline=datetime.datetime(2026, 12, 2, 9, 20, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="research",
                name="mid-0",
                binding=_gpu_spec(
                    cluster="cluster-a",
                    priority_class="standard",
                    preemption=None,
                    drain=mrbv1alpha1.Drain(
                        reason="NotSelected", until=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC)
                    ),
                    pool="gpu",
                ),
                unsettled=fsv1alpha1.UnsettledItem(namespace="research", name="mid-0", reason="NotSelected"),
                deadline=datetime.datetime(2026, 12, 2, 9, 6, tzinfo=datetime.UTC),
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-a", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
    # prod-0's binding began being deleted at 08:45, and hasn't gone.
    Case(
        name="BindingStuck",
        reason="A replica whose binding has taken longer to delete than a placement has to bind keeps no room, so a lower-priority replica takes it.",
        clusters=[
            _ready_cluster(
                name="cluster-b",
                pools=[
                    icv1alpha1.SchedulablePool(
                        name="gpu", nodes=1, devices=[_gpu_device(name="gpu", claim="DRA", count=1, memory="23034Mi")]
                    )
                ],
            )
        ],
        replicas=[
            _gpu_replica(
                name="prod-0",
                namespace="ml-team",
                deployment="prod",
                priority_class="production",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
            _gpu_replica(
                name="dev-0",
                namespace="ml-team",
                deployment="dev",
                priority_class="dev",
                created=datetime.datetime(2026, 12, 2, 9, 0, tzinfo=datetime.UTC),
                gpus=1,
                selector=_MEM_20,
            ),
        ],
        bindings=[],
        deleting={("ml-team", "prod-0"): datetime.datetime(2026, 12, 2, 8, 45, tzinfo=datetime.UTC)},
        avoid={},
        classes={
            "production": mpcv1alpha1.Spec(value=1000),
            "standard": mpcv1alpha1.Spec(value=500),
            "dev": mpcv1alpha1.Spec(value=100),
        },
        policy=scheduling.Policy(
            cluster_labels={},
            namespaces={"ml-team"},
            timeout=datetime.timedelta(minutes=15),
            drain=datetime.timedelta(seconds=60),
            limits=scheduling.Limits(victims=64, hold_nodes=64),
        ),
        now=datetime.datetime(2026, 12, 2, 9, 5, tzinfo=datetime.UTC),
        want=[
            scheduling.Decision(
                namespace="ml-team",
                name="prod-0",
                binding=None,
                unsettled=fsv1alpha1.UnsettledItem(namespace="ml-team", name="prod-0", reason="Unbinding"),
                deadline=None,
            ),
            scheduling.Decision(
                namespace="ml-team",
                name="dev-0",
                binding=_gpu_spec(cluster="cluster-b", priority_class="dev", preemption=None, drain=None, pool="gpu"),
                unsettled=None,
                deadline=None,
            ),
        ],
    ),
]


@pytest.mark.parametrize("case", PLAN_CASES, ids=lambda case: case.name)
def test_plan(case: Case) -> None:
    """plan() decides each replica's binding, in plan order."""
    got = scheduling.plan(
        case.clusters,
        case.replicas,
        scheduling.Composed(bindings=case.bindings, deleting=case.deleting, avoid=case.avoid),
        case.classes,
        case.policy,
        case.now,
    )
    assert got == case.want, case.reason


@pytest.mark.parametrize("case", PLAN_CASES, ids=lambda case: case.name)
def test_partial_writes(case: Case) -> None:  # noqa: MPT103  # Checks a property of every PLAN_CASES input.
    """Whatever subset of a pass's writes lands, the next pass drains and deletes only victims a preemptor names.

    Crossplane applies a pass's bindings one at a time, in no set order, stops
    at the first error that isn't Invalid, and writes the scheduler's status
    last. This runs a pass on a plan case's inputs, then the next pass five
    seconds later on every state that a subset of the first pass's writes can
    leave: each binding it creates, updates or deletes, and its status.

    No such state has a victim start draining unless its preemptor's binding,
    naming it, landed too. A state can have a victim still draining for a
    preemptor that has stopped naming it, as when the preemptor's pods bind,
    and the next pass must release such a victim rather than leave it
    draining, or delete its binding when the drain ends.
    """
    first = scheduling.plan(
        case.clusters,
        case.replicas,
        scheduling.Composed(bindings=case.bindings, deleting=case.deleting, avoid=case.avoid),
        case.classes,
        case.policy,
        case.now,
    )
    observed = {(metadata.namespace(b.metadata), metadata.name(b.metadata)): b for b in case.bindings}
    decided = {(d.namespace, d.name): d.binding for d in first}
    writes = [
        key
        for key in sorted(observed.keys() | decided.keys())
        if decided.get(key) != (observed[key].spec if key in observed else None)
    ]
    avoid = {
        (d.namespace, d.name): d.unsettled.avoidCluster
        for d in first
        if d.unsettled is not None and d.unsettled.avoidCluster is not None
    }

    # Each problem is what's wrong, which writes landed, whether the status
    # landed, and the replicas it's wrong about.
    problems = []
    unnamed = _victims_unnamed(decisions=first, uids=_uids(bindings=observed))
    if unnamed:
        problems.append(("first pass drains unnamed victims", [], False, unnamed))
    subsets = [list(c) for n in range(len(writes) + 1) for c in itertools.combinations(writes, n)]
    for landed, status in itertools.product(subsets, [False, True]):
        bindings = {key: b for key, b in observed.items() if key not in landed}
        deleting = dict(case.deleting)
        for key in landed:
            spec = decided.get(key)
            old = observed[key].metadata if key in observed else None
            if spec is None:
                deleting[key] = case.now
                continue
            bindings[key] = mrbv1alpha1.ModelReplicaBinding(
                metadata=metav1.ObjectMeta(
                    name=key[1],
                    namespace=key[0],
                    uid=old.uid if old is not None else f"{key[1]}-new",
                    creationTimestamp=old.creationTimestamp if old is not None else case.now,
                ),
                spec=spec,
            )
        second = scheduling.plan(
            case.clusters,
            case.replicas,
            scheduling.Composed(
                bindings=list(bindings.values()), deleting=deleting, avoid=avoid if status else case.avoid
            ),
            case.classes,
            case.policy,
            case.now + datetime.timedelta(seconds=5),
        )
        uids = _uids(bindings=bindings)
        found = [
            ("drains start unnamed", _drains_started_unnamed(before=observed, after=bindings, uids=uids)),
            ("next pass drains unnamed victims", _victims_unnamed(decisions=second, uids=uids)),
            ("next pass deletes unnamed victims", _victims_deleted(decisions=second, bindings=bindings, uids=uids)),
        ]
        problems += [(what, landed, status, keys) for what, keys in found if keys]
    assert problems == [], case.reason


def _uids(*, bindings: dict[tuple[str, str], mrbv1alpha1.ModelReplicaBinding]) -> dict[tuple[str, str], str]:
    """The UID of each binding, by its replica's namespace and name."""
    return {key: b.metadata.uid for key, b in bindings.items() if b.metadata is not None and b.metadata.uid}


def _drains_started_unnamed(
    *,
    before: dict[tuple[str, str], mrbv1alpha1.ModelReplicaBinding],
    after: dict[tuple[str, str], mrbv1alpha1.ModelReplicaBinding],
    uids: dict[tuple[str, str], str],
) -> list[tuple[str, str]]:
    """The replicas whose bindings began draining as preempted between before and after, though none after names them."""
    named = {v.bindingUID for b in after.values() if b.spec.preemption for v in b.spec.preemption.victims}
    return [
        key
        for key, b in after.items()
        if b.spec.drain is not None
        and b.spec.drain.reason == "Preempted"
        and (key not in before or before[key].spec.drain is None)
        and uids.get(key) not in named
    ]


def _victims_unnamed(
    *, decisions: list[scheduling.Decision], uids: dict[tuple[str, str], str]
) -> list[tuple[str, str]]:
    """The replicas the decisions drain as preempted, though no binding they decide on preempts them.

    uids are the UIDs of the bindings the decisions were made from.
    """
    named = {
        v.bindingUID for d in decisions if d.binding and d.binding.preemption for v in d.binding.preemption.victims
    }
    return [
        (d.namespace, d.name)
        for d in decisions
        if d.binding is not None
        and d.binding.drain is not None
        and d.binding.drain.reason == "Preempted"
        and uids.get((d.namespace, d.name)) not in named
    ]


def _victims_deleted(
    *,
    decisions: list[scheduling.Decision],
    bindings: dict[tuple[str, str], mrbv1alpha1.ModelReplicaBinding],
    uids: dict[tuple[str, str], str],
) -> list[tuple[str, str]]:
    """The replicas whose bindings drain as preempted, which the decisions delete though no preemptor they keep names them."""
    named = {
        v.bindingUID for d in decisions if d.binding and d.binding.preemption for v in d.binding.preemption.victims
    }
    decided = {(d.namespace, d.name): d.binding for d in decisions}
    return [
        key
        for key, b in bindings.items()
        if b.spec.drain is not None
        and b.spec.drain.reason == "Preempted"
        and decided.get(key) is None
        and uids.get(key) not in named
    ]
