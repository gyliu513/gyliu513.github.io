---
layout: post
title: 'llm-d Deep Dive M05: One endpoint, many models: the IPP'
date: 2026-12-19 11:27:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m05-payload-processor/
series: llm-d Deep Dive
series_id: M05
series_part: Part 3 Core Components
description: A few base models and dozens of LoRA adapters share one OpenAI-compatible endpoint because the IPP reads the request body and decides "which pool", and the EPP then decides "which pod in that pool".
---

{% include llm-d-series-header.html %}

{% raw %}
> Before this: [M04 Which pod gets the request: the Router and EPP](/llm-d-series/m04-router-epp/), [T02 Envoy ext_proc](/llm-d-series/t02-envoy-ext-proc/)
>
> In one sentence: a few base models and dozens of LoRA adapters share one OpenAI-compatible endpoint because the IPP reads the request body and decides "which pool", and the EPP then decides "which pod in that pool".

## Where this article sits in the overview

![llm-d at a glance: the journey of one request](/images/llm-d-series/common/llm-d-overview.svg)

This article covers the box labeled M5 in the top left of the overview, the "IPP payload processor", and how it works with the gateway proxy and the EPP. The EPP from M04 only answers "which pod inside one pool". Here we take one step back: before the request has a pool at all, who reads the body and who makes the call?

## 1. The problem: one URL, dozens of model names

Picture an internal platform that exposes one OpenAI-compatible URL, `https://llm.example.com/v1/chat/completions`. Behind it sit two base models: `Qwen/Qwen3-32B` on 8 replicas for chat and `deepseek/DeepSeek-r1` on 4 replicas for reasoning-heavy work. On top of Qwen there are 30 LoRA (Low-Rank Adaptation) adapters such as `food-review-1` and `travel-assistant`, one per internal team. The client knows exactly one thing: put `"model": "food-review-1"` in the request body.

Ordinary L7 routing falls short here. The OpenAI API path is the same for every model, `/v1/chat/completions`, so you cannot split traffic by path. The model name lives inside the JSON body, while most gateways route only on path and headers. Even if the gateway could read the body, the name `food-review-1` does not say which base model it belongs to; someone has to maintain an adapter-to-base-model mapping. And because teams keep adding adapters, that mapping cannot be baked into the gateway's routes, or every new adapter means a route change.

Some users want to go further. The client does not want to name a model at all; it sends `"model": "auto"` and expects the platform to pick one based on cost or current load. That is no longer "route by name", it is "choose the model for the client".

