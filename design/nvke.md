# NVKE-provisioned inference clusters

**Status:** Draft
**Date:** December 2026
**Author:** Christopher Haar

## Summary

Modelplane provisions inference clusters on managed Kubernetes services. An
`InferenceCluster` with `source: EKS` becomes a control plane Amazon operates
and node groups Amazon boots. Raw infrastructure has no such service to call:
plain EC2 instances, Vultr bare metal, and on-prem GPU hosts need something to
install Kubernetes on them before Modelplane can schedule models there.

[NVKE](https://github.com/dsx-ai-factory/nvke), NVIDIA's Kubernetes cluster
engine, fills that role. Its controller runs on a management cluster, boots
machines through [Cluster API](https://cluster-api.sigs.k8s.io/)
infrastructure providers, attests each node with
[SPIRE](https://spiffe.io/docs/latest/spire-about/), and runs kubeadm against
it. A REST API exposes clusters and node pools, and provider-nvke wraps that
API as Crossplane managed resources.

This design adds `NVKE` as a cluster source:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: aws-inference
spec:
  cluster:
    source: NVKE
    nvke:
      credentials: {type: ClusterProviderConfig, name: aws-eu-central-1}
      kubernetesVersion: "1.37.2"
      release: nvkr-1.37.2          # NVKE release; specifies the node image
      controlPlaneVIP: 10.0.0.100
      infraProvider: ClusterAPI     # or NICo, NVKE's native hardware path
      clusterAPI:
        cluster:                    # Cluster API manifest, passed through
          apiVersion: infrastructure.cluster.x-k8s.io/v1beta2
          kind: AWSCluster
          spec:
            region: eu-central-1
            network:
              vpc: {id: vpc-0def456}  # the management cluster's VPC
            controlPlaneLoadBalancer:
              loadBalancerType: disabled  # NVKE serves the API at the VIP
            controlPlaneEndpoint: {host: 10.0.0.100, port: 6443}
        controlPlane:
          count: 3
          machineTemplate:
            apiVersion: infrastructure.cluster.x-k8s.io/v1beta2
            kind: AWSMachineTemplate
            spec:
              template:
                spec: {instanceType: m7i.2xlarge, ami: {id: ami-0abc123}}
  stack: Dynamo
  nodePools:
  - {name: h100, className: nvke-aws-p5, nodeCount: 2}
```

The `InferenceClass` describes one node and contains its Cluster API machine
template. The `InferenceCluster` describes the cluster: credentials, version,
release, and control plane. Modelplane passes the embedded Cluster API
manifests through to provider-nvke without interpreting them, so the same API
drives EC2 through [CAPA](https://cluster-api-aws.sigs.k8s.io/) for teams
that don't want a managed control plane, bare metal through NVKE's
pre-provisioned-host provider where none exists, and any other Cluster API
infrastructure provider the management plane installs. With
`infraProvider: NICo`, site and instance-type IDs replace the manifests and
NVKE provisions from its native NICo hardware sites.

## Background

**How NVKE provisions a node.** A management cluster runs the NVKE API, its
controller, a SPIRE server, and Cluster API. The controller itself runs
`kubeadm init` and `join`. For each
node it renders the caller's machine template, writes a bootstrap Secret of
cloud-init user data, and creates a generic Cluster API `Machine`. The
infrastructure provider boots the machine with that user data, an `nvke-agent`
on the node connects back to the management cluster over SPIFFE mTLS, and the
controller joins the node to the cluster. Nodes need a route to the
management cluster, which on EC2 means sharing its VPC.

**The Crossplane pieces around NVKE.** provider-nvke and configuration-nvke
connect NVKE to Crossplane, and Modelplane includes neither. provider-nvke is
a Crossplane provider for the NVKE REST API: `Cluster` and `NodePool` managed
resources,
and a `ClusterProviderConfig` that holds the API endpoint and credentials.
configuration-nvke is a Crossplane configuration whose `ManagementPlane` XR
installs an NVKE management cluster (the API, the controller, SPIRE, and
Cluster API with its infrastructure providers) and emits the
`ClusterProviderConfig` for it. Modelplane sits on top. It composes
provider-nvke resources and never talks to the NVKE API or the management
cluster directly. This design assumes a `ManagementPlane` already runs.

**The provider blocks.** NVKE's cluster and node-pool APIs take exactly one
provider block per resource. The `nico` block is NVKE's native path. It
provisions from a NICo site's hardware inventory, with org, site, and VPC
IDs on the cluster and an instance type and fabric partition per node pool.
The infrastructure-provider-agnostic
[`infra` block](https://github.com/dsx-ai-factory/nvke/blob/311ece44506be3e38da87596a956dd5f239986eb/controller/api/openapi.yaml)
takes Cluster API manifests instead:

- Cluster: `cluster`, an arbitrary Cluster API infrastructure cluster
  manifest, applied as-is.
- Control plane and node pool: `machineTemplate`, an arbitrary Cluster API
  machine template rendered per node, plus `bootstrapFiles` (cloud-init
  `write_files`) and `preKubeadmCommands` (cloud-init `runcmd`).

NVKE's own [CAPD example](https://github.com/dsx-ai-factory/nvke/blob/311ece44506be3e38da87596a956dd5f239986eb/cli/examples/capd-cluster.yaml)
drives a Docker-backed cluster through this block. CAPA and other providers
take the same fields.

**What NVKE decides for the caller.** Three NVKE behaviors constrain the API:

- The cluster endpoint is NVKE's `controlPlaneVIP`, or the first
  control-plane node's IP when unset. The controller ignores the
  infrastructure provider's endpoint, such as the load balancer CAPA creates,
  and refuses to replace a control-plane node without a VIP.
- A release specifies the machine image and the cloud-init template the
  controller renders per node. Images must satisfy NVKE's
  [image contract](https://github.com/dsx-ai-factory/nvke/blob/311ece44506be3e38da87596a956dd5f239986eb/os-image/SPEC.md),
  which pre-installs nvke-agent, spire-agent, and the network stack.
- The SPIRE attestation method (`tpm`, `joinToken`, or `dsxImds`) is a
  controller-wide setting. One management plane attests every node the same
  way, so TPM-less cloud instances need a `joinToken` management plane.

## Goals

- Provision clusters and node pools through NVKE from the same
  `InferenceCluster` and `InferenceClass` API that drives the managed clouds.
- Pass Cluster API manifests through unmodified, so a new infrastructure
  provider needs no Modelplane release.
- Keep the existing split: the class describes one node, the cluster
  describes where and how many.

The design leaves out:

- Composing the management plane, including installing infrastructure
  providers and granting the NVKE controller RBAC for their kinds. That is
  configuration-nvke's `ManagementPlane`.
- Validating the embedded manifests against provider schemas. The management
  cluster's admission and the NVKE API do that.
- Building conformant machine images and managing NVKE releases.

## Proposal

**`InferenceClass` gains an `NVKE` provisioning provider.** Alongside the
cloud blocks, `spec.provisioning.nvke` describes one node. A required
`infraProvider` enum states how NVKE gets its machines, `ClusterAPI` or
`NICo`, each with a subobject:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceClass
metadata:
  name: nvke-aws-p5
spec:
  provisioning:
    provider: NVKE
    nvke:
      accelerator: {type: nvidia-h100, count: 8}
      infraProvider: ClusterAPI
      clusterAPI:
        machineTemplate:
          apiVersion: infrastructure.cluster.x-k8s.io/v1beta2
          kind: AWSMachineTemplate
          spec:
            template:
              spec:
                instanceType: p5.48xlarge
                ami: {id: ami-0abc123}  # satisfies NVKE's image contract
                iamInstanceProfile: nvke-nodes
        bootstrapFiles: []        # cloud-init write_files, optional
        preKubeadmCommands: []    # cloud-init runcmd, optional
  devices:
  - driver: gpu.nvidia.com
    # Omitted for brevity
```

`machineTemplate` is an object with
`x-kubernetes-preserve-unknown-fields: true`, the pass-through treatment
`ModelDeployment` gives picker configuration and volumes. The three
`clusterAPI` fields mirror NVKE's node-pool `infra` block one to one, so
composition copies them rather than translating. Modelplane renames the
block to `clusterAPI` because the subobject holds Cluster API manifests.

**`InferenceCluster` gains an `NVKE` source**, shown in the summary.
`controlPlaneVIP` is optional. Without it the cluster serves its API at the
first control-plane node's IP, NVKE refuses control-plane replacement, and
the cluster's conditions say so. NVKE realizes the VIP with kube-vip, whose
ARP mode doesn't work in a VPC, so a VIP on EC2 takes extra network
engineering. The summary's `clusterAPI.cluster` disables CAPA's control-plane
load balancer, which NVKE ignores.

**Composition follows the existing dispatch.** `compose-inference-cluster`
gains an NVKE case that composes an internal `NVKECluster`, mirroring
`EKSCluster` and its peers, and a `compose-nvke-cluster` function turns that
into provider-nvke resources: one `Cluster`, and one `NodePool` per pool with
`infra` copied from the class:

```yaml
apiVersion: nvke.m.crossplane.io/v1alpha1
kind: NodePool
metadata:
  name: aws-inference-h100
  namespace: modelplane-system
spec:
  forProvider:
    clusterIDRef: {name: aws-inference}
    name: h100
    desiredNodeCount: 2
    nodeLabels: {modelplane.ai/pool: h100}
    infra:
      machineTemplate: {...}      # copied from the InferenceClass
  providerConfigRef: {kind: ClusterProviderConfig, name: aws-eu-central-1}
```

provider-nvke's `Cluster` and `NodePool` mirror the NVKE API's provider
blocks, so `nico` and `clusterAPI` map to the `nico` and `infra` blocks in
`spec.forProvider`.

**Invalid specs fail in the XRD.** CEL rules mirror the accelerator checks.
`spec.provisioning.nvke` requires `provider: NVKE` and the reverse, and the
same holds for `spec.cluster.nvke` and `source: NVKE`. `infraProvider`
requires its matching subobject, as `source` requires `gke` or `eks` today,
and `clusterAPI.machineTemplate` must set `apiVersion` and `kind`. The
composition rejects a `className`
whose class provisions with a different provider, since classes are separate
objects.

**Failures surface as conditions.** Modelplane cannot verify that an AMI
satisfies the image contract or that the management plane attests with join
tokens. Join failures surface through the `NodePool`'s conditions, as node
group failures do on the managed clouds.

**NICo sites set `infraProvider: NICo`.** NICo is NVKE's native hardware
provider. Machines come from a site's inventory, the release images them, and
the site's management plane attests them by TPM, so there is no machine
template and no cloud-init to write. The fields copy through to
provider-nvke's `nico` blocks unchanged, and `infinibandPartitionID` selects
the GPU fabric partition, the NICo counterpart of `fabric: InfiniBand` on
EKS and Nebius pools:

```yaml
apiVersion: modelplane.ai/v1alpha1
kind: InferenceClass
metadata:
  name: nvke-nico-gb200
spec:
  provisioning:
    provider: NVKE
    nvke:
      accelerator: {type: nvidia-gb200, count: 4}
      infraProvider: NICo
      nico:
        instanceTypeID: 7f3e9c2a-...    # hardware SKU in the site inventory
        vpcPrefixIDs: [a1b2c3d4-...]    # or subnetIDs, per site networking
        infinibandPartitionID: 9e8d7c6b-...
  devices:
  - driver: gpu.nvidia.com
    # Omitted for brevity
```

The matching `InferenceCluster` sets NICo identifiers where the summary's
example sets Cluster API manifests:

```yaml
      infraProvider: NICo
      nico:
        orgID: dipfedrcvjiw
        siteID: 4c1d2e3f-...
        vpcID: 5a6b7c8d-...
        controlPlane:
          count: 3
          instanceTypePreference: [8a9b0c1d-...]
```

The IDs come from NICo itself, and NVKE doesn't discover inventory. The
platform team records the site, VPC, prefix, partition, and instance-type IDs
from the NICo API before authoring the class, as NVKE's
[NICo provider guide](https://github.com/dsx-ai-factory/nvke/blob/311ece44506be3e38da87596a956dd5f239986eb/docs/operate/provider-nico.md)
describes, and confirms each instance type has an allocation for the org. An
instance type without one doesn't report an error and provisions nothing:
machines wait with the reason `InstanceTypeUnavailable`.

**Bare metal outside NICo sites uses `ClusterAPI`.** NVKE includes
[cluster-api-provider-provisioned](https://github.com/dsx-ai-factory/nvke/tree/311ece44506be3e38da87596a956dd5f239986eb/cluster-api-provider-provisioned),
a Cluster API provider for pre-provisioned hosts. A `ProvisionedCluster`
holds a hostname and IP inventory, and `ProvisionedMachine`s bind machines to
hosts. A Vultr bare-metal or on-prem class sets `clusterAPI.machineTemplate`
to a `ProvisionedMachineTemplate`. Booting the hosts and registering the
inventory stay out of band.

## Future improvements

- An `infraProvider: AWS` variant with typed fields (instance type, AMI,
  subnet) that renders the machine template, the way the managed clouds
  expose `instanceType`. The discriminator makes the addition purely
  additive, and pass-through stays as the escape hatch.
- Reporting NVKE's releases in the `InferenceCluster` status, and validating
  `spec.cluster.nvke.release` against them at composition time.
- Mapping `minNodeCount` and `maxNodeCount` once NVKE grows autoscaling.

## Alternatives considered

**Typed per-provider schemas, such as an `aws` block and a `vultr` block.**
Model each infrastructure provider's fields in the XRD, as the managed clouds
do. This gives users completion and validation. Rejected because it
re-implements every Cluster API provider's schema inside Modelplane, drifts
with their API versions, and still needs a pass-through for providers nobody
anticipated. NVKE itself chose pass-through, and matching it keeps the
composition a copy.

**Referencing pre-created Cluster API objects instead of embedding them.**
The class references an `AWSMachineTemplate` that someone applied to the
management cluster out of band, keeping large manifests out of the XRD. Rejected
because NVKE's API takes the manifests inline and renders the template per
node itself. A reference would make Modelplane read from the management
cluster only to inline the result: an extra hop and split ownership.

**Mirroring NVKE's union without a discriminator.** Optional `nico` and
`infra` siblings with CEL requiring exactly one, the smallest delta to
NVKE's REST API. Rejected because the schema then infers the variant from
whichever subobject the user set, which the Kubernetes API conventions warn
against, and every other Modelplane variant pairs a required discriminator
(`source`, `provider`) with a subobject per variant. NVKE's `infra` name
lost for the same reason: the subobject holds Cluster API manifests, and
`clusterAPI` says so.

**Putting the per-node fields only on the `InferenceCluster`.** One place
instead of two. Rejected because the machine template defines one node, which
is what an `InferenceClass` is for, and clusters reuse classes.
The split matches where `instanceType` and `accelerator` live today.

**A separate top-level XR instead of a new source.** Expose `NVKECluster`
directly rather than extending `InferenceCluster`. Rejected because every
other source is a value of `spec.cluster.source`, and NVKE clusters still
need stacks, node pools, scheduling, and routing, all of which hang off
`InferenceCluster`.
