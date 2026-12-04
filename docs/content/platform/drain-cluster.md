---
title: Drain a Cluster
weight: 35
description: Take an InferenceCluster out of service by tainting it, so Modelplane moves its replicas onto other clusters.
---
**API:** [`modelplane.ai/v1alpha1` · InferenceCluster]({{< ref "/reference/inferenceclusters" >}}) · [`ModelDeployment`]({{< ref "/reference/modeldeployments" >}})

Taking a cluster out of service, for maintenance or decommissioning, means
telling Modelplane to stop scheduling there and, when you can't wait for work to
finish, to move what's already running. You do this by tainting the
`InferenceCluster`. It's the fleet-level counterpart to `kubectl drain` on a
node. Modelplane places the affected replicas on other clusters whose hardware
fits, the same way it placed them to begin with.

Taints follow the Kubernetes model and come in two effects:

- **`NoSchedule`** stops new replicas landing on the cluster but leaves the ones
  already there running. Existing work finishes on its own while nothing new
  arrives.
- **`NoExecute`** also moves the replicas already there. Each one drains, then
  waits, and the [FleetScheduler]({{< ref "/platform/fleet-scheduler.md" >}})
  places it on another cluster that fits.

## Taint the cluster

Add a taint to `spec.taints`, each with a `key`, an optional `value`, and an
`effect`:

```yaml {nocopy=true}
apiVersion: modelplane.ai/v1alpha1
kind: InferenceCluster
metadata:
  name: gke-us-east
spec:
  taints:
  - key: modelplane.ai/maintenance
    effect: NoSchedule    # NoExecute to also move running replicas off
  # cluster source and node pools unchanged
```

Removing the taint lets the cluster take work again, but Modelplane doesn't move
replicas back. A taint only governs where new replicas can land, so replicas
that moved away stay where they went.

## What happens to running replicas

A `NoExecute` taint starts each replica on the cluster draining. Its
deployment withdraws the replica's `ModelEndpoint`, and the gateway sends it no
new requests. The replica keeps running for the FleetScheduler's [drain
period]({{< ref "/platform/fleet-scheduler.md#drain-period" >}}). Then it goes
back to waiting and its workload on the drained cluster is deleted.

The FleetScheduler places a waiting replica the way it places a new one, on
another cluster whose hardware satisfies the deployment's device selectors and
that isn't repelling the replica. The replica competes with every other waiting
replica by priority, so it can preempt lower-priority work on the clusters that
remain. It keeps its name, and its model reloads on the new cluster. The
deployment's other replicas keep serving while one moves.

When every other cluster is full or tainted, the replica waits until capacity
frees up. It counts in the deployment's `status.replicas.waiting`, and
`ReplicasScheduled` is False with the reason the replica's binding gives, so a
drain that can't finish is visible rather than silent. The deployment isn't
`Ready` while a replica waits, but `ReplicasServing` is True as long as one
replica serves.

Under `NoSchedule`, only new placement is blocked. Running replicas don't move.

## Keep a deployment through a drain

To keep a critical deployment on a cluster through a drain, an ML team gives it
a matching toleration under `spec.template.spec.tolerations`. A replica that
tolerates a cluster's `NoSchedule` taint can still be placed there, and one that
tolerates a `NoExecute` taint isn't moved when that taint is applied.

```yaml {nocopy=true}
apiVersion: modelplane.ai/v1alpha1
kind: ModelDeployment
spec:
  replicas: 2
  template:
    spec:
      tolerations:
      - key: modelplane.ai/maintenance
        operator: Exists    # Exists ignores value; Equal matches key and value
      # engines unchanged
```

A toleration matches a taint by `key` and `effect`. `operator: Exists` matches
any value for the key, while the default `Equal` matches key and value together.
An empty `key` with `Exists` tolerates every taint on the cluster. An empty
`effect` matches both effects. A replica is placed on, or left on, a tainted
cluster only when it tolerates every taint on the cluster.

## Confirm the drain

Modelplane doesn't publish a per-cluster replica count. Check a drain the way
you check a drained node, by listing the
[bindings]({{< ref "/platform/fleet-scheduler.md#bindings" >}}) that place
replicas on the cluster:

```bash
kubectl get modelreplicabindings -A -l modelplane.ai/cluster=gke-us-east
```

A replica draining shows `ClusterUnsuitable` in the `DRAINING` column. A replica
waiting for a new cluster has no `modelplane.ai/cluster` label on its binding,
so it doesn't appear. Once that returns nothing, or only replicas that tolerate
the taint and are meant to stay, the drain is done. The cluster still refuses
deletion while a replica is placed on it, an `InferenceGateway` runs on it, a
`ModelService` routes through such a gateway, or a `ModelCache` stages onto it.
A taint doesn't move a cache. Narrow its `clusterSelector` to take it off the
cluster.
