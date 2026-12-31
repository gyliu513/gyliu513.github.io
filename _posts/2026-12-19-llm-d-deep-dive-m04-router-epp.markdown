---
layout: post
title: 'llm-d Deep Dive M04: Which pod gets the request: the Router and EPP'
date: 2026-12-19 11:28:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m04-router-epp/
series: llm-d Deep Dive
series_id: M04
series_part: Part 3 Core Components
description: The EPP (Endpoint Picker) turns "which pod should serve this request" into a pluggable Filter, Score, Pick pipeline that reads live state from an asynchronous data layer and picks the best of dozens of replicas for each request.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [T02 Envoy ext_proc](/llm-d-series/t02-envoy-ext-proc/), [M03 The journey of one request](/llm-d-series/m03-request-journey/)
>
> In one sentence: the EPP (Endpoint Picker) turns "which pod should serve this request" into a pluggable Filter, Score, Pick pipeline that reads live state from an asynchronous data layer and picks the best of dozens of replicas for each request.

## The problem: dozens of pods, why this one?

Picture a typical deployment: one model, Qwen3-32B, running as 32 vLLM replicas behind a single OpenAI-compatible endpoint. Most of the traffic is multi-turn chat and agent calls, and every request carries a system prompt plus history worth several thousand tokens. A conventional L7 load balancer does round robin or least connections. It is blind to three things that matter a lot for LLM inference.

The first is the prefix cache. vLLM's automatic prefix caching keeps computed KV cache blocks in GPU memory. If the same 8,000-token prefix lands on the same pod again, prefill (running the whole prompt through the model) is mostly skipped and TTFT (Time To First Token) drops from seconds to tens of milliseconds. Round robin scatters a conversation's follow-up turns across 32 pods, so the hit rate falls to roughly 1 in 32.

The second is queueing. Request sizes vary wildly; a 100k-token document and a 50-token greeting look identical to a connection counter. Balancing on connections can leave one pod with a dozen queued requests while its neighbour sits idle. vLLM publishes `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc` on `/metrics`, but a generic load balancer never reads them.

The third is that pods are not interchangeable. Some may already have a given LoRA adapter loaded and others not; in prefill/decode (P/D) disaggregation, pods have prefill and decode roles. Pick wrong and you pay to load an adapter on the spot, or you send work to the wrong stage.

So llm-d needs a picker that understands inference: it reads the request, reads each pod's live state, and decides. That component is the EPP, which lives in [`cmd/epp`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/epp) of the [llm-d-router](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66) repository. In the series [overview diagram](/images/llm-d-series/common/llm-d-overview.svg) this article covers the row marked M4 inside the blue "EPP endpoint picker (llm-d-router)" box, "Scheduling: filter → scorer → picker", together with the data layer behind it. Flow control in the same box is covered in , the KV index in [M06](/llm-d-series/m06-kv-aware-routing/), and latency prediction in [M07](/llm-d-series/m07-predicted-latency-routing/).

![llm-d overview](/images/llm-d-series/common/llm-d-overview.svg)

## The idea: break pod selection into small composable plugins

Three design choices explain most of the EPP, and none of them needs code to understand.

**The proxy moves bytes; the EPP only decides.** The EPP never forwards the request body. A proxy, usually Envoy, hands the request headers and body to the EPP over ext_proc (External Processing). The EPP computes a target and writes it into the `x-gateway-destination-endpoint` header, and the proxy sends the request there. The EPP can focus on scheduling while connection handling, retries and TLS stay in the proxy. The EPP docs are explicit that `FULL_DUPLEX_STREAMED` is the only supported body processing mode (see [epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md)).

**A decision is a pipeline.** Filters first remove unfit candidates (wrong role, wrong labels). Several scorers then each rate the survivors from 0 to 1 from their own angle (how much prefix is cached, how long the queue is, how full the KV cache is). The scores are combined with weights and a picker makes the final choice. Each stage is a plugin that you declare, combine and weight in YAML.

**Data is separate from decisions.** Scheduling sits on the request path and has to be fast, so it cannot ask every pod "how busy are you?" at request time. The EPP runs an asynchronous data layer that keeps discovering endpoints, scraping metrics and maintaining a prefix index in the background, and stores the results as attributes on each endpoint. Scheduling plugins read those attributes and make no network calls.

