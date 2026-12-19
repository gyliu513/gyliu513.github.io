---
layout: post
title: 'llm-d Deep Dive T02: Envoy ext_proc'
date: 2026-12-13 21:11:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/t02-envoy-ext-proc/
series: llm-d Deep Dive
series_id: T02
series_part: Part 2 Architecture
description: How a gateway hands "how should this request be processed, and where should it go" to an external program. Envoy's ext_proc filter streams each phase of an HTTP request to an external service over a bidirectional gRPC stream, and that service mutates headers, mutates the body, or names the destination outright.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [T01 Gateway API and the Inference Extension](/llm-d-series/t01-gateway-api-inference-extension/)
>
> In one sentence: how a gateway hands "how should this request be processed, and where should it go" to an external program. Envoy's ext_proc filter streams each phase of an HTTP request to an external service over a bidirectional gRPC stream, and that service mutates headers, mutates the body, or names the destination outright.

## 1. What problem it solves

An L7 proxy does the same things every day: accept connections, terminate TLS, match routes, pick an upstream, forward, retry, log. Doing these well at production scale is hard, which is why everyone reuses mature proxies like Envoy and NGINX. The trouble is that applications always want something the proxy does not understand: route on a field inside the request body, call an external model for content moderation, pick a machine based on live backend state.

Building that logic into the proxy has two problems. First, Envoy is C++, so an extension has to be compiled in and released with the proxy; the language and release cadence are locked together. Second, this kind of logic usually carries its own state and dependencies, such as a prefix tree, periodic metric scrapes from dozens of pods, or a connection to a tokenizer service. Running that inside proxy worker threads is neither safe nor easy to scale.

Envoy's External Processing filter (ext_proc) answers this: at a few key points in handling an HTTP request, the proxy sends data to an external gRPC service and waits for instructions before continuing. The external service can be written in any language and deployed and scaled on its own, while the proxy keeps doing everything it is good at.

## 2. How it works

### 2.1 Envoy's filter chain

Envoy processes a request as a pipeline. A listener accepts the connection and hands it to a chain of network filters. The one that speaks HTTP is `http_connection_manager` (HCM). HCM parses the byte stream into HTTP requests and passes each one through a chain of HTTP filters. The last filter is always `router`, which uses the route table to choose a cluster (a set of upstream hosts) and sends the request. The request direction is called decode and runs filters in configured order; the response direction is called encode and runs them in reverse.

![Envoy filter chain](/images/llm-d-series/t02-envoy-ext-proc/t02-filter-chain.svg)

ext_proc is an HTTP filter placed before `router`. What makes it special is that it does not decide anything itself. For each HTTP request it opens a gRPC stream to an external service, sends the phases of the request and response over it, and applies the service's replies. Its position determines what it can influence: because it sits before `router`, headers it changes can change the routing result.

### 2.2 One bidirectional stream, six phases

