---
layout: post
title: 'llm-d Deep Dive M03: The journey of one request'
date: 2026-12-13 21:10:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m03-request-journey/
series: llm-d Deep Dive
series_id: M03
series_part: Part 2 Architecture
description: Between the client sending a request and tokens streaming back, the request passes through a proxy, an optional IPP, the EPP and a model server (plus a pd-sidecar in the decode pod when prefill and decode are split); this article walks that path step by step and tells you which later article covers each stretch.
---

{% include llm-d-series-header.html %}

{% raw %}
> Before this: [T01 Gateway API and the Inference Extension](/llm-d-series/t01-gateway-api-inference-extension/), [T02 Envoy ext_proc](/llm-d-series/t02-envoy-ext-proc/)
>
> In one sentence: between the client sending a request and tokens streaming back, the request passes through a proxy, an optional IPP, the EPP and a model server (plus a pd-sidecar in the decode pod when prefill and decode are split); this article walks that path step by step and tells you which later article covers each stretch.

## 1. The problem: who actually touches a request?

Take a common setup: 8 vLLM replicas serve one model, and a user is in a multi-turn chat. This turn carries 6000 tokens of history. The previous turn landed on replica 3, and replica 3's KV cache (the stored attention keys and values for tokens it has already processed) still holds those 6000 tokens. With a plain round-robin or least-connections load balancer in front, the request has a 1 in 8 chance of landing on replica 3 again. The other 7 times out of 8, the 6000-token prefill (running the whole prompt through the model) is recomputed and TTFT (Time To First Token) goes up. If an offline job dumps twenty thousand requests into the system at the same moment, the chat request also ends up waiting behind them in a model server's local queue.

So llm-d has to answer four questions: who decides which pod gets the request; what information that decision is based on; how the request gets there once the decision is made; and how tokens flow back, and what needs recording on the way. Each question maps to one or more components. Later main-line articles dig into each one. This article is the map: first the big picture, then the request in time order, and finally the logical components separated from how they are realized on Kubernetes and off it.

## 2. The idea: start from the overview diagram

![llm-d overview](/images/llm-d-series/common/llm-d-overview.svg)

One design choice sits behind the whole diagram: **moving bytes and making decisions are separate jobs**. The proxy (Envoy or another L7 proxy) does what it is good at: connections, TLS, forwarding and streaming responses. Routing decisions go to a separate service, the EPP (Endpoint Picker), and the two talk over Envoy's ext_proc (External Processing) protocol. Model servers only compute. For each request the proxy pauses, asks the EPP where to send it, gets back a pod address, and forwards (see [router/README.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/README.md)). That way llm-d does not have to build a proxy, yet it can go deep on inference-specific logic such as KV cache locality, queue depth and priority.

Each block in the diagram and where it is covered:

| Block | What it does | On the request path? | Covered in |
|---|---|---|---|
| Client | Sends OpenAI-compatible requests (`/v1/chat/completions` and so on) | Start | This article |
| Gateway proxy | Accepts the request, calls ext_proc, forwards, streams tokens back | Yes | [T01](/llm-d-series/t01-gateway-api-inference-extension/), [T02](/llm-d-series/t02-envoy-ext-proc/), this article |
| IPP (Inference Payload Processor) | Reads the body and picks the pool (pool-level routing) | Optional | [M05](/llm-d-series/m05-payload-processor/) |
| EPP · scheduling | filter → scorer → picker, chooses a pod within the pool | Yes | [M04](/llm-d-series/m04-router-epp/) |
| EPP · KV index | Subscribes to model server KV events, knows which pod caches which prefix | Optional | [M06](/llm-d-series/m06-kv-aware-routing/), [T03](/llm-d-series/t03-prefix-hash-and-kv-events/) |
| Latency predictor | Trains online models predicting TTFT and TPOT (Time Per Output Token) | Optional | [M07](/llm-d-series/m07-predicted-latency-routing/), [T04](/llm-d-series/t04-gbdt-latency-prediction/) |
| Endpoint pool A: standard | A set of equivalent vLLM replicas | Yes | [M04](/llm-d-series/m04-router-epp/), M14 |

