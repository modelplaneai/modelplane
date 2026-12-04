---
title: Ergo
weight: 32
description: Amazon's 1.1 trillion parameter agentic MoE served MXFP4 by vLLM on one 8x B300 node on a bring-your-own EKS Spot cluster.
model: Amazon-FMR/Ergo
vendors: [Amazon]
clouds: [EKS, Existing]
accelerators: [B300]
engines: [vLLM]
arch: MoE
precisions: ["MXFP4"]
size: 1.1T A55B
ctx: "1,048,576"
servingModes: [Standalone]
engineImages: [vllm/vllm-openai:amazon-fmr-ergo]
gpuNote: 8× per node
---
<!-- vale write-good.Passive = NO -->
<!-- vale Microsoft.Foreign = NO -->
Amazon's Ergo (1.1 trillion parameters, 55 billion active, MXFP4) served by a
vLLM nightly as one `Standalone` engine across all 8 B300s of an EKS
`p6-b300.48xlarge` Spot node, at the model's full one million token context.
The engine is tensor-parallel with expert parallelism and uses DSpark
speculative decoding. The manifest comments cover speculative decoding,
kernel settings, and the output token limit.

This recipe ran end to end on EKS in `us-east-1` on 2026-12-02 and 2026-12-03:
serving, tool calling and streaming through an `InferenceGateway`, and
SemiAnalysis's AgentX benchmark at 41 concurrent sessions.

The cluster is the bring-your-own EKS Spot cluster the
[Muse Spark Open recipe](../muse-spark-open/) describes. Follow the
[requirements for an existing cluster]({{< ref "/platform/inference-cluster.md#requirements-for-an-existing-cluster" >}}).
`Amazon-FMR/Ergo` is public, so you can skip the Hugging Face token. The engine
downloads about 626 GB of weights to the node's disk at startup. Apply the
platform manifests first, then the `ModelDeployment` and `ModelService`.

## Validated deployments

{{< validated-deployments >}}

## Platform

Placing the model also takes a
[`FleetScheduler`]({{< ref "/platform/fleet-scheduler.md" >}}). Without one, its
replicas wait.

{{< manifests "recipes/eks-b300-spot/inference-class.yaml" >}}

{{< manifests "recipes/eks-b300-spot/inference-cluster.yaml" >}}

## Deployment

{{< manifests "recipes/ergo/model-deployment.yaml" >}}

{{< manifests "recipes/ergo/model-service.yaml" >}}
<!-- vale Microsoft.Foreign = YES -->
<!-- vale write-good.Passive = YES -->