![Figure 1: Where the EPP sits on the request path](/images/llm-d-series/m04-router-epp/epp-in-request-path.svg)

## How it is built

### Layers inside the EPP

A request entering the EPP passes through four layers (see [epp.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md)):

1. **Ext-proc server**: implements Envoy's ext_proc gRPC service, in [`pkg/epp/handlers/server.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/handlers/server.go). It listens on port 9002 by default (`--grpc-port`).
2. **Request handler**: a parser plugin turns the wire protocol into an internal `InferenceRequest`. Without configuration the EPP enables `openai-parser`, `anthropic-parser`, `vllmhttp-parser` and a few others, which claim requests by path; `/v1/chat/completions`, for example, belongs to `openai-parser`. Everything downstream is protocol-agnostic.
3. **Flow control**: an optional queuing, priority and fairness layer behind the `flowControl` feature gate, covered in M08.
4. **Scheduler**: the subject of this article; it selects the target endpoint.

An endpoint here is one model-serving instance that can take requests, usually one port on one pod. In vLLM data-parallel mode a pod can expose several endpoints, which is why the code says endpoint rather than pod.

### The scheduling pipeline: profiles, filters, scorers, pickers

Scheduling starts in [`Scheduler.Schedule`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/scheduling/scheduler.go). It does not run one filter-and-score pass directly. It first asks a ProfileHandler which SchedulingProfiles to run.

A SchedulingProfile is a set of filters, a set of weighted scorers and one picker. The ProfileHandler has two extension points: `Pick` chooses which profiles run in this round, and `ProcessResults` merges their outputs once they are done. `Schedule` is a loop: call `Pick`, run the profiles it returned, hand the results back to `Pick`, and stop when `Pick` returns an empty set. Then `ProcessResults` produces the final `SchedulingResult`.

Why the extra layer? Because some requests need more than one target. With P/D disaggregation, `disagg-profile-handler` runs a prefill profile and a decode profile. The decode endpoint goes back to the proxy as the primary destination, the prefill endpoint is written into a request header, and a sidecar next to the decode pod coordinates the remote prefill (see M09). An ordinary deployment has a single profile and the EPP uses `single-profile-handler` automatically.

Inside a profile, [`SchedulerProfile.Run`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/scheduling/scheduler_profile.go) always runs in the same order:

- **Filters** run one after another, each returning a subset of the candidates. If nothing survives, the profile returns a `ServiceUnavailable` error; the request is never sent somewhere arbitrary.
- **Scorers** each score the remaining endpoints. The contract is a score in `[0,1]`, and values outside that range are clamped. The final score is `Σ(score × weight)`, and an omitted weight defaults to 1.0.
- **The picker** selects the target(s) from the scored list. If none is configured, `max-score-picker` is injected and returns a single endpoint by default.

![Figure 2: One scheduling decision](/images/llm-d-series/m04-router-epp/scheduling-pipeline.svg)

The lower half of Figure 2 is a worked example. The weights are the EPP's built-in default: with no configuration file at all, [`defaults.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/config/loader/defaults.go) uses `queue-scorer` 2, `kv-cache-utilization-scorer` 2 and `prefix-cache-scorer` 3. Pod D is removed by a `label-selector-filter` (the default has no filter; it is there for illustration). Pod A has the fullest KV cache and not the shortest queue, but 80% of the prompt is already cached there and prefix carries the biggest weight, so it wins with 4.0. That is what weights express: a cache hit is worth more than balance, but not unconditionally. If Pod A's queue keeps growing, its queue score drops to 0, its KV score falls too, and Pod B overtakes it.

Scorers also implement `Category()`, returning `Affinity` (prefers locality such as cache hits), `Distribution` (prefers spreading load) or `Balance`. It does not enter the arithmetic, but it helps you sanity-check a profile: affinity alone creates hot spots, distribution alone wastes the cache.

### Built-in plugins

