---
title: Build the platform
weight: 30
description: Give the control plane cloud credentials, provision your first GPU cluster, and set up the gateway and the fleet scheduler.
---
This is the platform team's side of Modelplane. You give the control plane
credentials for your cloud account and register your first GPU cluster: a
hardware profile published as an `InferenceClass` and an `InferenceCluster` that
offers it. You also set up the gateway that fronts your models, and the
`FleetScheduler` that places them.

In the next step, the ML team will create a model deployment that schedules
against this capacity without knowing which cluster it runs on.

## Prerequisites

This step needs a running control plane. If you haven't [installed
Modelplane]({{< ref "/install" >}}) yet, do that first.

You also need an account with one of these providers:

{{< tabs >}}
{{< tab "EKS" >}}
- An AWS account with permissions to create EKS clusters, VPCs, and IAM roles
- AWS access key ID and secret access key
{{< /tab >}}
{{< tab "GKE" >}}
- A GCP service account JSON key, granted these roles on the project:

  | Role | Needed for |
  |---|---|
  | `roles/container.admin` | the cluster and its node pools |
  | `roles/compute.admin` | the VPC network and subnet |
  | `roles/serviceusage.serviceUsageAdmin` | enabling the APIs the cluster needs |
  | `roles/iam.serviceAccountAdmin` | the node service account |
  | `roles/iam.serviceAccountKeyAdmin` | the node service account's key |
  | `roles/iam.serviceAccountUser` | attaching that account to the nodes |
  | `roles/resourcemanager.projectIamAdmin` | granting the node account `container.admin` |

  Review the last one before you hand the key over. Modelplane grants the node
  service account `roles/container.admin`, so the credential doing the
  provisioning has to be able to set project IAM policy.
{{< /tab >}}
{{< tab "AKS" >}}
- An Azure account with permissions to create AKS clusters and managed identities
- An Azure service principal JSON with `clientId`, `clientSecret`, `subscriptionId`, and `tenantId`
{{< /tab >}}
{{< tab "Nebius" >}}
- A Nebius account with permissions to create clusters
- A Nebius service account JSON key and your project ID
{{< /tab >}}
{{< tab "Vultr" >}}
- A Vultr account with access to GPU plans
- A Vultr API key
{{< /tab >}}
{{< tab "Civo" >}}
- A Civo account with access to GPU node sizes
- A Civo API key
{{< /tab >}}
{{< tab "CoreWeave" >}}
- A CoreWeave account with quota in `US-EAST-04A` for two `rtxp6000-8x` GPU
  nodes and two `turin-gp` CPU nodes
- A CoreWeave API access token belonging to a user who can administer CKS
  clusters
{{< /tab >}}
{{< tab "UpCloud" >}}
- An UpCloud account with access to GPU plans (quota is granted per account; ask UpCloud support to raise it)
- An UpCloud API token
{{< /tab >}}
{{< /tabs >}}

## Configure cloud credentials

Give the control plane credentials so it can provision clusters in your cloud
account.

{{<tabs>}}
{{< tab "EKS" >}}
Create an AWS credentials file:

{{< editCode >}}
```ini
[default]
aws_access_key_id = $@<aws_access_key>$@
aws_secret_access_key = $@<aws_secret_key>$@
```
{{< /editCode >}}

Create a Kubernetes secret:

{{< editCode >}}
```bash
kubectl create secret generic aws-creds \
  --from-file=credentials=$@</path/to/aws-credentials>$@ \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-aws.yaml" >}}
{{< /tab >}}

{{<tab "GKE" >}}
Create a Kubernetes secret:

{{< editCode >}}
```bash
kubectl create secret generic gcp-creds \
  --from-file=credentials=$@<path/to/gcp-key>$@.json \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig`, setting `projectID` to your GCP project:

{{< manifests path="getting-started/clusterproviderconfig-gke.yaml" apply="false" >}}

{{< editCode >}}
```bash
curl -fsSL {{< manifest-url "getting-started/clusterproviderconfig-gke.yaml" >}} \
  | sed 's/my-gcp-project/$@<your-gcp-project>$@/' \
  | kubectl apply -f -