### 2.1 What to add when reading the overview

The overview simplifies things so it fits on one page. Checked against the source, these points fill in the gaps:

- **"Standalone or Gateway API" in the gateway box refers to the two proxy modes.** The proxy runs in one of two modes ([proxy.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/proxy.md)). Gateway Mode uses Gateway API and an HTTPRoute. Standalone Mode runs Envoy as a sidecar of the EPP pod with no Gateway, HTTPRoute or gateway controller. The llm-d guides **default to Standalone Mode** on Kubernetes ([optimized-baseline](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/README.md)).
- **An "endpoint pool" is an InferencePool resource on Kubernetes.** Logically it is "a set of endpoints the EPP can choose from". Without Kubernetes there is no InferencePool, and the EPP reads its endpoint list from `endpoints.yaml` (section 4).
- **The return trip is not drawn.** The response body also streams back through the EPP (ext_proc in `FULL_DUPLEX_STREAMED` mode), where the EPP releases in-flight counts, parses usage and records metrics. Step 11 in Figure 1 fills this in.
- **The P/D pool is entered through the decode pod.** The proxy sends the request to the pd-sidecar in the decode pod, which then calls the prefill pod. KV is pulled by the decode side from the prefill side over NIXL; the arrow in the diagram shows the direction the data moves.
- **"vLLM offloading" in the tiered KV cache box means `OffloadingConnector`.** The main path today is vLLM's native `OffloadingConnector` (GPU → CPU memory → filesystem, see [kv-offloader.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/kv-offloader.md)); LMCache and similar engines are out-of-tree connectors. The KV indexer moved from llm-d-kv-cache into llm-d-router (it is the "KV index" row inside the EPP), and llm-d-kv-cache now mainly holds supporting pieces such as `pvc_evictor` and the older `llmd_fs_backend`.
- **"Scale any pool":** a KEDA ScaledObject can target any model server workload. KEDA and the HPA exist only on Kubernetes, which is why the box carries the K8s tag; see M12 for what to do elsewhere.

## 3. How it works: walking the request path

![Figure 1: The full sequence of one request](/images/llm-d-series/m03-request-journey/request-sequence.svg)

The steps below follow the numbers in Figure 1. Code links are pinned to llm-d-router `c01ba39` and llm-d `234d1c7`.

**① Client → proxy.** The client sends an ordinary OpenAI-compatible HTTP request. The proxy (Envoy, Istio, agentgateway, a GKE load balancer and so on) terminates the connection and TLS and matches a route. If the backend is an inference pool, the proxy does not pick a pod itself; it holds the request and enters the ext_proc filter.

**② Optional: the IPP picks a model and pool.** When one endpoint serves several base models or several pools, the proxy first hands the request to the IPP. The IPP reads the `model` field from the body and rewrites headers so the proxy can select the target pool ([ipp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/ipp.md)). The split is: the IPP decides "which pool", the EPP decides "which pod in that pool". A single-model deployment skips this step.

