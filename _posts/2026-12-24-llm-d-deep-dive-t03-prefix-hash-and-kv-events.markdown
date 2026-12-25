---
layout: post
title: 'llm-d Deep Dive T03: Tokenizers, prefix hashing and ZMQ event streams'
date: 2026-12-24 21:58:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/t03-prefix-hash-and-kv-events/
series: llm-d Deep Dive
series_id: T03
series_part: Part 3 Core Components
description: 'For a scheduler to know which pod already caches a prefix, it needs three things: token IDs identical to the model server''s, a chained per-block hash it can compare block by block, and a live stream of block stored/removed events from the model servers.'
---

{% include llm-d-series-header.html %}

{% raw %}
> Prerequisites: [T00 vLLM internals you need](/llm-d-series/t00-vllm-core/), [M04 Which pod gets the request: the Router and EPP](/llm-d-series/m04-router-epp/)
>
> In one sentence: for a scheduler to know which pod already caches a prefix, it needs three things: token IDs identical to the model server's, a chained per-block hash it can compare block by block, and a live stream of block stored/removed events from the model servers.

## 1. The problem it solves

vLLM's Automatic Prefix Caching (APC) keeps computed KV cache blocks in GPU memory. If the next request starts with the same prefix, those blocks are reused and the corresponding part of prefill (the phase that processes the whole prompt in one pass) is skipped. On a single server vLLM handles this on its own.

The trouble starts with replicas. With 8 vLLM replicas of one model, each replica knows only its own cache. Spray requests at random and a user's second chat turn has a 7 in 8 chance of landing on a replica that has never seen the conversation, which makes the prefix cache close to useless. So the routing layer has to answer one question: **where is this request's prefix cached right now?**

Answering it precisely takes three pieces:

1. Turn the request into the exact token ID sequence the model server will use (section 2).
2. Split those tokens into blocks and hash them as a chain, producing block keys that can be compared against the cache block by block (section 3).
3. Know, in near real time, which blocks each pod has stored and evicted (section 4).

None of this is specific to llm-d; SGLang, TensorRT-LLM and Dynamo all have their own versions. This article covers the principles first, then how llm-d implements them, and ends with a GPU-free experiment using llm-d-inference-sim.

## 2. Tokenizers: why the router has to tokenize too

![From a request to token IDs to KV blocks](/images/llm-d-series/t03-prefix-hash-and-kv-events/tokenize-to-blocks.svg)

A tokenizer maps text to IDs in the model's vocabulary. KV cache is stored per token position, so the identity of a cached prefix is a token ID sequence, not a string.

For chat-style APIs there is one more layer between text and tokens: the chat template. It is a Jinja program shipped with the model that turns the `messages` array into the format the model was trained on: special tokens such as `<|im_start|>`, role names, tool definitions, switches like "thinking enabled". The same messages can produce different tokens if the template version changes, a `tools` field is dropped, or `add_generation_prompt` is flipped.

That is why the router must tokenize, and must tokenize exactly like the model server:

- Approximating with characters (say, 4 bytes per token) can tell that two requests look alike, but it cannot know where the server's real block boundaries are.
- If the router loads its own tokenizer and renders its own template, any version drift makes the token sequences diverge at some position. Because of the chained hash in the next section, every block after that point stops matching.

llm-d currently avoids keeping a tokenizer in the EPP (Endpoint Picker, the part of the llm-d Router that chooses a pod). It asks vLLM to render instead. The `vllm` backend of the `token-producer` plugin calls vLLM's `/v1/completions/render`, `/v1/chat/completions/render`, `/v1/messages/render` and `/v1/responses/render` endpoints, and the token IDs it gets back are the ones vLLM will use at inference time ([plugin README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/tokenizer/README.md)). The renderer can be the model servers themselves (`vllm.endpointDiscovery`, round-robin over Ready endpoints) or a GPU-less `vllm launch render` process (`vllm.url`). The older gRPC-over-UDS tokenizer sidecar is deprecated.

