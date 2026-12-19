---
layout: post
title: 'llm-d Deep Dive T01: Gateway API and the Inference Extension'
date: 2026-12-08 18:14:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/t01-gateway-api-inference-extension/
series: llm-d Deep Dive
series_id: T01
series_part: Part 2 Architecture
description: How Kubernetes turns "a model" into something a gateway can route to. Gateway API provides a role-based routing model, the Inference Extension adds the InferencePool at one of its extension points, and the choice of pod is handed to an external Endpoint Picker.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [M02 What llm-d is](/llm-d-series/m02-what-is-llm-d/)
>
> In one sentence: how Kubernetes turns "a model" into something a gateway can route to. Gateway API provides a role-based routing model, the Inference Extension adds the InferencePool at one of its extension points, and the choice of pod is handed to an external Endpoint Picker.

## 1. What problem it solves

Forget llm-d for a moment. Say you run 8 vLLM replicas of Qwen3-32B on Kubernetes. The obvious setup is a Service with an Ingress in front, spreading traffic round-robin or by least connections. That works for ordinary web services. For LLM inference it has three problems:

- **Requests differ wildly in cost.** One request is a 50-token greeting, the next is a 30,000-token document. Spreading by connection count makes busy pods busier.
- **Pods are not interchangeable.** vLLM's prefix cache lives inside one pod. Sending the next turn of a conversation to the pod that already holds its prefix can cut TTFT (Time To First Token) several times over. A load balancer has no idea what each pod has cached.
- **A "model" is not a first-class object.** A Service only says "these pods, this port". There is nowhere to express priority, which model name to serve, or what to do when things break.

So there are two layers to the problem. First, the cluster needs a backend object that understands inference better than a Service does, so that gateway routing rules can point at it. Second, the logic that picks a pod needs live state from the model servers, and that logic does not belong inside every gateway vendor's codebase. Gateway API provides the framework for the first layer. The Gateway API Inference Extension (GAIE) adds inference-specific objects to that framework, and outsources the second layer to an external service called the Endpoint Picker (EPP).

## 2. How it works

### 2.1 From Ingress to Gateway API

Ingress is Kubernetes' original L7 entry API. It packs hosts, paths, TLS and the backend Service into one object. Anything beyond those fields (timeouts, retries, header-based routing, traffic splitting) has to come from annotations that each controller defines on its own. The same Ingress has to be rewritten when you switch implementations, and app developers and cluster operators edit the same object, which makes permissions awkward.

Gateway API is the next-generation entry API from Kubernetes SIG Network. Its core resources live in `gateway.networking.k8s.io/v1`. The key design choice is **one resource per role**:

| Role | Resource | Concern |
|---|---|---|
| Infrastructure provider | `GatewayClass` | Which gateway implementations exist in this cluster, e.g. `istio`, `agentgateway` |
| Cluster operator | `Gateway` | Which ports, protocols and certificates to listen on, and which namespaces may attach routes |
| Application developer | `HTTPRoute` and other routes | Which paths or headers go to which backends, with what weights |

![Ingress compared with Gateway API](/images/llm-d-series/t01-gateway-api-inference-extension/t01-ingress-to-gateway-api.svg)

The three are tied together by references: `Gateway.spec.gatewayClassName` names a GatewayClass, `HTTPRoute.spec.parentRefs` names a Gateway, and `HTTPRoute.spec.rules[].backendRefs` names backends. Gateway API deliberately leaves extension points open: a GatewayClass can carry implementation-specific parameters, route rules can attach filters, and **`backendRef` is not tied to one type**. With an explicit `group` and `kind`, a backend can be something other than a Service, as long as the gateway implementation knows how to handle it. That is the door the Inference Extension walks through.

### 2.2 What the Inference Extension adds

GAIE is a subproject of Kubernetes SIG Network (repository `kubernetes-sigs/gateway-api-inference-extension`). llm-d pins v1.6.2, see llm-d-router's [`go.mod`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/go.mod#L63-L64) and the [kustomization](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/test/e2e/artifacts/components/crds-gie/kustomization.yaml) the tests use to install CRDs. At this version the GAIE repository keeps only one stable API: `InferencePool`.