All plugins live under [`pkg/epp/framework/plugins`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins), each with its own README. The table lists the ones you meet most often in scheduling; stability levels come from the registration code in [`runner.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/cmd/epp/runner/runner.go).

| Plugin type | Role | Signal | Stability |
|---|---|---|---|
| `label-selector-filter` | Filter | endpoint labels match a label selector | Stable |
| `prefill-filter` / `decode-filter` / `encode-filter` | Filter | the `llm-d.ai/role` label | Beta |
| `prefix-cache-affinity-filter` | Filter | "sticky" endpoints with high prefix hits, with a TTFT load gate | Beta |
| `slo-headroom-tier-filter` | Filter | tiers by SLO headroom (M07) | Beta |
| `queue-scorer` | Scorer | waiting queue length, min-max normalized | Beta |
| `kv-cache-utilization-scorer` | Scorer | `1 − KV usage` | Beta |
| `running-requests-size-scorer` | Scorer | number of running requests | Beta |
| `load-aware-scorer` | Scorer | waiting queue against a threshold, scores in `[0, 0.5]` | Beta |
| `prefix-cache-scorer` | Scorer | prefix match ratio (optionally match length) | Beta |
| `lora-affinity-scorer` | Scorer | adapter active 1.0, free slot 0.8, waiting 0.6 | Beta |
| `token-load-scorer` | Scorer | in-flight tokens (the uncached part) | Beta |
| `active-request-scorer` | Scorer | in-flight requests | Beta |
| `no-hit-lru-scorer` | Scorer | sends cold requests to the endpoint that least recently took one | Beta |
| `latency-scorer` | Scorer | predicted latency headroom against the SLO (M07) | Beta |
| `session-affinity-scorer` | Scorer | sends a session back to its previous endpoint | Alpha |
| `max-score-picker` / `random-picker` / `weighted-random-picker` | Picker | highest score / random / score-weighted random | Stable |
| `single-profile-handler` | ProfileHandler | runs a single profile | Stable |
| `disagg-profile-handler` | ProfileHandler | one profile each for prefill and decode | Beta |

Two pairs are easy to mix up. `queue-scorer` and `load-aware-scorer` both look at the waiting queue, but the former normalizes relative to the other candidates so the shortest queue always gets 1, while the latter uses an absolute threshold and caps an empty queue at 0.5, because an empty queue does not prove there is spare capacity. And `prefix-cache-scorer` versus `prefix-cache-affinity-filter`: the scorer with `max-score-picker` maximizes hits but tends to pile similar requests onto one pod; the filter first narrows candidates to the sticky set, lets load scorers balance inside it, and opens up all endpoints when the sticky ones get noticeably slower. At the pinned commit the optimized-baseline guide in the main repo uses exactly that: `prefix-cache-affinity-filter` plus `token-load-scorer` (see [optimized-baseline.values.yaml](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/router/optimized-baseline.values.yaml)).

### Plugin stability levels

Every plugin is registered with a stability level, defined in [`stability.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/interface/plugin/stability.go) and documented in [`pkg/epp/framework/plugins/README.md`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/README.md):

- **Alpha**: experimental; parameters and behaviour may change at any time. If the configuration uses any Alpha plugin, the EPP must be started with `--allow-experimental-plugins`, or it refuses to start.
- **Beta**: feature-complete and allowed by default. Backwards compatible within the current version, with a "+2 minor versions" deprecation window before removal.
- **Stable**: production grade and compatible across minor releases; breaking changes only on major versions.

Deprecation goes through `RegisterDeprecated`, which records the deprecating version, the planned removal version and the replacement type, and logs a warning on load. The README above says "currently all in-tree plugins are Alpha or Beta", yet `runner.go` already registers `label-selector-filter`, `max-score-picker`, `single-profile-handler` and others as `StabilityStable`. The README itself names `runner.go` as the single source of truth, so trust the code.

### The data layer: where the signals come from

Every number the scheduling plugins read comes from the data layer (see [datalayer.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/datalayer.md)). Its model is Source → Extractor → Attribute: a source fetches raw data, an extractor turns it into structured attributes, and those attributes are stored on each endpoint.

![Figure 3: The data layer](/images/llm-d-series/m04-router-epp/data-layer.svg)

