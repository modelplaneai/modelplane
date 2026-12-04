---
title: Muse Spark Open
weight: 31
description: Meta's 816 billion parameter agentic MoE served NVFP4 by SGLang on 4 of 8 B300s on a bring-your-own EKS Spot cluster.
model: meta-models/Muse-Spark-Open-816B-A42B-NVFP4
vendors: [Meta]
clouds: [EKS, Existing]
accelerators: [B300]
engines: [SGLang]
arch: MoE
precisions: ["NVFP4"]
size: 816B A42B
ctx: "1,048,576"
servingModes: [Standalone]
engineImages: [lmsysorg/sglang:nightly-dev-cu13-20261118-ecd3d75a]
gpuNote: 4× of 8 per node
---
<!-- vale write-good.Passive = NO -->
Meta's Muse Spark Open (816 billion parameters, 42 billion active, NVFP4)
served by SGLang as one `Standalone` engine on 4 of the 8 B300s in an EKS
`p6-b300.48xlarge` Spot node. The deployment adapts the configuration
SemiAnalysis's [InferenceX](https://github.com/SemiAnalysisAI/InferenceX) runs
for its B300 agentic coding benchmark, without the `SGLANG_SIMULATE_ACC_*`
variables. These benchmark-only settings can make SGLang accept incorrect
draft tokens. The engine is tensor and expert parallel
across 4 GPUs and uses DFlash speculative decoding. HiCache keeps KV cache in
host memory, so long agent prefixes stay cached. The manifest comments cover
speculative decoding, HiCache, and the request limit.

This recipe ran end to end on EKS in `us-east-1` on 2026-12-02 and 2026-12-03:
serving, tool calling and streaming through an `InferenceGateway`, and
SemiAnalysis's AgentX benchmark at 38 concurrent sessions.

Modelplane doesn't provision Spot EKS node pools, so the cluster is your own,
registered with `source: Existing`. Create it with an eksctl Spot node group
of `p6-b300.48xlarge` nodes with a 1.5 TB root volume, labeled
`modelplane.ai/pool=gpu-b300-8x-spot` and tainted
`nvidia.com/gpu=true:NoSchedule`. Follow the
[requirements for an existing cluster]({{< ref "/platform/inference-cluster.md#requirements-for-an-existing-cluster" >}}),
including removing the NVIDIA device plugin DaemonSet that eksctl installs.

The weights are gated. Accept Meta's Muse Model License on the
[model's Hugging Face page](https://huggingface.co/meta-models/Muse-Spark-Open-816B-A42B-NVFP4)
with the account that owns your token. Normally, a
[`ModelCache` with `authSecret`]({{< ref "/models/model-cache.md#authenticating" >}})
stages gated weights. Here the engine downloads the weights to the node's disk
because the test cluster had no ReadWriteMany StorageClass or EFS. This recipe
supports one replica in total. The scheduler can pack two replicas onto one
node, and their downloads can fill its disk.

Apply the platform manifests first, then apply the `ModelDeployment` and
`ModelService`. Once Modelplane creates the workload namespace, create the
`hf-token` Secret there while the engine pod waits for it. Set
`WORKLOAD_NAMESPACE` to the namespace shown by the first command and
`HF_TOKEN` to your Hugging Face token.

```bash
kubectl --kubeconfig ./workload-kubeconfig get namespaces | grep mp-ml-team
kubectl --kubeconfig ./workload-kubeconfig -n "$WORKLOAD_NAMESPACE" create secret generic hf-token \
  --from-literal=HF_TOKEN="$HF_TOKEN"
```

## Validated deployments

{{< validated-deployments >}}

## Platform

Placing the model also takes a
[`FleetScheduler`]({{< ref "/platform/fleet-scheduler.md" >}}). Without one, its
replicas wait.

{{< manifests "recipes/eks-b300-spot/inference-class.yaml" >}}

{{< manifests "recipes/eks-b300-spot/inference-cluster.yaml" >}}

## Deployment

{{< manifests "recipes/muse-spark-open/model-deployment.yaml" >}}

{{< manifests "recipes/muse-spark-open/model-service.yaml" >}}
<!-- vale write-good.Passive = YES -->
