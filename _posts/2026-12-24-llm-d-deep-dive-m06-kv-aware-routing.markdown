---
layout: post
title: 'llm-d Deep Dive M06: KV-cache-aware routing'
date: 2026-12-24 21:57:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m06-kv-aware-routing/
series: llm-d Deep Dive
series_id: M06
series_part: Part 3 Core Components
description: Send each request to a pod that already caches its prefix so prefill is not repeated, without letting a popular prefix overwhelm one pod.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [M04 Which pod gets the request: the Router and EPP](/llm-d-series/m04-router-epp/), [T03 Tokenizers, prefix hashing and ZMQ event streams](/llm-d-series/t03-prefix-hash-and-kv-events/)
>
> In one sentence: send each request to a pod that already caches its prefix so prefill is not repeated, without letting a popular prefix overwhelm one pod.

![llm-d at a glance](/images/llm-d-series/common/llm-d-overview.svg)

This article covers the "KV index" box marked M6 inside the EPP (Endpoint Picker) in the overview diagram, plus the dashed "KV events" line pointing to it from vLLM: how the EPP learns which pod caches which prefix, and how it turns that into routing decisions.

## 1. The problem: prefix caching breaks down across replicas

Start with a concrete case. Every request to a customer-support app carries the same 6,000-token system prompt (product manual, tool definitions, conversation rules), followed by this turn's 1,200-token question and earlier turns. The model runs on 8 vLLM replicas.

vLLM's Automatic Prefix Caching lets the second request with that prefix skip those 6,000 tokens of prefill (the phase that processes the whole prompt in one pass). Prefill cost grows with prompt length, and for long prompts it dominates TTFT (Time To First Token). With a prefix hit, only the new 1,200 tokens need computing.

But the prefix cache is **private to each vLLM process**. If the load balancer in front uses round-robin or random selection, turn N of a conversation has a 7 in 8 chance of landing on another replica that lacks the prefix, and all 6,000 tokens are recomputed. Worse, every replica ends up caching its own copy of the same system prompt; eight copies take GPU memory that could hold other prefixes, and the hit rate drops further.