**Endpoint discovery.** On Kubernetes the EPP watches an `InferencePool` and the pods it selects by default. If you would rather not install the InferencePool CRD, `--endpoint-selector` with `--endpoint-target-ports` gives the EPP a pod selector directly (the code calls this standalone mode), but it still watches Kubernetes pods. Both are Kubernetes only. Without Kubernetes at all, configure the `file-discovery` plugin to read an endpoints file, with optional `watchFile` hot reload. When a discovery plugin is configured, the EPP starts no controller manager and needs no RBAC; see [discovery.md](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/discovery.md).

**Metrics scraping.** `metrics-data-source` periodically sends `GET /metrics` to every endpoint and `core-metrics-extractor` maps the result to standard attributes. Both are injected by default, so this works with no configuration. The mapping is per inference engine; the engine type comes from the `llm-d.ai/engine-type` pod label and defaults to vLLM. For vLLM it maps `vllm:num_requests_waiting` → `WaitingQueueSize`, `vllm:num_requests_running` → `RunningRequestsSize`, `vllm:kv_cache_usage_perc` → `KVCacheUsagePercent`, and `vllm:lora_requests_info` → the LoRA `ActiveModels` / `WaitingModels`. For SGLang the inputs are `sglang:num_queue_reqs`, `sglang:num_running_reqs` and `sglang:token_usage`. Built-in configs also cover ATOM, TokenSpeed, trtllm-serve and Triton (see [`factories.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/datalayer/extractor/metrics/factories.go)). The base polling tick is `--refresh-metrics-interval`, 50ms by default, and metrics not refreshed within `--metrics-staleness-threshold` (2s by default) count as stale.

**Other sources.** `kv-events-source` (Alpha) subscribes to the KV cache block events vLLM publishes over ZMQ and feeds `precise-prefix-cache-producer`, which maintains an exact prefix index; that is the topic of [M06](/llm-d-series/m06-kv-aware-routing/). `models-data-source` polls `/v1/models` for the loaded models.

**Request-time producers.** Some data only exists once you have the request, such as "how much of this prompt is cached on each endpoint". Plugins implementing `DataProducer` compute it once per request, before scheduling. `approx-prefix-cache-producer` estimates prefix hits from the EPP's own routing history, and `inflight-load-producer` counts requests and tokens the EPP has dispatched to each endpoint that have not finished yet. The latter matters: metrics are scraped periodically, and between two scrapes the EPP may already have sent dozens of requests to the same pod. Looking only at metrics causes herding, and the in-flight counters fill that gap. These producers are registered with `RegisterAsDefaultProducer`, so if a scorer declares that it needs their output and you did not configure one, the EPP instantiates it for you. Plugins declare their inputs through `Consumes()`, and at startup the framework checks that the dependency graph is acyclic and that every required key has a producer.

**About server introspection.** [llm-d-api-extensions](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/README.md) adds three read-only vLLM endpoints, `GET /plugins/llm-d-server-introspection/{config,devices,kv-cache}`, describing the server's launch parameters, hardware and KV cache capacity, explicitly for llm-d's routing and scheduling. At the pinned commit, however, nothing in the llm-d-router source calls these paths. The EPP still gets its information from `/metrics`, `/v1/models` and KV events.

### EndpointPickerConfig: wiring plugins together

The EPP is configured with an `EndpointPickerConfig` YAML passed through `--config-file` or `--config-text` (see [configuration.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/configuration.md)). It looks like a Kubernetes resource but is not a CRD: no controller reconciles it, it is read once at startup, and a change needs a restart. Use `apiVersion: llm-d.ai/v1`; the older `v1alpha1` still loads but is reported as deprecated.

Think of the config as a graph. The `plugins` section declares nodes (type, instance name, parameters), and the `schedulingProfiles`, `flowControl` and `dataLayer` sections reference those nodes by name to give them roles. A type can be instantiated several times under different names, for example one filter per P/D profile with different parameters. Here is a complete example that combines a filter, three scorers and weights:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- name: stable-only                # one type, any number of named instances
  type: label-selector-filter
  parameters:
    matchLabels:
      tier: stable
- type: prefix-cache-scorer        # its approx-prefix-cache-producer is instantiated automatically
- type: queue-scorer
- type: kv-cache-utilization-scorer
- type: max-score-picker
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: stable-only         # filters run first
  - pluginRef: prefix-cache-scorer
    weight: 3
  - pluginRef: queue-scorer
    weight: 2
  - pluginRef: kv-cache-utilization-scorer
    weight: 2
  - pluginRef: max-score-picker    # injected if omitted
```

A few defaults are worth remembering. If `schedulingProfiles` is omitted entirely, a profile named `default` is generated that references every filter, scorer and picker in `plugins` (so declaring two pickers and omitting profiles is an error). A profile without a picker gets `max-score-picker`. A single profile implies `single-profile-handler`. Plugins such as `DataProducer` and `Admitter` are wired automatically by interface as soon as they appear in `plugins`. Before deploying, `--validate-config` checks the configuration and exits without starting servers or contacting Kubernetes.

With the Helm charts on Kubernetes, the config goes into a ConfigMap through `router.epp.pluginsConfigFile` and `router.epp.pluginsCustomConfig`, which is how all the guides do it. Outside Kubernetes it is just a file.

### High availability: how several EPP replicas cooperate

The EPP sits on the request path, so if it is down every request suffers. Production deployments run several replicas, in one of three modes (see the [router operations guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/components/router.md) and [llm-d-router operations.md](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/operations.md)).

![Figure 4: Three high-availability modes for the EPP](/images/llm-d-series/m04-router-epp/ha-modes.svg)

**Active-passive with a Lease.** With `--ha-enable-leader-election`, replicas elect a leader through a `coordination.k8s.io/Lease`, and only the leader serves ext_proc traffic. This relies on the Kubernetes API. Switchover takes 10 to 30 seconds; if the proxy is configured to fail open, it sends requests straight to the backends in the meantime and routing is entirely unoptimized.

**Active-passive with priority routing.** Instead of an election, Envoy uses priorities (primary at priority 0, standby at priority 1) plus outlier detection. Switchover is under a second and the standby stays warm. In the Helm chart this is `router.proxy.priorityRouting.enabled`; GKE Gateway mode uses Preferred Backends for the same effect. This is purely proxy configuration, so in principle the same Envoy setup works outside Kubernetes. The docs recommend it over Lease-based election.

**Active-active.** Turn election off and every replica serves traffic. Throughput scales almost linearly (the docs quote 2.0x for two replicas, 2.7x for three, 3.5x for four), and an HPA can scale the replica count. The catch is that replicas share no state by default: each knows only the requests it dispatched, and `approx-prefix-cache-producer` only learns prefixes from traffic it routed itself, so hit rates drop noticeably. The Alpha `redis-syncer` (`router.epp.crossReplica.enabled` in the chart) uses an external Redis 7.4 or newer to share in-flight load and a recent window of prefix hashes. It is eventually consistent, so two replicas can still make the same decision at the same moment. Flow-control queues and fairness accounting are always per replica and are not synchronized. Plugins that read live backend metrics, such as `queue-scorer` and `kv-cache-utilization-scorer`, work naturally in active-active because they read the backends directly.

### Writing a custom plugin

When the built-in plugins are not enough, write your own. Every plugin implements the base `plugin.Plugin` interface (a single `TypedName()` method) and then the role interfaces from [`scheduling/plugins.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/interface/scheduling/plugins.go):

```go
type Filter interface {
    plugin.Plugin
    Filter(ctx context.Context, request *InferenceRequest, pods []Endpoint) []Endpoint
}
type Scorer interface {
    plugin.Plugin
    Category() ScorerCategory
    Score(ctx context.Context, request *InferenceRequest, pods []Endpoint) map[Endpoint]float64
}
type Picker interface {
    plugin.Plugin
    Pick(ctx context.Context, scoredPods []*ScoredEndpoint) *ProfileRunResult
}
```

Plugins are built by a factory `func(name string, parameters *json.Decoder, handle plugin.Handle) (plugin.Plugin, error)` and registered with `plugin.Register(type, stability, factory)`. An out-of-tree plugin does not touch the llm-d-router repo: you write your own `main`, register the plugin, then start the runner (see [plugins-vs-builtins.md](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/plugins-vs-builtins.md)). The scorer below gives 1 to endpoints carrying a given label, which is one way to say "prefer the H100 nodes":

```go
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"

	ctrl "sigs.k8s.io/controller-runtime"

	"github.com/llm-d/llm-d-router/cmd/epp/runner"
	fwkplugin "github.com/llm-d/llm-d-router/pkg/epp/framework/interface/plugin"
	fwksched "github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
)

const PreferLabelScorerType = "prefer-label-scorer"

var _ fwksched.Scorer = &PreferLabelScorer{} // compile-time interface check

type preferLabelParams struct {
	Key   string `json:"key"`
	Value string `json:"value"`
}

type PreferLabelScorer struct {
	typedName fwkplugin.TypedName
	params    preferLabelParams
}

func (s *PreferLabelScorer) TypedName() fwkplugin.TypedName      { return s.typedName }
func (s *PreferLabelScorer) Category() fwksched.ScorerCategory { return fwksched.Affinity }

func (s *PreferLabelScorer) Score(_ context.Context, _ *fwksched.InferenceRequest,
	endpoints []fwksched.Endpoint) map[fwksched.Endpoint]float64 {
	scores := make(map[fwksched.Endpoint]float64, len(endpoints))
	for _, ep := range endpoints {
		if ep.GetMetadata().Labels[s.params.Key] == s.params.Value {
			scores[ep] = 1.0
		} else {
			scores[ep] = 0.0
		}
	}
	return scores
}

func PreferLabelScorerFactory(name string, raw *json.Decoder, _ fwkplugin.Handle) (fwkplugin.Plugin, error) {
	p := preferLabelParams{}
	if raw != nil {
		if err := raw.Decode(&p); err != nil {
			return nil, fmt.Errorf("parse %s parameters: %w", PreferLabelScorerType, err)
		}
	}
	if p.Key == "" {
		return nil, fmt.Errorf("%s: parameter 'key' is required", PreferLabelScorerType)
	}
	return &PreferLabelScorer{
		typedName: fwkplugin.TypedName{Type: PreferLabelScorerType, Name: name},
		params:    p,
	}, nil
}

func main() {
	// New plugins should start as Alpha, which requires --allow-experimental-plugins
	fwkplugin.Register(PreferLabelScorerType, fwkplugin.StabilityAlpha, PreferLabelScorerFactory)
	if err := runner.NewRunner().WithExecutableName("my-epp").Run(ctrl.SetupSignalHandler()); err != nil {
		os.Exit(1)
	}
}
```

This compiles against the pinned commit. Add `type: prefer-label-scorer` with its parameters under `plugins`, reference it with `pluginRef` and a weight in a profile, and you are done. Forget `--allow-experimental-plugins` and `--validate-config` tells you straight away: `plugin 'prefer-h100' (type: 'prefer-label-scorer') has Alpha stability level, but command line flag --allow-experimental-plugins is not set`.

![Figure 5: A plugin from registration to execution](/images/llm-d-series/m04-router-epp/plugin-lifecycle.svg)

A plugin that reads metrics should also implement `Consumes()` from `ConsumerPlugin` to declare the data keys it needs (see how [`queuedepth/queue.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/scorer/queuedepth/queue.go) declares `WaitingQueueSizeKey`). The framework uses this to check that a producer exists, and at run time it limits which attributes the plugin may read or write; violations are counted in `llm_d_epp_plugin_data_scope_violations_total`. Also keep plugins and builtins apart: a policy users can switch off or swap is a plugin, while infrastructure the EPP cannot run without (such as the flow-control runtime) is a builtin and never enters the registry.