**③ Proxy → EPP.** The proxy streams headers and body chunks to the EPP over an ext_proc gRPC stream. llm-d only supports the `FULL_DUPLEX_STREAMED` body mode ([epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md)) because the response body also has to flow through the EPP later. On the EPP side the entry point is the ext_proc loop in [`handlers/server.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/server.go).

**④ Parsing.** A Parser plugin turns the body into an internal `InferenceRequest`. The default `openai-parser` handles `/chat/completions`, `/completions`, `/responses`, `/conversations` and `/embeddings`; there is also `vllmgrpc-parser`, and `passthrough-parser`, which ignores the payload entirely (and so rules out prefix-cache-aware scheduling). After this point the EPP only deals with `InferenceRequest` and does not care about the original protocol ([request-handling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/request-handling.md)).

**⑤ Admission and flow control.** The request is assigned to a flow keyed by `(fairness ID, priority)`. The fairness ID comes from the `x-llm-d-inference-fairness-id` header, and the priority comes from the InferenceObjective named in `x-llm-d-inference-objective`. With the `flowControl` feature gate on, requests wait in in-memory queues inside the EPP, the next one is chosen in three tiers (priority band, then fairness policy, then ordering policy), and a saturation detector decides when to release it. Requests that wait too long or hit a full queue get a 429 or 503, with the reason in the `x-llm-d-request-dropped-reason` header ([flow-control.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/flow-control.md)). With the gate off there is no queuing; under saturation only "sheddable" requests (negative priority) are rejected outright. In the source this step is `d.admissionController.Admit(...)` in [`director.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/requestcontrol/director.go#L341-L345), with the comment "Admit may block until flow control admits the request". Queuing before picking a pod is deliberate: once a request sits in one model server's local queue it cannot be moved, so deciding later lets it go to a better endpoint.

**⑥ Preparing scheduling data.** Once released, the EPP locates candidate endpoints and runs DataProducer plugins that attach data to the request and endpoints. `approx-prefix-cache-producer` or `precise-prefix-cache-producer` computes prefix hits per endpoint (the latter consults the KV index), `predicted-latency-producer` asks the latency predictor sidecars for per-endpoint TTFT and TPOT predictions, and `inflight-load-producer` tracks in-flight requests and tokens per endpoint. Admitter plugins then get one more chance to stop the request; for example `latency-slo-admitter` rejects sheddable requests when no endpoint can meet the SLO.

**⑦ Scheduling.** The Scheduler asks a ProfileHandler which scheduling profiles to run (the default `single-profile-handler` runs one; P/D uses `disagg-profile-handler` with a prefill and a decode profile). Each profile runs Filters (drop unsuitable endpoints), Scorers (each returns 0 to 1, combined by weight) and a Picker (by default `max-score-picker` takes the highest score) ([scheduling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/scheduling.md)). The no-Kubernetes guide, for example, weights `prefix-cache-scorer` at 3 and `queue-scorer`, `kv-cache-utilization-scorer` and `no-hit-lru-scorer` at 2 each. In the scenario from section 1, replica 3 scores close to 1 on prefix hits and wins unless its queue is long. PreRequest plugins run after the pick, for example to increment the in-flight count.

**⑧ EPP → proxy.** The EPP writes the chosen endpoint into the `x-gateway-destination-endpoint` request header (value `IP:port`) and also into dynamic metadata under the `envoy.lb` namespace ([`metadata/consts.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/metadata/consts.go), [`handlers/request.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/request.go)). This is the Endpoint Picker Protocol defined by GAIE.

**⑨⑩ Proxy → model server, tokens back.** Envoy uses an `ORIGINAL_DST` cluster that reads this header and connects straight to the target pod's IP and port, then forwards the original request (the no-Kubernetes guide's [`envoy.yaml`](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/envoy/envoy.yaml) shows `use_http_header: true` and `http_header_name: x-gateway-destination-endpoint`). vLLM or SGLang runs prefill and decode and streams tokens back as SSE (Server-Sent Events).

**⑪⑫ Response phase.** Response headers and every response body chunk pass through the EPP over ext_proc before the proxy hands them to the client. The EPP runs `ResponseHeaderProcessor` and `ResponseBodyProcessor` plugins here: decrementing in-flight counts, parsing usage, recording metrics such as `llm_d_epp_request_ttft_seconds` and `llm_d_epp_request_output_tokens`, and handing training samples to the latency predictor. Streaming requests need `stream_options: {"include_usage": true}` for the EPP to see usage.

### 3.1 Execution order inside the EPP

![Figure 2: The plugin stages inside the EPP](/images/llm-d-series/m03-request-journey/epp-pipeline.svg)

