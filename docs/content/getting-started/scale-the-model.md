---
title: Scale the model
weight: 60
description: Serve the model from two regions behind one endpoint.
---
A `ModelService` can front more than one `ModelDeployment`. Here you add a second
deployment in a different region and point the same service at both. The
endpoint you already curled stays the same. Behind it, traffic now load-balances
across two regions.

```mermaid
graph LR
    subgraph fleet ["Fleet"]
        IC1["cluster-a\nfirst cluster"]
        IC2["cluster-b\nadded cluster"]
    end

    subgraph ml ["ML team"]
        MD1["ModelDeployment\nqwen-demo"]
        MD2["ModelDeployment\nqwen-west\ntargets cluster-b"]
        MS["ModelService qwen\nmodel: ml-team/qwen"]
    end

    IC1 --> MD1
    IC2 --> MD2
    MD1 --> MS
    MD2 --> MS
```

## Add a second deployment

The new deployment targets the cluster you added in the last step. On
EKS, GKE, AKS, Vultr, and Civo it pins to a second region with a
`clusterSelector`, and on CoreWeave it pins to the second cluster the same
way. On Nebius, which runs one region per project, the capacity selector
alone routes it to the `H100` tier:

{{< tabs >}}
{{< tab "EKS" >}}
{{< manifests "getting-started/eks/model-deployment-west.yaml" >}}
{{< /tab >}}
{{< tab "GKE" >}}
{{< manifests "getting-started/gke/model-deployment-west.yaml" >}}
{{< /tab >}}
{{< tab "AKS" >}}
{{< manifests "getting-started/aks/model-deployment-west.yaml" >}}
{{< /tab >}}
{{< tab "Nebius" >}}
{{< manifests "getting-started/nebius/model-deployment-scale.yaml" >}}
{{< /tab >}}
{{< tab "Vultr" >}}
{{< manifests "getting-started/vultr/model-deployment-west.yaml" >}}
{{< /tab >}}
{{< tab "Civo" >}}
{{< manifests "getting-started/civo/model-deployment-west.yaml" >}}
{{< /tab >}}
{{< tab "CoreWeave" >}}
{{< manifests "getting-started/coreweave/model-deployment-scale.yaml" >}}
{{< /tab >}}
{{< /tabs >}}

Wait until its replica is `Ready`, then check placement. You now have one replica
per region:

```bash
kubectl get modelreplica -n ml-team
```

```shell {nocopy=true}
NAME              CLUSTER       CLASS   SCHEDULED   SERVING   SYNCED   READY   COMPOSITION                   AGE
qwen-demo-ce036   eks-us-east           Scheduled   True      True     True    modelreplicas.modelplane.ai   42m
qwen-west-2696a   eks-us-west           Scheduled   True      True     True    modelreplicas.modelplane.ai   8m
```

## Front both with one service

Update the `ModelService` to select both deployments. Each entry in
`spec.endpoints` adds its matching replicas to the same model:

{{< manifests "getting-started/model-service-multi.yaml" >}}

The model name doesn't change. Callers that had it before still have it; they
don't know the fleet changed. The gateway load-balances across both regions, and
if one region's replicas fail it sends every request to the other. The gateway
itself runs in one region. Tolerating the loss of that region requires a second
gateway on a cluster in the other. Send the same request as before:

```bash
ADDRESS=$(kubectl get ig public -o jsonpath='{.status.endpoints.openAI}')
```

```bash
kubectl run -i --rm curl-test \
  --image=curlimages/curl \
  --restart=Never \
  --env="ADDRESS=$ADDRESS" \
  -- sh -c 'curl -v "$ADDRESS/chat/completions" \
  -H "Content-Type: application/json" \
  -d "{\"model\":\"ml-team/qwen\",\"messages\":[{\"role\":\"user\",\"content\":\"What is Kubernetes in one sentence?\"}],\"max_tokens\":100}"'
```

## That's the tour

You installed a control plane, built a multi-region GPU fleet, deployed a model
across it, and ended with one stable endpoint serving requests. The platform
team published hardware. The ML team described what the model needs. Modelplane
placed the model and served it behind that endpoint.

[Clean up]({{< ref "getting-started/clean-up.md" >}}) tears everything down
when you're done.

For more on the resources you used:

* [InferenceClass]({{< ref "platform/inference-class.md" >}})
* [InferenceCluster]({{< ref "platform/inference-cluster.md" >}})
* [ModelDeployment]({{< ref "models/model-deployment.md" >}})
* [ModelService]({{< ref "models/model-service.md" >}})

Modelplane is in active development and we're building in the open. If you're
running your own inference fleet and want to shape where this goes, we'd love to
hear from you. Star the [repository](https://github.com/modelplaneai/modelplane),
join us in [Slack](https://slack.modelplane.ai), or read the
[manifesto](https://modelplane.ai).