## Try it: an EPP on simulators, no Kubernetes

This experiment needs neither a GPU nor Kubernetes. We start three fake vLLM servers with [llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/tree/887934bf10fe567d31bb0ba62e2544ba291bf879), label one of them `tier: canary` and expect it never to be picked, then saturate another one and check that the EPP steers around it. The layout follows the [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md).

Step 1: start three simulators. Without `--render-url` the simulator uses its built-in lightweight tokenizer, so any model name works. `--max-num-seqs 2` makes it queue easily:

```bash
# or use the image ghcr.io/llm-d/llm-d-inference-sim with the same arguments
for i in 0 1 2; do
  llm-d-inference-sim --model demo-model --port 800$i --max-num-seqs 2 \
    --time-to-first-token=300ms --inter-token-latency=50ms &
done
```

Step 2: write the endpoints file `/etc/epp/endpoints.yaml` (`file-discovery` requires literal IPv4 addresses):

```yaml
endpoints:
  - name: sim-0
    address: 127.0.0.1
    port: "8000"
    labels: {tier: stable}
  - name: sim-1
    address: 127.0.0.1
    port: "8001"
    labels: {tier: stable}
  - name: sim-canary
    address: 127.0.0.1
    port: "8002"
    labels: {tier: canary}
```

Step 3: the EPP config `/etc/epp/config.yaml`, which is the example above plus discovery and the data layer:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- name: file-discovery
  type: file-discovery
  parameters:
    path: /etc/epp/endpoints.yaml
    watchFile: true
