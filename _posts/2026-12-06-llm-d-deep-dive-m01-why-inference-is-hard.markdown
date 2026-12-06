---
layout: post
title: 'llm-d Deep Dive M01: Why LLM serving is hard'
date: 2026-12-06 11:08:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m01-why-inference-is-hard/
series: llm-d Deep Dive
series_id: M01
series_part: Part 1 Background
zh_url: https://llm-d-series.vercel.app/01-background/M01-why-inference-is-hard/
description: Why round-robin and ordinary HTTP load balancing waste GPUs, what single-instance and cluster-level optimization each solve, and the questions the rest of this series answers.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [T00 vLLM internals you need](/llm-d-series/t00-vllm-core/)
>
> In one sentence: why round-robin and ordinary HTTP load balancing waste GPUs, what single-instance and cluster-level optimization each solve, and the questions the rest of this series answers.

## 1. The problem: same GPUs, slower cluster

Picture a very common deployment: 8 vLLM instances serving Llama-3-8B, one H100 each, behind an ordinary L7 load balancer doing round-robin. Dozens of applications use it. Each has its own system prompt of 2,000 to 6,000 tokens; user questions are usually a hundred or two tokens, and multi-turn chats resend the growing history every turn.

By the estimate in [T00](/llm-d-series/t00-vllm-core/), one such GPU holds about 400,000 tokens of KV cache. Eight of them hold 3.2 million tokens, far more than all the system prompts combined. Yet once traffic arrives you see some odd things:

- The prefix hit rate, `vllm:prefix_cache_hits_total / vllm:prefix_cache_queries_total`, is low, even though most prompt tokens are repeated system prompts.
- All 8 instances receive almost the same number of requests, yet one or two of them keep spiking in `vllm:num_requests_waiting`, and they drag P99 TTFT up.
- Adding machines helps less than expected. Double the instance count and the hit rate actually drops.

All three have the same root cause. Round-robin and least-connections assume that requests are uniform and replicas are interchangeable, and LLM inference requests violate both. This article first pins down how LLM requests differ from web requests, then uses a concrete example and a reproducible experiment to put numbers on the waste, explains what single-instance optimization (vLLM) and cluster-level optimization (llm-d) each solve, and ends with the list of questions the series answers.

## 2. The idea: three ways LLM requests differ from web requests

![Three ways LLM requests differ from web requests](/images/llm-d-series/m01-why-inference-is-hard/web-vs-llm.svg)

### 2.1 Stateful: the KV cache stays on the GPU that built it

Web services strive to be stateless. Session data lives in Redis or a database, any replica can handle any request, and every replica pays the same cost. That is why round-robin, random and least-connections all work well.

The state in LLM inference is the KV cache. Whichever instance prefilled a prompt keeps that prompt's KV in its HBM. If the next request with the same prefix lands on the same instance, the prefix is reused and only the new few hundred tokens are computed. If it lands elsewhere, that instance has no such KV and must prefill from scratch. This is not application-level session state, and the load balancer cannot see it, but it decides whether a request costs 1x or 10x or more.

### 2.2 Length and cost vary enormously

A web request takes milliseconds to tens of milliseconds, and requests look alike. An LLM request may have 100 input tokens of small talk or a 100k-token document; it may produce a single classification token or a reasoning trace of tens of thousands. Prefill cost grows roughly linearly with input length (faster for long contexts, where attention dominates) and decode time grows linearly with output length. A 1000x cost difference between two requests is normal. "Every replica gets the same number of requests" is therefore meaningless; what needs balancing is token load and KV usage.

### 2.3 Long-lived streaming

A web request returns in tens of milliseconds and frees its connection. An LLM request streams for seconds to minutes and holds a batch slot plus an ever-growing chunk of KV memory the whole time. The load balancer sees "12 connections on this replica"; it cannot see that one of them is a 30k-token document and the other 11 are short questions. By the time it notices the replica slowing down, a queue has already formed behind it.

## 3. Scattered prefixes, in numbers

### 3.1 One system prompt, four pods

Start with the simplest case (Figure 2). App A has a 4,000-token system prompt and 200-token user questions. Four requests arrive in a row and the cluster has four pods.

![Requests sharing one system prompt, scattered by round-robin](/images/llm-d-series/m01-why-inference-is-hard/prefix-scatter.svg)

Round-robin sends A1 through A4 to pods 1 through 4. Each pod sees the system prompt for the first time and prefills 4,200 tokens, 16,800 tokens in total, and the same system-prompt KV is now stored on four GPUs.