llm-d handles both with the IPP (Inference Payload Processor). The code lives in the [llm-d-inference-payload-processor](https://github.com/llm-d/llm-d-inference-payload-processor/tree/373c6b25056a848be71792395ce4add108d9d682) repository. It started life as BBR (Body Based Routing) in the Gateway API Inference Extension, outgrew the name, and moved to the llm-d organization; the motivation is in [proposals/llm-d-inference-payload-processor.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/proposals/llm-d-inference-payload-processor.md).

## 2. The idea: two-level routing

Split "who should serve this request" into two questions and give each to a different component:

![Two-level routing. IPP picks the pool, EPP picks the pod](/images/llm-d-series/m05-payload-processor/fig1-two-level-routing.svg)

The first level is the pool level. Each InferencePool (a group of model servers running the same base model) serves exactly one base model plus its LoRA adapters. The IPP reads the full request body, takes the `model` field, looks up `food-review-1` in its mapping, finds `Qwen/Qwen3-32B`, and writes the header `X-Gateway-Base-Model-Name: Qwen/Qwen3-32B`. The gateway proxy sees the new header and its route rules send the request to `qwen-pool`.

The second level is the endpoint level. Once the request reaches `qwen-pool`, that pool's own EPP (Endpoint Picker) runs the filter, scorer and picker steps from M04 and chooses a pod. The EPP does not rewrite the model name, so vLLM on the pod still sees `food-review-1` and serves it with the matching LoRA.

The [IPP architecture doc](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/architecture.md) summarizes the split in a table. In our own words:

| | IPP | EPP (llm-d-router) |
|---|---|---|
| Question | Which pool | Which pod in the pool |
| Signal | Request and response payload (model name, body fields) | Pool state (KV cache, load, priority) |
| Hook | ext_proc, before routing | ext_proc, as the InferencePool's backend extension |
| Deployment | One per gateway | One per pool |

Each side stays simple. The IPP does not need pod load, and the EPP does not need to know how many models exist. A new LoRA only touches the mapping, not the routes; a new base model is one more pool plus one more route rule.

The pattern "read the body, set a header, let the proxy re-route" has nothing to do with Kubernetes. On Kubernetes the route rules are Gateway API HTTPRoutes; elsewhere they live in the proxy's own route table, for example `headers` matches in a static Envoy config. Section 3.6 goes into this.

## 3. Implementation

### 3.1 The IPP is an ext_proc service

The IPP implements Envoy's [External Processing (ext_proc)](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/ext_proc_filter) gRPC protocol, covered in T02. The proxy streams request headers, request body, response headers, response body and so on to the IPP, which replies with mutations. By default the gRPC port is 9004, the health port 9005 and the Prometheus metrics port 9090 (see [pkg/server/options.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/server/options.go)).

Two details make or break it. First, the request body must be sent in `FULL_DUPLEX_STREAMED` mode, because the IPP needs the whole body to parse the JSON. Second, after processing the body the IPP sets `ClearRouteCache: true` in its reply ([pkg/handlers/request.go line 132](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/handlers/request.go#L132)). Envoy caches the route match for a request; without clearing it, a header added later such as `X-Gateway-Base-Model-Name` may not change the chosen route. Once the cache is cleared Envoy re-matches on the new headers, which is what makes "read the body first, then pick the pool" work. For the same reason the IPP also resets `Content-Length` after rewriting a body, so the upstream sees a length that matches the new payload.

Every enabled ext_proc event costs one more round trip between proxy and IPP. A routing-only deployment can turn off all response events; the Helm chart exposes the six switches as `provider.supportedEvents`.

### 3.2 Processing pipeline and plugins

The IPP framework holds no opinions; plugins do all the work, declared in a YAML file called `PayloadProcessorConfig`. The API types are in [apix/config/v1alpha1/payloadprocessorconfig_types.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/apix/config/v1alpha1/payloadprocessorconfig_types.go) and the `apiVersion` is `llm-d.ai/v1alpha1`. It is not a real CRD (CustomResourceDefinition); it only borrows the Kubernetes decoder, and validation happens in the loader at startup. The shape mirrors the EPP's `EndpointPickerConfig`: every plugin is instantiated once under the top-level `plugins` list and referenced by name elsewhere.

![The IPP processing pipeline and data layer](/images/llm-d-series/m05-payload-processor/fig2-ipp-pipeline.svg)

A request passes through these stages ([pkg/handlers/request.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/handlers/request.go), [response.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/handlers/response.go)):

1. `preProcessing`: global, runs before a profile is chosen.
2. `profilePicker`: picks one profile. With exactly one profile and no picker configured, the loader enables `single-profile-picker`; with several profiles and no picker, startup fails.
3. The selected profile's `request` plugins, in declared order.
4. The request goes through the proxy and the EPP to a model server.
5. The selected profile's `response` plugins.
6. `postProcessing`: global, on the response path.

A profile is a named set of request and response plugins, and each request runs exactly one. That lets one IPP deployment treat different classes of traffic differently. One caveat: the IPP repo's architecture.md and configuration.md describe the pre and post stages as "reserved, not yet invoked", but at the pinned commit `HandleRequestBody` already calls the pre-processors and the response path calls the post-processors. The docs lag the code.

Plugins are classified by the interface they implement, defined in [pkg/framework/interface/requesthandling/plugins.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/interface/requesthandling/plugins.go) and [modelselector/plugins.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/interface/modelselector/plugins.go): `RequestProcessor` mutates the request; `ResponseProcessor` runs once the full response body has arrived (and forces response buffering); `ResponseChunkProcessor` handles streamed chunks one by one (and cannot share a profile with a `ResponseProcessor`); `ResponseHeadersProcessor` runs only at the response-headers phase (works for streaming and non-streaming); `ProfilePicker` picks a profile; and `Filter`, `Scorer` and `Picker` form the model selection pipeline.

The plugins registered by the default runner are listed in [registerInTreePlugins in cmd/runner/runner.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/cmd/runner/runner.go#L293):

| Category | Plugin type | What it does |
|---|---|---|
| Request | `body-field-to-header` | Copies a body field into a header; parameters `fieldName`, `headerName` |
| Request | `base-model-to-header` | Maps a model or LoRA name to its base model and writes `X-Gateway-Base-Model-Name` |
| Request | `model-selector` | Entry point of the model selection framework; runs Filter, Score, Pick |
| Profile picker | `single-profile-picker` | Auto-enabled when there is one profile |
| Filter | `model-group-name-filter` | Filters on the `model` field: `auto` keeps all, `auto/<group>` keeps that group, anything else matches exactly |
| Scorer | `inflight-requests-scorer` | Fewer in-flight requests, higher score |
| Scorer | `costguard` | Scores by the observed per-request cost, with epsilon-greedy exploration |
| Scorer | `session-affinity` | Keeps a session on the model it used last time |
| Picker | `max-score-picker`, `random-picker`, `weighted-random-picker` | Highest score, uniform random, score-weighted random |
| Data layer | `request-metadata-extractor`, `model-cost-extractor`, `model-config-datasource` | See section 3.5 |
| Response | `model-name-to-header` | Writes the model that was actually selected into a response header |

The repo also contains `cost-scorer`, which ranks by input-token price only. It exists in source but the default runner does not register it, so you would need your own runner build. `costguard` is its successor.

### 3.3 Routing by model name: base-model-to-header and the mapping

Multi-pool routing needs just two plugins. Both the Helm chart's default config ([templates/config.yaml](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/config/charts/payload-processor/templates/config.yaml)) and the built-in default used when no config is passed ([pkg/config/loader/defaults.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/config/loader/defaults.go)) are this:

```yaml
apiVersion: llm-d.ai/v1alpha1
kind: PayloadProcessorConfig
plugins:
- type: body-field-to-header
  parameters:
    fieldName: model
    headerName: X-Gateway-Model-Name
- type: base-model-to-header
profiles:
- name: default
  plugins:
    request:
    - pluginRef: body-field-to-header
    - pluginRef: base-model-to-header
```

`base-model-to-header` gets its mapping from ConfigMaps labeled `inference.llm-d.ai/ipp-managed: "true"`. Each ConfigMap describes one base model and its adapters:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: qwen-model-mapping
  labels:
    inference.llm-d.ai/ipp-managed: "true"
data:
  baseModel: "Qwen/Qwen3-32B"
  adapters: |
    - food-review-1
    - travel-assistant
```

Inside the plugin a controller-runtime reconciler watches these ConfigMaps ([configmap_reconciler.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/plugins/requesthandling/basemodelextractor/configmap_reconciler.go)), so adds, edits and deletes take effect live, with no IPP restart. An unknown model name produces an empty header value, so your route rules need a fallback. Model names must be globally unique across all pools; if the same name shows up in two ConfigMaps, routing becomes ambiguous.

On Kubernetes the route rules are plain HTTPRoutes with an exact header match and an InferencePool backend. [guides/multi-model-routing](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/multi-model-routing) has the full manifests; one of them:

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: qwen-route
spec:
  parentRefs:
  - name: llm-d-inference-gateway
  rules:
  - matches:
    - headers:
      - name: X-Gateway-Base-Model-Name
        value: Qwen/Qwen3-32B
    backendRefs:
    - group: inference.networking.k8s.io
      kind: InferencePool
      name: qwen-pool
```

The guide warns specifically against `httpRoute.create=true` when deploying the InferencePools: a pool's own catch-all route would conflict with header-based routing.

### 3.4 The model selection framework: Filter, Score, Pick

[Proposal 043](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/proposals/043-model-selection-framework/README.md) takes the upstream scheduler's Filter, Scorer and Picker pattern and applies it one level up. The upstream scheduler picks an endpoint; this framework picks a model. The proposal is still marked Proposed, but the framework and several plugins are already usable on main.

![The model selection framework, Filter → Score → Pick](/images/llm-d-series/m05-payload-processor/fig3-model-selector.svg)

Here is how it runs. `model-selector` sits in a profile's `request` list as an ordinary request plugin. Filter, Scorer and Picker references in the same list are not executed as request plugins; the loader attaches them to the `model-selector` pipeline by interface ([buildProfiles and buildModelSelector in configloader.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/config/loader/configloader.go#L213)). At request time `model-selector` reads every candidate model from the datastore, runs the Filters, has each Scorer return a score in [0, 1], combines them using each reference's `weight`, and lets the single Picker choose. The chosen name is written back into the body's `model` field and also stored in CycleState (per-request state shared between plugins). Later plugins run as usual, as if the client had asked for that model in the first place.

A few rules to remember. Every Scorer reference must carry a `weight` or the config fails to load. If no Picker is referenced, `max-score-picker` is added. If the Filters leave zero candidates, the request fails. If the datastore holds no candidates at all, `model-selector` returns an error, so you must configure a data source. `max-score-picker` tends to pile traffic onto one model when many concurrent requests get identical scores; `weighted-random-picker` uses A-Res weighted sampling to balance "follow the score" against "spread the load".

Order in the `request` list matters. `base-model-to-header` reads whatever `model` is in the body at that moment, so it must come after `model-selector`; otherwise it maps `auto` and gets an empty value. The full example in the IPP repo's plugins.md happens to put it first, so be careful if you copy it.

### 3.5 The data layer

Things a Scorer needs, like "how many requests are in flight for each model" or "what did each request actually cost", are cross-request state. The data layer maintains them, decoupled from the request path. Data-layer plugins can only be referenced from the top-level `datalayer` section, never from a profile. There are three kinds:

- Extractors are event driven. The framework emits a `RequestEvent` after the request plugins finish and a `ResponseEvent` when response body handling starts; events go through a buffered channel, non-blocking, to every Extractor. `request-metadata-extractor` keeps per-model in-flight counts for `inflight-requests-scorer`. `model-cost-extractor` turns the response's `usage.prompt_tokens` and `usage.completion_tokens` into a dollar cost per request and keeps a t-digest of them for `costguard`.
- DataSources watch an external source. `model-config-datasource` reads a JSON file (parameter `modelsPath`) listing model names, input and output prices per million tokens, and model groups, and it watches the file's directory to keep the datastore in sync. It defines the candidate set for `model-selector`.
- Collectors poll on a timer. None ship in tree yet.

### 3.6 Integration modes: Istio, GKE, None

![Three integration modes](/images/llm-d-series/m05-payload-processor/fig4-integration-modes.svg)

You deploy one IPP per gateway. The Helm chart ([config/charts/payload-processor](https://github.com/llm-d/llm-d-inference-payload-processor/tree/373c6b25056a848be71792395ce4add108d9d682/config/charts/payload-processor)) generates different proxy-side resources depending on `provider.name`:

- `istio`: an `EnvoyFilter` that inserts the ext_proc filter at the front of the target Gateway's filter chain (`INSERT_FIRST`), so the IPP runs before the InferencePool's EPP, plus a `DestinationRule` for the IPP Service. You can move the insertion point with `provider.istio.envoyFilter.operation` and `anchorSubFilter`.
- `gke`: a `GCPRoutingExtension` that registers the IPP as a GKE Gateway routing extension, plus a `HealthCheckPolicy`.
- `none` (the chart default): only the Deployment, Service, config ConfigMap and RBAC (Role-Based Access Control) rules. Wiring the proxy is up to you. The multi-model-routing guide's "for standalone (no gateway), omit `provider.name`" refers to this mode.

The first two are Kubernetes-only. In `none` mode any proxy that speaks ext_proc can front the IPP, as long as three things hold: the request body uses `FULL_DUPLEX_STREAMED`; the proxy lets ext_proc clear the route cache and re-matches afterwards; and the route table matches on `X-Gateway-Base-Model-Name`. The IPP repo's own e2e environment does exactly this with a plain static Envoy config ([deploy/environments/dev/e2e-infra/envoy.yaml](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/deploy/environments/dev/e2e-infra/envoy.yaml)), with no Gateway API and no InferencePool. An excerpt (the router filter's typed_config and the cluster definitions are left out):

```yaml
http_filters:
  - name: envoy.filters.http.ext_proc
    typed_config:
      "@type": type.googleapis.com/envoy.extensions.filters.http.ext_proc.v3.ExternalProcessor
      grpc_service:
        envoy_grpc:
          cluster_name: ext_proc_cluster   # points at the IPP on port 9004
      processing_mode:
        request_header_mode: SEND
        request_body_mode: FULL_DUPLEX_STREAMED
        response_header_mode: SKIP
        response_body_mode: NONE
  - name: envoy.filters.http.router
route_config:
  virtual_hosts:
    - name: backend
      domains: ["*"]
      routes:
        - match:
            prefix: "/"
            headers:
              - name: X-Gateway-Base-Model-Name
                string_match:
                  exact: "ipp-test-llama"
          route:
            cluster: llama_cluster
```

In this config each model maps straight to an ordinary Envoy cluster, with no EPP. To add EPPs outside Kubernetes, start from the Envoy plus EPP setup in [guides/no-kubernetes-deployment](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment): put the IPP's ext_proc filter ahead of the EPP's, and run one EPP per base model. How to call a different EPP per route (for example with Envoy's per-route ext_proc overrides) has no ready-made example in the llm-d repos yet; treat that part as to be verified.

One limitation has to be stated plainly. At the pinned commit the IPP process unconditionally calls `ctrl.GetConfig()` and builds a controller-runtime manager at startup ([cmd/runner/runner.go line 159](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/cmd/runner/runner.go#L159)), and `base-model-to-header` can only read its mapping from ConfigMaps. So the proxy can live outside Kubernetes, but the IPP itself needs a reachable Kubernetes API. The EPP already has file-based discovery; the IPP has no equivalent "read the mapping from a file" plugin yet. `model-config-datasource` does read a file, but it feeds the model-selection candidates, not the base-model mapping.

### 3.7 Writing a custom plugin

[docs/create_new_plugin.md](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/create_new_plugin.md) walks through the whole flow using `body-field-to-header`. It boils down to four steps: define a struct that implements `TypedName()`; implement an extension-point interface, such as `RequestProcessor`'s `ProcessRequest(ctx, cycleState, request) error`; write a factory matching `plugin.FactoryFunc` (`func(name string, parameters json.RawMessage, handle Handle) (Plugin, error)`) that parses the parameters; and register it with `plugin.Register(typeName, factory)`. After that the type name can be used in a `PayloadProcessorConfig`. The Nemo Guardrails request and response guardrails mentioned in the migration proposal are a typical use of this.

### 3.8 Metrics

All IPP metrics carry the `ipp_` prefix ([pkg/metrics/metrics.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/metrics/metrics.go)): `ipp_success_total`, `ipp_body_field_not_found_total`, `ipp_plugin_duration_seconds` (by `extension_point`, `plugin_type`, `plugin_name`), `ipp_model_selector_e2e_duration_seconds`, `ipp_model_selector_attempt_total` (by `status`) and `ipp_request_ttft_seconds`, where TTFT is Time To First Token. The metrics endpoint has auth on by default (`--metrics-endpoint-auth=true`), so scrapers need Kubernetes credentials; outside Kubernetes set it to `false`. M15 covers these alongside the EPP metrics.

## 4. Try it

### 4.1 One endpoint, two pools, on kind

This experiment reuses the IPP repo's e2e manifests: one IPP, two `llm-d-inference-sim` simulators (no GPU needed) and a plain Envoy. Envoy adds a response header `x-ipp-routed-pool` that tells you which pool served the request. You need Docker, kind, kubectl and envsubst.

```bash
git clone https://github.com/llm-d/llm-d-inference-payload-processor.git && cd llm-d-inference-payload-processor
git checkout 373c6b25056a848be71792395ce4add108d9d682

kind create cluster --name ipp-demo
make image-build-local    # builds ghcr.io/llm-d/llm-d-inference-payload-processor:e2e
kind load docker-image ghcr.io/llm-d/llm-d-inference-payload-processor:e2e --name ipp-demo

export NAMESPACE=ipp-demo
export IPP_IMAGE=ghcr.io/llm-d/llm-d-inference-payload-processor:e2e
export SIM_IMAGE=ghcr.io/llm-d/llm-d-inference-sim:v0.9.0
kubectl create namespace $NAMESPACE
for f in deploy/components/ipp/rbac.yaml deploy/components/ipp/service.yaml \
         deploy/components/ipp/deployment.yaml \
         deploy/components/model-server/llama/deployment.yaml \
         deploy/components/model-server/deepseek/deployment.yaml \
         deploy/environments/dev/e2e-infra/envoy.yaml; do
  envsubst < $f | kubectl apply -f -
done
kubectl -n $NAMESPACE wait --for=condition=Available deploy --all --timeout=180s
kubectl -n $NAMESPACE port-forward svc/envoy 8081:8081 &

for m in ipp-test-llama llama-adapter-1 deepseek-adapter-2; do
  curl -s -o /dev/null -D - localhost:8081/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"$m\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}" \
    | grep -i x-ipp-routed-pool
done
```

You should see `llama`, `llama`, `deepseek`. The IPP Deployment passes no config file, so it runs the built-in default config, and the mapping comes from the `ipp-managed` ConfigMaps (`llama-adapters`, `deepseek-adapters`) shipped with the model server manifests. The simulators do not actually load those adapters, so the status code may not be 200, but the routing header already shows the IPP did its job. `kubectl -n ipp-demo logs deploy/payload-processor` shows its decisions. `make test-e2e` in the repo automates the same flow.

Then try two small changes. Add `- my-new-lora` to the `adapters` list of the `llama-adapters` ConfigMap and, without restarting anything, request `my-new-lora`: it should land on llama. Request a name that does not exist: the header is empty, Envoy's fallback route fires, and `x-ipp-routed-pool` reads `default`.

### 4.2 A config for automatic model selection

These Helm values turn on `auto` model selection. They use only plugins registered in the default runner, and the model list is rendered by the chart's `payloadProcessor.models` into `/config/models.json`:

```yaml
payloadProcessor:
  customConfig:          # the chart adds apiVersion and kind
    plugins:
    - type: model-config-datasource
      parameters:
        modelsPath: /config/models.json
    - type: request-metadata-extractor
    - type: model-selector
    - type: model-group-name-filter
    - type: inflight-requests-scorer
    - type: session-affinity
    - type: weighted-random-picker
    - type: base-model-to-header
    - type: model-name-to-header
    profiles:
    - name: auto
      plugins:
        request:
        - pluginRef: model-selector          # pick the model first, rewrite the body
        - pluginRef: model-group-name-filter
        - pluginRef: inflight-requests-scorer
          weight: 2
        - pluginRef: session-affinity
          weight: 1
        - pluginRef: weighted-random-picker
        - pluginRef: base-model-to-header    # then set the routing header from the new name
        response:
        - pluginRef: session-affinity        # remember which model this session used
    postProcessing:
      plugins:
      - pluginRef: model-name-to-header      # tell the client which model actually served it
    datalayer:
      extractors:
      - pluginRef: request-metadata-extractor
      datasources:
      - pluginRef: model-config-datasource
  models:
    models:
    - name: Qwen/Qwen3-32B
    - name: deepseek/DeepSeek-r1
    groups:
    - name: chat
      models: [Qwen/Qwen3-32B, deepseek/DeepSeek-r1]
```

A client sends `"model": "auto/chat"`. `model-group-name-filter` keeps the two models in the chat group, the one with fewer in-flight requests scores higher, follow-up requests with the same `x-session-id` lean toward the same model, and finally `base-model-to-header` sets the routing header from the chosen name so the HTTPRoute can send the request to the right pool. I checked the structure and every field against the source and chart templates at the pinned commit, but I have not run it on a real cluster; treat it as a starting point.

## 5. Limitations and what comes next

- The IPP cannot run without a Kubernetes API today, and the mapping only comes from ConfigMaps. A non-Kubernetes deployment either gives it a reachable API server or waits for a file-based mapping plugin.
- Model names must be globally unique; that follows from "one name maps to one base model".
- One more ext_proc hop means one more round trip, and the IPP reads the whole body, so long-context requests pay for their size in latency. Turning off response events halves the round trips for routing-only setups.
- The model selection framework is still a proposal, and its "Configuration API" section is still TODO. The repo docs also disagree with the code in a few places: the pre and post stages are already wired; `model-config-datasource` is in fact registered in the default runner; and the full example in plugins.md writes `postProcessing` as a list, while the type requires `postProcessing.plugins`. Trust the code.
- Choosing a model and choosing a pod are two independent decisions. The IPP knows nothing about KV cache hits in the target pool, and the EPP cannot change the model already chosen. There is no design doc yet for connecting the two layers.

## 6. Summary

- The IPP answers "which pool", the EPP answers "which pod in the pool". Both are ext_proc services, and the IPP runs first.
- Multi-model routing takes two plugins, `body-field-to-header` and `base-model-to-header`. The latter uses ConfigMaps labeled `inference.llm-d.ai/ipp-managed` to map LoRA names back to base models and writes `X-Gateway-Base-Model-Name`.
- What makes it work is the IPP clearing the proxy's route cache in its ext_proc reply, so the proxy re-routes on the new header.
- `model-selector` applies Filter, Score, Pick at the model level and supports logical names such as `auto` and `auto/<group>`, fed by data-layer Extractors and DataSources.
- The Helm chart supports Istio, GKE and None. The proxy side can avoid Gateway API entirely, but the IPP process itself currently needs a Kubernetes API.

## 7. Further reading

- [IPP architecture](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/architecture.md), [configuration reference](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/configuration.md), [plugin reference](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/plugins.md)
- [Proposal 043: model selection framework](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/proposals/043-model-selection-framework/README.md)
- [costguard scorer](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/plugins/modelselector/scorer/costguard/README.md), [session-affinity scorer](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/plugins/modelselector/scorer/sessionaffinity/README.md)
- [llm-d docs: IPP](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/ipp.md), [multi-model routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/multi-model-routing/README.md)
- [T01 Gateway API and the Inference Extension](/llm-d-series/t01-gateway-api-inference-extension/) for HTTPRoute and InferencePool
{% endraw %}

{% include llm-d-series-nav.html %}
