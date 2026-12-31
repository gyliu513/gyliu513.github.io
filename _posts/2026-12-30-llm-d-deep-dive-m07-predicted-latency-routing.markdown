---
layout: post
title: 'llm-d Deep Dive M07: Predicted-latency routing'
date: 2026-12-30 22:09:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m07-predicted-latency-routing/
series: llm-d Deep Dive
series_id: M07
series_part: Part 3 Core Components
description: Change the scheduling goal from "pick the least loaded pod" to "pick the pod that will finish fastest" by having the EPP ask an online-trained model how long this request would take on each machine, then choosing by prediction and SLO.
---

{% include llm-d-series-header.html %}

{% raw %}
> 
>
> Prerequisites: [M06 KV-cache-aware routing](/llm-d-series/m06-kv-aware-routing/), [T04 Online latency prediction with gradient-boosted trees](/llm-d-series/t04-gbdt-latency-prediction/)
>
> In one sentence: change the scheduling goal from "pick the least loaded pod" to "pick the pod that will finish fastest" by having the EPP ask an online-trained model how long this request would take on each machine, then choosing by prediction and SLO.

## Where this fits in the overview

In the [overview diagram](/images/llm-d-series/common/llm-d-overview.svg), this article covers the dashed "Latency predictor" box marked M7 to the right of the EPP (Endpoint Picker), and the dashed link between it and the EPP's scheduling pipeline (filter → scorer → picker). M04 covered the EPP plugin framework and M06 covered scoring on prefix-cache hits. This article adds a layer on top of both: hand the signals to a model that directly outputs predicted TTFT (Time To First Token) and TPOT (Time Per Output Token). How the model itself is trained is the subject of the topic article [T04](/llm-d-series/t04-gbdt-latency-prediction/); here we only look at how routing uses it.

## 1. The problem: the least loaded pod is not always the fastest

Start with a concrete case. Two vLLM pods serve the same model and look almost identical right now: 8 running requests, 1 waiting, KV cache 35% used. A request with a 6000-token prompt arrives. Load scorers such as `queue-scorer` and `kv-cache-utilization-scorer` give both pods the same score. But the first 90% of this prompt is already cached on pod B, so pod B only has to prefill (process the prompt) about 600 tokens, while pod A has to process all 6000.

![Same load metrics, very different latency](/images/llm-d-series/m07-predicted-latency-routing/load-vs-latency.svg)

The numbers in Figure 1 come from the [T04](/llm-d-series/t04-gbdt-latency-prediction/) experiment: a predictor trained on synthetic data gives a TTFT p90 of about 871 ms on pod A and about 236 ms on pod B, more than three times apart. Load metrics miss this because they count requests. The llm-d [latency predictor architecture doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/latency-predictor.md) groups the gaps into four:

- **Request cost varies by orders of magnitude.** A 10-token prompt and a 10,000-token prompt are both "one request" in a queue.
- **Cache reuse is unstable.** Prefix hit rates move as traffic shifts, so any fixed weighting between cache affinity and load drifts out of tune.
- **Objectives conflict.** Lower TPOT wants load spread out; lower TTFT and more cache reuse want it consolidated. No fixed set of weights is right in every regime.
- **No notion of an SLO.** A load scorer cannot answer "can this pod serve this request within the caller's latency budget?"

The [predicted-latency-routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/predicted-latency-routing/README.md) adds a typical case: long-generation workloads such as agentic tool loops, long-horizon coding and reasoning-heavy decode. A replica decoding one multi-thousand-token trace looks idle by request count while incoming prefill is already stuck behind decode memory bandwidth and KV cache contention. The Optimized Baseline in M06 estimates prefill congestion with a static `peakPrefillThroughput`, which must be calibrated offline per hardware and model and ignores decode TPOT entirely.

## 2. The idea: predict latency directly, then choose by latency and SLO

The idea fits in three sentences:

1. **Learn a function.** Input: the pod's current state plus this request's features. Output: TTFT and TPOT for this request on this pod. Pod state includes KV cache usage, waiting and running request counts, and tokens in flight; request features include input length and the prefix hit ratio on that pod.
2. **Learn it online.** No offline calibration. When a request finishes, its features at dispatch time plus the measured latency go back as a training sample, and the model retrains every few seconds, following drift in traffic and cache state.
3. **Choose by headroom.** Predict once per candidate pod and compute headroom = SLO − predicted. Positive headroom means the pod is expected to meet the SLO. Without an SLO this degrades to "pick the lowest prediction".