Prefix-aware routing sends all four to pod 1. A1 misses and prefills 4,200 tokens; A2 to A4 hit the prefix and compute only 200 tokens each. That is 4,800 tokens in total, 71% less. The KV is stored once, and the other three pods keep their cache for other applications.

Time makes it more tangible. Suppose an instance prefills on the order of 10,000 tokens per second (an assumption for the arithmetic; the real figure depends on model, hardware and concurrency). Then a 4,200-token prefill takes about 420 ms and a 200-token one about 20 ms. For the user, TTFT goes from over 400 ms to a few tens of milliseconds.

You might object that after a while every pod will have cached the system prompt and everything will hit. With a single application and enough memory, that is true, at the price of N cold starts and N duplicate copies of the KV. Real clusters have more than one prefix.

### 3.2 With many prefixes, round-robin hit rates collapse

Real traffic carries many distinct prefixes: system prompts for dozens of apps, the histories of thousands of multi-turn chats, the tool definitions and intermediate results an agent sends each turn. Under round-robin every pod sees every prefix, so every pod "wants" to cache all of them. Each GPU has to hold the whole cluster's prefix working set. Add more replicas and the burden per GPU does not shrink; the effective cache capacity of the cluster stays at one GPU's worth.

Pin prefixes to instances and the working set is split N ways. Each GPU only holds its share, and the effective capacity approaches the sum of N GPUs. Multi-turn chat is the extreme case: under round-robin the next turn lands on the previous turn's pod with probability 1/N, 12.5% with 8 pods, before counting evictions. Agents amplify this further: one task calls the model dozens of times, each call carries all earlier tool calls and results, the prefix keeps growing, and every miss recomputes more tokens. That is why the optimized-baseline guide lists "multi-turn" first among the ways LLM requests break round-robin's assumptions.

I ran an experiment with [llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/kv-cache.md) (full commands in section 6): 4 simulated instances, each with 1024 blocks × 16 = 16,384 tokens of KV; 16 apps with about 2,100-token system prompts each, about 33,600 tokens together, more than one instance holds but less than four; 160 requests in random order.

![When the cache cannot hold every prefix, round-robin hit rate collapses](/images/llm-d-series/m01-why-inference-is-hard/cache-collapse.svg)

| Policy | Prefix hit rate | Mean TTFT | P90 TTFT |
|---|---|---|---|
| Round-robin | 37.7% | 160 ms | 251 ms |
| App pinned to an instance | 89.6% | 34 ms | 249 ms |

Under round-robin each instance would need 33,600 tokens but only fits about 7 apps, so the hit rate approaches 7/16. With pinning each instance holds 4 apps, about 8,400 tokens, with room to spare, giving 89.6%; the missing 10% is each app's first cold request. Mean TTFT differs by more than 4x, and in the simulator all of it comes from prefill work avoided. P90 is similar for both because cold requests need a full prefill under either policy. On real GPUs, the prefill compute saved can also serve more requests, so the gain is larger than the simulator shows.

### 3.3 Equal request counts are not equal load

The second kind of waste comes from cost variance (Figure 4). Round-robin gives each of four pods three requests, which looks fair. Counted in prompt tokens, pod 2 got a 32k-token document and carries more than 12x the load of pod 1, and the short requests behind it wait. Least-connections does not help: it counts connections, not their weight, and because decode runs for tens of seconds the connection count barely moves in the meantime.

![Equal request counts are not equal load](/images/llm-d-series/m01-why-inference-is-hard/load-imbalance.svg)

To spread load properly, a scheduler has to look at each instance's queue length, KV usage and in-flight tokens, not request counts. vLLM already reports all of these as Prometheus metrics (see section 4.1 of T00). What is missing is a scheduling layer that reads them and understands prefixes.

### 3.4 What single-instance and cluster-level optimization each solve

![What vLLM and llm-d each optimize](/images/llm-d-series/m01-why-inference-is-hard/single-vs-cluster.svg)

Model servers such as vLLM, SGLang and TensorRT-LLM optimize a single instance. Inside one GPU (or one tensor-parallel group) they manage memory with PagedAttention, avoid recomputation with prefix caching, and keep the GPU full every step with continuous batching and chunked prefill. They guarantee that a request that reaches them is handled efficiently. They cannot decide whether the request should have reached them in the first place.

Cluster-level questions have to be answered outside the instance:

- Which instance should a request go to so that it hits its prefix without overloading a hot replica?
- Under overload, who is served first, who waits, who is rejected?
- Prefill and decode have different bottlenecks; should they run on different instances?
- When KV cache does not fit on one GPU, can it live in CPU memory, on disk or on another instance, with routing aware of it?
- How should the replica count follow traffic, and based on which signals?