A public test on the llm-d blog puts numbers on the gap ([KV-Cache Wins You Can See](https://llm-d.ai/blog/kvcache-wins-you-can-see), 2025-09-24): 8 vLLM pods with 2 H100s each, 150 enterprise customers with 6,000-token contexts, 1,200-token questions, load ramping from 3 to 60 QPS. Random scheduling had a P90 TTFT of 92.551 s, load-only scheduling 94.865 s, and scheduling on precise cache locality 0.542 s. Section 4 has the full data.

So the question is: **how do you send a request to where its prefix is cached, without creating hot spots?**

## 2. The idea: know where the cache is, then trade hits against load

### 2.1 Two ways of knowing

![Approximate vs precise prefix routing](/images/llm-d-series/m06-kv-aware-routing/approx-vs-precise.svg)

To answer "which pod holds this prefix", the EPP has two possible sources:

- **Approximate**: the EPP keeps its own books. Each time it sends a request to a pod, it notes that this prefix is probably on that pod now, and checks those notes for the next request with the same prefix. No model server cooperation is needed, but the notes drift from reality: when a pod evicts a prefix under memory pressure, the EPP does not find out.
- **Precise**: the model servers tell the EPP. vLLM emits an event over ZMQ every time it stores or evicts a KV block. The EPP subscribes to every pod and maintains an index that matches the real caches. The cost is tokenization identical to vLLM's, an event channel, and some operational work.

Both split the prompt into fixed-size blocks, hash them as a chain, and count how many consecutive blocks from block 0 each pod has cached. Blocks, chained hashing, why tokenization must match and the event format are covered in [T03](/llm-d-series/t03-prefix-hash-and-kv-events/); this article reuses its terms: block key, request key, engine key.

### 2.2 Cache hits and load pull in opposite directions

Once you know each pod's hit level, the obvious move is to send to whichever pod hits the most. That creates hot spots: one popular system prompt pulls every request onto the same pod, its queue grows, and TTFT ends up worse than recomputing on a cold pod. At the other extreme, weighted random selection by hit score removes hot spots, but many requests go to cold pods and the cache benefit is diluted.

llm-d's current recommendation can be summed up as "sticky until saturated" (see the [llm-d blog](https://llm-d.ai/blog/sticky-until-saturated-token-aware-routing)):

1. Narrow the candidates to the pods that have the prefix cached.
2. If those pods are so busy that they would be much slower than a cold pod, lift the restriction and let every pod compete.
3. Pick the least-loaded pod among the survivors, where the load measure already subtracts what is cached.

### 2.3 When to use which

Approximate indexing goes wrong mainly when the cache does not fit. Suppose each pod's KV memory holds 300k tokens, while the prefixes of all active sessions add up to six times that. The approximate index remembers that it sent a prefix somewhere, but not that the pod evicted it to make room. The more confidently it sends requests back to the "usual" pod, the more likely it lands them on a pod that no longer has the cache and that it has already turned into a hot spot. When the working set fits comfortably in GPU memory, approximate and precise behave almost the same, because prefixes that were sent are mostly still there.

A rule of thumb:

- Little prefix reuse, or a working set much smaller than total cache capacity: the approximate implementation in the optimized-baseline guide is enough, with no extra dependencies.
- Multi-turn chat, agents, long system prompts, RAG: long, heavily reused prefixes and real cache pressure call for the precise implementation.
- CPU offloading, P/D disaggregation, multimodal or LoRA: cache state is even harder to infer from "I sent it there", so precise routing pays off more.

## 3. Implementation: plugins and data flow

The EPP is built from plugins (see [M04](/llm-d-series/m04-router-epp/)): DataProducer plugins prepare per-endpoint data before scheduling, then Filter, Scorer and Picker plugins filter, score and choose. KV-aware routing is a combination of the plugins below, all under llm-d-router's [`pkg/epp/framework/plugins`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins).

### 3.1 The approximate implementation

| Plugin | Role |
|---|---|
| [`token-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/tokenizer/README.md) (`estimate` backend) | No tokenizer; packs every 4 request bytes into one pseudo-token. Auto-created by the framework when not configured |
| [`approx-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/approximateprefix/README.md) | Splits into `blockSizeTokens` blocks (default 64), chains them with xxhash, keeps one LRU per pod (`lruCapacityPerServer`, default 31250), and writes each endpoint's `PrefixCacheMatchInfo` |
| [`prefix-cache-scorer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/scorer/prefix/README.md) or [`prefix-cache-affinity-filter`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/README.md) | Consume `PrefixCacheMatchInfo` to score or filter |

The approximate producer "learns" after scheduling: in `PreRequest` it records the chosen pod in its index. If the response shows the request never ran (the stream ended before its first chunk, or an error status came back), it removes the entries this request added, so a retry of a failed prompt is not treated as a hit. `autoTune` is on by default and infers block size and per-pod capacity from the model server's metrics.

Note that the llm-d architecture doc still says the approximate implementation approximates tokens from characters. That is outdated: the current code gets token IDs from `token-producer` (pseudo-tokens with the default `estimate` backend) and chunks by tokens.

### 3.2 The precise implementation

![The precise prefix routing chain end to end](/images/llm-d-series/m06-kv-aware-routing/precise-chain.svg)

The [precise-prefix-cache-routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md) has a complete deployment. The data moves along two paths.

**Write path (events into the index)**

1. vLLM enables KV events with `--kv-events-config`. Each pod binds a ZMQ PUB socket on `tcp://*:5556` with topic `kv@$(POD_IP):$(POD_PORT)@<model>`, plus a ROUTER socket on 5559 for replay.
2. In the EPP, [`precise-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/README.md) is registered as an extractor on `endpoint-notification-source`. When an endpoint appears it opens a ZMQ SUB to it, and when the endpoint goes away it tears the subscription down ([extractor.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/extractor.go)).
3. Events enter [`kvevents.Pool`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/README.md), whose per-pod sharded workers decode them and update [`kvblock.Index`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/README.md): `BlockStored` computes request keys from the event's `token_ids` and records the pod and tier; `BlockRemoved` maps the engine key back to the request key and evicts it.

**Read path (request to decision)**

1. [`token-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/tokenizer/README.md) with the `vllm` backend calls `/v1/completions/render`, `/v1/chat/completions/render` and friends for exact token IDs. The guide uses `vllm.endpointDiscovery` to render on the model servers themselves, round-robin over Ready endpoints, retrying once on another endpoint after a failure. vLLM 0.30 serves these endpoints only with `--enable-scale-out`.
2. `precise-prefix-cache-producer` chunks the tokens into request keys, looks them up, finds each pod's longest consecutive run from block 0, and writes `PrefixCacheMatchInfo`. GPU-tier hits weigh 1.0 and CPU-tier hits 0.8.
3. Filters and scorers consume that data and choose a pod.
4. After the choice, `speculativeIndexing: true` makes the producer write short-lived speculative entries for that pod in `PreRequest` (TTL 2 s by default). The real `BlockStored` arrives only after vLLM finishes prefill; same-prefix requests that arrive in the meantime keep their affinity through the speculative entries.

**The KV indexer has moved.** The `kvcache`, `kvblock` and `kvevents` libraries used to live in the [llm-d-kv-cache](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/README.md) repository and now live in llm-d-router's [`pkg/kvcache`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache) and [`pkg/kvevents`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents) (llm-d/llm-d-router#1886), embedded as libraries in the EPP process. Some links in the llm-d docs still point at `plugins/requestcontrol/dataproducer/...`; the actual path today is `plugins/requesthandling/dataproducer/...`.

### 3.3 Filtering and scoring: trading hits against load

![Trading cache hits against load](/images/llm-d-series/m06-kv-aware-routing/affinity-vs-load.svg)

`prefix-cache-scorer` is a stateless scorer whose score is, by default, the hit ratio (matched blocks / total blocks); `matchLengthWeight` can blend in the absolute match length. The problem is the picker it is paired with: `max-score-picker` creates hot spots and `weighted-random-picker` dilutes hits. The [filter README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/README.md#difference-from-prefix-cache-scorer) lays out this dilemma clearly.

That is why both the optimized-baseline and precise-prefix-cache-routing guides use a filter plus a load scorer instead:

- [`prefix-cache-affinity-filter`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/README.md) keeps only the "sticky" pods whose prefix score is at least `affinityThreshold` (default 0.80), or all pods if none qualify. Then it applies a TTFT load gate: it estimates each pod's TTFT as `in-flight tokens / peakPrefillThroughput`, and if the best sticky pod is slower than the best non-sticky pod by more than `maxTTFTPenaltyMs` (default 18000), it drops stickiness, keeps every pod, and counts one `llm_d_epp_prefix_cache_affinity_filter_decisions_total{outcome="load_override"}`. `explorationProbability` (default 0) can skip the gate at random so the cache gradually spreads to other pods.
- [`inflight-load-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/inflightload/README.md) tracks in-flight requests and tokens per endpoint. It counts only the **uncached** part of each request, so a cache hit naturally lowers that pod's load.
- [`token-load-scorer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/scorer/tokenload/README.md) scores by in-flight tokens, `1 - min(1, tokens / queueThresholdTokens)`, and the default `max-score-picker` takes the least loaded.

The filter README adds one constraint that is easy to miss: with this filter in place, do not also add a weighted prefix scorer. Otherwise, after the gate opens up, the prefix scorer drags requests back to the hot pod and the gate stops working.

`peakPrefillThroughput` depends on hardware and model. The default of 15928 tokens/s was measured for Qwen 32B on 2 × H100 (TP=2) as the prefill throughput of one 8192-token chunk; the precise routing guide uses 15926, measured with the [calibration script](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/recipes/router/calibration/README.md). Re-measure for another model or accelerator, or set `ttftSource` to `latencyPredictor` to use the latency predictor instead (see [M07](/llm-d-series/m07-predicted-latency-routing/)).

### 3.4 EPP configuration for precise routing

These are the plugins from [precise-prefix-cache-routing.values.yaml](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/router/precise-prefix-cache-routing.values.yaml), with comments removed:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
  - type: token-producer
    parameters:
      modelName: Qwen/Qwen3-32B
      vllm:
        endpointDiscovery:
          attemptTimeout: 2s
        messagesRenderMode: auto
        responsesRenderMode: auto
  - type: endpoint-notification-source
  - type: precise-prefix-cache-producer
    parameters:
      tokenProcessorConfig:
        blockSizeTokens: 64
        hashAlgorithm: xxh64
      speculativeIndexing: true
      indexerConfig:
        kvBlockIndexConfig:
          enableMetrics: true
      kvEventsConfig:
        engineType: "vllm"
        topicFilter: "kv@"
        concurrency: 8
        discoverPods: true
        podDiscoveryConfig:
          socketPort: 5556
          replaySocketPort: 5559
  - type: inflight-load-producer
    parameters:
      prefixMatchInfoProducerName: precise-prefix-cache-producer
  - type: prefix-cache-affinity-filter
    parameters:
      prefixMatchInfoProducerName: precise-prefix-cache-producer
      peakPrefillThroughput: 15926
  - type: token-load-scorer
dataLayer:
  sources:
    - pluginRef: endpoint-notification-source
      extractors:
        - pluginRef: precise-prefix-cache-producer
schedulingProfiles:
  - name: default
    plugins:
      - pluginRef: prefix-cache-affinity-filter
      - pluginRef: token-load-scorer
```

Things that must line up:

- `blockSizeTokens: 64` must equal vLLM's `--block-size=64`; change them together. The hash algorithm (`xxh64`) and seed need not match vLLM, thanks to the dual-key design described in T03.
- `modelName` must be the model the servers actually load, or the render call is rejected.
- `prefixMatchInfoProducerName: precise-prefix-cache-producer` is required. Leave it out and the filter and scorer read an auto-created approximate producer instead, wasting the precise index.

### 3.5 Without Kubernetes

None of the logical components depend on Kubernetes. The EPP needs to reach each model server's ZMQ port and a render endpoint, and that is all. Only endpoint discovery is Kubernetes-specific: the guide finds pods through the InferencePool's label selector. The setting is named `discoverPods`, but the producer actually consumes the data layer's endpoint notifications, so the `file-discovery` plugin from the [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md) can drive the subscriptions too. Each endpoints-file entry can set `zmqPort` for its event port; otherwise `socketPort` plus the `rankIndex` offset is used. According to [file_discovery_test.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/file_discovery_test.go), an entry with an explicit `zmqPort` subscribes to live events only, with no replay or snapshot.

The older alternative is the centralized shape: the EPP binds one socket via `kvEventsConfig.zmqEndpoint` and every vLLM connects to it. It is deprecated because the EPP can only tell which pod sent an event from the topic, and binding a non-loopback address requires an explicit `allowUntrustedPublishers: true`.

## 4. Try it

### 4.1 Deploy precise routing on Kubernetes and verify it

All commands come from the [precise routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md). The default configuration needs 4 GPUs (2 replicas × TP=2):

```bash
git clone https://github.com/llm-d/llm-d.git && cd llm-d
export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))
export GUIDE_NAME=precise-prefix-cache-routing
export NAMESPACE=llm-d-precise-prefix-cache-routing
export ACCELERATOR_TYPE=gpu MODEL_SERVER=vllm INFRA_PROVIDER=base MODEL=Qwen/Qwen3-32B
source ${REPO_ROOT}/guides/env.sh
# First install the GAIE CRDs and create the namespace and llm-d-hf-token secret as the guide shows

export ROUTER_BASE_VALUES="${REPO_ROOT}/guides/recipes/router/base.values.yaml"
export ROUTER_VALUES="${REPO_ROOT}/guides/${GUIDE_NAME}/router/${GUIDE_NAME}.values.yaml"
helm install ${GUIDE_NAME} ${ROUTER_STANDALONE_CHART} \
  -f ${ROUTER_BASE_VALUES} -f ${ROUTER_VALUES} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}

kubectl apply -n ${NAMESPACE} \
  -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/${ACCELERATOR_TYPE}/${MODEL_SERVER}/${INFRA_PROVIDER}/
```

Verify in three steps (full scripts in the guide's Verification section):

1. **Render works**: call `/v1/completions/render` on every model server pod and look for `token_ids` in the reply. Without `--enable-scale-out` you get a 404, and routing silently degrades to "no cache information".
2. **The EPP renders by itself**: around one request, `llm_d_epp_token_producer_render_duration_seconds_count{result="success"}` should go up and `llm_d_epp_token_producer_render_failures_total` should not.
3. **Affinity is engaged**: send 10 requests sharing a ~2k-token prefix, 3 s apart (longer than the 2 s speculative TTL, so routing relies on real events). Each pod's `vllm:request_success_total` should show the requests concentrated on one pod, with its `vllm:prefix_cache_hits_total` a large share of `vllm:prefix_cache_queries_total`.

In day-to-day operation, the most useful comparison is the cached-token share on both sides: on the EPP, `llm_d_epp_prefix_predicted_cached_tokens_sum / llm_d_epp_prefix_prompt_tokens_sum` (how much the EPP believes the chosen pod had cached); on the model servers, `vllm:prefix_cache_hits_total / vllm:prefix_cache_queries_total` (how much actually hit). With a complete index the two track each other. If the model servers' share is clearly higher, the index is missing blocks; if both are low, the workload simply shares few prefixes.

### 4.2 Measuring multi-turn TTFT

This article does not invent comparison numbers. The published result is the blog test from section 1:

![Published benchmark](/images/llm-d-series/m06-kv-aware-routing/benchmark-ttft.svg)

| Configuration | Output tok/s | P90 TTFT (s) | Mean TTFT (s) |
|---|---|---|---|
| precise-scheduling | 8730.0 | 0.542 | 0.298 |
| approximate-scheduling | 6944.4 | 31.083 | 13.316 |
| load-scheduling | 4428.7 | 94.865 | 46.987 |
| random-scheduling | 4428.7 | 92.551 | 45.281 |

The post concludes that precise scheduling gives about 57x lower P90 TTFT than approximate and about 25% more throughput. In that workload the cache demand is about 73% of the cluster's total cache and a single pod holds only about 1/8 of it, so the approximate index often believes a prefix is present after it has been evicted. Keep in mind that this was a September 2025 llm-d build whose default plugin mix differs from today's filter plus token-load scorer on main, and that the post names the model as Qwen3-32B in the body but Qwen/Qwen-32B in its appendix. The llm-d README also cites a Tesla and Red Hat result: on 4 × AMD MI300X running Llama 3.1 70B, prefix-cache-aware routing gave 3x higher output throughput and 2x faster TTFT than round-robin ([blog](https://llm-d.ai/blog/production-grade-llm-inference-at-scale-kserve-llm-d-vllm)).

To measure in your own environment, use [llm-d-benchmark](https://github.com/llm-d/llm-d-benchmark/blob/8390501eca29829fc3da4927b14e1624b3df86cb/README.md). It ships a multi-turn shared-prefix workload, [`shared_prefix_multi_turn_chat.yaml.in`](https://github.com/llm-d/llm-d-benchmark/blob/8390501eca29829fc3da4927b14e1624b3df86cb/workload/profiles/inference-perf/shared_prefix_multi_turn_chat.yaml.in): `shared_prefix` data with `enable_multi_turn_chat: true` (each turn appends the history to the next request), a 1,000-token system prompt, 200-token questions and 200-token outputs, in four 60-second stages from 2 to 5 QPS. Run it once against an optimized-baseline (approximate) deployment and once against precise-prefix-cache-routing (precise):

```bash
curl -sSL https://raw.githubusercontent.com/llm-d/llm-d-benchmark/main/install.sh | bash
cd llm-d-benchmark && source .venv/bin/activate

llmdbenchmark --spec guides/precise-prefix-cache-routing run \
  --endpoint-url "http://${IP}" \
  --model Qwen/Qwen3-32B \
  --namespace ${NAMESPACE} \
  --harness inference-perf \
  --workload shared_prefix_multi_turn_chat.yaml
```

Compare mean and P90 TTFT per QPS stage, and record the two hit-rate ratios from the previous section alongside. To widen the gap, copy the profile and raise `system_prompt_len`, `num_groups` and `num_prompts_per_group` until cache demand exceeds a single pod's capacity. llm-d-benchmark also has a full-factorial experiment, [`experiments/precise-prefix-cache-aware.yaml`](https://github.com/llm-d/llm-d-benchmark/blob/8390501eca29829fc3da4927b14e1624b3df86cb/experiments/precise-prefix-cache-aware.yaml), sweeping `num_groups` (40, 60) and `system_prompt_len` (8000, 5000, 1000). The run-only command in its comments references `shared_prefix_synthetic.yaml`, which does not exist under `workload/profiles/inference-perf/` (only `shared_prefix_synthetic_heavy.yaml.in` does), so check before using it.

### 4.3 Without a GPU

You can still see half of the chain without a GPU. [T03's experiment](/llm-d-series/t03-prefix-hash-and-kv-events/#8-experiment-watch-kv-events-without-a-gpu) runs llm-d-inference-sim with `--enable-kvcache`, subscribes to its `BlockStored` and `BlockRemoved` events, and shows that hits are silent. To attach an EPP as well, follow the no-kubernetes-deployment guide, list a few simulator instances with `file-discovery`, and add the precise plugins from section 3.4. Note that without `--render-url` the simulator uses pseudo-tokens, while the EPP's `vllm` render backend needs a real `vllm launch render` service; if the two disagree on tokens nothing will match. This combination has not been verified end to end for this article (to be verified).

## 5. Limitations and what is next

- **A single EPP replica.** The precise routing guide requires one EPP replica: `token-load-scorer`'s in-flight token counts are local to each process, so two replicas would each see half the load and mis-trigger the filter's gate. The index itself is fine, since each replica subscribes independently and converges.
- **Index recovery has a blind spot.** After an EPP restart it asks vLLM for a replay over port 5559, and vLLM keeps only the last 10,000 event batches. vLLM emits `BlockStored` only for newly stored blocks, never for hits, and an event whose parent block is missing from the index is dropped. So a shared system prompt cached before the replay window, and every block built on it, stays out of the index until it is evicted and stored again. The experimental snapshot option (`podDiscoveryConfig.snapshotSocketPort`, which depends on the unreleased vllm-project/vllm#57789) is meant to close that gap. SGLang has no replay buffer.
- **Render sits on the critical path.** Every request is rendered before it is routed, so slow renders add straight to TTFT, and a failed render forwards the request without cache information. The guide caps each attempt with `attemptTimeout: 2s` and recommends watching `llm_d_epp_token_producer_render_failures_total`. Rendering on the model servers also competes with inference for CPU; under pressure, switch to a dedicated `vllm launch render` pool.
- **Hybrid-attention models.** Blocks in groups such as sliding-window attention do not form a prefix, so the router indexes only full-attention-style groups and counts skipped events in `llm_d_epp_kv_cache_events_stores_skipped_total`. Finer "partial hit" handling is still in progress.
- **Data-parallel ranks.** In shared-frontend DP deployments the rank must flow through to index entries; that work is ongoing (llm-d-kv-cache#357).

## 6. Summary

- The prefix cache is private to each vLLM process, so with replicas the router has to send requests back to where their cache is; otherwise long-prompt prefill is recomputed over and over.
- llm-d has two implementations: approximate (`approx-prefix-cache-producer`, the EPP keeps its own books, no dependencies) and precise (`precise-prefix-cache-producer`, subscribing to vLLM's ZMQ KV events, with `token-producer` calling vLLM render for exact tokens). Both produce `PrefixCacheMatchInfo`.
- The precise chain: vLLM `--kv-events-config` → per-pod ZMQ PUB → `kvevents.Pool` → `kvblock.Index` → `precise-prefix-cache-producer` → `prefix-cache-affinity-filter` + `token-load-scorer`. Block size must match vLLM; the hash algorithm need not.
- The trade-off between hits and load is handled by a filter rather than weighted scoring: narrow to warm pods, open up when they are too busy, then pick by token load net of cached tokens.
- Published numbers show precise scheduling taking P90 TTFT from tens of seconds to under a second under heavy cache pressure, but on a 2025 build. Measure in your own environment with llm-d-benchmark's multi-turn shared-prefix workload, and compare the hit ratios on the EPP and vLLM sides.

## 7. Further reading

- [Prefix-Cache Aware Routing](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/prefix-cache-aware-routing.md), [KV-Cache Indexer](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/kv-indexer.md)
- [precise-prefix-cache-routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md), [optimized-baseline guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/README.md)
- [prefix-cache-affinity-filter README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/README.md), [precise-prefix-cache-producer README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/README.md)
- llm-d blog: [KV-Cache Wins You Can See](https://llm-d.ai/blog/kvcache-wins-you-can-see), [Sticky Until Saturated](https://llm-d.ai/blog/sticky-until-saturated-token-aware-routing)
- [Benchmarking with llm-d-benchmark](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/validation/benchmark.md)
{% endraw %}

{% include llm-d-series-nav.html %}