The step list in the EPP doc (parse → flow control → schedule) is a summary. For the exact order, read [`Director.HandleRequest`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/requestcontrol/director.go#L210): the parsed request goes through the model-rewrite check and request-header plugins, then `Admit` (where flow control may block), then candidate lookup, DataProducers, Admitters, `scheduler.Schedule`, and finally `prepareRequest`, which runs PreRequest plugins and sets the target address. This matches the flowchart in [request-handling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/request-handling.md): Parser → FlowControl → DataProducer → Admitter → Scheduler. One practical consequence is that the more expensive DataProducer work (tokenization, prefix matching, latency prediction) only runs for released requests; queued requests do not pay for it.

The lower half of Figure 2 is the data layer ([datalayer.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/datalayer.md)), which runs asynchronously to requests. A discovery plugin maintains the candidate endpoint list, `metrics-data-source` periodically scrapes each model server's `/metrics`, and `core-metrics-extractor` turns metrics such as `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc` into endpoint attributes. The KV index subscribes over ZMQ to KV events published by the model servers ([kv-indexer.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/kv-indexer.md)). The latency predictor is a set of training and prediction sidecars in the EPP pod ([latency-predictor.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/latency-predictor.md)). The request-path stages only read data that is already prepared, so a scheduling decision normally does not need to call the model servers on the spot.

### 3.2 The extra hops with P/D disaggregation

![Figure 3: The model-server side with P/D disaggregation](/images/llm-d-series/m03-request-journey/pd-path.svg)

With prefill/decode disaggregation, the proxy-to-EPP exchange is unchanged; what changes is step ⑦ and what happens after step ⑨ ([pd-disaggregation.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/disaggregation/pd-disaggregation.md)):

1. [`disagg-profile-handler`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/profilehandler/disagg/disagg_profile_handler.go) runs the decode profile first by default to pick D, then asks a decider whether the uncached part of the prompt on D is long enough to be worth splitting. Only then does it run the prefill profile to pick P. Both kinds of pod live in the same pool and are told apart by the `llm-d.ai/role` label.
2. The EPP makes D the forwarding target and puts P's address in the `x-llm-d-prefiller-host-port` request header (defined in [`routing/common.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/common/routing/common.go)).
3. The proxy sends the request to D, where it actually enters the pd-sidecar in the decode pod (source in [`cmd/pd-sidecar`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/pd-sidecar); the old llm-d-routing-sidecar repository is archived). The sidecar first sends P a prefill-only request (`max_tokens=1`), and P returns `kv_transfer_params`.
4. The sidecar hands the request plus those parameters to the local vLLM decode engine, which pulls the KV from P over NIXL (over RDMA when available), generates tokens, and streams them back through the sidecar and the proxy.

Requests without the P header go straight to the local decode engine. llm-d-router also contains an experimental [`cmd/coordinator`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/coordinator): a standalone service that orchestrates encode, prefill and decode stages, sending each stage back through the same proxy and EPP to pick a pod, which suits multimodal workloads ([coord-disaggregation guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/coord-disaggregation/README.md)). M09 covers the details.

### 3.3 When the EPP is down

The error codes above only apply while the EPP is alive. If the EPP process is gone, the InferencePool's `failureMode` decides what the proxy does. `FailOpen` (what the llm-d router recipe sets) makes Envoy bypass the EPP and send the request directly to some model server endpoint: the request is served, but with no queuing, fairness or saturation protection. `FailClose` (the API default) fails the request. Which one you want depends on whether you value availability or pool protection more.

## 4. Logical components versus deployment

Everything so far describes logical components. How they are realized differs a lot between Kubernetes and other environments. Here is the mapping first:

| Logical component | On Kubernetes | Without Kubernetes |
|---|---|---|
| Proxy | Gateway + HTTPRoute (Gateway Mode), or an Envoy sidecar in the EPP pod / its own Deployment (Standalone Mode) | An Envoy process or container on a host |
| EPP | Deployment + Service from the `llm-d-router-standalone` or `llm-d-router-gateway` Helm chart | The `bin/epp` binary or the `llm-d-router-endpoint-picker` container |
| Endpoint discovery | InferencePool selector, or the `--endpoint-selector` label selector | The `file-discovery` plugin reading `endpoints.yaml` |
| Model servers | Deployment (single host), LeaderWorkerSet (multi-host), two pod groups for P/D | Processes started by docker, systemd, Slurm, Ray and so on |
| Priority definitions | InferenceObjective CRD | Not supported |
| Autoscaling | KEDA ScaledObject → HPA | Nothing built in; bring your own scheduler |
| Metrics collection | ServiceMonitor / PodMonitor | Prometheus `static_configs` |

![Figure 4: The Kubernetes realization](/images/llm-d-series/m03-request-journey/deploy-k8s.svg)

**On Kubernetes** (Figure 4), the EPP is installed from the [llm-d-router Helm charts](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts). `llm-d-router-standalone` puts Envoy in the EPP pod by default (`proxy.mode: sidecar`); setting it to `service` turns the proxy into its own Deployment that can scale independently. `llm-d-router-gateway` installs only the EPP, the InferencePool, an HTTPRoute and provider-specific configuration (such as an Istio DestinationRule), and relies on a Gateway implementation already in the cluster for the proxy (Istio, agentgateway, GKE Gateway, Envoy AI Gateway, NGINX Gateway Fabric and others). The InferencePool ties the Gateway and EPP together: `selector` tells the EPP which pods to watch, `targetPorts` gives the inference port, and `endpointPickerRef` tells the gateway controller which EPP Service to point ext_proc at ([inferencepool.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/inferencepool.md)). The InferencePool and everything it references must be in the same namespace. Model servers come from the guides' Kustomize overlays: single-host replicas are a Deployment, multi-host replicas a LeaderWorkerSet, and P/D is two groups of pods labeled with `llm-d.ai/role`, where decode pods carry an extra pd-sidecar container. The IPP is its own Deployment; its Helm chart generates an EnvoyFilter for Istio or a GCPRoutingExtension for GKE to attach it to the Gateway, so today it only appears in Gateway Mode.

![Figure 5: Running without Kubernetes](/images/llm-d-series/m03-request-journey/deploy-no-k8s.svg)

**Without Kubernetes** (Figure 5), following [guides/no-kubernetes-deployment](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md), a router node runs one Envoy and one EPP, and worker hosts run vLLM. The protocols between them are identical to Kubernetes: Envoy listens on `:8081`, points ext_proc at `127.0.0.1:9002`, and does `ORIGINAL_DST` forwarding on `x-gateway-destination-endpoint`. The only difference is how the EPP learns which endpoints exist. Its config declares the `file-discovery` plugin, which reads `/etc/epp/endpoints.yaml`; each entry has a name, an IPv4 address, a port and labels, and with `watchFile: true` the file is reloaded whenever it is atomically replaced with `mv` ([plugin source](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/datalayer/discovery/file/plugin.go)). So a Slurm job script, a Ray driver or your own ops tooling does service discovery simply by rewriting this file after starting or stopping workers. In this mode `--pool-name` and `--pool-namespace` are just labels on metrics and logs. P/D works too: put `llm-d.ai/role: prefill` or `decode` in each endpoint's `labels` and run the pd-sidecar next to decode.

The trade-offs, stated plainly ([no-kubernetes-deployment.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md)): InferenceObjective-driven flow control priorities, the InferenceModelRewrite model renamer and PodMonitor discovery are unavailable. Scoring, prefix-cache affinity, saturation-based admission and Prometheus metrics on `--metrics-port` all work. KEDA and HPA are Kubernetes components, so there is no ready-made autoscaling off Kubernetes. The EPP still exposes metrics such as `llm_d_epp_flow_control_queue_size` and `llm_d_epp_inflight_requests` that your own scaling logic can consume before rewriting `endpoints.yaml`, but you have to build that part.

## 5. Core components, side paths and the ecosystem

![Figure 6: Core components, side paths and ecosystem tools](/images/llm-d-series/m03-request-journey/core-vs-ecosystem.svg)

With all the repositories laid out together, it is easy to lose track of which ones a request actually passes through. Figure 6 splits them into four layers.

**The core of the request path** is just three things: the proxy, the EPP (llm-d-router) and the model servers. With P/D, the pd-sidecar in the decode pod is on the path as well. **Optional pieces on the path** include the IPP, the latency predictor, the experimental coordinator, and the tiered KV cache inside the model server. When enabled they sit on the path; when disabled requests are still served.

**The offline entry** ([batch/README.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/batch/README.md)) consists of two components that can be deployed alone or together. [llm-d-batch-gateway](https://github.com/llm-d/llm-d-batch-gateway/tree/e2b1cb5c130d31a87fe912b18563235c9c46b509) offers an OpenAI-compatible `/v1/batches` and `/v1/files`: an apiserver accepts jobs and a batch-processor splits them into individual inference requests sent to the llm-d Router, with metadata in PostgreSQL, the queue in Redis and files in S3 or a filesystem. [llm-d-async](https://github.com/llm-d/llm-d-async/tree/cae01441ad31b4c25307603482d362e5b435d49b) pulls requests from Redis or Pub/Sub queues and paces dispatch with gates; for example the `prometheus-saturation` gate reads the EPP's pool saturation metric and holds back while the pool is saturated. Used together, batch-gateway hands requests to async instead of dispatching directly. Either way the requests enter through the proxy and follow the same path as online traffic, usually at a lower priority.

**The autoscaling loop** ([keda-epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/autoscaling/keda-epp.md)): the EPP exposes metrics, Prometheus scrapes them, KEDA's Prometheus scaler evaluates a value, and the HPA that KEDA creates and owns adjusts model server replicas. The signal can be in-flight requests, flow control queue depth, pool saturation, token backlog, or predicted latency headroom against an SLO. GPU utilization is not used because during decode it can sit near 100% whether the server is lightly loaded or overloaded. WVA is deprecated.

**Observability** ([operations/observability](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/observability)): the EPP, vLLM, the pd-sidecar and batch-gateway each expose Prometheus metrics; vLLM, the pd-sidecar and the EPP can export traces over OTLP to an OpenTelemetry Collector; the repository ships Grafana dashboards and alert rules.

**Ecosystem tools** are not on the request path: llm-d-benchmark runs load tests and experiments, llm-d-inference-sim is a vLLM simulator that needs no GPU, llm-d-prism collects and analyzes benchmark data, and llm-d-pd-utils provides agent skills for preflight checks and network tests. M16 covers them.

## 6. Try it: the whole path without Kubernetes or GPUs

The steps below replace vLLM with two llm-d-inference-sim instances and wire up "Envoy → EPP → model server" on one Linux host, following the no-Kubernetes guide. Commands and configs come from the guide at the pinned commit; the only change is swapping vLLM for the simulator.

```bash
git clone https://github.com/llm-d/llm-d.git && cd llm-d
git checkout 234d1c785fef0af582a1e0412ada6c8154b15899
source guides/env.sh            # provides ROUTER_EPP_IMAGE / ROUTER_EPP_VERSION
export ENVOY_IMAGE=docker.io/envoyproxy/envoy:distroless-v1.33.2
export SIM_IMAGE=ghcr.io/llm-d/llm-d-inference-sim:v0.9.0

# 1. Two simulated vLLM workers; a made-up model name makes the simulator use its built-in tokenizer
for i in 0 1; do
  docker run -d --name sim-$i --network host ${SIM_IMAGE} \
    --model sim-model --port $((8000 + i))
done

# 2. Config: reuse the guide's EPP plugin config; list both workers in the endpoints file
sudo mkdir -p /etc/epp /etc/envoy
sudo cp guides/no-kubernetes-deployment/router/epp/config.yaml /etc/epp/config.yaml
sudo cp guides/no-kubernetes-deployment/router/envoy/envoy.yaml /etc/envoy/envoy.yaml
sudo tee /etc/epp/endpoints.yaml >/dev/null <<'EOF'
endpoints:
  - name: sim-0
    address: 127.0.0.1
    port: "8000"
    labels:
      model: sim-model
  - name: sim-1
    address: 127.0.0.1
    port: "8001"
    labels:
      model: sim-model
EOF

# 3. EPP and Envoy
docker run -d --name epp --network host -v /etc/epp:/etc/epp:ro \
  "${ROUTER_EPP_IMAGE}:${ROUTER_EPP_VERSION}" \
  --config-file=/etc/epp/config.yaml \
  --pool-name=file-discovery --pool-namespace=default \
  --grpc-port=9002 --grpc-health-port=9003 --metrics-port=9090 \
  --secure-serving=false --health-checking=true --v=2
docker run -d --name envoy --network host \
  -v /etc/envoy/envoy.yaml:/etc/envoy/envoy.yaml:ro \
  "${ENVOY_IMAGE}" -c /etc/envoy/envoy.yaml --log-level warn
```

Send a few requests and see where the EPP scheduled them:

```bash
for i in $(seq 1 6); do
  curl -s http://127.0.0.1:8081/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d '{"model":"sim-model","messages":[{"role":"user","content":"The same long system prompt ..."}]}' >/dev/null
done
curl -s http://127.0.0.1:9090/metrics | grep -E '^llm_d_epp_(scheduler_attempts_total|request_total)'
curl -s http://127.0.0.1:19000/clusters | grep '^ext_proc.*health_flags'   # expect healthy
```

`llm_d_epp_scheduler_attempts_total` carries an `endpoint_name` label, so you can see whether each pick went to `sim-0` or `sim-1`; identical requests tend to land on the same endpoint because of `prefix-cache-scorer`. Then try a hot reload: remove `sim-1` from the list, write it to a temp file and `sudo mv` it over `/etc/epp/endpoints.yaml`. `docker logs epp` shows `endpoints file changed, reloading`, and from then on every request goes to `sim-0`.

A few notes: `--network host` needs Linux (Docker Desktop on macOS does not give the same behavior). The simulator image tag comes from its README; if it does not match the code at `887934b`, run `make build` in the llm-d-inference-sim repository and start `./bin/llm-d-inference-sim --model sim-model --port 8000` directly. These commands were assembled from the source and guide at the pinned commits and were not run line by line on a real host while writing; if anything differs, the guide wins. Clean up with `docker rm -f envoy epp sim-0 sim-1`.

## 7. Limitations and what is changing

- **One EPP sees one pool.** The EPP only picks pods within a pool; choosing across pools or models belongs to the IPP or gateway routing. With several active-active EPP replicas, the prefix index stays consistent only if every EPP subscribes to every pod (see kv-indexer.md).
- **FailOpen switches the protection off.** While the EPP is down, requests are forwarded directly, without flow control or saturation protection.
- **Flow control is off by default.** It needs the `flowControl` feature gate, and outside Kubernetes there is no InferenceObjective to define priorities yet.
- **There are two ways to orchestrate P/D.** The pd-sidecar is the mature path; the coordinator lives in the same repository but is experimental and may change.
- **The IPP is only documented for Kubernetes.** Chaining it into an Envoy filter chain off Kubernetes should work in principle, but no guide covers it; to be verified.
- **The docs drift slightly from the code.** Some plugin links in request-handling.md still point at old `plugins/requestcontrol/...` paths; the code now lives under `plugins/requesthandling/...`. When in doubt, trust the code.

## 8. Summary

A request's path through llm-d is: client → proxy → (optional IPP picks the pool) → EPP parses, queues, prepares data and schedules → proxy forwards on `x-gateway-destination-endpoint` → model server (with P/D, first the pd-sidecar, which calls prefill and then lets decode pull the KV over NIXL) → tokens flow back through the proxy and the EPP to the client. Decisions are made only in the EPP, which relies on a data layer that runs asynchronously to requests. The protocols on this path are the same on Kubernetes and off it; what differs is how endpoints are discovered and how components are started and scaled. The offline entry, the autoscaling loop and observability are side paths, and the ecosystem tools are off the path entirely. From M04 onward, the series follows this path one stretch at a time.

## 9. Further reading

- llm-d architecture overview: [docs/architecture/README.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/README.md)
- Router docs: [epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md), [proxy.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/proxy.md), [request-handling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/request-handling.md), [flow-control.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/flow-control.md), [scheduling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/scheduling.md), [datalayer.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/datalayer.md)
- EPP entry point and main flow: [`cmd/epp`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/epp), [`requestcontrol/director.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/requestcontrol/director.go), [`server/options.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/server/options.go) (command-line flags)
- P/D: [pd-disaggregation.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/disaggregation/pd-disaggregation.md), [`cmd/pd-sidecar`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/pd-sidecar)
- Without Kubernetes: [guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md), [architecture note](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md)
- Side paths: [batch](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/batch/README.md), [autoscaling](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/autoscaling/README.md), [observability](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/observability/README.md)
- Figure generator: images/gen_m03.py
{% endraw %}

{% include llm-d-series-nav.html %}