These are the questions llm-d answers. It does not replace vLLM. It sits in front of a fleet of vLLM (or SGLang, and so on) instances, reads their metrics and KV events, and makes cluster-level decisions.

## 4. Implementation: how llm-d takes these on

Below is the series' master overview diagram. This article is about why the diagram exists at all: why an LLM-aware scheduling layer belongs between the gateway and the model servers. The EPP scheduling box and the InferencePools below it are the focus here; later articles cover the rest, and the circled labels give the main-line article numbers.

![llm-d at a glance](/images/llm-d-series/common/llm-d-overview.svg)

The request path is: the client calls a gateway proxy (Envoy, for example); the proxy hands the request to the EPP (Endpoint Picker, the core of llm-d-router) over the ext_proc protocol; the EPP picks a target and tells the proxy, which forwards the request. The EPP's data layer keeps scraping metrics from every instance, and scheduling runs a filter → score → pick pipeline.

llm-d's recommended out-of-the-box setup, [optimized-baseline](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/README.md), takes on both kinds of waste from section 3 directly. Its README opens by saying that traditional HTTP requests are fast, uniform and cheap, so round-robin balances them well, while LLM requests are multi-turn, slow and non-uniform and break all three assumptions. Its [router configuration](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/router/optimized-baseline.values.yaml) has just four plugins:

```yaml
plugins:
- type: approx-prefix-cache-producer
- type: inflight-load-producer
- type: prefix-cache-affinity-filter
- type: token-load-scorer
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: prefix-cache-affinity-filter
  - pluginRef: token-load-scorer
```

- `approx-prefix-cache-producer` splits prompts into blocks approximately (by characters) inside the EPP, builds the prefix hash chain, and remembers which prefixes were recently sent to which pod. It needs no cooperation from the model servers.
- [`prefix-cache-affinity-filter`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity) narrows candidates to "sticky" instances with high prefix reuse, addressing sections 3.1 and 3.2. When those instances run hot, a saturation-aware override spreads load; its threshold, `peakPrefillThroughput`, depends on model and hardware and is measured with a calibration recipe.
- [`token-load-scorer`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/scorer/tokenload) scores instances by the prefill tokens they are handling, addressing section 3.3.