- name: stable-only
  type: label-selector-filter
  parameters:
    matchLabels:
      tier: stable
- type: prefix-cache-scorer
- type: queue-scorer
- type: kv-cache-utilization-scorer
- type: max-score-picker
- name: metrics-source
  type: metrics-data-source
- name: metrics-extractor
  type: core-metrics-extractor
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: stable-only
  - pluginRef: prefix-cache-scorer
    weight: 3
  - pluginRef: queue-scorer
    weight: 2
  - pluginRef: kv-cache-utilization-scorer
    weight: 2
  - pluginRef: max-score-picker
dataLayer:
  injectDefaults: false
  discovery:
    endpoints:
      pluginRef: file-discovery
  sources:
  - pluginRef: metrics-source
    extractors:
    - pluginRef: metrics-extractor
```

Step 4: validate and start the EPP. Build the binary with `make build-epp` in the llm-d-router repo or use the image `ghcr.io/llm-d/llm-d-router-endpoint-picker`. `--emit-endpoint-scores` writes each endpoint's total score into the dynamic metadata returned to Envoy, which is handy for watching decisions:

```bash
epp --config-file=/etc/epp/config.yaml --validate-config   # prints "Configuration is valid"

epp --config-file=/etc/epp/config.yaml \
    --pool-name=file-discovery --pool-namespace=default \
    --grpc-port=9002 --grpc-health-port=9003 --metrics-port=9090 \
    --secure-serving=false --health-checking=true \
    --emit-endpoint-scores --v=2