```
{{< /editCode >}}
{{< /tab >}}

{{< tab "AKS" >}}
Create a Kubernetes secret from your service principal JSON:

{{< editCode >}}
```bash
kubectl create secret generic azure-credentials \
  --from-file=credentials.json=$@</path/to/azure-sp>$@.json \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-azure.yaml" >}}
{{< /tab >}}

{{< tab "Nebius" >}}
Create a Kubernetes secret from your service account JSON:

{{< editCode >}}
```bash
kubectl create secret generic nebius-credentials \
  --from-file=credentials.json=$@</path/to/nebius-sa>$@.json \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig`, setting `projectID` to your Nebius project:

{{< manifests path="getting-started/clusterproviderconfig-nebius.yaml" apply="false" >}}

{{< editCode >}}
```bash
curl -fsSL {{< manifest-url "getting-started/clusterproviderconfig-nebius.yaml" >}} \
  | sed 's/project-e00example/$@<your-nebius-project>$@/' \
  | kubectl apply -f -
```
{{< /editCode >}}
{{< /tab >}}

{{< tab "Vultr" >}}
Create a Kubernetes secret from your API key, as the JSON `creds` key
the provider parses:

{{< editCode >}}
```bash
kubectl create secret generic vultr-credentials \
  --from-literal=creds='{"api_key": "$@<vultr-api-key>$@"}' \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-vultr.yaml" >}}
{{< /tab >}}

{{< tab "Civo" >}}
Create a Kubernetes secret from your API key, as the JSON `creds` key
the provider parses:

{{< editCode >}}
```bash
kubectl create secret generic civo-credentials \
  --from-literal=creds='{"token": "$@<civo-api-key>$@"}' \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-civo.yaml" >}}
{{< /tab >}}

{{< tab "CoreWeave" >}}
Create a Kubernetes secret from your API access token, as the JSON `creds`
key the provider parses:

{{< editCode >}}
```bash
kubectl create secret generic coreweave-credentials \
  --from-literal=creds='{"token": "$@<coreweave-api-token>$@"}' \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-coreweave.yaml" >}}

{{< hint "note" >}}
The token also authenticates Modelplane to each CKS cluster, and each
cluster's kubeconfig Secret in `modelplane-system` holds a copy of it. Limit
who can read Secrets there.
{{< /hint >}}
{{< /tab >}}

{{< tab "UpCloud" >}}
Create a Kubernetes secret from your API token, as the JSON `creds` key
the provider parses:

{{< editCode >}}
```bash
kubectl create secret generic upcloud-credentials \
  --from-literal=creds='{"token": "$@<upcloud-api-token>$@"}' \
  -n crossplane-system
```
{{< /editCode >}}

Apply the `ClusterProviderConfig` referencing your secret:

{{< manifests "getting-started/clusterproviderconfig-upcloud.yaml" >}}
{{< /tab >}}
{{</tabs>}}

## Publish hardware and register the cluster

The `InferenceClass` describes a hardware profile and how to provision it. The
`InferenceCluster` registers a cluster that offers it. Apply both:

{{< tabs >}}
{{< tab "EKS">}}
{{< manifests "getting-started/eks/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/eks-us-east --timeout=20m
```
{{< /tab >}}

{{< tab "GKE" >}}
Apply the manifest:

{{< manifests path="getting-started/gke/platform.yaml" apply="false" >}}

```bash
kubectl apply -f {{< manifest-url "getting-started/gke/platform.yaml" >}}
```

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/gke-us-central --timeout=20m
```
{{< /tab >}}

{{< tab "AKS" >}}
{{< manifests "getting-started/aks/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/aks-westeurope --timeout=20m
```
{{< /tab >}}

