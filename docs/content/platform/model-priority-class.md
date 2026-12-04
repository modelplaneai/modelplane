---
title: Set Model Priority
weight: 34
description: Rank deployments by importance, so Modelplane places the most important replicas first and makes room for them when the fleet runs short of GPUs.
---
**API:** [`modelplane.ai/v1alpha1` · ModelPriorityClass]({{< ref "/reference/modelpriorityclasses" >}}) · [`ModelDeployment`]({{< ref "/reference/modeldeployments" >}})
<!-- vale write-good.Passive = NO -->
A fleet usually has more work than GPUs. A `ModelPriorityClass` says which work
matters most when that's true. The platform team creates the classes, and each
ML team picks one for a deployment with `priorityClassName`.

{{< manifests "concepts/model-priority-class.yaml" >}}

A class is cluster-scoped. Its `value` ranks it, and a higher `value` is more
important. The value is an integer no greater than one billion, like the value
of a Kubernetes `PriorityClass`. Unlike one, it's mutable. The
[FleetScheduler]({{< ref "/platform/fleet-scheduler.md" >}}) reads values when
it plans. A new value reorders the fleet on the next pass, without touching a
deployment or restarting a pod. `description` is optional, and tells ML teams
when to use the class.

A deployment without a class has priority 0, so a class with a negative
`value` ranks below it.

## Pick a class

An ML team sets `spec.template.spec.priorityClassName` on its deployment.
This deployment runs at the `production` priority:

{{< manifests "concepts/model-deployment-priority.yaml" >}}

To see the classes the platform team has published:

```bash
kubectl get modelpriorityclass
```

While the named class doesn't exist, the deployment's unplaced replicas wait,
and its `ReplicasScheduled` condition is False with the reason
`PriorityClassNotFound`. A replica that's already placed keeps its placement.
You can delete a class only once no placed replica uses it.

## What priority does

Priority has three effects.

- **Order.** The scheduler places waiting replicas highest priority first. Among
  replicas of equal priority, the oldest goes first.
- **Preemption.** When a replica fits on no cluster, the scheduler can stop
  replicas of strictly lower priority to make room for it, unless its class
  sets [`preemptionPolicy: Never`](#wait-instead-of-preempting). Equal priority
  never preempts. A replica that's stopped this way drains, then waits until it
  can be placed again, and reloads its model once placed.
- **Binding on each cluster.** Modelplane creates a Kubernetes `PriorityClass`
  named `modelplane-<name>` on every `InferenceCluster` for each class, and one
  named `modelplane` with value 0 for replicas without a class. Each engine pod
  of a replica takes the one that matches, so when GPUs free up, a cluster
  binds the pods of the more important replica first. The `PriorityClass` never
  preempts a pod itself. Which replicas stop is the fleet's decision. Kubernetes
  sets a pod's priority when it creates the pod, so a new value, or a new class
  on a deployment, reorders the fleet at once but reaches the cluster's binding
  order only for pods created afterward.

[How it schedules]({{< ref "/architecture/scheduling.md" >}}) describes the
order and preemption in full.

## Wait instead of preempting

A class's `preemptionPolicy` is `PreemptLowerPriority` unless you set it to
`Never`. A replica of a `Never` class is placed ahead of less important waiting
replicas, but when it fits on no cluster it waits for room instead of stopping
anything. More important replicas can still preempt it.

{{< manifests "concepts/model-priority-class-never.yaml" >}}

The policy applies to the FleetScheduler's decisions. The `PriorityClass` each
cluster gets for a class never preempts a pod, whatever `preemptionPolicy` says.

## What priority doesn't do

A class ranks work. It doesn't limit it. Any ML team can use any class, and
Modelplane doesn't cap the GPUs a namespace or a class can claim. While demand
exceeds supply, a replica of lower priority waits for as long as more important
replicas hold the GPUs it needs.
<!-- vale write-good.Passive = YES -->
