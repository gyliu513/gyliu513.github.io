---
layout: post
title: 'llm-d Deep Dive T00: vLLM internals you need'
date: 2026-12-08 09:00:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/t00-vllm-core/
series: llm-d Deep Dive
series_id: T00
series_part: Part 1 Background
zh_url: https://llm-d-series.vercel.app/01-background/T00-vllm-core/
description: Prefill and decode, the KV cache, PagedAttention, prefix caching and continuous batching, plus the signals vLLM hands to upper-layer schedulers; every routing and KV optimization later in the series builds on these.
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: none
>
> In one sentence: prefill and decode, the KV cache, PagedAttention, prefix caching and continuous batching, plus the signals vLLM hands to upper-layer schedulers; every routing and KV optimization later in the series builds on these.

## 1. What problem this solves

Most of what llm-d does is make better decisions on behalf of model servers at cluster scale: which replica gets a request, whether prefill and decode should be split, where KV cache goes when it does not fit. Whether those decisions make sense depends on understanding what happens inside a single model server. Take the rule "send requests with the same prefix to the same pod". You only know why it works, and when it stops working, once you know that vLLM caches prefixes in blocks and that a cache hit must start at the first token and stay contiguous.

This article leaves llm-d components aside and covers five scheduling-relevant mechanisms in vLLM, the default model server in llm-d today:

1. The two phases of inference, prefill and decode, and their different bottlenecks.
2. What the KV cache is and why it takes most of the GPU memory.
3. PagedAttention: managing KV the way an operating system pages memory.
4. Automatic Prefix Caching (APC): how block hashes form a chain.
5. Continuous batching and chunked prefill: what the GPU computes in each step.

It then comes back to llm-d and lists the metrics, events and extension points vLLM exposes to upper-layer scheduling.

## 2. How it works

### 2.1 Two phases: prefill is compute-bound, decode is bandwidth-bound

A generation request runs in two stages inside the model server (Figure 1).

**Prefill** feeds the whole prompt into the model in one forward pass. All prompt tokens are processed in parallel, the first output token comes out, and the Key and Value vectors for every layer and every token are written into the KV cache. This is dominated by large matrix multiplies with thousands of tokens at once, so the GPU's arithmetic units are the limit: prefill is compute-bound. Its duration grows with prompt length and sets TTFT (Time To First Token).

**Decode** then produces one new token per step. For that single token the GPU reads all weights from HBM (High Bandwidth Memory) and also reads the request's entire KV for attention. A lot of bytes move and very little math happens, so memory bandwidth is the limit: decode is memory-bandwidth-bound. Step time sets TPOT (Time Per Output Token).

![The two phases of inference](/images/llm-d-series/t00-vllm-core/phases.svg)

Arithmetic intensity (FLOPs per byte read from HBM) makes this concrete. An H100 SXM delivers roughly 989 dense BF16 TFLOPS and 3.35 TB/s of HBM bandwidth. Their ratio, about 295, is the ridge point: below it you are bandwidth-bound, above it compute-bound. Decode at batch size 1 performs about 2 FLOPs for every 2 bytes of weights it reads, an intensity of roughly 1, two orders of magnitude below the ridge. A 2000-token prefill reuses each weight 2000 times and lands in the thousands.

