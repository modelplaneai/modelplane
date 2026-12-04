---
title: FAQ
weight: 35
description: Short answers to the questions people ask first about Modelplane.
---
<!-- vale write-good.TooWordy = NO -->
<!-- vale write-good.Passive = NO -->
Short answers to the questions that come up first, with links to the full
treatment. If you're new here, read the [Introduction]({{< ref "/overview" >}})
and [How Modelplane works]({{< ref "/overview/how-it-works" >}}) first.

## What Modelplane is

{{< qa "Is Modelplane a serving engine like vLLM?" >}}
No, Modelplane is the control plane *above* the engine. It composes serving
engines like vLLM, SGLang, and NVIDIA TensorRT-LLM, and operates them across a
fleet of clusters. It doesn't serve tokens itself. You bring the engine; Modelplane schedules
it, routes to it, scales it, and caches its weights across your inference fleet.
{{< /qa >}}

{{< qa "Does Modelplane replace vLLM or SGLang?" >}}
No, they run the model; Modelplane runs the fleet. A `ModelDeployment` specifies
your engine container and its flags, and Modelplane composes it onto the right
cluster. Switching or upgrading engines is a change to your deployment, not to
Modelplane.
{{< /qa >}}

{{< qa "How is Modelplane different from KServe or NVIDIA Dynamo?" >}}
Scope. KServe and Dynamo are cluster orchestrators: they schedule, scale, route,
and cache within one Kubernetes cluster. Modelplane runs those operations
across a fleet of clusters, clouds, and regions. It uses llm-d for
inference-aware routing, and installs a per-cluster
[serving stack]({{< ref "/platform/inference-cluster.md#serving-stack" >}}) that's
Standard by default or Dynamo, which brings in NVIDIA's Grove, KAI Scheduler, and
ModelExpress.
{{< /qa >}}

{{< qa "How is Modelplane different from a managed provider like Baseten or Fireworks?" >}}
Managed providers run fleet-scale serving inside their own closed platform.
Modelplane is the open equivalent that runs in infrastructure you own. The
difference is open, in your own infrastructure, community-driven, and neutral
across the stack, not scope. You can still route to a managed provider from Modelplane.
{{< /qa >}}

## What it supports

{{< qa "What models does Modelplane support?" >}}
Modelplane supports any model, including open weights, custom models, and just about
anything that can be downloaded from Hugging Face, NVIDIA NGC, and other registries.
{{< /qa >}}

{{< qa "Does Modelplane support NVIDIA?" >}}
Yes, across the stack. NVIDIA is the most widely available accelerator on the
clouds Modelplane runs on and the primary target today. Modelplane binds NVIDIA
GPUs to pods through Dynamic Resource Allocation (DRA), matching devices by
attributes such as GPU memory and architecture with CEL selectors.

The software stack rides on the engine-agnostic API. NVIDIA NIM microservices and
the TensorRT-LLM engine run as engine containers like any other, Modelplane stages
weights and NIM-style artifacts from NVIDIA NGC alongside Hugging Face and other
registries, and a cluster can run NVIDIA's
[Dynamo serving stack]({{< ref "/platform/inference-cluster.md#serving-stack" >}}),
with deeper Dynamo integration on the roadmap.
{{< /qa >}}

{{< qa "Which engines and accelerators are supported?" >}}
The API is engine-agnostic: any engine that runs as a container works, and its
flags are yours to write. Multiple accelerators are supported as long as they
can be bound through DRA, and the device model (DRA plus CEL selectors) is built to
extend to other accelerators and fabrics.
{{< /qa >}}

{{< qa "Which clouds or neoclouds does Modelplane support?" >}}
Today Modelplane provisions clusters on a few hyperscalers and neoclouds, and supports
bringing your own Kubernetes cluster anywhere. More provisioners are on the roadmap; the
bring-your-own path means you can run on any Kubernetes now. See
[Supported Providers]({{< ref "platform/providers.md" >}}) for the full matrix of clouds,
neoclouds, and their Crossplane providers.
{{< /qa >}}

{{< qa "Can I bring my own cluster, or run on a neocloud or on-premise?" >}}
Yes, an `InferenceCluster` with `source: Existing` registers a cluster you already
run, through its kubeconfig. Modelplane installs the serving stack it needs but
doesn't provision the infrastructure. This is how you run on neoclouds and
on-premise today.
{{< /qa >}}

## What it requires

{{< qa "Where does Modelplane run?" >}}
Modelplane runs as a control plane on a control cluster: an ordinary Kubernetes
cluster with Crossplane installed, with no GPUs of its own. The inference clusters
it manages do the serving, and each needs Dynamic Resource Allocation (DRA,
Kubernetes v1.35+) to bind GPUs to pods. Modelplane assumes exclusive ownership of
every inference cluster, so dedicate each one to Modelplane rather than sharing it
with other workloads.
{{< /qa >}}