```

In file-discovery mode `--pool-name` and `--pool-namespace` are only labels in metrics and logs; they do not point at any Kubernetes object.

Step 5: start Envoy with the guide's [`envoy.yaml`](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/envoy/envoy.yaml). It listens on 8081, sends ext_proc to `localhost:9002`, and forwards through an `ORIGINAL_DST` cluster keyed on the `x-gateway-destination-endpoint` header.

Step 6: observe. First confirm the EPP discovered three endpoints and is scraping them:

```bash
curl -s localhost:9090/metrics | grep -E '^llm_d_epp_(ready_endpoints|per_endpoint_queue_size)'
# llm_d_epp_per_endpoint_queue_size{model_server_endpoint="sim-0",name="file-discovery"} 0
# llm_d_epp_per_endpoint_queue_size{model_server_endpoint="sim-1",name="file-discovery"} 0
# llm_d_epp_per_endpoint_queue_size{model_server_endpoint="sim-canary",name="file-discovery"} 0
# llm_d_epp_ready_endpoints{name="file-discovery"} 3
```

Then bypass Envoy to flood sim-0 with eight long requests so it queues, and send a few requests through Envoy:

```bash
for i in $(seq 8); do
  curl -s localhost:8000/v1/completions -H 'Content-Type: application/json' \
    -d '{"model":"demo-model","prompt":"load","max_tokens":200}' >/dev/null &
done
for p in a b c; do
  curl -s localhost:8081/v1/completions -H 'Content-Type: application/json' \
    -d "{\"model\":\"demo-model\",\"prompt\":\"question $p\",\"max_tokens\":20}" >/dev/null