Two consequences follow. First, decode needs large batches to amortize the cost of reading weights, so a model server tries to keep many requests in decode at once, and the number it can hold is capped by how much KV cache fits. Second, prefill and decode on the same GPU interfere: a long prefill stretches the step for every decode request in the same batch. Chunked prefill (section 2.5) and P/D disaggregation ([M09](https://llm-d-series.vercel.app/en/03-components/M09-pd-disaggregation/)) exist to deal with this.

### 2.2 How big the KV cache is

Attention lets every new token attend to the Keys and Values of all earlier tokens. Recomputing them at every step would cost time quadratic in sequence length, so the server stores the computed K and V. That store is the KV cache, and its size is easy to compute exactly:

> KV bytes per token = 2 (K and V) × layers × KV heads × head dimension × bytes per element

![How big the KV cache is](/images/llm-d-series/t00-vllm-core/kv-size.svg)

Take Llama-3-8B: 32 layers, 8 KV heads thanks to GQA (Grouped-Query Attention), head dimension 128, BF16 at 2 bytes per element:

- Per token: 2 × 32 × 8 × 128 × 2 = 131,072 bytes = 128 KiB
- One request with 8K tokens of context: 8192 × 128 KiB = 1 GiB

Llama-3-70B has 80 layers and otherwise the same shape, so it needs 320 KiB per token and 2.5 GiB for an 8K request. Older models without GQA are worse: Llama-2-7B, with 32 KV heads, needs 512 KiB per token.

Now put Llama-3-8B on one 80 GB H100 (a rough estimate). vLLM defaults to `--gpu-memory-utilization 0.9`, leaving about 72 GB. BF16 weights take about 16 GB. Count about 4 GB for activations, CUDA graphs and other runtime overhead. That leaves about 52 GB for KV cache, and 52 GB ÷ 128 KiB is about 400,000 tokens, enough for only about 48 concurrent requests at 8K context. Weights are a fixed cost; KV is a variable cost that grows linearly with concurrency and context length. It sets how many requests one GPU can serve at once, and therefore how large a decode batch can get.

That is why the KV cache is the protagonist of this series. It is expensive (most of the HBM), it is stateful (it lives on one particular GPU), and it is reusable (the same prefix always yields the same KV).

### 2.3 PagedAttention: paging the KV cache

Early serving systems reserved one contiguous region per request, sized for the maximum possible length. Nobody knows in advance how long a request will run, so most of the reservation sits empty (internal fragmentation), and gaps between regions of different sizes go unused (external fragmentation). The PagedAttention paper (Kwon et al., SOSP 2023) measured that only about 20% to 38% of the KV memory in existing systems actually held token state.

PagedAttention borrows the idea of virtual memory (Figure 3):

- KV memory is split into fixed-size **physical blocks**, each holding the KV for a fixed number of tokens (`--block-size`, 16 by default on CUDA).
- Each request has a **block table** that maps its logical block numbers to physical block numbers. Physical blocks need not be contiguous.
- A new block is allocated only when the current one fills up, so the waste is at most the unfilled tail of the last block.
- Physical blocks are reference-counted, so several requests can point at the same one. In the figure, requests A and B share physical blocks #8 and #0 for their common system prompt.

![PagedAttention pages the KV cache](/images/llm-d-series/t00-vllm-core/paged-attention.svg)

Paging saves more than memory. Once the block is the unit of KV, sharing, eviction and transfer all happen per block: prefix caching shares blocks, KV offloading moves blocks to CPU memory, and P/D disaggregation ships blocks to the decode instance over RDMA. When llm-d talks about KV events, the KV index or block size, this is the block it means.

### 2.4 Automatic prefix caching: block hashes form a chain

Many requests start the same way: an application's system prompt, few-shot examples, the growing history of a multi-turn chat, the tool definitions an agent sends every turn. The KV for those tokens is identical, so there is no reason to compute it again. vLLM's APC does exactly this. It is on by default in the V1 engine and can be controlled explicitly with `--enable-prefix-caching` / `--no-enable-prefix-caching`.

The question is how to recognize "this block has been computed before". vLLM hashes every **full** block. The hash input has three parts: the previous block's hash, this block's token IDs, and extra keys (LoRA adapter, hashes of multimodal content, `cache_salt` and similar). The first block uses a fixed seed in place of a parent. The hash function is selectable with `--prefix-caching-hash-algo`; some llm-d guides set it to `sha256_cbor`.

![Prefix-cache block hashes form a chain](/images/llm-d-series/t00-vllm-core/prefix-hash-chain.svg)

Because each block's hash includes its parent's hash, the hashes of a sequence form a chain (Figure 4). The chain has three properties that later articles rely on:

1. **Only a contiguous prefix can hit.** The first three blocks of request 2 match request 1 exactly, so their hashes match and the blocks are reused. The fourth block holds a different question, so its hash differs, and everything after it must be recomputed. Even if a later block happens to contain the same tokens as some other request, its chain is different and so is its hash.
2. **Only full blocks are cached.** A trailing partial block is not hashed. In the hands-on section you will see a 914-token prompt hit 912 tokens on the second request: exactly 57 full blocks.
3. **Hashes are deterministic.** The same token sequence produces the same chain on any machine. Components elsewhere in the cluster can therefore compute which blocks a request's prefix maps to, then ask which pod holds those blocks. That is the foundation of precise prefix-aware routing in llm-d.

When are cached blocks evicted? When a request finishes, its blocks drop to reference count zero, but their contents stay in a free queue and the hash table still points at them. When a new block is needed, the allocator reclaims free blocks in least-recently-used (LRU) order. Prefix caching is therefore opportunistic: a prefix keeps hitting until other traffic pushes it out. The flip side is that the more distinct prefixes one instance has to cache, the faster each of them gets evicted.

### 2.5 Continuous batching and chunked prefill

**Continuous batching** (also called iteration-level scheduling, introduced by the Orca paper) addresses batches of uneven length. With static batching the whole batch waits for its longest request; slots freed by short requests sit idle and new requests cannot join. Continuous batching re-forms the batch at every forward pass: finished requests leave immediately and waiting requests join on the next step (Figure 5a). The GPU stays busy, which is a large part of why vLLM achieves high throughput.

**Chunked prefill** addresses interference between prefill and decode. vLLM's scheduler has a per-step token budget, `--max-num-batched-tokens`, and `--max-num-seqs` caps the number of requests in flight. Each step it first schedules running decode requests (one token each) and gives the remaining budget to prefill; a prompt that does not fit is split into chunks and finished over several steps (Figure 5b). Without chunking, a 2000-token prefill makes that one step long and every decode request in the batch sees a TPOT spike; with chunking, step times stay even. Chunked prefill is enabled by default in the V1 engine.

![Continuous batching and chunked prefill](/images/llm-d-series/t00-vllm-core/batching.svg)

What happens when KV runs out? If a step needs new blocks and memory is full, the scheduler preempts some running requests, frees their blocks and requeues them. A preempted request has to prefill again, which is expensive. A `vllm:kv_cache_usage_perc` that sits near 1 is the early warning.

## 3. Compared with alternatives

| Aspect | vLLM | SGLang | TensorRT-LLM |
|---|---|---|---|
| KV memory | PagedAttention, fixed-size blocks | Paged KV pool, configurable page size (`--page-size`) | Paged KV cache |
| Prefix reuse | Block hash chain (APC), whole-block hits | RadixAttention, radix tree over token sequences | KV cache reuse |
| Batching | Continuous batching + chunked prefill | Continuous batching + chunked prefill | In-flight batching |
| KV events | `--kv-events-config`, published over ZMQ | `--enable-kv-cache-events` + `--kv-events-config` | The llm-d KV indexer docs say it publishes events, but the indexer integrates vLLM and SGLang today |
| KV tiers / transfer | `--kv-transfer-config` connectors | HiCache, `--disaggregation-*` flags | Host-memory tier via `KvCacheConfig.host_cache_size`; P/D transfer via `cache_transceiver_config` (NIXL by default, or UCX) |

The three engines solve the same in-instance problems with different details. What matters to an upper-layer scheduler is that all of them manage KV in blocks (or pages), all reuse prefixes, and all report queue length and KV utilization as metrics. That lets llm-d drive different engines with one scheduling framework; it only needs to know what each engine calls its metrics.

## 4. How llm-d uses it

The llm-d [model servers documentation](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/model-servers/README.md) defines model servers as the compute layer: they load weights, run prefill and decode, manage the local KV cache, and expose an OpenAI-compatible API, a `GET /health` probe and Prometheus metrics. vLLM is the default engine, SGLang is a first-class engine, and TensorRT-LLM (`trtllm-serve`) is also on the supported list. Figure 6 maps what vLLM exposes to who consumes it in llm-d.

![What vLLM exposes to upper layers](/images/llm-d-series/t00-vllm-core/vllm-interfaces.svg)

### 4.1 Prometheus metrics

The EPP (Endpoint Picker, the part of the llm-d router that chooses the target replica) scrapes each instance's `/metrics` and turns it into a few engine-neutral signals. The mapping lives in llm-d-router's [`factories.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/datalayer/extractor/metrics/factories.go):

| EPP signal | vLLM metric | SGLang metric | Meaning |
|---|---|---|---|
| `TotalQueuedRequests` | `vllm:num_requests_waiting` | `sglang:num_queue_reqs` | Requests waiting in the queue |
| `TotalRunningRequests` | `vllm:num_requests_running` | `sglang:num_running_reqs` | Requests currently executing |
| `KVCacheUtilization` | `vllm:kv_cache_usage_perc` | `sglang:token_usage` | KV memory in use (0 to 1) |
| `BlockSize`, `NumGPUBlocks` | `block_size`, `num_gpu_blocks` labels on `vllm:cache_config_info` | `sglang:page_size`, `sglang:num_pages` | Block size and total block count |

`vllm:lora_requests_info` drives LoRA-affinity scheduling. `vllm:prefix_cache_hits_total` divided by `vllm:prefix_cache_queries_total` gives the prefix hit rate, the first thing to check when asking whether routing is working (see [Model Server Metrics](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/operations/observability/model-server-metrics.md)). TensorRT-LLM reports `trtllm_num_requests_waiting`, `trtllm_kv_cache_utilization` and related gauges at `/prometheus/metrics` once `return_perf_metrics` and `enable_iter_perf_stats` are turned on through `--extra_llm_api_options`.

The EPP picks the metric names from the engine label `llm-d.ai/engine-type` and assumes vLLM when the label is missing. On Kubernetes this is a pod label. Without Kubernetes, the EPP reads an [`endpoints.yaml`](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/router/epp/endpoints.yaml) through the file-discovery plugin, and each endpoint there has a `labels` field as well. Scraping itself is plain HTTP and has nothing to do with Kubernetes.

### 4.2 KV events

Metrics tell the EPP how much KV an instance uses, not which prefixes it holds. For that, vLLM can enable KV events with `--kv-events-config`: whenever blocks are stored or evicted, it publishes `BlockStored`, `BlockRemoved` and `AllBlocksCleared` over ZeroMQ (ZMQ). A `BlockStored` event carries the block hashes, the parent hash, the tokens in the blocks, LoRA information and extra keys, which are exactly the nodes of the chain from section 2.4. In llm-d's [precise prefix-cache routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md), vLLM is started with:

```
--block-size=64
--kv-events-config '{"enable_kv_cache_events":true,"publisher":"zmq","endpoint":"$(KV_EVENTS_ENDPOINT)","replay_endpoint":"$(KV_EVENTS_REPLAY_ENDPOINT)","topic":"kv@$(POD_IP):$(POD_PORT)@Qwen/Qwen3-32B"}'
```

The [KV indexer](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/kv-indexer.md) inside the EPP subscribes to these events and keeps a fleet-wide "block → pods" view. Events can be delivered two ways: centralized (every instance connects to one address the EPP binds) or pod discovery (each instance binds its own port and the EPP finds and subscribes to each one through Kubernetes label selectors). Pod discovery is Kubernetes-only; outside Kubernetes, use the centralized mode. SGLang publishes the same three event types when started with `--enable-kv-cache-events` and `--kv-events-config`.

### 4.3 Render endpoints

To compute block hashes for a request you need exactly the token IDs the model server will see, which means applying the chat template and tokenizing. vLLM provides `/v1/completions/render` and `/v1/chat/completions/render`, which render and tokenize without running inference, and `vllm launch render <model>` starts a GPU-less render server. The EPP's `token-producer` plugin calls them for token IDs and hands them to `precise-prefix-cache-producer`, which queries the KV index. [T03](https://llm-d-series.vercel.app/en/03-components/T03-prefix-hash-and-kv-events/) and [M06](https://llm-d-series.vercel.app/en/03-components/M06-kv-aware-routing/) go into the details.

### 4.4 KV transfer connectors

`--kv-transfer-config` is vLLM's extension point for letting outside systems read and write KV blocks. llm-d uses `NixlConnector` (in P/D disaggregation the decode instance pulls KV blocks straight out of the prefill instance's GPU memory over RDMA), the native `OffloadingConnector` (evicted blocks go to CPU memory or a shared filesystem), `LMCacheConnector` and `MooncakeConnector`. The `kv_transfer_params` field in the request body (for example `do_remote_prefill`) tells a decode instance whether its KV comes from a remote prefill; without it a vLLM decode instance prefills locally, so the EPP can skip disaggregation for short or already-cached prompts. See [M09](https://llm-d-series.vercel.app/en/03-components/M09-pd-disaggregation/) and [M10](https://llm-d-series.vercel.app/en/03-components/M10-tiered-kv-cache/).

### 4.5 Endpoint plugins: llm-d-api-extensions

Everything above is built into vLLM. llm-d also wants information vLLM core does not expose: how the server was launched, what hardware it runs on, how large the KV cache turned out after profiling. [llm-d-api-extensions](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/README.md) adds this without patching vLLM by using vLLM's [endpoint plugin framework](https://docs.vllm.ai/en/latest/design/endpoint_plugins/): a Python package registers plugin classes under the `vllm.endpoint_plugins` entry point and vLLM mounts their routes at startup. Plugins are off by default; only those named in the `VLLM_PLUGINS` environment variable load.

Three read-only endpoints exist today (see [vllm/README.md](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/vllm/README.md)):

- `GET /plugins/llm-d-server-introspection/config`: model, dtype, `max_model_len`, `gpu_memory_utilization`, `enable_prefix_caching`, `max_num_batched_tokens`, `enable_chunked_prefill`, parallelism and the KV connector config. It needs no engine, so it also works on a CPU-only render server.
- `GET /plugins/llm-d-server-introspection/devices`: device name, total memory and compute capability per rank. It also needs `DeviceInfoWorkerExtension` installed through `--worker-extension-cls`.
- `GET /plugins/llm-d-server-introspection/kv-cache`: post-profiling KV capacity (`kv_cache_size_tokens`, `num_gpu_blocks`, `max_concurrency`) and per-attention-group block size and page bytes, which correctly describes hybrid models with several groups.

The plugins tolerate vLLM version drift: a field they cannot read comes back as `null`, and a plugin that fails to initialize only turns its own endpoint into a 503 without stopping the server. As of the pinned commits, llm-d-router has no code that consumes these endpoints yet; they are an interface prepared for future scheduling and capacity planning. The repository is engine-neutral at the top level, and its README says SGLang support would land as a sibling directory once SGLang has a comparable extension point.

## 5. Experiment

The steps below use [llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/kv-cache.md), a GPU-free simulator that mimics vLLM, to watch whole-block prefix hits and KV events. Its block management, ZMQ event format and `vllm:*` metrics follow vLLM. Without `--render-url` it uses a built-in simplified tokenizer, so token boundaries differ from a real model, which does not matter for observing cache behavior.

First, check the KV numbers from section 2.2:

```python
def kv_bytes_per_token(layers, kv_heads, head_dim, dtype_bytes=2):
    return 2 * layers * kv_heads * head_dim * dtype_bytes

for name, cfg in {"Llama-3-8B": (32, 8, 128), "Llama-3-70B": (80, 8, 128)}.items():
    b = kv_bytes_per_token(*cfg)
    print(f"{name}: {b/1024:.0f} KiB/token, 8K context = {b*8192/2**30:.2f} GiB")
print(f"tokens in 52 GB: {52e9 / kv_bytes_per_token(32, 8, 128):,.0f}")
```

Then build and start the simulator. KV simulation requires `POD_IP`, which ends up in the event topic:

```bash
git clone https://github.com/llm-d/llm-d-inference-sim && cd llm-d-inference-sim
git checkout 887934bf10fe567d31bb0ba62e2544ba291bf879
make build

POD_IP=127.0.0.1 ./bin/llm-d-inference-sim --model sim-model --port 8000 \
  --max-model-len 8192 --enable-kvcache --block-size 16 \
  --zmq-endpoint tcp://127.0.0.1:5557
```

In another terminal, run a minimal ZMQ subscriber (`pip install pyzmq msgpack`). The subscriber binds and the simulator connects, which is the "centralized" delivery mode from the KV indexer docs:

```python
import zmq, msgpack
s = zmq.Context().socket(zmq.SUB)
s.bind("tcp://*:5557")
s.setsockopt_string(zmq.SUBSCRIBE, "kv@")
while True:
    topic, seq, payload = s.recv_multipart()
    ts, events, *rank = msgpack.unpackb(payload)
    for e in events:
        print(topic.decode(), e[0], "blocks:", len(e[1]), "parent:", e[2] if e[0] == "BlockStored" else "-")
```

Send two requests with the same system prompt and different questions:

```bash
P=$(python3 -c "print(' '.join(f'line {i}: you are a careful assistant.' for i in range(100)))")
for q in "What is PagedAttention?" "What is continuous batching?"; do
  curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' \
    -d "{\"model\":\"sim-model\",\"max_tokens\":8,\"messages\":[{\"role\":\"system\",\"content\":\"$P\"},{\"role\":\"user\",\"content\":\"$q\"}]}" \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['usage'])"
done
curl -s localhost:8000/metrics | grep -E '^vllm:(prefix_cache|cache_config)'
```

On the author's machine the output was (exact numbers depend on tokenization):

```
{'prompt_tokens': 914, ..., 'prompt_tokens_details': {'cached_tokens': 0}}
{'prompt_tokens': 915, ..., 'prompt_tokens_details': {'cached_tokens': 912}}
vllm:cache_config_info{block_size="16",cache_dtype="auto",num_cpu_blocks="0",num_gpu_blocks="1024"} 1
vllm:prefix_cache_hits_total{model_name="sim-model"} 912
vllm:prefix_cache_queries_total{model_name="sim-model"} 1829
```

The subscriber received a single event:

```
kv@127.0.0.1:8000@sim-model BlockStored blocks: 57 parent: 0
```

Each observation matches a property from section 2.4. The second request hit 912 tokens, exactly 57 full blocks, and the partial tail did not count. The first request stored 57 blocks in one `BlockStored` whose parent hash 0 marks the start of the chain. The second request's new tokens did not fill a block, so it produced no event. Add `--latency-calculator per-token --prefill-time-per-token 100us` to the simulator flags and the second request's TTFT also drops noticeably, because the simulator charges prefill time only for uncached tokens.

## 6. Summary

- Prefill is compute-bound and sets TTFT; decode is bandwidth-bound, sets TPOT, and needs big batches to be efficient.
- KV size per token can be computed exactly: 128 KiB for Llama-3-8B, 320 KiB for Llama-3-70B. It consumes most of HBM and caps concurrency.
- PagedAttention splits KV into blocks, and the block is the unit of sharing, offload, transfer and events.
- Prefix-cache block hashes form a chain: hits must be contiguous from token 0, only full blocks are cached, and hashes are deterministic.
- Continuous batching keeps the GPU full every step; chunked prefill uses a token budget so long prefills do not stall decode.
- vLLM hands its internal state to upper layers through metrics, KV events, render endpoints, KV connectors and endpoint plugins, and llm-d's routing, P/D disaggregation, tiered KV and autoscaling are built on those interfaces.

Main-line articles that depend on this one: [M01 Why LLM serving is hard](/llm-d-series/m01-why-inference-is-hard/), [M04 The Router and EPP](https://llm-d-series.vercel.app/en/03-components/M04-router-epp/), [M06 KV-cache-aware routing](https://llm-d-series.vercel.app/en/03-components/M06-kv-aware-routing/), [M09 Splitting prefill and decode](https://llm-d-series.vercel.app/en/03-components/M09-pd-disaggregation/), [M10 When the KV cache does not fit](https://llm-d-series.vercel.app/en/03-components/M10-tiered-kv-cache/).

## 7. Further reading

- Kwon et al., [Efficient Memory Management for Large Language Model Serving with PagedAttention](https://arxiv.org/abs/2309.06180), SOSP 2023
- Yu et al., [Orca: A Distributed Serving System for Transformer-Based Generative Models](https://www.usenix.org/conference/osdi22/presentation/yu), OSDI 2022
- vLLM docs: [Automatic Prefix Caching](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html), [Endpoint plugins](https://docs.vllm.ai/en/latest/design/endpoint_plugins/)
- llm-d: [Model Servers](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/model-servers/README.md), [vLLM in llm-d](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/model-servers/vllm.md), [SGLang in llm-d](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/model-servers/sglang.md)
- [llm-d-api-extensions](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/README.md)
- [llm-d-inference-sim KV cache docs](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/kv-cache.md)
- NVIDIA TensorRT-LLM, [`KvCacheConfig` reference](https://nvidia.github.io/TensorRT-LLM/1.3.0/llm-api/reference/KvCacheConfig.html) (`host_cache_size`) and Dynamo, [KV cache transfer in disaggregated serving](https://docs.nvidia.com/dynamo/latest/backends/trtllm/kv-cache-transfer.html)
{% endraw %}

{% include llm-d-series-nav.html %}