For more precision, switch to [precise prefix-cache routing](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md): the model servers publish KV events and the EPP maintains a fleet-wide KV index from real tokens and the event stream. [M06](https://llm-d-series.vercel.app/en/03-components/M06-kv-aware-routing/) covers it.

Keep the logical components separate from how they are deployed. The EPP, the scheduling plugins and metrics scraping have nothing to do with Kubernetes. On Kubernetes, the set of instances is defined by an InferencePool resource through label selectors and the gateway is configured with the Gateway API; those two are Kubernetes-specific. Without Kubernetes, the [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md) uses a standalone Envoy plus the EPP's file-discovery plugin: the instance list lives in an `endpoints.yaml` that the EPP watches and hot-reloads.

## 5. Limitations and what comes next

Prefix affinity and load balancing pull against each other. Sending every request with a given prefix to one instance can make that instance a hotspot; if one popular app's traffic all lands on a single GPU, a high hit rate does not save you. That is why the optimized-baseline filter has a saturation override and why precise routing also pairs an affinity filter with a load scorer. How to set the threshold and when to trade hit rate for balance are discussed in [M04](https://llm-d-series.vercel.app/en/03-components/M04-router-epp/) and [M07](https://llm-d-series.vercel.app/en/03-components/M07-predicted-latency-routing/).

Approximate prefix routing only remembers what it sent where; it does not know what an instance actually evicted, and under memory pressure its view drifts from reality. Precise routing fixes that at the cost of a render service and a ZMQ event stream. [T03](https://llm-d-series.vercel.app/en/03-components/T03-prefix-hash-and-kv-events/) and M06 go through the trade-off.

The experiment in this article runs on a simulator, so its numbers show the trend only. On real GPUs, saved prefill compute turns into capacity for more requests; throughput and tail-latency gains have to be measured for a specific model and hardware with tools such as [llm-d-benchmark](https://github.com/llm-d/llm-d-benchmark/tree/8390501eca29829fc3da4927b14e1624b3df86cb).

## 6. Try it: reproduce the hit-rate collapse with the simulator

No GPU needed. Build `llm-d-inference-sim` as in [section 5 of T00](/llm-d-series/t00-vllm-core/#5-experiment), then start four instances. Each has only 1024 KV blocks, and the `per-token` latency model makes TTFT grow only with uncached tokens:

```bash
for i in 0 1 2 3; do
  POD_IP=127.0.0.1 ./bin/llm-d-inference-sim --model sim-model --port 800$i \
    --max-model-len 8192 --enable-kvcache --kv-cache-size 1024 --block-size 16 \
    --latency-calculator per-token --prefill-overhead 5ms \
    --prefill-time-per-token 100us --inter-token-latency 10ms > sim$i.log 2>&1 &
done
```

Save the script below as `exp.py`. It simulates traffic from 16 apps. `rr` mode round-robins by request order, `affinity` mode pins each app to an instance by its number, and at the end it sums hit rates from the four instances' `/metrics`:

```python
import json, random, sys, time, urllib.request
mode = sys.argv[1]  # rr | affinity
ports, apps = [8000, 8001, 8002, 8003], 16

def sysprompt(a):
    return " ".join(f"app{a} rule{i} keep answers short and polite." for i in range(300))

def metric(port, name):
    for line in urllib.request.urlopen(f"http://localhost:{port}/metrics").read().decode().splitlines():
        if line.startswith(name):
            return float(line.split()[-1])
    return 0.0

def totals():
    return (sum(metric(p, "vllm:prefix_cache_hits_total") for p in ports),
            sum(metric(p, "vllm:prefix_cache_queries_total") for p in ports))

h0, q0 = totals()
random.seed(1)
ttft = []
for i in range(160):
    a = random.randrange(apps)
    port = ports[i % 4] if mode == "rr" else ports[a % 4]
    body = {"model": "sim-model", "max_tokens": 5, "stream": True,
            "messages": [{"role": "system", "content": sysprompt(a)},
                         {"role": "user", "content": f"question {i}"}]}
    req = urllib.request.Request(f"http://localhost:{port}/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req) as r:
        r.readline()  # first streamed chunk
        ttft.append(time.time() - t)
        r.read()
h1, q1 = totals()
ttft.sort()
print(f"{mode}: hit rate {(h1-h0)/(q1-q0):.1%}, mean TTFT {sum(ttft)/len(ttft)*1000:.0f} ms, "
      f"p90 {ttft[int(len(ttft)*0.9)]*1000:.0f} ms")
```

Run round-robin, restart the four instances to clear their caches, then run affinity:

```bash
python3 exp.py rr
pkill -f llm-d-inference-sim   # then restart the 4 instances with the loop above
python3 exp.py affinity
```

Output on the author's machine:

```
rr: hit rate 37.7%, mean TTFT 160 ms, p90 251 ms
affinity: hit rate 89.6%, mean TTFT 34 ms, p90 249 ms
```

Change a few parameters to see the pattern. Raise `--kv-cache-size` to 4096 so one instance can hold all 16 apps, and round-robin climbs to 62.2% in the author's run while affinity stays at 89.6%; the remaining gap is round-robin cold-starting every app on each of the four instances. Raise `apps` to 64 so the working set exceeds all four instances combined, and round-robin falls to 4.4% while affinity manages only 33.4%; at that point it is time to think about KV tiering ([M10](https://llm-d-series.vercel.app/en/03-components/M10-tiered-kv-cache/)) or more capacity. To see the EPP actually make this decision, point the no-kubernetes-deployment guide's `endpoints.yaml` at these four simulated instances; that step is left for [M04](https://llm-d-series.vercel.app/en/03-components/M04-router-epp/).

## 7. Summary

- LLM requests differ from web requests in three fundamental ways: they are stateful (the KV cache lives on one GPU), their cost varies enormously, and they stream for a long time. The premises behind round-robin and least-connections no longer hold.
- Scattering prefixes wastes twice: duplicate prefill burns compute and duplicate KV burns memory. When the prefix set exceeds one GPU's cache, round-robin shrinks the cluster's effective cache to a single GPU and the hit rate collapses. In the experiment: 37.7% for round-robin, 89.6% for affinity.
- Equal request counts are not equal load; scheduling has to look at queues, KV usage and token load.
- vLLM keeps each GPU busy; llm-d makes decisions across instances: routing, flow control, phase splitting, KV tiering and autoscaling.
- llm-d's default setup counters both kinds of waste with a prefix-affinity filter plus a token-load scorer, and none of the logical components depend on Kubernetes.

## 8. The questions this series answers

| Question | Article |
|---|---|
| What is llm-d made of, and how does it relate to vLLM and Kubernetes? | [M02 What llm-d is](https://llm-d-series.vercel.app/en/01-background/M02-what-is-llm-d/) |
| How does a gateway hand a request to an external scheduler? | [T01 Gateway API and the Inference Extension](https://llm-d-series.vercel.app/en/02-architecture/T01-gateway-api-inference-extension/), [T02 Envoy ext_proc](https://llm-d-series.vercel.app/en/02-architecture/T02-envoy-ext-proc/) |
| Which components does one request pass through? | [M03 The journey of one request](https://llm-d-series.vercel.app/en/02-architecture/M03-request-journey/) |
| Which pod gets a request, and how is it scored? | [M04 Which pod gets the request: the Router and EPP](https://llm-d-series.vercel.app/en/03-components/M04-router-epp/) |
| How does one endpoint serve many models? | [M05 One endpoint, many models: the IPP](https://llm-d-series.vercel.app/en/03-components/M05-payload-processor/) |
| How do we know which pod caches which prefix? | [T03 Tokenizers, prefix hashing and ZMQ event streams](https://llm-d-series.vercel.app/en/03-components/T03-prefix-hash-and-kv-events/), [M06 KV-cache-aware routing](https://llm-d-series.vercel.app/en/03-components/M06-kv-aware-routing/) |
| Can we predict latency first and route on the prediction? | [T04 Online latency prediction with gradient-boosted trees](https://llm-d-series.vercel.app/en/03-components/T04-gbdt-latency-prediction/), [M07 Predicted-latency routing](https://llm-d-series.vercel.app/en/03-components/M07-predicted-latency-routing/) |
| Who gets served under overload? | [T05 Queueing theory and feedback control](https://llm-d-series.vercel.app/en/03-components/T05-queueing-and-feedback-control/), [M08 Who gets served under overload: flow control](https://llm-d-series.vercel.app/en/03-components/M08-flow-control/) |
| Prefill and decode compete; can we split them? | [T06 NIXL, UCX and RDMA](https://llm-d-series.vercel.app/en/03-components/T06-nixl-ucx-rdma/), [M09 Splitting prefill and decode](https://llm-d-series.vercel.app/en/03-components/M09-pd-disaggregation/) |
| What if the KV cache does not fit on one GPU? | [T07 LMCache and KV offloading](https://llm-d-series.vercel.app/en/03-components/T07-lmcache-kv-offloading/), [M10 When the KV cache does not fit](https://llm-d-series.vercel.app/en/03-components/M10-tiered-kv-cache/) |
| How do we serve MoE models with hundreds of billions of parameters? | [T08 MoE, expert parallelism and DeepEP](https://llm-d-series.vercel.app/en/03-components/T08-moe-expert-parallelism/), [T09 LeaderWorkerSet](https://llm-d-series.vercel.app/en/03-components/T09-leaderworkerset/), [M11 Wide EP](https://llm-d-series.vercel.app/en/03-components/M11-wide-ep/) |
| How does the replica count follow traffic? | [T10 KEDA](https://llm-d-series.vercel.app/en/03-components/T10-keda/), [M12 Autoscaling on EPP signals with KEDA](https://llm-d-series.vercel.app/en/03-components/M12-autoscaling/) |
| Can requests that are not urgent be shifted to quieter times? | [M13 Requests that can wait: async and batch](https://llm-d-series.vercel.app/en/03-components/M13-async-and-batch/) |
| Why do new replicas start slowly, and how can that be sped up? | [T11 Faster model loading and cold starts](https://llm-d-series.vercel.app/en/04-practice/T11-model-loading/) |
| How do these pieces combine into deployable setups? | [M14 Well-lit paths in practice](https://llm-d-series.vercel.app/en/04-practice/M14-well-lit-paths/) |
| How do we know the system is healthy? | [T12 Prometheus and OpenTelemetry](https://llm-d-series.vercel.app/en/05-operations/T12-prometheus-opentelemetry/), [M15 Observability](https://llm-d-series.vercel.app/en/05-operations/M15-observability/) |
| What other tools exist, and how do I get involved? | [M16 Ecosystem tools and community](https://llm-d-series.vercel.app/en/05-operations/M16-ecosystem/) |

## 9. Further reading

- [llm-d Architecture](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/README.md)
- [Prefix-Cache Aware Routing](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/prefix-cache-aware-routing.md): approximate versus precise implementations
- [Optimized Baseline guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/optimized-baseline/README.md)
- [No-Kubernetes Deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md)
- [Model Server Metrics](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/observability/model-server-metrics.md): how to read hit rate and related metrics
{% endraw %}

{% include llm-d-series-nav.html %}
