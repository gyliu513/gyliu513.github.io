---
layout: post
title: 'llm-d Deep Dive T04: Online latency prediction with gradient-boosted trees'
date: 2026-12-30 22:10:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/t04-gbdt-latency-prediction/
series: llm-d Deep Dive
series_id: T04
series_part: Part 3 Core Components
description: Use an ensemble of small decision trees to learn, from live traffic, "how long will this request take on this machine", retraining every few seconds and swapping in new models without downtime.
---

{% include llm-d-series-header.html %}

{% raw %}
> 
>
> Prerequisites: [M06 KV-cache-aware routing](/llm-d-series/m06-kv-aware-routing/)
>
> In one sentence: use an ensemble of small decision trees to learn, from live traffic, "how long will this request take on this machine", retraining every few seconds and swapping in new models without downtime.

## 1. The problem

Say you run a few inference servers with the same model. A request arrives and, before sending it anywhere, you want to know: on server A, how long until the first token? How long per token after that? Those two numbers are TTFT (Time To First Token) and TPOT (Time Per Output Token).

Can you compute them with a formula? In principle you could write a queueing-plus-compute model: TTFT ≈ queue wait + prefill (prompt processing) time, where prefill time is proportional to the uncached tokens and slows down with concurrency. Real systems are non-linear and full of knees, though: preemption kicks in as the KV cache fills, long decodes in the batch slow prefill down, and the coefficients differ for every GPU and model. A hand-written formula is either too coarse or needs offline calibration per hardware.

The alternative is to **learn from data**. When a request finishes you know the server state when it was dispatched and its true latency: a labeled sample. More traffic means more samples, and the samples naturally reflect today's hardware, model and load. What remains is picking a model. It must capture non-linearity and feature interactions, predict in milliseconds, retrain on CPU in seconds, and output a quantile such as the p90, not just the mean. Gradient-boosted decision trees (GBDT) fit those requirements well.

## 2. How it works, just enough

### 2.1 One decision tree

A decision tree is a chain of if/else: "fewer than 2000 uncached tokens? yes goes left, no goes right", with a number at each leaf. Training picks the feature and threshold whose split minimizes the error on each side, then recurses until a depth limit. Trees are naturally good at step-shaped relationships with knees (latency jumping once KV usage passes 90%) and at interactions (split on queued vs idle first, then on input length).

### 2.2 Boosting: each tree fixes the previous error

One tree is too coarse, and a deep one overfits. Boosting starts with a constant prediction (the global mean, say), computes each sample's residual, and fits a shallow tree to the residuals. It adds that tree's output, scaled by a small learning rate, to the prediction, recomputes residuals and fits the next tree. A few hundred shallow trees, each correcting a little, add up to the final prediction.

![Gradient boosting is a chain of small trees, each fixing the last error](/images/llm-d-series/t04-gbdt-latency-prediction/boosting-intuition.svg)

"Gradient" means each step actually fits the negative gradient of the loss with respect to the current prediction. For squared error that gradient is exactly the residual; swap in a different loss and the same machinery predicts something else.

### 2.3 Mean or p90: the quantile loss

With squared error the model learns the conditional mean. Routing and SLOs care about the tail, though: a pod averaging 300 ms with occasional 2-second spikes should not look better than a steady 400 ms pod. Quantile regression uses the pinball loss: when the actual value is above the prediction (under-prediction) each unit of error costs α, and when it is below (over-prediction) it costs 1 − α. At α = 0.9 under-prediction costs nine times as much, so the optimum sits at the 90th percentile of the conditional distribution: about 90% of requests finish faster than predicted. XGBoost's `reg:quantileerror` and LightGBM's `quantile` objective both implement this loss. A quantile model looks worse on MAPE (Mean Absolute Percentage Error) than a mean model because it deliberately predicts high; judge it by whether its coverage is close to 90%.

## 3. Compared with the alternatives