The hand-tuned weights (how much prefix, how much queue, how much KV) become the model's job. The model is an XGBoost gradient-boosted tree ensemble, for reasons T04 goes into: few features, non-linear interactions, millisecond inference, and retraining on CPU in seconds.

## 3. Implementation

### 3.1 Components: one training server, several prediction servers

The predictor lives in the [llm-d-latency-predictor](https://github.com/llm-d/llm-d-latency-predictor/tree/51e801acb515d2cd49342ce63da04ffd5cea0f7c) repository as two FastAPI services:

- **Training server**, [`training/training_server.py`](https://github.com/llm-d/llm-d-latency-predictor/blob/51e801acb515d2cd49342ce63da04ffd5cea0f7c/training/training_server.py), port 8000 by default. It accepts samples on `POST /add_training_data_bulk`, stores them in buckets keyed by queue depth × KV usage × prefix hit, retrains the TTFT and TPOT models on a background thread every `LATENCY_RETRAINING_INTERVAL_SEC`, and serves the model files through `/model/{name}/info` and `/model/{name}/download`.
- **Prediction server**, [`prediction/prediction_server.py`](https://github.com/llm-d/llm-d-latency-predictor/blob/51e801acb515d2cd49342ce63da04ffd5cea0f7c/prediction/prediction_server.py), port 8001 by default. Every `MODEL_SYNC_INTERVAL_SEC` seconds it asks the training server for newer models, downloads, validates and atomically swaps them in, then answers on `/predict`, `/predict/bulk` and `/predict/bulk/strict`. It is stateless, so you can run several.

Training and prediction are split because their load shapes differ. Training is infrequent, CPU-heavy batch work that needs one instance. Prediction sits on the request hot path, runs once per candidate pod per request, and has to scale out.

![How the latency predictor is deployed and called](/images/llm-d-series/m07-predicted-latency-routing/predictor-deployment.svg)

### 3.2 Deployment shape: sidecar or service

On Kubernetes the predictor is enabled through the llm-d-router Helm chart with `router.latencyPredictor.enabled`. In the [chart's values.yaml](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/routerlib/values.yaml), `router.latencyPredictor.mode` takes two values:

- **`sidecar` (default)**: `training-server` and `prediction-server-1..N` run as containers in the EPP pod. `predictionServers.count` sets how many prediction containers there are, with ports counting up from `startPort` (8001). The EPP reaches them on `localhost`. The guide's router pod has four containers: `epp`, `envoy-proxy`, `training-server` and `prediction-server-1`.
- **`service`**: the training server is a single-replica Deployment and the prediction servers are a Deployment with `predictionServers.count` replicas, each behind one Service. The EPP points at the two Service URLs.

Both modes end up as two EPP environment variables, see [`_latency-predictor.tpl`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/routerlib/templates/_latency-predictor.tpl): `TRAINING_SERVER_URL` is one URL and `PREDICTION_SERVER_URL` is a comma-separated list. The Helm chart, Deployments and Services are the K8s-specific realization. **Without K8s**, the logical components are identical: run two `uvicorn` processes on the EPP host and point those two variables at them. The EPP itself follows the [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md) and reads its endpoints from a YAML file through the `file-discovery` plugin.

A few chart defaults differ from the predictor code defaults, so trust the chart when troubleshooting: the chart retrains every 10 seconds (code default 1800), syncs models every 30 seconds (code default 10), and sets `LATENCY_OBJECTIVE_TYPE` to `mean` (code default `quantile`). A freshly trained model therefore reaches predictions within about 40 seconds, which is the figure the guide quotes.

### 3.3 The EPP side: `predicted-latency-producer`

Only one EPP plugin talks to the predictor: [`predicted-latency-producer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/README.md). It is a DataProducer that also hooks PreRequest, ResponseHeader and ResponseBody. A request passes through it in three steps:

1. **Before scheduling, predict in bulk.** In [`Produce`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/dataproducer_hooks.go) it parses the SLO headers, reads the prefix match info that `approx-prefix-cache-producer` attached to each endpoint, computes `prefix_cache_score` (matched blocks / total blocks), records each endpoint's in-flight load, builds one feature row per candidate, and sends them together to the prediction server's `/predict/bulk/strict`. The client ([`latencypredictorclient`](https://github.com/llm-d/llm-d-router/tree/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/latencypredictorclient)) also coalesces concurrent requests arriving within a 1 ms window into one HTTP call (`LATENCY_COALESCE_WINDOW_MS`) and caps in-flight calls with `LATENCY_MAX_CONCURRENT_DISPATCHES` (default 36). With several prediction URLs it picks one at random.
2. **Write back endpoint attributes.** Predictions and headroom are stored as a `LatencyPredictionInfo` attribute on each endpoint. Filters, scorers and the admitter downstream all read that attribute rather than calling each other.
3. **After the response, send samples back.** Response hooks record the measured latency, build a training entry and buffer it. A background loop flushes the buffer to the training server's `/add_training_data_bulk` every second (`LATENCY_FLUSH_INTERVAL_SEC`, default 1), at most `LATENCY_MAX_SAMPLE_SIZE` entries per flush, randomly sampled if there are more.

One parameter matters a lot: `streamingMode`. With the default `false`, TTFT is recorded at end of stream, so it is really end-to-end latency, and TPOT is not trained; this works for streaming and non-streaming clients alike. With `true`, TTFT is recorded on the first streamed chunk and TPOT is sampled over later tokens, which gives a real TPOT model but requires every request to set `"stream": true`. Mixed traffic produces wrong samples.

TPOT headroom has one more detail. The EPP keeps, per pod, a queue of the TPOT SLOs of running requests. Headroom uses the smaller of the new request's TPOT SLO and the tightest TPOT SLO already running on that pod, times `sloBufferFactor` (default 1.0). A new request must not only meet its own target but also not drag down a strict request already on the pod. The code is in [`prediction.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/prediction.go).

### 3.4 The scheduling pipeline

Predictions are just data; a chain of plugins decides which pod wins. The guide's two values files define two modes:

![The plugin pipelines of the two scheduling modes](/images/llm-d-series/m07-predicted-latency-routing/scheduling-pipeline.svg)

Plugin by plugin:

- **[`prefix-cache-affinity-filter`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/README.md)**: if any pod's prefix hit ratio reaches `affinityThreshold`, keep only those "sticky" pods; if none do, keep everyone. It has a TTFT load gate: if the best sticky pod's predicted TTFT is worse than the best non-sticky pod's by more than `maxTTFTPenaltyMs` (5000 in the guide), it drops stickiness and keeps all pods. `ttftSource: latencyPredictor` makes it use the predictor's TTFT instead of the Optimized Baseline estimate from `peakPrefillThroughput`. The SLO mode instantiates it twice: `strict-affinity-filter` at 0.99 and `loose-affinity-filter` at 0.8. There is also `explorationProbability`, default 0, which the guide leaves off.
- **[`slo-headroom-tier-filter`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/filter/sloheadroomtier/README.md)**: splits pods into a positive tier (TTFT and TPOT headroom both ≥ 0) and a negative tier. When both exist, it keeps only the positive tier 99% of the time and only the negative tier 1% of the time (`epsilonExploreNeg`), so a pod recovering from overload still gets occasional traffic and its state gets re-evaluated.
- **[`latency-scorer`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/scorer/latency/README.md)**: normalizes TTFT and TPOT headroom to [0, 1] and blends them, `ttftWeight` 0.8 and `tpotWeight` 0.2 by default. `headroomSelectionStrategy` defaults to `least`, which prefers the pod closest to the SLO boundary, a form of bin-packing that keeps roomier pods free for bursts; `most` prefers the pod with the most headroom. When every pod misses, it first restricts to idle pods with no dispatched requests, then buckets by "TPOT only missed", "TTFT only missed" and "both missed" and scores only the mildest bucket. If the predictor is unavailable it falls back to a composite of KV usage, queue depth and prefix hit (`compositeKVWeight` and its two siblings all default to 1), so a predictor outage degrades routing to heuristics instead of dropping traffic.
- **[`weighted-random-picker`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/scheduling/picker/weightedrandom/README.md)**: draws one pod at random, weighted by score, instead of taking the top score. The reason is simple: if every EPP replica and every concurrent request picks the current best pod, it stops being the best almost immediately.
- **[`latency-slo-admitter`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/admitter/latencyslo/README.md)**: an admission plugin that only acts on sheddable requests with priority < 0. It admits if any pod is predicted to meet the SLO, or any pod is idle, or any pod is cold with KV usage under 2% (predictions are unreliable there). Otherwise it returns HTTP 429 with `x-llm-d-request-dropped-reason: rejected-saturated`, the same response Flow Control (M08) uses when it sheds. Requests with priority ≥ 0 always pass and go on to find the pod with the smallest deficit.

![Headroom tiers and scoring](/images/llm-d-series/m07-predicted-latency-routing/headroom-scoring.svg)

### 3.5 How an SLO is expressed

SLOs are per request and travel as HTTP headers, defined in [`pkg/epp/metadata/consts.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/metadata/consts.go):

| Header | Meaning | Legacy alias |
|---|---|---|
| `x-llm-d-slo-ttft-ms` | TTFT target in milliseconds | `x-slo-ttft-ms` |
| `x-llm-d-slo-tpot-ms` | TPOT target in milliseconds | `x-slo-tpot-ms` |
| `x-llm-d-inference-objective` | Names an InferenceObjective, which sets priority | `x-gateway-inference-objective` |

Priority comes from the InferenceObjective (a CRD on K8s) and defaults to 0 when the header is absent. Without SLO headers the SLO plugins are no-ops, so one pipeline serves SLO and non-SLO traffic. All of these headers are client-supplied, and the guide is explicit: in production, strip incoming `x-llm-d-*`, `x-slo-*` and `x-gateway-inference-objective` at an authenticated ingress (or an Envoy `ext_authz` filter) and inject trusted values based on the caller's tenant tier.

### 3.6 Composing with P/D disaggregation and multimodal

The predictor runs only in the router pod and does not touch model servers, so it layers onto other topologies. The guide's [`predicted-latency-pd.values.yaml`](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/predicted-latency-routing/router/predicted-latency-pd.values.yaml) uses two `latency-scorer` instances: the prefill profile scores on TTFT only (`ttftWeight: 1, tpotWeight: 0`) and the decode profile on TPOT only, prefix affinity runs on prefill only, and `streamingMode: true` is required. Training samples carry a `pod_type` field that separates prefill, decode and monolithic pods, and TPOT is neutralized for prefill pods so it does not affect their score. P/D disaggregation itself is covered in M09.

## 4. Try it

### 4.1 Follow the guide on K8s (GPUs required)

The guide defaults to two `Qwen/Qwen3-32B` replicas at TP=2, four GPUs in total. The four router containers request 18 vCPU and 24 GiB together, of which the two predictor sidecars take 10 vCPU and 8 GiB. The core steps:

```bash
export REPO_ROOT=$(git rev-parse --show-toplevel)   # run inside the llm-d repo
export GUIDE_NAME=predicted-latency-routing NAMESPACE=llm-d-predicted-latency
source ${REPO_ROOT}/guides/env.sh
export ROUTER_BASE_VALUES=${REPO_ROOT}/guides/recipes/router/base.values.yaml
# routing only; use predicted-latency-slo.values.yaml for SLO-aware mode
export ROUTER_VALUES=${REPO_ROOT}/guides/${GUIDE_NAME}/router/predicted-latency.values.yaml
helm install ${GUIDE_NAME} ${ROUTER_STANDALONE_CHART} \
  -f ${ROUTER_BASE_VALUES} -f ${ROUTER_VALUES} \
  -n ${NAMESPACE} --version ${ROUTER_CHART_VERSION}
kubectl apply -n ${NAMESPACE} -k ${REPO_ROOT}/guides/${GUIDE_NAME}/modelserver/gpu/vllm/base/
```

A successful request only proves the stack is up, not that predictions are in use, because a dead predictor silently falls back to heuristics. Following the guide, send 200 requests and then check two places:

```bash
EPP_POD=$(kubectl get pods -n ${NAMESPACE} -o name | grep "^pod/${GUIDE_NAME}-epp-" | head -1 | cut -d/ -f2)
# samples received by the training server, about 175 to 190 (10% held out as a test set)
kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${EPP_POD}:8000/proxy/metrics" | grep '^training_samples_count{model="ttft"' | awk '{s+=$NF} END {print s}'
# prediction server status; last_model_load advancing after traffic means a trained model landed
kubectl get --raw "/api/v1/namespaces/${NAMESPACE}/pods/${EPP_POD}:8001/proxy/status"
```

With monitoring on, `llm_d_epp_request_predicted_ttft_seconds_count` should grow along with `llm_d_epp_request_ttft_seconds_count`. In SLO mode, send a request with targets like this (`IP` is the router Service address from step 1 of the guide, reachable from inside the cluster):

```bash
curl -sS -N http://${IP}/v1/completions -H 'Content-Type: application/json' \
  -H 'x-llm-d-slo-ttft-ms: 2000' -H 'x-llm-d-slo-tpot-ms: 100' \
  -d '{"model": "Qwen/Qwen3-32B", "prompt": "Explain prefill vs decode.", "max_tokens": 128, "stream": true}'
```

### 4.2 A minimal setup without K8s or GPUs

This setup combines three pieces: the predictor as two `uvicorn` processes, [llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/tree/887934bf10fe567d31bb0ba62e2544ba291bf879) as the model servers, and the EPP launched with the flags from the no-kubernetes-deployment guide. I ran the first step locally (see T04). The EPP plus simulator part is assembled from the two guides' configs and has not been run end to end; every parameter name was checked against the source.

Step one, start the predictor from the llm-d-latency-predictor repo root after `make install`. `/local_models` is usually not writable outside a container, so point the local model paths at a writable directory:

```bash
export LATENCY_RETRAINING_INTERVAL_SEC=10 LATENCY_OBJECTIVE_TYPE=mean
uvicorn training.training_server:app --port 8000 &
mkdir -p /tmp/lp
export TRAINING_SERVER_URL=http://localhost:8000 MODEL_SYNC_INTERVAL_SEC=10 LATENCY_OBJECTIVE_TYPE=mean \
  LOCAL_TTFT_MODEL_PATH=/tmp/lp/ttft.joblib LOCAL_TPOT_MODEL_PATH=/tmp/lp/tpot.joblib \
  LOCAL_TTFT_SCALER_PATH=/tmp/lp/ttft_scaler.joblib LOCAL_TPOT_SCALER_PATH=/tmp/lp/tpot_scaler.joblib \
  LOCAL_TTFT_GATED_MODEL_PATH=/tmp/lp/ttft_gated.joblib LOCAL_TPOT_GATED_MODEL_PATH=/tmp/lp/tpot_gated.joblib
uvicorn prediction.prediction_server:app --port 8001 &
```

Step two, after `make build` in the llm-d-inference-sim repo, start two simulators whose latency depends on load (with the `per-token` calculator, prefill time grows with uncached tokens, and `time-factor-under-load` raises latency with concurrency):

```bash
for p in 8100 8200; do
  ./bin/llm-d-inference-sim --model Qwen/Qwen3-32B --port ${p} \
    --latency-calculator per-token --prefill-overhead 30ms --prefill-time-per-token 250us \
    --inter-token-latency 12ms --time-factor-under-load 2.0 --max-num-seqs 8 &
done
```

Step three, the EPP config: take the no-kubernetes guide's `config.yaml` and swap the scheduling section for the predicted-latency one:

```yaml
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- name: file-discovery
  type: file-discovery
  parameters: {path: /etc/epp/endpoints.yaml, watchFile: true}
- {name: metrics-source, type: metrics-data-source}
- {name: metrics-extractor, type: core-metrics-extractor}
- type: approx-prefix-cache-producer
- type: predicted-latency-producer
- type: prefix-cache-affinity-filter
  name: loose-affinity-filter
  parameters: {affinityThreshold: 0.8, ttftSource: latencyPredictor, maxTTFTPenaltyMs: 5000}
- type: latency-scorer
- type: weighted-random-picker
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: loose-affinity-filter
  - pluginRef: latency-scorer
  - pluginRef: weighted-random-picker
dataLayer:
  injectDefaults: false
  discovery: {endpoints: {pluginRef: file-discovery}}
  sources:
  - pluginRef: metrics-source
    extractors: [{pluginRef: metrics-extractor}]
```

List `127.0.0.1:8100` and `127.0.0.1:8200` in `endpoints.yaml`, then start the EPP with the two environment variables and otherwise the guide's flags, with an Envoy in front configured as in the guide:

```bash
TRAINING_SERVER_URL=http://localhost:8000 PREDICTION_SERVER_URL=http://localhost:8001 \
./bin/epp --config-file=/etc/epp/config.yaml --pool-name=file-discovery --pool-namespace=default \
  --grpc-port=9002 --grpc-health-port=9003 --metrics-port=9090 --secure-serving=false \
  --health-checking=true --v=2
```

After some traffic, `last_model_load` in `curl localhost:8001/status` should advance and `curl localhost:9090/metrics | grep predicted_ttft` should show counts.

## 5. Results and limits

### 5.1 Published numbers

All numbers below come from the official llm-d blog post [Predicted-Latency Based Scheduling for LLMs](https://llm-d.ai/blog/predicted-latency-based-scheduling-for-llms) (March 2026) and the architecture doc. I have not measured them myself.

- On a production workload (Qwen3-480B, 13 servers with 8×H200 each, about 94% prefix hit rate), compared with the tuned "load + prefix" heuristic (Load + Prefix 322), E2E p50 fell from 13.42 s to 9.06 s, TTFT p50 from 3.38 s to 0.97 s and TPOT p50 from 28 ms to 22 ms. The post summarizes this as 43% lower E2E p50 and 70% lower TTFT p50.
- Across five benchmark scenarios, predicted-latency routing beat or matched load + prefix routing in four; in scenario C, dominated by cache evictions, it only matched.
- Both models reach roughly 5% MAPE (Mean Absolute Percentage Error).
- Each prediction sidecar sustains about 300 QPS of predictions on a `c4-standard-192` node. At 1,000 cluster QPS the average prediction latency is 5 ms and p99 49 ms with 2 prediction servers; at 10,000 QPS the average is about 48 ms and p99 about 137 ms with 4.

### 5.2 Limits

- **Homogeneous pools only.** The features describe pod load, not GPU type, parallelism or model version. In a mixed-hardware pool the model would treat genuinely different states as the same, and the guide says to skip this path in that case.
- **Prediction cost grows with QPS × pod count.** Each request is predicted once per candidate pod. Large pools need more prediction servers, and the CPU cost is real (the guide's sidecars take 10 vCPU).
- **Cold start carries no information.** A new training server fits a placeholder model on one synthetic row that predicts a near-constant ~10 ms, until 10 samples arrive, the next retrain runs and the next sync lands. Routing is close to weighted random during that window.
- **Streaming mode must match the traffic.** SLO mode needs `streamingMode: true` and all-streaming requests; mixed traffic pollutes the samples. A high TPOT violation rate at low QPS usually means `streamingMode` is off.
- **Slow to react to discrete events.** The blog notes that in cache-eviction-heavy scenarios performance is driven by discrete eviction events, which greedy per-request routing handles poorly; it points to KV cache pinning and combinations with `no-hit-lru-scorer` as next steps.
- **SLO headers need a trust boundary.** Clients set them, so without sanitizing at ingress, clients pick their own priority.

### 5.3 Looking ahead

Predictions are also an autoscaling signal: the SLO-aware KEDA setup uses the P90 of the `llm_d_epp_request_predicted_ttft_seconds` and `llm_d_epp_request_predicted_tpot_seconds` histograms divided by the SLO as its saturation signal. [T04](/llm-d-series/t04-gbdt-latency-prediction/) walks through the derivation and M12 covers it in depth. Modeling heterogeneous pools is the follow-up work the blog names.

## Summary

- Load metrics count requests; latency depends on request cost, cache hits and decode pressure, and the two often disagree.
- llm-d trains two XGBoost models online to predict TTFT and TPOT. The EPP's `predicted-latency-producer` predicts in bulk for every candidate pod and sends measured samples back.
- The predictor is one training server plus stateless prediction servers, deployed by Helm as sidecars or services on K8s, and as two processes plus two environment variables elsewhere.
- Scheduling combines `prefix-cache-affinity-filter`, `slo-headroom-tier-filter`, `latency-scorer`, `weighted-random-picker` and `latency-slo-admitter` around one quantity, headroom = SLO − predicted, with SLOs expressed per request through `x-llm-d-slo-ttft-ms` / `x-llm-d-slo-tpot-ms`.
- When the predictor fails, routing falls back to a heuristic composite score instead of dropping traffic, but the pool must be homogeneous and SLO mode needs all-streaming traffic.

## Further reading

- [Latency Predictor architecture doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/latency-predictor.md)
- [Predicted Latency-Based Routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/predicted-latency-routing/README.md)
- [`predicted-latency-producer` plugin README](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/README.md)
- [llm-d-latency-predictor repository](https://github.com/llm-d/llm-d-latency-predictor/tree/51e801acb515d2cd49342ce63da04ffd5cea0f7c)
- Blog: [Predicted-Latency Based Scheduling for LLMs](https://llm-d.ai/blog/predicted-latency-based-scheduling-for-llms)
- [EPP HTTP headers reference](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/api-reference/epp-http-headers.md)
{% endraw %}

{% include llm-d-series-nav.html %}