The default `token-producer` backend is `estimate`: no model at all, it packs every 4 bytes of the request into one pseudo-token ([`packBytes`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/tokenizer/estimate.go#L667-L679), `BytesPerToken = 4`). That is good enough for approximate prefix routing but cannot line up with vLLM's real blocks.

## 3. Chained per-block hashing

![Chained per-block hashing](/images/llm-d-series/t03-prefix-hash-and-kv-events/chained-hash.svg)

### 3.1 How vLLM hashes blocks

vLLM v1 manages KV cache in fixed-size blocks, 16 tokens by default (`--block-size`). Only full blocks get a hash and can be reused; a partial tail block does not take part.

Block hashes are chained like this (`hash_block_tokens` in vLLM's `vllm/v1/core/kv_cache_utils.py`):

```text
h0 = hash(NONE_HASH, tokens[0:16],  extra_keys0)
h1 = hash(h0,        tokens[16:32], extra_keys1)
h2 = hash(h1,        tokens[32:48], extra_keys2)
```

A few details:

- **The `NONE_HASH` starting point**: block 0 has no parent, so a seed-derived constant stands in. If `PYTHONHASHSEED` is set it is the seed. If not, and a non-cryptographic hash (the xxhash family) is selected, each process picks a random seed and block hashes are not reproducible across processes.
- **The hash function**: chosen with `--prefix-caching-hash-algo`; options include sha256, sha256_cbor, xxhash and xxhash_cbor (check your vLLM version).
- **extra_keys**: inputs that change the KV contents but are not in the token IDs. They include the LoRA name, multimodal item identifiers with their offset inside the block, `cache_salt` (block 0 only) and a digest of prompt embeddings.

Chaining is what makes the scheme work. Block i's hash covers blocks 0 to i-1. Under causal attention block i's KV depends on all earlier tokens anyway, so "block i has the same hash" is equivalent to "the prefix up to block i is identical". To compare two requests you walk from block 0; the first mismatching block is where the prefixes diverge.

### 3.2 How llm-d's index computes block keys

llm-d's KV index code lives in [`pkg/kvcache/kvblock/token_processor.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go). Structurally it does what vLLM does (chunk, take the parent hash, hash `[parent, tokens, extra]`), but with its own algorithm:

| Setting | Default | Notes |
|---|---|---|
| `blockSizeTokens` | 16 ([L37](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go#L35-L37)) | Tokens per block. A partial tail is dropped ([`chunkTokens`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go#L326-L340)) |
| `hashAlgorithm` | `cbor-fnv` | FNV-64a over the canonical CBOR encoding of `[parent, tokens, extra]`; the alternative `xxh64` runs XXH64 over the little-endian bytes ([L39-L48](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go#L39-L48)) |
| `hashSeed` | empty string | Combined with the model name to derive the chain's starting point ([`getInitHash`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go#L177-L185)) |

The chain itself is [`prefixHashes`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/token_processor.go#L292-L319): each block's result becomes the next block's `parent`. Multimodal hashes and `cache_salt` are folded in through `BlockExtraFeatures`; LoRA requests use the adapter name instead of the base model name for the starting point. The precise routing guide sets the algorithm to `xxh64`, which its comment says is about 8x faster than `cbor-fnv` ([guide values](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/router/precise-prefix-cache-routing.values.yaml)).

One point is easy to get wrong. Early versions tried to reproduce vLLM's block hashes bit for bit, which meant aligning `PYTHONHASHSEED` and the algorithm on both sides. The current design no longer needs that, thanks to the **dual-key design** in section 5: the index keys on its own hashes (request keys) and uses vLLM's hashes (engine keys) only for bookkeeping. Algorithm and seed therefore need not match vLLM. Two things still must:

- **The token IDs themselves.** That is section 2's requirement, and the [engineadapter README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/engineadapter/README.md) states it as the cross-engine contract: "the engine must publish the token IDs the router's tokenizer produces for the same prompt".
- **The block size.** The precise routing guide sets both vLLM `--block-size` and `blockSizeTokens` to 64 and says to "change them together".

Note that the comment on the `HashSeed` field in `token_processor.go` still says it "should be aligned with vLLM's `PYTHONHASHSEED`". That is a leftover from the old design; the [`preciseprefixcache` README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/README.md#engine-compatibility) and llm-d-kv-cache's [configuration.md](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/docs/configuration.md) both say alignment is not required.

## 4. ZMQ event streams: how vLLM reports cache changes

![ZMQ PUB/SUB event flow](/images/llm-d-series/t03-prefix-hash-and-kv-events/zmq-pubsub.svg)

### 4.1 ZMQ PUB/SUB in brief

ZeroMQ (ZMQ) is a messaging library embedded in the process; there is no broker to deploy. Its PUB/SUB pattern is one-way fan-out: a publisher writes topic-tagged messages, subscribers filter by topic prefix. Two properties matter here:

- **Who binds and who connects is independent of who sends and who receives.** A PUB can bind and wait, or connect to a bound SUB.
- **PUB/SUB does not guarantee delivery.** A late subscriber, a network blip or a full buffer all drop messages. You need sequence numbers to detect gaps and a side channel to fill them.

### 4.2 vLLM's event format

vLLM turns on KV events with `--kv-events-config`. The precise routing guide uses ([patch-vllm.yaml](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/modelserver/gpu/vllm/base/patch-vllm.yaml)):

```json
{"enable_kv_cache_events": true, "publisher": "zmq",
 "endpoint": "tcp://*:5556", "replay_endpoint": "tcp://*:5559",
 "topic": "kv@$(POD_IP):$(POD_PORT)@Qwen/Qwen3-32B"}
```

Every ZMQ message has three frames (llm-d parses them in [`parseEventFrame`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/zmq_subscriber.go#L111-L119)):

| Frame | Content |
|---|---|
| 0 | Topic; llm-d's convention is `kv@<pod-ip>:<port>@<model>` |
| 1 | 8-byte big-endian sequence number, monotonic per publisher |
| 2 | msgpack-encoded event batch: `[ts, events, data_parallel_rank]` |

`events` carries three event types (field order in [`vllm_msgpack.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/engineadapter/vllm_msgpack.go#L200-L223)):

- **`BlockStored`**: `block_hashes`, `parent_block_hash`, `token_ids`, `block_size`, `lora_id`, `medium` (the storage tier, e.g. GPU or CPU), `lora_name`, `extra_keys`, plus newer fields such as `group_idx` and `kv_cache_spec_kind`. The important part is that it carries `token_ids`.
- **`BlockRemoved`**: `block_hashes`, `medium` and a few more; engine hashes only, no tokens.
- **`AllBlocksCleared`**: the whole cache was dropped, for example when RL training swaps weights.

Events can be encoded as positional arrays (the older format) or as maps with named fields (introduced by vLLM PR #42892). llm-d's `VLLMAdapter` reads both.

One more property: vLLM emits `BlockStored` only when it **computes and caches a new block**. A prefix-cache hit emits nothing. This matters a lot for index recovery, which [M06](/llm-d-series/m06-kv-aware-routing/) covers.

### 4.3 Two connection shapes, and replay

| Shape | Who binds | Properties |
|---|---|---|
| Pod discovery (recommended) | Each vLLM pod binds `tcp://*:5556` | The EPP opens one SUB per pod and connects; several EPP replicas can each subscribe to every pod; events are attributed to the pod that was dialed |
| Centralized (deprecated) | The EPP binds one SUB | All pods connect; the EPP can only learn the pod from the topic, so anyone who can reach the socket can impersonate a pod; binding a non-loopback address requires `allowUntrustedPublishers` |

Replay uses a ZMQ ROUTER socket (port 5559 in the guide) backed by an in-memory buffer of recent batches in vLLM. A subscriber asks for a resend by sequence number when it first connects, joins mid-stream, or sees a gap. With per-pod subscriptions, a sequence number that goes backwards means the engine restarted with an empty cache, and the subscriber clears that pod's entries ([zmq_subscriber.go L232-L241](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/zmq_subscriber.go#L232-L241)).

## 5. The index: data structures and backends

![Dual-key design](/images/llm-d-series/t03-prefix-hash-and-kv-events/dual-key-index.svg)

### 5.1 The dual-key design

At scoring time the index has only the request's tokens; it cannot ask a model server what its hash for a block is. Yet `BlockRemoved` events carry only engine keys. llm-d keeps two key spaces side by side ([llm-d-kv-cache architecture.md](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/docs/architecture.md#the-dual-key-design)):

- On `BlockStored`, its own TokenProcessor computes a request key R from `token_ids`, stores `R → {pod, tier}`, and records `engine key E → R`.
- On `BlockRemoved`, it looks up `E → R` and removes that pod's entry from R.
- On `AllBlocksCleared`, a reverse `pod → request keys` map clears the pod in one go.
- At scoring time, it computes request keys from the prompt tokens and looks them up. Engine keys are never involved.

If a new block's parent is not in the index, the request key for that chain cannot be computed and the event is dropped. A system prompt cached before the subscription started keeps every block built on top of it out of the index.

When a GPU block is offloaded to CPU, vLLM emits another `BlockStored` without tokens (with `medium` set to CPU). The index resolves the request key through `E → R` and adds a CPU-tier entry. Scoring weights the GPU tier at 1.0 and CPU at 0.8.

### 5.2 The event pipeline

[`kvevents.Pool`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/README.md) shards messages across workers by an FNV-1a hash of the pod identifier, so events from one pod are applied in order; `concurrency` sets the worker count. Each worker decodes with an engine adapter (one for vLLM, one for SGLang) and applies `Add`, `Evict` or `Clear` to the index. When several engines or HMA (heterogeneous-memory-aware) groups hold the same block, a reference-counting dedup filter decides when a removal really goes through.

### 5.3 Backends

`kvblock.Index` is an interface with three implementations ([kvblock README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/README.md)), configured under `indexerConfig.kvBlockIndexConfig`; the first one configured wins:

| Backend | Config key | Storage | Use it for |
|---|---|---|---|
| In-memory (default) | `inMemoryConfig` (`size`, `podCacheSize`) | Two-level LRU: outer keyed by block key, inner holds the pods; default 100M keys and 10 pods per key ([in_memory.go L45-L46](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/in_memory.go#L45-L46)) | Almost every deployment |
| Cost-aware memory | `costAwareMemoryConfig` (`size`, e.g. `2GiB`) | Ristretto cache evicting against a byte budget | Entries of very different sizes, e.g. multimodal or LoRA |
| Redis | `redisConfig` (`address`) | An external Redis-protocol server | A persistent or cross-replica shared index (rare) |

Valkey speaks the Redis protocol, so you can point `redisConfig.address` at a Valkey instance. The `valkeyConfig` block (with an RDMA switch) shown in llm-d-kv-cache's [`examples/valkey_configuration.md`](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/examples/valkey_configuration.md) belongs to the old library; after the move to llm-d-router, `IndexConfig` has only the three keys above ([index.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/index.go#L28-L46)).

The upstream recommendation is the in-memory backend. KV state is short-lived, and each EPP replica that subscribes to every pod converges to the same index on its own; an external store only adds a network hop and a failure point.

## 6. Compared with the alternatives

| Approach | How it knows where the cache is | Pros | Cons |
|---|---|---|---|
| Consistent hashing / session stickiness | Pin a session ID or prefix hash to a pod | Simple, stateless | No idea whether the pod still holds the cache; uneven load |
| Approximate index (router keeps its own books) | Remembers which prefixes it sent where | No dependency on the model server, no extra network | Still believes a prefix is there after the pod evicted it |
| Event-driven index (this article) | Model servers push real store/evict events | Matches the real cache; handles tiers, multimodal, LoRA | Needs exact tokenization, ZMQ reachability and an event pipeline to operate |
| Ask the model servers directly | Query every pod before each routing decision | Most accurate | N round trips per request; latency is unacceptable |

llm-d ships both the second and the third, as approximate and precise prefix routing; see [M06](/llm-d-series/m06-kv-aware-routing/).

## 7. How llm-d uses it

**The code has moved.** The three indexer libraries `kvcache`, `kvblock` and `kvevents` used to live in the [llm-d-kv-cache](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/README.md) repository and have moved into llm-d-router (llm-d/llm-d-router#1886), where new development happens:

- [`pkg/kvcache`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache): the read path; `Indexer` computes block keys and does longest-prefix matching.
- [`pkg/kvcache/kvblock`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock): the TokenProcessor and index backends.
- [`pkg/kvevents`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents): ZMQ subscriptions, sharded workers, engine adapters.

They are libraries embedded in the EPP process and owned by the [`precise-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache) plugin, not a separate service.

**Separate the logical pieces from the deployment:**

- Logically you need two kinds of reachability: the EPP must reach each model server's event port (5556 by default, replay on 5559), and it must reach a render endpoint.
- On Kubernetes, the EPP discovers pods through the InferencePool and opens a subscription per pod; `podLabelSelector` can restrict which pods it subscribes to.
- Without Kubernetes, the `file-discovery` plugin reads the model server list from an endpoints file ([no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md)), and subscriptions follow endpoint changes the same way. Each entry can set `zmqPort` for its event port, and co-located ranks shift the port by `rankIndex` (see [file_discovery_test.go](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/preciseprefixcache/file_discovery_test.go)). The setting is still called `discoverPods`, which sounds Kubernetes-only, but what it actually consumes is the data layer's endpoint notifications.

**Observability:** with `indexerConfig.kvBlockIndexConfig.enableMetrics` set, the EPP exports metrics such as `llm_d_epp_kv_cache_events_messages_received_total`, `llm_d_epp_kv_cache_events_pool_queue_depth` and `llm_d_epp_kv_cache_index_lookup_latency_seconds`. `kvEventsConfig.tracing: true` adds OpenTelemetry spans for event processing (off by default, because events far outnumber requests). The full list is in the [Metrics section of the precise routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/precise-prefix-cache-routing/README.md#metrics).

## 8. Experiment: watch KV events without a GPU

[llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/kv-cache.md) imitates a vLLM server. With `--enable-kvcache` it simulates prefix caching and publishes `BlockStored`, `BlockRemoved` and `AllBlocksCleared` over ZMQ in vLLM's format. Without `--render-url` it uses a built-in regex tokenizer (its token IDs are pseudo-hashes that do not match a real model, which is fine for watching events).

**Step 1: build the simulator** (needs Go; its ZMQ is pure Go, no libzmq required):

```bash
git clone https://github.com/llm-d/llm-d-inference-sim.git && cd llm-d-inference-sim
git checkout 887934bf10fe567d31bb0ba62e2544ba291bf879
go build -o bin/llm-d-inference-sim ./cmd/llm-d-inference-sim
```

**Step 2: a subscriber script** `kv_sub.py` (`pip install pyzmq msgpack`). It uses the centralized shape: the script binds and the simulator connects. When the simulator's `--zmq-endpoint` is a concrete address (no `*`), it dials out.

```python
import struct, sys, zmq, msgpack

endpoint = sys.argv[1] if len(sys.argv) > 1 else "tcp://127.0.0.1:5557"
sub = zmq.Context().socket(zmq.SUB)
sub.bind(endpoint)                      # publishers connect to us
sub.setsockopt_string(zmq.SUBSCRIBE, "kv@")
print("listening on", endpoint, flush=True)

while True:
    topic, seq, payload = sub.recv_multipart()   # 3 frames
    seq = struct.unpack(">Q", seq)[0]            # 8-byte big-endian sequence
    ts, events, *rest = msgpack.unpackb(payload, raw=False, strict_map_key=False)
    print(f"topic={topic.decode()} seq={seq} events={len(events)} dp_rank={rest[0] if rest else None}")
    for ev in events:
        f = ev if isinstance(ev, dict) else None  # map format or positional array
        tag = f["type"] if f else ev[0]
        if tag == "BlockStored":
            hashes, parent, tokens, bs = (ev[1], ev[2], ev[3], ev[4]) if f is None else \
                (f["block_hashes"], f.get("parent_block_hash"), f["token_ids"], f["block_size"])
            print(f"  BlockStored  blocks={len(hashes)} parent={parent} block_size={bs} "
                  f"tokens={len(tokens)} first_hash={hashes[0]}")
        elif tag == "BlockRemoved":
            hashes = ev[1] if f is None else f["block_hashes"]
            print(f"  BlockRemoved blocks={len(hashes)} first_hash={hashes[0]}")
        else:
            print(f"  {tag}")
    sys.stdout.flush()
```

**Step 3: start everything and send requests.** The cache is deliberately tiny (8 blocks of 16 tokens) so eviction shows up:

```bash
python3 kv_sub.py &
POD_IP=127.0.0.1 ./bin/llm-d-inference-sim --model test-model --port 18000 \
  --enable-kvcache --block-size 16 --kv-cache-size 8 \
  --zmq-endpoint tcp://127.0.0.1:5557 --event-batch-size 4 &

P=$(python3 -c 'print(" ".join(["shared system prompt about llm-d routing"]*12))')
for q in "question one" "question two"; do
  curl -s localhost:18000/v1/completions -H 'Content-Type: application/json' \
    -d "{\"model\":\"test-model\",\"prompt\":\"$P $q\",\"max_tokens\":4}" > /dev/null
done
P2=$(python3 -c 'print(" ".join(["a completely different long prompt to force eviction"]*14))')
curl -s localhost:18000/v1/completions -H 'Content-Type: application/json' \
  -d "{\"model\":\"test-model\",\"prompt\":\"$P2\",\"max_tokens\":4}" > /dev/null
sleep 2; curl -s localhost:18000/metrics | grep -E '^vllm:prefix_cache_(hits|queries)_total'
```

Actual output from a run at the pinned commit (hash values differ every run):

```text
topic=kv@127.0.0.1:18000@test-model seq=0 events=4 dp_rank=0
  BlockStored  blocks=6 parent=0 block_size=16 tokens=96 first_hash=4444453909155400166
  BlockRemoved blocks=1 first_hash=5506277297203215961
  BlockRemoved blocks=1 first_hash=13601348695871389786
  BlockRemoved blocks=1 first_hash=4221796122515555732
topic=kv@127.0.0.1:18000@test-model seq=1 events=3 dp_rank=0
  BlockRemoved blocks=1 first_hash=4618735969032932869
  BlockRemoved blocks=1 first_hash=4892827226545362215
  BlockStored  blocks=7 parent=0 block_size=16 tokens=112 first_hash=2579586335612369218
vllm:prefix_cache_hits_total{model_name="test-model"} 96
vllm:prefix_cache_queries_total{model_name="test-model"} 308
```

How to read it:

- The first request's prefix fills 6 full blocks (96 tokens) and produces one `BlockStored`; `parent=0` means the chain starts at the head.
- The second request hits all 6 blocks (`prefix_cache_hits_total` is exactly 96 = 6 × 16) and **emits no event at all**: hits are silent.
- The third request needs 7 new blocks in an 8-block cache, so 5 old blocks are evicted (5 `BlockRemoved`) and 7 new ones stored.
- The topic is `kv@<POD_IP>:<port>@<model>` and the sequence starts at 0. The simulator flushes a batch every `--event-batch-size` events or once a second, so the order inside a batch reflects the buffer at flush time.

To go further, add `--use-vllm-map-event-format` to see the map encoding, or `--kv-events-replay-endpoint tcp://*:5558` to open the replay socket. To get token IDs that match a real model, start a `vllm launch render` container as the simulator README describes and pass `--render-url`.

## 9. Summary

- A cached prefix is identified by its token ID sequence, and the chat template is part of that sequence. Precise matching needs the router to get exactly the tokens inference will use; llm-d asks vLLM's `/render` endpoints for them.
- Chained hashing makes "block i matches" equivalent to "the prefix up to block i matches", which turns prefix matching into a block-by-block walk from block 0.
- vLLM publishes `BlockStored`, `BlockRemoved` and `AllBlocksCleared` over ZMQ PUB/SUB as three frames: topic, sequence number, msgpack batch. Sequence numbers plus a ROUTER replay socket make up for PUB/SUB's lack of delivery guarantees.
- llm-d's index uses dual keys: request keys it computes itself, engine keys only for bookkeeping. Hash algorithm and seed need not match vLLM; tokens and block size must.
- The KV indexer moved from llm-d-kv-cache to `pkg/kvcache` and `pkg/kvevents` in llm-d-router and runs as a library inside the EPP; the in-memory backend is the default.

[M06 KV-cache-aware routing](/llm-d-series/m06-kv-aware-routing/) builds directly on the terms defined here: block key, request key, engine key and chained hash. It covers how the index turns into routing decisions and how to trade cache hits against load balance.

## 10. Further reading

- llm-d architecture docs: [KV-Cache Indexer](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/kv-indexer.md), [Prefix-Cache Aware Routing](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/kv-management/prefix-cache-aware-routing.md)
- llm-d-kv-cache design docs: [architecture.md](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/docs/architecture.md), [configuration.md](https://github.com/llm-d/llm-d-kv-cache/blob/822e6dd9c459632f34f872b4a5094766fbce2663/docs/configuration.md)
- llm-d-router code: [kvblock README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvcache/kvblock/README.md), [kvevents README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/kvevents/README.md)
- llm-d-inference-sim: [KV cache docs](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/kv-cache.md), [tokenization docs](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/docs/tokenization.md)
- vLLM: [Automatic Prefix Caching](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching/)
- The ZeroMQ guide: [zguide](https://zguide.zeromq.org/)
{% endraw %}

{% include llm-d-series-nav.html %}