The ext_proc service definition is short ([external_processor.proto](https://github.com/envoyproxy/envoy/blob/main/api/envoy/service/ext_proc/v3/external_processor.proto)):

```protobuf
service ExternalProcessor {
  rpc Process(stream ProcessingRequest) returns (stream ProcessingResponse);
}
```

Each HTTP request maps to one `Process` call, which is one bidirectional gRPC stream. The proxy writes `ProcessingRequest` messages, a oneof split along the HTTP lifecycle into six kinds: `request_headers`, `request_body`, `request_trailers`, `response_headers`, `response_body`, `response_trailers`. A request can also carry `metadata_context` (proxy-side metadata) and `attributes` (connection, route and similar properties).

The external service writes back `ProcessingResponse`, also a oneof, with one reply type per phase: `HeadersResponse`, `BodyResponse`, `TrailersResponse`, plus the special `immediate_response`. Alongside the reply it can attach `dynamic_metadata`, which lands in Envoy's dynamic metadata where later filters and load balancing can read it.

Each per-phase reply contains a `CommonResponse` that can:

- **Mutate headers**: `set_headers` and `remove_headers` in `header_mutation`.
- **Mutate the body**: `body_mutation` replaces the whole body or the current chunk.
- **Force a new route lookup**: `clear_route_cache=true`. The route may already have been computed during the headers phase; if the external service changes a header that route matching depends on, it must set this flag so Envoy picks the route again.
- **Answer the client directly**: send `immediate_response` instead of a normal reply, with status, headers and body. The request never reaches the upstream. Rate limiting, auth failures and overload rejections all use this.

### 2.3 Processing modes: which phases are sent, and how bodies travel

Not every phase needs the external service. The filter's `processing_mode` controls each of the six phases ([processing_mode.proto](https://github.com/envoyproxy/envoy/blob/main/api/envoy/extensions/filters/http/ext_proc/v3/processing_mode.proto)). Header and trailer modes are `DEFAULT`, `SEND` and `SKIP`. Body modes need more care because they decide latency and memory:

![ext_proc body send modes](/images/llm-d-series/t02-envoy-ext-proc/t02-body-modes.svg)

- `NONE`: the body is not sent; this is the default. Use it for header-only logic.
- `STREAMED`: the body is sent in chunks and the server answers each one.
- `BUFFERED`: Envoy buffers the whole body in memory and sends it once; over the buffer limit, the request errors out.
- `BUFFERED_PARTIAL`: Envoy sends what it has once the limit is reached; the rest is not sent.
- `FULL_DUPLEX_STREAMED`: true full duplex. Envoy sends each chunk as it arrives without waiting for replies. The server may process and answer chunk by chunk, or buffer headers, body and trailers entirely and then reply in header, body, trailer order. Body replies use `StreamedBodyResponse`, and the number of chunks returned does not have to match the number received. This mode requires the matching trailer mode to be `SEND`, since trailers are one of the signals that the body has ended.

Inference requests fit the last mode well. The request body must be read in full to parse the prompt, but Envoy should not have to buffer tens of kilobytes or more itself. The response is an SSE stream that must pass through chunk by chunk, or users lose streaming output.

Two related knobs are worth knowing. `allow_mode_override` lets the server change later phases' modes with `mode_override` in its reply, but it is not supported with `FULL_DUPLEX_STREAMED`. `message_timeout` is how long Envoy waits for a reply to each message, 200 ms by default. According to the proto comments on Envoy's main branch this timer does not apply in `FULL_DUPLEX_STREAMED`; behavior across Envoy versions is to be verified. llm-d sets it to 1000 seconds, and the chart docs ask for a value larger than the longest time EPP flow control may hold a request in its queue.

### 2.4 How the external service says "send it there"

ext_proc has no "choose the upstream" field. Naming a destination relies on combining it with other Envoy features. Two patterns are common:

1. **Set a header and use a cluster that picks hosts by header.** An Envoy `ORIGINAL_DST` cluster with `original_dst_lb_config.use_http_header` enabled reads an `ip:port` from a named header and connects straight to it. The external service only has to write that header.
2. **Write dynamic_metadata for a load balancer that reads it.** For example, write under the `envoy.lb` namespace for subset load balancing or a gateway implementation's own extension.

GAIE's Endpoint Picker Protocol requires both (see [T01](/llm-d-series/t01-gateway-api-inference-extension/#23-where-the-endpoint-picker-idea-comes-from)). llm-d-router implements it in [`generateRequestHeaderResponse`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/request.go#L146-L177): one `HeadersResponse` sets the `x-gateway-destination-endpoint` header, sets `ClearRouteCache: true`, and writes the same `ip:port` under `envoy.lb` in `DynamicMetadata` ([`generateMetadata`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/request.go#L260-L286); keys in [`consts.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/metadata/consts.go#L25-L40)). With the `--emit-endpoint-scores` flag it also attaches `x-gateway-destination-endpoint-scores` in the same namespace. On the proxy side, both the [no-Kubernetes guide's envoy.yaml](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/envoy/envoy.yaml#L99-L101) and the [standalone chart](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/llm-d-router-standalone/values.yaml#L381-L383) use the first pattern: an `ORIGINAL_DST` cluster reading `x-gateway-destination-endpoint`.

If one header decides where traffic goes, clients must not be allowed to send it. The standalone chart uses HCM's `early_header_mutation_extensions` to strip any client-supplied `x-gateway-destination-endpoint` before routing ([values.yaml](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/llm-d-router-standalone/values.yaml#L246-L253)). Do the same in a hand-written Envoy config.

### 2.5 Putting it together

Figure 2 shows the messages that actually appear on the ext_proc stream when the llm-d EPP handles one streaming chat request. You can follow the order in the main loop of [`Process`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/server.go#L488) and in [`updateStateAndSendIfNeeded`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/server.go#L1077). On `request_headers` the EPP records the headers and does not reply. Body chunks go into a buffer as they arrive. Only at `end_of_stream` or trailers does the EPP parse the request, run flow control and scheduling, and then send the headers reply followed by the body replies. That is exactly the "buffer everything, then reply" option that `FULL_DUPLEX_STREAMED` allows.

![Message order on the ext_proc stream](/images/llm-d-series/t02-envoy-ext-proc/t02-ext-proc-sequence.svg)

Two exceptions are worth noting. A request without a body (`end_of_stream` already on the headers) is routed to a random endpoint right away. A WebSocket upgrade is routed to a decode endpoint, after which the EPP stops processing that stream ([request.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/request.go#L44-L96)).

## 3. Compared with the alternatives

| Approach | Runs where | Sees the body | Sees the response | Can choose the upstream | Good for |
|---|---|---|---|---|---|
| ext_proc | External gRPC service | Yes, several modes | Yes: headers, body, trailers | Yes, via header or metadata plus a cluster | Stateful logic that reads bodies and handles streaming responses |
| ext_authz | External gRPC or HTTP service | Optional, buffered | No | Only adds headers; meant for allow or deny | Authentication, admission |
| Lua filter | Inside Envoy | Yes, usually buffered | Yes | Can change headers | Simple rewrites with no external state |
| Wasm filter | Sandbox inside Envoy | Yes | Yes | Can change headers | In-process extensions that need stronger isolation |
| Custom load balancing policy | Inside Envoy, compiled in | No | No | Yes, that is its job | Generic algorithms that need only host-level signals |

ext_authz is question and answer: the proxy sends request details, the service says allow or deny and maybe adds a few headers. It cannot see the response or stream body changes. Lua and Wasm run in the proxy process with no network cost, but their state is confined to each worker thread or VM instance, which is awkward for complex state shared across requests and replicas, such as a prefix cache index for a whole pool. A custom load balancing policy is the most orthodox way to choose an upstream, but it cannot see the request body, so it cannot tokenize a prompt before computing prefix hits, and it must be compiled and shipped with the proxy.

ext_proc costs at least one inter-process round trip per request, and bodies pass through the external service. In return you get language freedom, independent releases, full visibility into requests and responses, and one protocol that several proxies implement. That is why GAIE chose it as the EPP interface: Istio, agentgateway, Envoy AI Gateway and GKE's load balancers can all talk to the same EPP.

## 4. How llm-d uses it

ext_proc is a proxy protocol and does not depend on Kubernetes. llm-d uses the same ext_proc interface with and without Kubernetes; the only difference is who writes the proxy configuration. In Gateway mode the gateway controller generates it from the InferencePool (`K8s`), in standalone mode the Helm chart renders it (`K8s`), and without Kubernetes it is an `envoy.yaml` you write yourself.

### 4.1 The EPP and the IPP are both ext_proc servers

llm-d has two ext_proc servers with different jobs ([ipp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/ipp.md)):

- **The IPP (Inference Payload Processor) picks the pool.** It sits at the gateway level, reads `model` from the request body, maps a LoRA adapter name back to its base model, writes an `X-Gateway-Base-Model-Name` header ([constant](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/framework/plugins/requesthandling/basemodelextractor/base_model_to_header.go#L36)), and sets `ClearRouteCache: true` in its reply ([request.go](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/pkg/handlers/request.go#L128-L140)) so HTTPRoutes match again on that header and select the right InferencePool.
- **The EPP (Endpoint Picker) picks the pod.** It is attached to one InferencePool backend, picks an `ip:port` inside the pool from KV cache, queue and prefix-hit signals, and writes `x-gateway-destination-endpoint`.

![IPP and EPP chained](/images/llm-d-series/t02-envoy-ext-proc/t02-ipp-epp-chain.svg)

Both require `FULL_DUPLEX_STREAMED`. The EPP docs state it is the only supported body mode ([epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md)), and the IPP says the same ([IPP architecture](https://github.com/llm-d/llm-d-inference-payload-processor/blob/373c6b25056a848be71792395ce4add108d9d682/docs/architecture.md)). On Istio, the IPP Helm chart creates an `EnvoyFilter` that inserts ext_proc into the gateway's filter chain; on GKE it creates a `GCPRoutingExtension`. [M04](/llm-d-series/m04-router-epp/) covers the EPP's internal pipeline, [M05](/llm-d-series/m05-payload-processor/) covers IPP plugins and multi-model routing, and [M03](/llm-d-series/m03-request-journey/) follows one request from IPP to EPP to vLLM.

This is the filter config llm-d uses for the EPP, taken from the no-Kubernetes guide; the standalone chart renders essentially the same thing:

```yaml
- name: envoy.filters.http.ext_proc
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.ext_proc.v3.ExternalProcessor
    grpc_service:
      envoy_grpc:
        cluster_name: ext_proc
        authority: localhost:9002
      timeout: 10s
    processing_mode:
      request_header_mode: SEND
      response_header_mode: SEND
      request_body_mode: FULL_DUPLEX_STREAMED
      response_body_mode: FULL_DUPLEX_STREAMED
      request_trailer_mode: SEND
      response_trailer_mode: SEND
    message_timeout: 1000s
```

All six phases are on because the EPP has work to do on the response too. It reads `x-gateway-destination-endpoint-served` from the `metadata_context` of `response_headers` to learn which endpoint actually served the request, and it parses usage from the response body to record TTFT, output token counts and similar metrics, decrementing its in-flight counters when the request ends.

### 4.2 Performance overhead

The ext_proc overhead has three sources: one gRPC stream per request; request and response bodies both pass through the EPP; and the EPP waits for the full request body before scheduling, and scheduling itself takes time. The llm-d docs do not publish a single overhead number, but they do provide metrics to measure it ([request-handling.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/request-handling.md)):

- `llm_d_epp_request_processing_duration_seconds`: time from request receipt until the EPP has handled the request body, roughly what the EPP adds to TTFT.
- `llm_d_epp_response_processing_duration_seconds`: EPP response processing time.
- `llm_d_epp_extproc_streams_inflight`, `llm_d_epp_extproc_stream_duration_seconds`, `llm_d_epp_extproc_streams_total`: the health of the ext_proc streams themselves, enabled with `--enable-grpc-stream-metrics`.

Common ways to reduce the cost: standalone mode puts Envoy and the EPP in one pod so ext_proc goes over localhost; the IPP docs recommend enabling only the phases your plugins actually consume, for example disabling all response phases in a routing-only deployment, since every enabled phase is another hop; and `--max-request-body-size` caps request bodies, with the EPP returning 413 above the limit so huge bodies do not tie up memory.

### 4.3 What happens on failure

Separate two kinds of failure. In the first, the EPP is alive but decides not to let the request through: 429 under overload, 503 when there are no endpoints, 503 for queued requests during a graceful shutdown. These are normal EPP answers sent as `ImmediateResponse`, with an `x-llm-d-request-dropped-reason` header explaining why ([flow-control.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/flow-control.md)).

In the second, the EPP is unreachable: connection failure, a stream reset midway, or a timeout. The proxy gets no answer at all, and the ext_proc filter's `failure_mode_allow` decides what happens. Per Envoy's definition, with the default `false` the filter fails and sends a local reply, 504 for timeouts and 500 otherwise; with `true` it skips external processing and the request carries on.

![Two behaviors when the EPP is unavailable](/images/llm-d-series/t02-envoy-ext-proc/t02-failure-modes.svg)

In Kubernetes Gateway mode this switch is expressed by the InferencePool's `endpointPickerRef.failureMode`, which the gateway controller translates. The GAIE API defaults to `FailClose`; llm-d's router recipe and chart default to `FailOpen`. The standalone chart's `router.proxy.failOpen` defaults to `true` and renders `failure_mode_allow: true` ([values.yaml](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/llm-d-router-standalone/values.yaml#L314)). Turning on `failure_mode_allow` alone is not enough: if the EPP never wrote `x-gateway-destination-endpoint`, the `ORIGINAL_DST` cluster has nowhere to connect. So the chart defines two routes. Requests carrying the header (scheduled by the EPP) go to `original_destination_cluster`; requests without it (the EPP was skipped) go to an `inference_pool_fallback` cluster that resolves a headless Service with `STRICT_DNS` to find every pod and spreads load with `LEAST_REQUEST`. Because the EPP clears the route cache after writing the header, scheduled requests re-match and hit the first route ([values.yaml](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/llm-d-router-standalone/values.yaml#L259-L290)).

Be clear about the price of fail-open. In the llm-d docs' words, while the EPP is down requests get no flow control: no queuing, no fairness, no saturation gating, so a request can land on a backend that is already saturated, and during the 10 to 30 seconds of a leader switchover routing is "purely unoptimized" ([router.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/components/router.md)). If protecting the backends matters more, for example a large model with very tight GPU memory, FailClose may be the better choice. Also note that agentgateway has no fail-open setting and always rejects requests when the EPP is unreachable.

Without Kubernetes, the [no-Kubernetes guide's envoy.yaml](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/envoy/envoy.yaml) leaves `failure_mode_allow` unset, which means fail-closed, and it has no fallback route; for fail-open, add one modeled on the standalone chart. The guide also configures gRPC health checks on the `ext_proc` cluster, which requires starting the EPP with `--health-checking=true`; otherwise Envoy marks the EPP unhealthy.

## 5. Try it

On a Linux host with no GPU and no Kubernetes, start two fake vLLM servers with `llm-d-inference-sim`, then run the EPP and Envoy as in the no-Kubernetes guide and watch the ext_proc message order and the fail-closed behavior. `--network host` works on Linux; with Docker Desktop on macOS, switch to port mappings.

```bash
mkdir -p /tmp/llmd-extproc/epp /tmp/llmd-extproc/envoy && cd /tmp/llmd-extproc
LLMD=https://raw.githubusercontent.com/llm-d/llm-d/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router
curl -sL $LLMD/epp/config.yaml   -o epp/config.yaml
curl -sL $LLMD/envoy/envoy.yaml  -o envoy/envoy.yaml

# Two simulated model servers. With a model name that is not a real model,
# the simulator uses its built-in simple tokenizer and downloads nothing.
cat > epp/endpoints.yaml <<'EOF'
endpoints:
  - name: sim-0
    address: 127.0.0.1
    port: "8000"
  - name: sim-1
    address: 127.0.0.1
    port: "8001"
EOF
docker run -d --name sim-0 --network host ghcr.io/llm-d/llm-d-inference-sim:v0.9.0 --model demo-model --port 8000
docker run -d --name sim-1 --network host ghcr.io/llm-d/llm-d-inference-sim:v0.9.0 --model demo-model --port 8001

# EPP: --v=5 turns on trace logs that show each ext_proc message
docker run -d --name epp --network host -v $PWD/epp:/etc/epp:ro \
  ghcr.io/llm-d/llm-d-router-endpoint-picker:main \
  --config-file=/etc/epp/config.yaml --pool-name=file-discovery --pool-namespace=default \
  --grpc-port=9002 --grpc-health-port=9003 --metrics-port=9090 \
  --secure-serving=false --health-checking=true --v=5

docker run -d --name envoy --network host -v $PWD/envoy/envoy.yaml:/etc/envoy/envoy.yaml:ro \
  docker.io/envoyproxy/envoy:distroless-v1.33.2 -c /etc/envoy/envoy.yaml --log-level warn
```

Send a few requests, then look for ext_proc traces in the EPP log:

```bash
for i in 1 2 3 4; do
  curl -s http://127.0.0.1:8081/v1/completions -H 'Content-Type: application/json' \
    -d '{"model":"demo-model","prompt":"hello from the ext_proc demo","max_tokens":8}'; echo
done
docker logs epp 2>&1 | grep -E 'Incoming body chunk|Sending request header response|Request handled' | tail -n 12
```

`Incoming body chunk` is a body chunk pushed by Envoy. `Sending request header response` is the headers reply the EPP sends only once the body is complete. The `Request handled` line carries `endpoint`, the `ip:port` written into `x-gateway-destination-endpoint`. The headers reply always appears after the last body chunk, which is steps 3 to 5 in Figure 2.

Now the failure behavior. Stop the EPP and send another request. Because the guide's envoy.yaml does not enable `failure_mode_allow`, Envoy answers with a 5xx of its own instead of forwarding to a sim:

```bash
docker stop epp
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8081/v1/completions \
  -H 'Content-Type: application/json' -d '{"model":"demo-model","prompt":"hi"}'
docker start epp
```

Clean up with `docker rm -f envoy epp sim-0 sim-1`.

## 6. Summary

- ext_proc is an Envoy HTTP filter that opens one bidirectional gRPC stream per request and hands headers, body, trailers and the matching response phases to an external service.
- The external service can mutate headers, mutate the body, reply directly, or choose the upstream through "write a header plus an `ORIGINAL_DST` cluster". When it changes a header that routing depends on, it must set `clear_route_cache`.
- `FULL_DUPLEX_STREAMED` keeps the proxy from buffering bodies and lets the server decide how much to buffer. It is the only body mode the llm-d EPP and IPP support.
- Compared with ext_authz, Lua, Wasm and custom load balancers, ext_proc buys language freedom, independent deployment and full request and response visibility, at the cost of an inter-process round trip per request.
- In llm-d the IPP picks the pool and the EPP picks the pod; both are ext_proc servers. What happens when the EPP is unreachable is decided by `failure_mode_allow` or the InferencePool's `failureMode`. llm-d defaults to fail-open and gives up scheduling and flow control while the EPP is down.

## 7. Further reading

- Envoy docs: [External Processing filter](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/ext_proc_filter), [ext_proc service proto](https://www.envoyproxy.io/docs/envoy/latest/api-v3/service/ext_proc/v3/external_processor.proto), [Original destination cluster](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/service_discovery#original-destination)
- [Endpoint Picker Protocol](https://github.com/kubernetes-sigs/gateway-api-inference-extension/tree/v1.6.2/docs/proposals/004-endpoint-picker-protocol)
- llm-d docs: [Proxy](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/proxy.md), [EPP](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md), [IPP](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/ipp.md), [Router operations](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/components/router.md)
- In this series: [M03 The journey of one request](/llm-d-series/m03-request-journey/), [M04 The Router and EPP](/llm-d-series/m04-router-epp/), [M05 The IPP](/llm-d-series/m05-payload-processor/)
{% endraw %}

{% include llm-d-series-nav.html %}