{{< tab "Nebius" >}}
{{< manifests "getting-started/nebius/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/nebius-eu-north --timeout=20m
```
{{< /tab >}}

{{< tab "Vultr" >}}
{{< manifests "getting-started/vultr/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/vultr-ewr --timeout=20m
```
{{< /tab >}}

{{< tab "Civo" >}}
{{< manifests "getting-started/civo/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes (Civo GPU
node images don't include the NVIDIA driver, so the inference stack's
GPU Operator installs it on first boot):

```bash
kubectl wait --for=condition=Ready ic/civo-nyc1 --timeout=20m
```
{{< /tab >}}

{{< tab "CoreWeave" >}}
{{< manifests "getting-started/coreweave/platform.yaml" >}}

Modelplane provisions the cluster:

```bash
kubectl wait --for=condition=Ready ic/coreweave-us-east-04 --timeout=45m
```
{{< /tab >}}

{{< tab "UpCloud" >}}
{{< manifests "getting-started/upcloud/platform.yaml" >}}

Modelplane provisions the cluster. This takes about 15 minutes:

```bash
kubectl wait --for=condition=Ready ic/upcloud-fi-hel2 --timeout=20m
```
{{< /tab >}}
{{< /tabs >}}

To see which stage provisioning is in, run `kubectl get ic`. The `CLUSTER`,
`POOLS` and `STACK` columns show each stage's progress. `CLUSTER` or `POOLS`
reads `Failed` while the cloud provider reports that it failed to create, update
or delete one of the stage's resources. Not every resource reports failures;
[provisioning status]({{< ref "platform/inference-cluster.md#provisioning-status" >}})
says which ones do.

{{< hint "note" >}}
Modelplane is reconciling the infrastructure against the source of truth, the
manifest you just applied.

While you wait, Modelplane is creating the cloud cluster and its GPU node
pool, then installing the inference stack with LeaderWorkerSet for multi-node
serving (the default; a cluster can opt into Grove and KAI Scheduler instead via
`InferenceCluster.spec.stack: Dynamo`), llm-d for inference-aware routing,
Envoy Gateway for traffic management, and the storage class for model weights.
This is the same reconciliation loop Crossplane uses to configure other
infrastructure, extended to the inference layer.
{{< /hint >}}

{{< hint "note" >}}
A cloud GPU cluster costs money while it runs. To stop the tour and resume
later, follow [Clean up]({{< ref "getting-started/clean-up.md" >}}).
{{< /hint >}}

## Set up the InferenceGateway

<!-- vale ai-tells.EmptyPadding = NO -->
The `InferenceGateway` is the address callers reach your models through. It
speaks the OpenAI and Anthropic APIs, authenticates callers, and resolves the
model a request names to a `ModelService`.
<!-- vale ai-tells.EmptyPadding = YES -->

It runs on an `InferenceCluster`, named by `spec.clusterName`
Each cloud's manifest names the cluster you just registered, so pick your
cloud's tab.

This one is the smallest useful shape: it answers on its address over plain HTTP
and doesn't authenticate callers. See
[Set Up the Gateway]({{< ref "/platform/inference-gateway" >}})
for an example with TLS and authentication.

{{< tabs >}}
{{< tab "EKS" >}}
{{< manifests "getting-started/eks/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "GKE" >}}
{{< manifests "getting-started/gke/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "AKS" >}}
{{< manifests "getting-started/aks/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "Nebius" >}}
{{< manifests "getting-started/nebius/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "Vultr" >}}
{{< manifests "getting-started/vultr/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "Civo" >}}
{{< manifests "getting-started/civo/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "CoreWeave" >}}
{{< manifests "getting-started/coreweave/inference-gateway.yaml" >}}
{{< /tab >}}
{{< tab "UpCloud" >}}
{{< manifests "getting-started/upcloud/inference-gateway.yaml" >}}
{{< /tab >}}
{{< /tabs >}}

Wait until the gateway is ready:

```bash
kubectl wait --for=condition=Ready ig/public --timeout=5m
```

## Create the FleetScheduler

The `FleetScheduler` decides which cluster each model replica runs on. Without
one, nothing is placed, and the ML team's replicas wait with the reason
`NoFleetScheduler`. A fleet normally has one. This one selects every cluster and
every namespace:

{{< manifests "getting-started/fleet-scheduler.yaml" >}}

Wait until it's ready:

```bash
kubectl wait --for=condition=Ready fleetscheduler/default --timeout=2m
```

[Set Up the Fleet Scheduler]({{< ref "/platform/fleet-scheduler" >}}) covers
choosing the clusters and namespaces a scheduler selects.

With the cluster registered, a gateway in front of it and a scheduler to place
models, the ML team can deploy a model.

## Next step

Now that the platform is provisioned, the ML team can [deploy a model]({{< ref
"getting-started/deploying-a-model.md" >}}) by describing what the model needs, not the infrastructure.