<!-- vale ai-tells.FormalRegister = NO -->
{{< qa "Do I need Crossplane?" >}}
Yes, Modelplane is built on [Crossplane](https://crossplane.io) and requires it. If your 
platform team already runs Crossplane to manage cloud infrastructure, Modelplane is the 
same pattern applied to inference. Modelplane uses Crossplane's function framework and shares its infrastructure providers.
{{< /qa >}}
<!-- vale ai-tells.FormalRegister  = YES -->


## What it can do

{{< qa "How does Modelplane decide where a model runs?" >}}
Two-level matching. First it filters clusters by their labels (tier, region,
provider) against your `clusterSelector`. Then it filters node pools by matching
your device requests, real DRA requests with CEL selectors over GPU memory,
architecture, and other attributes, against each pool's `InferenceClass`. A
`FleetScheduler` places each replica on a cluster and pool that fits and has
free capacity. When the fleet has more work than GPUs, a `ModelPriorityClass`
decides which replicas go first. Higher-priority replicas can stop
lower-priority ones to make room.
{{< /qa >}}

{{< qa "Can I serve across regions and clusters behind one endpoint?" >}}
Yes, a `ModelService` gives callers one model name and load-balances across
every replica of a deployment, wherever they run.
{{< /qa >}}

{{< qa "Can I route to a managed provider?" >}}
Yes, a `ModelService` can include a manually created `ModelEndpoint` that points at
an external SaaS endpoint like Together or Baseten alongside your self-hosted
replicas, and load-balances across all of them.
{{< /qa >}}

{{< qa "How do large or multi-node models work?" >}}
An engine can be a gang: a leader and one or more workers serving across nodes.
How Modelplane composes and schedules the gang depends on the cluster's
[serving stack]({{< ref "/platform/inference-cluster.md#serving-stack" >}}), a
LeaderWorkerSet on Standard or a gang-scheduled Grove PodCliqueSet on Dynamo. You
write the coordination (like Ray or vLLM's data-parallel coordinator) in the
engine flags; `MODELPLANE_LEADER_ADDRESS` resolves on either stack.
Multi-node deployments stage weights through a `ModelCache`.
{{< /qa >}}

{{< qa "What about disaggregated prefill/decode?" >}}
Set `serving.mode: PrefillDecode` and define separate prefill and decode engines.
Both run on the same cluster and hand off the KV cache over a fast fabric. You
write the routing that pairs each request: an endpoint picker, and a sidecar in
the decode pod. The KV-transfer flags live in your engine config.
{{< /qa >}}

{{< qa "How does scaling work?" >}}
Replicas are the only scaling axis. Each replica is a complete serving instance;
scaling `spec.replicas` adds or removes whole instances across the fleet. Because
a `ModelDeployment` exposes the Kubernetes scale subresource, `kubectl scale` and
KEDA work without anything extra. There's no per-pod autoscaling inside a cluster.
{{< /qa >}}

{{< qa "How are model weights handled?" >}}
A `ModelCache` stages weights once per cluster on shared (ReadWriteMany) storage,
and every pod reads them locally. Pods don't re-download on each start, and
concurrent starts don't race. It hydrates from Hugging Face today, is optional for
single-node deployments, and is recommended for multi-node ones.
{{< /qa >}}

## The project

{{< qa "Why did you pick Modelplane as a name for the project?" >}}
It's a fusion of AI Model and Control Plane. We also like that it implies that AI models
are their own layer (or plane) in the stack.
{{< /qa >}}

{{< qa "What does the logo signify?" >}}
Three popsicle sticks assembled to make a model plane. Balsa wood planes were the inspiration.
{{< /qa >}}

{{< qa "Is Modelplane production-ready?" >}}
Modelplane is in early development and moving fast. Treat it as early software. The
[platform docs]({{< ref "/platform" >}}) are specific about what's available today
versus what's planned. We are building it in the open.
{{< /qa >}}

{{< qa "What's the license and governance?" >}}
Modelplane is [Apache 2.0](https://github.com/modelplaneai/modelplane/blob/main/LICENSE),
with no usage caps or token metering, and is developed in the open. It's neutral
across models, engines, accelerators, and clouds, and is intended for donation to
a neutral open source foundation. It's a project from Upbound, the team behind Rook
and Crossplane, both CNCF Graduated and widely adopted projects.
{{< /qa >}}

{{< qa "How do I get involved?" >}}
Issues, discussions, and contributions are welcome on
[GitHub](https://github.com/modelplaneai/modelplane). See `CONTRIBUTING.md` for
development setup and the project's conventions.
{{< /qa >}}

## Next steps

{{< cardgroup cols="2" >}}
{{< card title="Get started" href="/getting-started/" >}}
Deploy Modelplane and serve your first model.
{{< /card >}}
{{< card title="How Modelplane works" href="/overview/how-it-works/" >}}
The architecture and the control loop, in one page.
{{< /card >}}
{{< /cardgroup >}}
<!-- vale write-good.TooWordy = YES -->
<!-- vale write-good.Passive = YES -->