Think of `InferencePool` (`inference.networking.k8s.io/v1`) as "a Service for inference". Its spec has just four fields ([type definition](https://github.com/kubernetes-sigs/gateway-api-inference-extension/blob/v1.6.2/api/v1/inferencepool_types.go), and the [API reference](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/api-reference/inferencepool.md) in the llm-d docs):

- `selector`: picks model server pods by label in the same namespace. To stay translatable into a Service it supports only `matchLabels`, and the CRD makes `matchLabels` required.
- `targetPorts`: 1 to 8 ports. Every `podIP:port` pair counts as its own endpoint, which matters when one pod runs several vLLM instances, for example with data parallelism.
- `appProtocol`: `http` (default) or `kubernetes.io/h2c`, the latter for gRPC model servers.
- `endpointPickerRef`: the EPP's Service and port, plus `failureMode`, either `FailOpen` or `FailClose`. The API default is `FailClose`.

In llm-d the `InferencePool` plays two roles at once ([inferencepool.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/inferencepool.md)). For the EPP, it is the list of pods to choose from. For the gateway controller, it says which EPP to wire up as the ext_proc filter, and what to do if that EPP is down.

The InferencePool's `status.parents` is written back by the gateway controller, one entry per Gateway that references the pool, with `Accepted` and `ResolvedRefs` conditions. Look here first when routing does not work: an empty `status.parents` means no gateway controller has claimed the pool, usually because the GatewayClass is wrong or the implementation has not enabled inference extension support (Istio, for example, needs `ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true`; see llm-d's [Istio doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/gateway/istio.md)). GAIE's experimental group `inference.networking.x-k8s.io/v1alpha1` also has an `InferencePoolImport`, which brings in pools exported from other clusters in multi-cluster setups ([type definition](https://github.com/kubernetes-sigs/gateway-api-inference-extension/blob/v1.6.2/apix/v1alpha1/inferencepoolimport_types.go)). The llm-d guides do not use it today, so this article leaves it aside.

Early GAIE also had an `InferenceModel` resource describing how important a model name was and how to split its traffic. It evolved into `InferenceObjective` and `InferenceModelRewrite`, and both moved out of GAIE into the llm-d-router repository. The GAIE v1.6.2 [README](https://github.com/kubernetes-sigs/gateway-api-inference-extension/blob/v1.6.2/README.md) and the llm-d-router [README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/README.md) both say it plainly: the EPP code and these two APIs moved to llm-d-router, and the Body Based Router (BBR) moved to llm-d-inference-payload-processor, the IPP we meet later. GAIE keeps the `InferencePool` API, the Endpoint Picker Protocol, a lightweight EPP (LWEPP) and the conformance tests. Their API group is now `llm-d.ai` ([`apix/`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/apix), CRDs under [`config/crd/bases`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/crd/bases)):

- `InferenceObjective`: assigns a `priority` to a class of requests and targets one or more InferencePools through `poolRefs` or `poolSelector`. A request names its objective with the `x-llm-d-inference-objective` header, and the EPP's flow control queues it accordingly ([type definition](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/apix/v1/inferenceobjective_types.go)). The CRD serves both `v1` and `v1alpha2`, stores `v1alpha2`, and marks `v1alpha2` as deprecated.
- `InferenceModelRewrite` (`llm-d.ai/v1alpha2`): matches the `model` field in the request body exactly and rewrites it to one or more weighted target model names, for canaries and A/B tests ([type definition](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/apix/v1alpha2/inferencemodelrewrite_types.go)).

The old copies of these resources in the `inference.networking.x-k8s.io` group are no longer supported (llm-d-router [RELEASE-NOTES](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/RELEASE-NOTES.md), 2026-10-01 entry). Many older tutorials still use `InferenceModel`, so copying them will not work.

![InferencePool and related resources](/images/llm-d-series/t01-gateway-api-inference-extension/t01-inference-resources.svg)

Note the two line styles in Figure 2. The Gateway, HTTPRoute and `endpointPickerRef` chain is read by the **gateway controller**, which turns it into proxy configuration. `selector` and `poolRefs` are read by the **EPP**. The gateway controller does not care about the priority of individual requests.

### 2.3 Where the Endpoint Picker idea comes from

In ordinary load balancing, picking a backend happens inside the proxy process. Envoy has round robin, least request, ring hash and so on, all fed by generic signals such as connection counts and health. Inference needs entirely different signals: queue length on each pod, KV cache usage, which prefixes are cached, and sometimes a tokenized prompt before any of that can be computed. Putting this logic into every gateway's C++ or Rust code is not realistic.

GAIE's answer is to make endpoint picking an **external service** and to define the protocol between it and the proxy, the [Endpoint Picker Protocol](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/v1.6.2/docs/proposals/004-endpoint-picker-protocol). The main points:

- The EPP must implement Envoy's External Processing (ext_proc) gRPC service and support streaming mode.
- Once it has picked, the EPP writes `ip:port` into the `x-gateway-destination-endpoint` request header and into the `dynamic_metadata` of its ext_proc response, under the namespace `envoy.lb` by default. It may list several endpoints separated by commas; on retry, the proxy walks down the list in order.
- The proxy may narrow the candidates with `x-gateway-destination-endpoint-subset` under the `envoy.lb.subset_hint` namespace.
- With no usable endpoint the EPP returns 503. When it decides to drop a request, for example a low-priority request under overload, it returns 429.
- On the response path, the proxy tells the EPP which endpoint actually served the request through `x-gateway-destination-endpoint-served`.

In llm-d-router these keys are defined in [`pkg/epp/metadata/consts.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/metadata/consts.go#L25-L40). The ext_proc details are the subject of the next article, [T02](/llm-d-series/t02-envoy-ext-proc/). For now, remember the division of labor: **the gateway handles connections, TLS, route matching and forwarding; the EPP answers one question, which `ip:port` should get this request.**

![Control plane and data path](/images/llm-d-series/t01-gateway-api-inference-extension/t01-control-and-data-path.svg)

Figure 3 separates the control plane from the data path. On the control plane, the gateway controller (Istio, agentgateway, GKE and others) reads HTTPRoutes and InferencePools from the API server and configures the proxy so that requests hitting this route go through ext_proc first, with this EPP as the ext_proc server. The EPP watches the InferencePool and pods on its own and scrapes each pod's metrics. On the data path, the proxy parks the request, hands it to the EPP, gets back an `ip:port`, and connects straight to that pod.

## 3. Compared with the alternatives

| Approach | Can it express an "inference backend"? | Can pod choice use model server state? | Portability |
|---|---|---|---|
| Service + Ingress | No, only a Service | No, only the implementation's built-in algorithms | Annotations differ per vendor |
| Gateway API with Service backends | No | No; weights work, but per-pod choice is still generic | Good |
| Service mesh (e.g. Istio DestinationRule) | No | Limited to generic policies such as locality and consistent hashing | Tied to one mesh |
| Write your own inference proxy | Yes | Yes | You maintain TLS, pooling, retries, observability and every other L7 feature |
| Gateway API + InferencePool + EPP | Yes | Yes, the EPP reads live metrics and prefix cache state | Standard API, several gateway implementations |

The trade-off in the last row: reuse a mature L7 proxy, and put the inference-specific intelligence in an external process that can evolve on its own. The cost is one extra inter-process call per request and one more stateful service to run. [T02](/llm-d-series/t02-envoy-ext-proc/) covers that overhead and the failure handling.

## 4. How llm-d uses it

### 4.1 Two modes on Kubernetes

The llm-d docs call the proxy plus the EPP the llm-d Router ([router/README.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/README.md)). On Kubernetes it has two deployment modes ([proxy.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/proxy.md)):

- **Gateway mode**, also called the Inference Gateway. It uses the full set of Gateway API resources from this article, with the gateway provided by Istio, agentgateway, Envoy AI Gateway, NGINX Gateway Fabric, GKE Gateway and others. One Gateway can host inference routes and ordinary Service routes side by side, and one HTTPRoute can split traffic across several InferencePools by weight. This suits shared entry points, canaries and multi-cluster setups. All of it is `K8s`-only.
- **Standalone mode**. Envoy runs as a sidecar in the same pod as the EPP, ext_proc goes over localhost, and no Gateway, HTTPRoute or gateway controller is needed. The llm-d-router standalone Helm chart renders a static Envoy config. It suits clusters still on classic Ingress, testing, batch jobs and RL training pipelines. The EPP can still discover pods through an InferencePool, or skip the InferencePool and select pods by label with the `--endpoint-selector` and `--endpoint-target-ports` flags ([options.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/server/options.go#L223-L234)).

The InferencePool template that the llm-d-router chart renders is in [`_inferencepool.yaml`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/routerlib/templates/_inferencepool.yaml). It defaults `failureMode` to `FailOpen`, the opposite of the GAIE API default `FailClose`: llm-d prefers to keep serving while the EPP is briefly unavailable, at the cost of losing smart scheduling and flow control during that window.

Multi-model setups add one more layer in front of the InferencePools. The IPP (Inference Payload Processor) reads `model` from the request body and writes an `X-Gateway-Base-Model-Name` header, and HTTPRoutes match on that header to pick an InferencePool (the [multi-model-routing HTTPRoutes](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/multi-model-routing/manifests/httproutes.yaml)). [M05](/llm-d-series/m05-payload-processor/) covers this layer in depth.

### 4.2 What replaces it without Kubernetes

Gateway API, InferencePool and InferenceObjective are all Kubernetes CRDs. Outside Kubernetes none of them exist, but llm-d's logical components are the same: one L7 proxy, one EPP, some model servers. The [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md) maps them:

- **Instead of Gateway + HTTPRoute**: a hand-written [`envoy.yaml`](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/envoy/envoy.yaml). It listens on 8081, sends every request through ext_proc (the EPP at `127.0.0.1:9002`), then hands it to an `ORIGINAL_DST` cluster that uses `original_dst_lb_config.http_header_name: x-gateway-destination-endpoint` to decide which host to connect to, based on the header the EPP wrote.
- **Instead of the InferencePool selector**: the EPP's `file-discovery` plugin reads an `endpoints.yaml` listing each vLLM's name, IPv4 address, port and labels. With `watchFile: true` it reloads after an atomic file swap ([plugin README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/datalayer/discovery/file/README.md)). It only accepts literal IPs and does not resolve hostnames. The plugin targets bare metal, Slurm, Ray and local development.
- **Instead of `endpointPickerRef.failureMode`**: the Envoy ext_proc filter's own `failure_mode_allow` field. The guide's envoy.yaml does not set it, so it takes Envoy's default of `false`, which amounts to FailClose.
- **No replacement for InferenceObjective or InferenceModelRewrite**: the [No-Kubernetes doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md) explicitly lists three things as out of scope: `InferenceObjective`-driven flow control, the `InferenceModelRewrite` model-name rewriter, and `PodMonitor`-based Prometheus discovery (use static `scrape_configs` instead). Scoring, prefix-cache affinity, saturation-based admission and the EPP's own metrics all still work.
- `--pool-name` and `--pool-namespace` are still passed, but only as labels on metrics and logs. They do not point to any Kubernetes object.

![Three ways to deploy](/images/llm-d-series/t01-gateway-api-inference-extension/t01-k8s-and-non-k8s.svg)

## 5. Try it

This experiment needs only a Kubernetes cluster that can install CRDs (kind is fine). No GPU and no gateway implementation. The goal is to see the shape of these resources yourself and confirm that the YAML in this article passes API server validation. Running the full request path needs a gateway implementation and an EPP; follow the [optimized-baseline guide](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline), or jump to the [no-Kubernetes experiment in T02](/llm-d-series/t02-envoy-ext-proc/#5-try-it).

Step one: install CRDs that match llm-d's pinned versions. That means Gateway API (llm-d-router depends on v1.6.3), the GAIE v1.6.2 InferencePool, and the `llm-d.ai` CRDs that ship with llm-d-router.

```bash
kind create cluster --name gaie-demo
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.6.3/standard-install.yaml
kubectl apply -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml
ROUTER=https://raw.githubusercontent.com/llm-d/llm-d-router/c01ba3994606ac4f0d312386f4b95a3992f81c66
kubectl apply -f $ROUTER/config/crd/bases/llm-d.ai_inferenceobjectives.yaml
kubectl apply -f $ROUTER/config/crd/bases/llm-d.ai_inferencemodelrewrites.yaml

kubectl api-resources --api-group=inference.networking.k8s.io
kubectl api-resources --api-group=llm-d.ai
kubectl explain inferencepool.spec.endpointPickerRef.failureMode
```

Step two: save the minimal YAML below as `minimal.yaml`. It matches the pinned APIs: Gateway and HTTPRoute use `gateway.networking.k8s.io/v1`, InferencePool uses `inference.networking.k8s.io/v1`, InferenceObjective uses `llm-d.ai/v1`. `gatewayClassName: istio` and the label come from llm-d's [Istio recipe](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/recipes/gateway/istio/gateway.yaml); change them for another gateway implementation.

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: llm-d-inference-gateway
  labels:
    istio.io/enable-inference-extproc: "true"   # Istio only, drop for other implementations
spec:
  gatewayClassName: istio
  listeners:
  - name: http
    protocol: HTTP
    port: 80
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: qwen-route
spec:
  parentRefs:
  - group: gateway.networking.k8s.io
    kind: Gateway
    name: llm-d-inference-gateway
  rules:
  - matches:
    - path:
        type: PathPrefix
        value: /
    backendRefs:
    - group: inference.networking.k8s.io
      kind: InferencePool
      name: qwen-pool
---
apiVersion: inference.networking.k8s.io/v1
kind: InferencePool
metadata:
  name: qwen-pool
spec:
  selector:
    matchLabels:
      app: vllm
  targetPorts:
  - number: 8000
  endpointPickerRef:
    name: qwen-pool-epp        # the EPP Service, usually created by the llm-d-router Helm chart
    port:
      number: 9002             # ext_proc gRPC port
    failureMode: FailOpen      # the API default is FailClose
---
apiVersion: llm-d.ai/v1
kind: InferenceObjective
metadata:
  name: interactive
spec:
  priority: 10
  poolRefs:
  - name: qwen-pool
```

```bash
kubectl apply -f minimal.yaml
kubectl get gateway,httproute,inferencepool,inferenceobjective
kubectl get inferencepool qwen-pool -o yaml   # status.parents stays empty without a gateway controller
```

Try two negative cases to watch CRD validation catch mistakes: change `failureMode` to `FailClosed` (with a d), or replace `selector.matchLabels` with `matchExpressions`. Both are rejected by `kubectl apply`. The first one is worth remembering: the llm-d-router chart README lists the options as `[FailOpen, FailClosed]`, while the CRD enum is `FailOpen;FailClose`.

Clean up with `kind delete cluster --name gaie-demo`.

## 6. Summary

- Gateway API splits the entry point by role into GatewayClass, Gateway and HTTPRoute, and leaves `backendRef` open for extension.
- GAIE uses that opening to add `InferencePool`: selector and targetPorts define the model servers, `endpointPickerRef` points to the EPP, and `failureMode` decides what happens when the EPP is unavailable.
- Pod selection lives in the external EPP. Proxy and EPP talk ext_proc, and the answer comes back in the `x-gateway-destination-endpoint` header and `envoy.lb` metadata.
- `InferenceObjective` and `InferenceModelRewrite` now live in llm-d-router under the `llm-d.ai` API group.
- All of this is Kubernetes. Without Kubernetes, a static Envoy config plus the EPP's `file-discovery` plugin gives the same logical structure.

This article is background for the "gateway" and "InferencePool" parts of [M03 The journey of one request](/llm-d-series/m03-request-journey/). [M04](/llm-d-series/m04-router-epp/) goes inside the EPP, and [M05](/llm-d-series/m05-payload-processor/) explains how the IPP picks a pool before the InferencePool is reached.

## 7. Further reading

- [Gateway API documentation](https://gateway-api.sigs.k8s.io/), especially "Roles and personas"
- [Gateway API Inference Extension documentation](https://gateway-api-inference-extension.sigs.k8s.io/)
- GAIE proposals: [002 API design](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/v1.6.2/docs/proposals/002-api-proposal), [004 Endpoint Picker Protocol](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/v1.6.2/docs/proposals/004-endpoint-picker-protocol), [0683 EPP architecture](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/v1.6.2/docs/proposals/0683-epp-architecture-proposal)
- llm-d docs: [InferencePool](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/inferencepool.md), [Proxy](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/proxy.md), [Installing Gateway API CRDs](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/gateway/install-crds.md), [No-Kubernetes deployment](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md)
{% endraw %}

{% include llm-d-series-nav.html %}