| Approach | Strengths | Weaknesses |
|---|---|---|
| Hand-written heuristics (weighted queue depth and KV usage) | Simple, no training | Weights need tuning, no notion of request cost or SLO |
| Linear model (e.g. scikit-learn's Bayesian Ridge) | Very fast, interpretable, has built-in uncertainty | Misses knees and interactions; quantiles only via "mean + k standard deviations" |
| XGBoost | Accurate, native quantile objective and categorical features, `hist` trains fast on CPU | Larger model files than linear, inference needs a dedicated service |
| LightGBM | Leaf-wise growth, usually faster and leaner for the same accuracy | Overfits more easily on small data, needs constraints like `min_child_samples` |
| Neural networks | Most expressive | No advantage with few samples and few features, costlier to train and serve |

XGBoost grows trees level by level by default, splitting every node of a level, so trees stay balanced. LightGBM always splits the single leaf with the largest gain, so error drops faster for the same number of leaves, at the price of needing more data. At the scale here (about a dozen numeric features, thousands to tens of thousands of samples, a retrain every few seconds) the two perform about the same and the choice is mostly an engineering one.

## 4. How llm-d uses it

### 4.1 Three model types, XGBoost by default

The llm-d latency predictor lives in the [llm-d-latency-predictor](https://github.com/llm-d/llm-d-latency-predictor/tree/51e801acb515d2cd49342ce63da04ffd5cea0f7c) repository. `ModelType` in [`common/types.py`](https://github.com/llm-d/llm-d-latency-predictor/blob/51e801acb515d2cd49342ce63da04ffd5cea0f7c/common/types.py) defines three: `bayesian_ridge`, `xgboost` and `lightgbm`, selected by the `LATENCY_MODEL_TYPE` environment variable. Both the training and prediction servers default to `xgboost`, and so does the llm-d-router Helm chart.

- **XGBoost**: 200 trees, max depth 6, learning rate 0.05, `subsample` and `colsample_bytree` at 0.8, `tree_method: hist`, `enable_categorical: True`. The parameters are in `_train_model_with_scaling` in [`training_server.py`](https://github.com/llm-d/llm-d-latency-predictor/blob/51e801acb515d2cd49342ce63da04ffd5cea0f7c/training/training_server.py).
- **LightGBM**: used only when you set `LATENCY_MODEL_TYPE=lightgbm` explicitly. Also 200 trees at depth 6, with `prefill_score_bucket` as a categorical feature. Like XGBoost, predictions are served over HTTP by the prediction server.
- **Bayesian Ridge**: from scikit-learn, the fallback. If importing `xgboost` or `lightgbm` fails, the training server logs a warning and falls back to Bayesian Ridge. Its coefficients can be exported: the training server exposes de-scaled coefficients on `/metrics`, and the EPP (Endpoint Picker) Go client caches them and computes the linear prediction in-process without HTTP, see [`latencypredictorclient/prediction.go`](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/requesthandling/dataproducer/predictedlatency/latencypredictorclient/prediction.go).

`pyproject.toml` also lists `river` (an online-learning library), but the current server code does not import it.

The objective is set by `LATENCY_OBJECTIVE_TYPE`. The code defaults to `quantile` with `LATENCY_QUANTILE_ALPHA` at 0.9, but the llm-d-router [Helm chart](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/config/charts/routerlib/values.yaml) sets both servers to `mean`. A deployment that follows the guide therefore predicts the mean, and the `/status` output in the [predicted-latency-routing guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/predicted-latency-routing/README.md) indeed shows `"objective_type":"mean"`.

### 4.2 Features

Each model's feature list is built in `_prepare_features_with_interaction`, identically on the training and prediction sides:

![The features the TTFT and TPOT models actually use](/images/llm-d-series/t04-gbdt-latency-prediction/features.svg)

A few design choices worth noting:

- **`effective_input_tokens` is a hand-built interaction**: `(1 − prefix_cache_score) × input_token_length`, the tokens that actually need prefill. Trees can learn interactions, but handing them the product saves many splits.
- **`prefill_score_bucket` cuts the prefix hit ratio into four bins** as a categorical feature, so a tree can split directly on "almost fully cached" versus "barely cached".
- **`is_queued` is a 0/1 flag** that gives trees a clean idle-vs-queued split point.
- **Tokens in flight** (`prefill_tokens_in_flight`, `decode_tokens_in_flight`) are counted by the EPP at dispatch time and capture pressure that model server metrics have not reported yet. They can be turned off with `LATENCY_ENABLE_TOKEN_IN_FLIGHT_FEATURES`; the multimodal `encoder_*` pair likewise with `LATENCY_ENABLE_ENCODER_FEATURES`.
- **`pod_type_cat`** separates monolithic, prefill and decode pods, so one model can learn both pod roles under P/D disaggregation.

### 4.3 Online training and hot reload

![Online training and model hot reload](/images/llm-d-series/t04-gbdt-latency-prediction/online-training-loop.svg)

**Storing samples.** The EPP posts a batch of samples to the training server's `/add_training_data_bulk` every second. The training server first routes about 10% (`LATENCY_TEST_TRAIN_RATIO`) to a test set by hashing the sample, then buckets the rest along three axes: 5 queue-depth bins (0, 1 to 2, 3 to 5, 6 to 10, 11 and up), 20 KV usage bins (5% each) and 4 prefix-hit bins, 400 buckets in all, each capped at `LATENCY_MAX_TRAINING_DATA_SIZE_PER_BUCKET` (500) with the oldest dropped when full. This is stratified sampling: keeping only the latest N samples would let a quiet period flush out every high-load sample, and the model would forget what congestion looks like.

**Training.** A background thread wakes every `LATENCY_RETRAINING_INTERVAL_SEC`. Once there are `LATENCY_MIN_SAMPLES_FOR_RETRAIN` samples it concatenates all buckets, retrains the TTFT and TPOT models, and evaluates them on the test set: coverage and violation rate for the quantile objective, MAE and RMSE for the mean objective, all exposed on `/metrics`. `LATENCY_ENSEMBLE_MODE` is on by default: when queued and non-queued samples each reach 200 (`LATENCY_MIN_SAMPLES_FOR_ENSEMBLE_SPLIT`), it also trains a pair of sub-models wrapped in a `QueueGatedModel`, and prediction picks one based on whether `num_request_waiting` is 0. The idle sub-model drops the queue columns, since TTFT on an idle server is almost entirely prefill.

**Code defaults differ from the chart.** In code, the retrain interval defaults to 1800 s, the minimum sample count to 1000 and model sync to 10 s; the chart sets 10 s, 100 and 30 s. A training server that starts without saved models (every new pod) fits a placeholder model on one synthetic row so it becomes ready quickly, and temporarily lowers the retrain threshold to `LATENCY_MIN_SAMPLES_FOR_RETRAIN_FRESH` (10).

**Hot reload.** Every `MODEL_SYNC_INTERVAL_SEC` the prediction server's `ModelSyncer` checks each model file: it calls `/model/{name}/info` and compares `last_modified`; if newer, it streams the file to a temp path, checks the length, test-loads it with `joblib.load`, and only then swaps it in with an atomic `os.replace`. The prediction server usually runs many uvicorn workers (`UVICORN_WORKERS` is 28 in the chart) and only one wins each download, so every worker calls `load_models` each cycle and relies on a checksum to return early when nothing changed. `POST /reload` triggers the same path by hand. The server keeps serving throughout.

Training and prediction are separate services because training is single-instance, infrequent and CPU-heavy, while prediction is on the request hot path, runs once per candidate pod per request and must scale out. On K8s, the chart's `router.latencyPredictor.mode` decides whether they are sidecars in the EPP pod or their own Deployments and Services; that part is **K8s-specific**. **Without K8s**, start two `uvicorn` processes and point the EPP's `TRAINING_SERVER_URL` and `PREDICTION_SERVER_URL` environment variables at them; for the EPP itself outside K8s see the [no-kubernetes-deployment guide](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment/README.md).

### 4.4 From prediction to scheduling score and autoscaling signal

![One prediction, two uses](/images/llm-d-series/t04-gbdt-latency-prediction/prediction-to-signals.svg)

**Scheduling.** The EPP's `predicted-latency-producer` plugin sends one feature row per candidate pod to the prediction server's `/predict/bulk/strict`, stores the results plus headroom (= SLO − predicted) as a `LatencyPredictionInfo` attribute on each endpoint, and plugins such as `latency-scorer` score and choose from there. Details are in [M07 Predicted-latency routing](/llm-d-series/m07-predicted-latency-routing/).

**Autoscaling.** The EPP also records the same predictions as the Prometheus histograms `llm_d_epp_request_predicted_ttft_seconds` and `llm_d_epp_request_predicted_tpot_seconds`. The [SLO-aware KEDA design](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/autoscaling/slo-aware-keda.md) uses [recording rules](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/workload-autoscaling/slo-aware/prometheus-rule.yaml) to compute a saturation signal every 15 s:

s_raw = max(P90 TTFT / S_ttft, P90 TPOT / S_tpot)

Each P90 prefers the predicted histogram and falls back to the measured one. s_raw is clamped to 2.0 (so a knee-region spike of tens of times the SLO cannot pin the average high) and then averaged over 45 s. The KEDA formula scales up when s > 0.55 and down when s < 0.40, holding steady in the hysteresis band between. The thresholds are low because the P90 of predicted latency sits at 0.2 to 0.45 of the SLO under healthy load and turns nearly vertical at the queueing knee; waiting for 1.0 is too late. Predictions beat measurements here because they lead: a measured latency exists only once the request finishes, while a prediction exists as soon as it arrives. The guide reports, on its benchmark workload, 95.8% combined SLO attainment at an average of 5.93 replicas, versus 100% for a static pool sized for peak at 8. KEDA and HPA are K8s-only; the Prometheus signal itself is platform-neutral. M12 goes through it in depth.

## 5. A small experiment

### 5.1 A toy model in a dozen lines

The code below simulates "queueing + prefill" latency on synthetic data and trains three models. Install `pip install xgboost lightgbm scikit-learn pandas` (on macOS XGBoost needs OpenMP: `brew install libomp`).

```python
import numpy as np, pandas as pd, xgboost as xgb, lightgbm as lgb
from sklearn.linear_model import BayesianRidge

rng = np.random.default_rng(0); n = 6000
X = pd.DataFrame({"kv_cache_percentage": rng.uniform(0, 1, n),
                  "input_token_length": rng.integers(50, 8000, n),
                  "num_request_waiting": rng.poisson(2, n),
                  "num_request_running": rng.integers(0, 32, n),
                  "prefix_cache_score": rng.choice([0, 0.3, 0.9], n)})
X["effective_input_tokens"] = (1 - X.prefix_cache_score) * X.input_token_length
y = (120 * X.num_request_waiting + 0.06 * X.effective_input_tokens * (1 + X.num_request_running / 16)
     + np.where(X.kv_cache_percentage > 0.9, 400, 0) + 20) * rng.lognormal(0, 0.15, n)   # "true" TTFT (ms)

tr, te = slice(0, 5000), slice(5000, n)
kw = dict(n_estimators=200, max_depth=6, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8)
models = {"xgboost-p90": xgb.XGBRegressor(objective="reg:quantileerror", quantile_alpha=0.9, tree_method="hist", **kw),
          "xgboost-mean": xgb.XGBRegressor(objective="reg:squarederror", tree_method="hist", **kw),
          "lightgbm-p90": lgb.LGBMRegressor(objective="quantile", alpha=0.9, verbosity=-1, **kw),
          "bayesian-ridge": BayesianRidge()}
for name, m in models.items():
    p = m.fit(X[tr], y[tr]).predict(X[te])
    print(f"{name:15s} MAPE={np.mean(abs(p - y[te]) / y[te]) * 100:5.1f}%  coverage={np.mean(y[te] <= p) * 100:5.1f}%")
```

Output on my machine:

```text
xgboost-p90     MAPE= 25.0%  coverage= 85.9%
xgboost-mean    MAPE= 13.7%  coverage= 53.2%
lightgbm-p90    MAPE= 24.8%  coverage= 85.4%
bayesian-ridge  MAPE= 29.9%  coverage= 55.0%
```

The mean-objective tree has the lowest error. The p90 models have higher MAPE but coverage close to 90%, which is exactly their job. XGBoost and LightGBM are nearly identical. The linear model clearly loses, because the data has a product term and a knee at 90% KV usage.

### 5.2 Run the real predictor locally

No GPU and no K8s needed. From the llm-d-latency-predictor repo root, after `make install`:

```bash
mkdir -p /tmp/lp/models /tmp/lp/local
# training server (retrain interval shortened to 5 s)
LATENCY_RETRAINING_INTERVAL_SEC=5 \
LATENCY_TTFT_MODEL_PATH=/tmp/lp/models/ttft.joblib LATENCY_TPOT_MODEL_PATH=/tmp/lp/models/tpot.joblib \
LATENCY_TTFT_SCALER_PATH=/tmp/lp/models/ttft_scaler.joblib LATENCY_TPOT_SCALER_PATH=/tmp/lp/models/tpot_scaler.joblib \
LATENCY_TTFT_GATED_MODEL_PATH=/tmp/lp/models/ttft_gated.joblib LATENCY_TPOT_GATED_MODEL_PATH=/tmp/lp/models/tpot_gated.joblib \
  uvicorn training.training_server:app --port 8000 &
# prediction server (/local_models is usually not writable outside a container, so use /tmp)
TRAINING_SERVER_URL=http://localhost:8000 MODEL_SYNC_INTERVAL_SEC=5 \
LOCAL_TTFT_MODEL_PATH=/tmp/lp/local/ttft.joblib LOCAL_TPOT_MODEL_PATH=/tmp/lp/local/tpot.joblib \
LOCAL_TTFT_SCALER_PATH=/tmp/lp/local/ttft_scaler.joblib LOCAL_TPOT_SCALER_PATH=/tmp/lp/local/tpot_scaler.joblib \
LOCAL_TTFT_GATED_MODEL_PATH=/tmp/lp/local/ttft_gated.joblib LOCAL_TPOT_GATED_MODEL_PATH=/tmp/lp/local/tpot_gated.joblib \
  uvicorn prediction.prediction_server:app --port 8001 &
```

Then play the EPP and feed 3000 samples built from the same formula:

```python
import random, requests
random.seed(0); entries = []
for _ in range(3000):
    kv, inp, wait, run = random.random(), random.randint(50, 8000), random.randint(0, 6), random.randint(0, 32)
    prefix = random.choice([0.0, 0.3, 0.9])
    ttft = (120 * wait + 0.06 * (1 - prefix) * inp * (1 + run / 16) + 20) * random.lognormvariate(0, 0.15)
    tpot = (15 + 0.8 * run + 20 * kv) * random.lognormvariate(0, 0.1)
    entries.append(dict(kv_cache_percentage=kv, input_token_length=inp, num_request_waiting=wait,
                        num_request_running=run, actual_ttft_ms=ttft, actual_tpot_ms=tpot,
                        num_tokens_generated=random.randint(1, 500), prefix_cache_score=prefix))
print(requests.post("http://localhost:8000/add_training_data_bulk", json={"entries": entries}).json())
```

Wait ten-odd seconds, check the status and make two predictions that differ only in prefix hit ratio:

```bash
curl -s localhost:8001/status
for s in 0.0 0.9; do curl -s -X POST localhost:8001/predict -H 'content-type: application/json' \
  -d "{\"kv_cache_percentage\":0.35,\"input_token_length\":6000,\"num_request_waiting\":1,\"num_request_running\":8,\"num_tokens_generated\":0,\"prefix_cache_score\":$s}"; echo; done
curl -s localhost:8000/metrics | grep ttft_importance
```

What I got (trimmed):

```text
{"is_ready":true,"model_type":"xgboost","objective_type":"quantile","quantile":0.9,...,"models_exist":{"ttft_model":true,"tpot_model":true,"ttft_gated":true,"tpot_gated":true},"ensemble_active":true}
{"ttft_ms":871.01,"tpot_ms":31.60,...}
{"ttft_ms":236.24,"tpot_ms":31.60,...}
ttft_importance{feature="num_request_waiting"} 0.176728
ttft_importance{feature="prefix_cache_score"} 0.171131
ttft_importance{feature="effective_input_tokens"} 0.150447
```

A few observations. `LATENCY_OBJECTIVE_TYPE` was not set locally, so the code default `quantile` applies. With enough samples, the queued and idle sub-models are active (`ensemble_active: true`). Same load, only the prefix hit differs, and the predicted TTFT p90 drops from 871 ms to 236 ms; this is the example in Figure 1 of [M07](/llm-d-series/m07-predicted-latency-routing/). The most important features are queue depth and the prefix-related columns, matching the formula used to generate the data.

## Summary

- Gradient boosting stacks hundreds of shallow trees, each correcting the previous error. It handles non-linearity and interactions over a few numeric features well, predicts fast and retrains fast on CPU.
- Switching to the pinball loss predicts quantiles such as the p90 directly; MAPE looks worse, so evaluate by coverage.
- llm-d uses XGBoost by default, LightGBM only when enabled explicitly, and scikit-learn's Bayesian Ridge as a fallback that the EPP can evaluate in-process. The code defaults to a quantile objective; the Helm chart sets mean.
- The training server keeps stratified buckets of samples and retrains every few seconds; prediction servers pull models periodically, validate them, and swap atomically without interrupting service.
- The same predictions feed scheduling scores and, through histogram metrics, act as a leading signal for SLO-aware autoscaling.

## Further reading

- [Latency Predictor architecture doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/router/latency-predictor.md)
- [SLO-aware KEDA control law](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/autoscaling/slo-aware-keda.md)
- [llm-d-latency-predictor repository](https://github.com/llm-d/llm-d-latency-predictor/tree/51e801acb515d2cd49342ce63da04ffd5cea0f7c)
- XGBoost docs: [Quantile Regression](https://xgboost.readthedocs.io/en/stable/python/examples/quantile_regression.html)
- LightGBM docs: [Features (leaf-wise growth)](https://lightgbm.readthedocs.io/en/stable/Features.html)
- Main-line articles in llm-d that build on this one: [M07 Predicted-latency routing](/llm-d-series/m07-predicted-latency-routing/)
{% endraw %}

{% include llm-d-series-nav.html %}