done
curl -s localhost:9090/metrics | grep '^llm_d_epp_scheduler_attempts_total'
```

I ran this against an EPP and simulator built from source at the pinned commit (with a minimal ext_proc client standing in for Envoy). sim-0's `llm_d_epp_per_endpoint_queue_size` rose to 4, every following request went to sim-1, and the dynamic metadata carried the scores `127.0.0.1:8000 → 2` and `127.0.0.1:8001 → 4`: neither had a prefix hit, both got 1 × 2 = 2 from KV, and sim-1 got another 1 × 2 = 2 from the queue. sim-canary never appears in the scores because the filter removed it. Try setting the `queue-scorer` weight to 0, restart the EPP, and see whether traffic returns to sim-0. Or remove sim-1 from the endpoints file (atomic replace with `mv`) and watch for `endpoints file changed, reloading` in the EPP log.

To do the same on Kubernetes, switch to InferencePool discovery and put the config into the Helm value `router.epp.pluginsCustomConfig`; nothing else changes.

## Limits and what comes next

**No hot reload of the config.** `EndpointPickerConfig` is read only at startup, so changing a weight means restarting the EPP. With active-active replicas you can roll the restart; with Lease-based active-passive, the 10 to 30 second switchover runs unoptimized.

**Weights are tuned by hand.** A weighted linear sum is simple and transparent, but the weights are empirical. Both the default 3:2:2 and the optimized-baseline filter plus token-load combination were measured on specific hardware and models, and the default `peakPrefillThroughput` of `prefix-cache-affinity-filter` is explicitly calibrated for Qwen3-32B on H100. New hardware or a new traffic shape means measuring again; the guides ship a calibration recipe ([`guides/recipes/router/calibration`](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/recipes/router/calibration)). The next step beyond hand-tuned weights is to predict latency directly and schedule on that, covered in [M07](/llm-d-series/m07-predicted-latency-routing/).

**Metrics lag.** Scraping is periodic, so metrics describe the past. The in-flight load producer and `--metrics-staleness-threshold` soften this, but a burst can still briefly concentrate on one endpoint.

**Cross-replica state is still Alpha.** `redis-syncer` and `k8s-peer-discovery` are Alpha, and flow control does not span replicas.

**Server introspection is not wired in yet.** llm-d-api-extensions can already report KV cache capacity, hardware and launch parameters, but the EPP does not consume them; it still infers such information from Prometheus metric labels (for example `vllm:cache_config_info`).

**Plugin stability is converging.** Most plugins are Beta and a few are Stable; the project plans to promote more to Stable as it approaches 1.0. The multi-cluster variants (`multicluster-queue-scorer` and friends) are all Alpha.

## Summary

- The EPP does not carry requests; it tells the proxy where to send them over ext_proc, in the `x-gateway-destination-endpoint` header.
- Scheduling is a ProfileHandler-driven Filter → Score → Pick pipeline, and the final score is the weighted sum of the scorers; P/D disaggregation uses multiple profiles.
- The data layer discovers endpoints, scrapes `/metrics`, and tracks prefixes and in-flight load in the background, so scheduling reads only local attributes.
- Plugins come in Alpha, Beta and Stable; Alpha needs `--allow-experimental-plugins`, and `runner.go` is the source of truth.
- The config is an `EndpointPickerConfig` read at startup, not a CRD, and the EPP can run with no Kubernetes at all using `file-discovery`.
- High availability comes in three forms, Lease active-passive, priority-routing active-passive and active-active, and active-active needs care with prefix state.

## Further reading

- EPP [architecture](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/epp.md), [scheduling](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/scheduling.md), [data layer](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/datalayer.md), [configuration](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/configuration.md)
- [Creating a new filter](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/create_new_filter.md), [plugins vs builtins and out-of-tree registration](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/plugins-vs-builtins.md)
- [Endpoint discovery and file-discovery](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/discovery.md), [the /debug/plugins/state endpoint](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/docs/plugin_debug.md)
- [Router operations and high availability](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/components/router.md), [No-Kubernetes deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md)
- [vLLM introspection endpoints in llm-d-api-extensions](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/vllm/README.md)
{% endraw %}

{% include llm-d-series-nav.html %}
