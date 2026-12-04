---
title: How Modelplane works
weight: 20
description: The architecture, the resources, and what happens when you deploy a model.
aliases:
  - /concepts/
  - /overview/concepts/
---
<!-- vale write-good.Passive = NO -->
Modelplane runs as a control plane on its own cluster, the **control cluster**,
above the **inference clusters** that actually serve models. It's built on
[Crossplane](https://crossplane.io): platform teams and developers describe what
they want as Kubernetes resources, and Modelplane continuously reconciles the
fleet to match, composing the clusters, scheduling replicas, and exposing
endpoints. This page is the full tour. It covers the architecture and resources, then walks through what happens when you deploy a model.

## Modelplane API

Modelplane's API is two sets of resources, one per team, with everything in
between filled in for you. Platform teams describe the fleet, ML teams describe a
model, and Modelplane composes the rest.

<div class="mp-lanes">
  <div class="mp-lane mp-lane--platform">
    <div class="mp-lane-title">Platform team creates</div>
    <a class="mp-chip" href="{{< ref "/platform/inference-gateway" >}}">
      <span class="mp-chip-name">InferenceGateway</span>
      <span class="mp-chip-desc">The front door for inference requests, speaking the OpenAI and Anthropic APIs. Runs on an InferenceCluster.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/platform/inference-class" >}}">
      <span class="mp-chip-name">InferenceClass</span>
      <span class="mp-chip-desc">A tested hardware recipe for a node pool: the devices it offers and how to provision it.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/platform/inference-cluster" >}}">
      <span class="mp-chip-name">InferenceCluster</span>
      <span class="mp-chip-desc">A Kubernetes cluster in the fleet, provisioned by Modelplane or brought as-is.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/platform/fleet-scheduler" >}}">
      <span class="mp-chip-name">FleetScheduler</span>
      <span class="mp-chip-desc">Places every replica on a cluster, in priority order, and makes room for important work when GPUs run short.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/platform/model-priority-class" >}}">
      <span class="mp-chip-name">ModelPriorityClass</span>
      <span class="mp-chip-desc">How important a model's replicas are when the fleet has more work than GPUs.</span>
    </a>
  </div>
  <div class="mp-lane mp-lane--ml">
    <div class="mp-lane-title">ML team creates</div>
    <a class="mp-chip" href="{{< ref "/models/model-deployment" >}}">
      <span class="mp-chip-name">ModelDeployment</span>
      <span class="mp-chip-desc">A model to serve, with engines, replica count, and an optional cache.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/models/model-service" >}}">
      <span class="mp-chip-name">ModelService</span>
      <span class="mp-chip-desc">One model name callers ask for, load-balanced across the endpoints it selects.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/models/model-cache" >}}">
      <span class="mp-chip-name">ModelCache</span>
      <span class="mp-chip-desc">Model weights staged once per cluster on shared storage.</span>
    </a>
  </div>
  <div class="mp-lane mp-lane--composed">
    <div class="mp-lane-title">Modelplane composes</div>
    <a class="mp-chip" href="{{< ref "/models/model-deployment" >}}">
      <span class="mp-chip-name">ModelReplica</span>
      <span class="mp-chip-desc">One complete serving instance, which runs on one cluster once placed.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/platform/fleet-scheduler#bindings" >}}">
      <span class="mp-chip-name">ModelReplicaBinding</span>
      <span class="mp-chip-desc">Where the scheduler placed one replica: the cluster it runs on.</span>
    </a>
    <a class="mp-chip" href="{{< ref "/models/model-endpoint" >}}">
      <span class="mp-chip-name">ModelEndpoint</span>
      <span class="mp-chip-desc">A reachable endpoint, one per serving replica or set manually for an external provider.</span>
    </a>
  </div>
</div>

The hierarchy mirrors Kubernetes core one scope up: `ModelDeployment` →
`ModelReplica` → `ModelService` → `ModelEndpoint` parallels `Deployment` → `Pod` → `Service` →
`Endpoint`, across a fleet instead of within one cluster.

## Reconciliation

Once the resources exist, Modelplane keeps the fleet matching them. Five concerns
run continuously:

1. **Provisioning.** From an `InferenceCluster`, Modelplane creates a full cluster 
   and its GPU node pools, or brings in a cluster you already run on
   any Kubernetes, and installs the serving stack on each.
2. **Scheduling.** A `FleetScheduler` places the whole fleet's work in priority
   order: it pins each `ModelReplica` to a cluster and pool whose hardware meets
   the model's requirements, and makes less important replicas wait or stop when
   GPUs run short. The cluster's own scheduler then binds the GPUs to the
   serving pods through DRA.
3. **Autoscaling.** Replicas are the scaling axis. Scaling a `ModelDeployment`'s
   `spec.replicas` adds or removes whole serving instances through the standard
   Kubernetes scale subresource, so `kubectl scale` or a KEDA `ScaledObject` work
   out of the box.
4. **Routing.** A `ModelService` gives callers one model name to ask the gateway
   for, and load-balances across the deployment's `ModelEndpoints`,
   wherever their replicas run. `ModelEndpoints` can also point at external
   inference services.
5. **Caching.** A `ModelCache` stages model weights on cluster storage once, so
   serving pods read them locally instead of re-downloading on every start.

## Universal compatibility

Modelplane is deliberately unopinionated about the engine. A `ModelDeployment`
describes the *shape* of a deployment, how many pods, on how many nodes, with
which devices, and nothing about how the engine runs internally. The engine flags
you write carry parallelism (tensor, pipeline, data, expert), quantization, and KV
transfer; Modelplane never injects them.

This is what lets one API serve any container-based engine and any topology
without special cases. Modelplane composes the engine onto the right cluster
resource and injects almost nothing, just the address a multi-node leader is
reachable at, so a worker can join it. New engines and new parallelism strategies
work without a change to Modelplane. The community publishes recipes (worked, copyable
manifests) to bridge the gap that flexibility leaves, rather than hard-coding
choices into the API.

## Fleet scheduler

For each replica, the scheduler picks a `(cluster, pool)` in two steps:

1. **Filter clusters** by `clusterSelector.matchLabels` against the standard
   Kubernetes labels on each `InferenceCluster`, the organizational metadata:
   tier, region, provider, compliance posture.
2. **Filter pools** by matching each device request in the deployment's
   `nodeSelector.devices` against the pool's `InferenceClass`. A request is based
   on DRA: a `count` and CEL selectors over a device's attributes and capacity, like
   "a GPU with at least 141Gi of memory." A pool fits when it has the devices the
   model asks for, free on enough of its nodes to fit a replica.

An agent on each cluster reports the free devices on each pool's nodes, and the
scheduler fits replicas against those, so replicas share a node when it has
room. A replica that fits nowhere waits, and its `Scheduled` condition says why.
The `FleetScheduler` places waiting replicas highest priority first in one pass
over the fleet, and a replica can stop lower-priority replicas to make room. It
records each decision in a `ModelReplicaBinding`. Placed replicas stay where
they are across passes. If a cluster is deleted, its replicas go back to waiting
and the scheduler places them elsewhere. [How it schedules]({{< ref
"/architecture/scheduling.md" >}}) covers the placement rules and their limits
in full.

## Deploying a model

Creating a `ModelDeployment` starts the whole loop. Modelplane creates a
`ModelReplica` for each replica you asked for. The `FleetScheduler` considers
the ready clusters (filtered by your label selector if you set one) and pins
each replica to a cluster whose pools fit its engines' device requests.
Modelplane turns each placed `ModelReplica` into the right serving workload on
its cluster, creates a `ModelEndpoint` per serving replica, and your
`ModelService` routes traffic across them under one stable model name on the
gateway. Scale the deployment up or down and the same loop re-converges.

## Serving topologies

A single-node deployment composes to a Kubernetes Deployment fronted by a
service. When a model is too large for one node, an engine becomes a gang: a
`Leader` member and one or more `Worker` members serving the model together
across nodes. How Modelplane composes and schedules the gang depends on the
cluster's [serving stack]({{< ref "/platform/inference-cluster.md#serving-stack" >}}),
Standard or Dynamo. Gang deployments should stage their weights through a
`ModelCache` so that the pods share one copy instead of each pulling the same
model.

Disaggregated serving splits prefill and decode into separate engines
(`serving.mode: PrefillDecode`) that run on the same cluster and hand off the KV
cache between them. You write the routing that pairs each request's prefill and
decode, as well as the engines' KV-transfer flags.
[Configure Routing]({{< ref "/models/routing" >}}) describes what to write.

## Next steps

{{< cardgroup cols="2" >}}
{{< card title="FAQ" href="/overview/faq/" >}}
Quick answers on how Modelplane compares and what it requires.
{{< /card >}}
{{< card title="Get started" href="/getting-started/" >}}
Put it together: deploy Modelplane and serve a model.
{{< /card >}}
{{< /cardgroup >}}
<!-- vale write-good.Passive = YES -->
