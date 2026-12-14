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

"""The node-local disk components: a CSI driver and its StorageClass.

Engines use local disk to offload KV cache. A pool gets it when its
InferenceClass sets provisioning localDisk, and a ModelDeployment mounts a
generic ephemeral volume of the modelplane-local StorageClass. See
design/kv-cache-offload.md.
"""

from function.stacks.components import Chart, Component, Manifests

STORAGE_CLASS = "modelplane-local"

_KEY = "local-csi-driver"
_NAMESPACE_KEY = "local-csi-driver-namespace"
_NAMESPACE = "local-csi-driver"
_PROVISIONER = "localdisk.csi.acstor.io"
_LABEL_POOL = "modelplane.ai/pool"
# The disk models a GCE Local SSD reports, numbered by its position on the
# node. The largest GPU machine types (A3 Ultra, A4) have 32. GCE persistent
# disks report nvme_card-pd, so the boot disk stays out.
_GCE_LOCAL_SSD_MODELS = [f"nvme_card{i}" for i in range(32)]


def components(pools: list[str]) -> list[Component]:
    """The components that give the named pools local disk volumes.

    The driver's node DaemonSet runs only on those pools. It stripes the
    node's raw NVMe disks into one volume group and publishes each node's
    free capacity. Disk pools are fixed-size, so the cluster autoscaler never
    has to simulate a node's disk.
    """
    # The node DaemonSet runs at system-node-critical priority. GKE admits
    # such pods only in a namespace whose ResourceQuota permits that priority
    # class, and refuses them with FailedCreate until the quota exists. The
    # namespace and quota come first, so the DaemonSet's first pods are
    # admitted.
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _NAMESPACE}}
    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "allow-critical-pods", "namespace": _NAMESPACE},
        "spec": {
            "hard": {"pods": "1000"},
            "scopeSelector": {
                "matchExpressions": [
                    {
                        "operator": "In",
                        "scopeName": "PriorityClass",
                        "values": ["system-node-critical", "system-cluster-critical"],
                    },
                ],
            },
        },
    }
    driver = Chart(
        key=_KEY,
        release="mp-local-csi-driver",
        namespace=_NAMESPACE,
        chart="local-csi-driver",
        repository="oci://localcsidriver.azurecr.io/acstor/charts",
        version="0.4.4",
        depends_on=[_NAMESPACE_KEY],
        values={
            # The driver's built-in filter matches the EC2 and Azure NVMe disk
            # models, but not GCE's.
            "diskSelection": {"addonModels": _GCE_LOCAL_SSD_MODELS},
            "daemonset": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {"matchExpressions": [{"key": _LABEL_POOL, "operator": "In", "values": sorted(pools)}]},
                        ],
                    },
                },
            },
        },
    )
    storage_class = {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "StorageClass",
        "metadata": {"name": STORAGE_CLASS},
        "provisioner": _PROVISIONER,
        "reclaimPolicy": "Delete",
        "volumeBindingMode": "WaitForFirstConsumer",
        "allowVolumeExpansion": True,
    }
    return [
        Manifests(key=_NAMESPACE_KEY, manifests=[namespace, quota]),
        driver,
        Manifests(key="local-disk", manifests=[storage_class]),
    ]
