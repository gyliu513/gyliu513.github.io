---
layout: post
title: 'llm-d Deep Dive: what happens to an inference request, in 29 articles'
date: 2026-12-06 11:10:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/introduction/
series: llm-d Deep Dive
series_id: intro
series_part: ''
zh_url: https://llm-d-series.vercel.app/
---

{% include llm-d-series-header.html %}

{% raw %}
A series of articles explaining [llm-d](https://github.com/llm-d): why it exists, how it is built, how each major component works, and how to run it in production. The whole series follows one question: **what happens to an inference request after it enters llm-d?**

The series has two tracks:

- **Main line (M01 to M16)**: each article starts from a concrete problem and introduces the component that solves it.
- **Topic deep dives (T00 to T12)**: the underlying technologies llm-d builds on, each explained on its own and then tied back to how llm-d uses it. Main-line articles only touch on these briefly and link here for the details.

![Series map](/images/llm-d-series/common/series-map.svg)

## The big picture

Every main-line article comes back to this diagram and says which part of it it covers. Circled labels are main-line article numbers.

![llm-d at a glance: the journey of one request](/images/llm-d-series/common/llm-d-overview.svg)

## Contents (in recommended reading order)

### Part 1 Background

| Code | Title | Type |
|---|---|---|
| T00 | [vLLM internals you need](/llm-d-series/t00-vllm-core/) | Must-read topic |
| M01 | [Why LLM serving is hard](/llm-d-series/m01-why-inference-is-hard/) | Main line |
| M02 | [What llm-d is](https://llm-d-series.vercel.app/en/01-background/M02-what-is-llm-d/) | Main line |

### Part 2 Architecture

| Code | Title | Type |
|---|---|---|
| T01 | [Gateway API and the Inference Extension](https://llm-d-series.vercel.app/en/02-architecture/T01-gateway-api-inference-extension/) | Must-read topic, Kubernetes only |
| T02 | [Envoy ext_proc](https://llm-d-series.vercel.app/en/02-architecture/T02-envoy-ext-proc/) | Must-read topic |
| M03 | [The journey of one request](https://llm-d-series.vercel.app/en/02-architecture/M03-request-journey/) | Main line |

### Part 3 Core Components

| Code | Title | Type |
|---|---|---|
| M04 | [Which pod gets the request: the Router and EPP](https://llm-d-series.vercel.app/en/03-components/M04-router-epp/) | Main line |
| M05 | [One endpoint, many models: the IPP](https://llm-d-series.vercel.app/en/03-components/M05-payload-processor/) | Main line |
| T03 | [Tokenizers, prefix hashing and ZMQ event streams](https://llm-d-series.vercel.app/en/03-components/T03-prefix-hash-and-kv-events/) | Topic |
| M06 | [KV-cache-aware routing](https://llm-d-series.vercel.app/en/03-components/M06-kv-aware-routing/) | Main line |
| T04 | [Online latency prediction with gradient-boosted trees](https://llm-d-series.vercel.app/en/03-components/T04-gbdt-latency-prediction/) | Topic |
| M07 | [Predicted-latency routing](https://llm-d-series.vercel.app/en/03-components/M07-predicted-latency-routing/) | Main line |
| T05 | [Queueing theory and feedback control](https://llm-d-series.vercel.app/en/03-components/T05-queueing-and-feedback-control/) | Must-read topic |
| M08 | [Who gets served under overload: flow control](https://llm-d-series.vercel.app/en/03-components/M08-flow-control/) | Main line |
| T06 | [NIXL, UCX and RDMA](https://llm-d-series.vercel.app/en/03-components/T06-nixl-ucx-rdma/) | Must-read topic |
| M09 | [Splitting prefill and decode](https://llm-d-series.vercel.app/en/03-components/M09-pd-disaggregation/) | Main line |
| T07 | [LMCache and KV offloading](https://llm-d-series.vercel.app/en/03-components/T07-lmcache-kv-offloading/) | Topic |
| M10 | [When the KV cache does not fit](https://llm-d-series.vercel.app/en/03-components/M10-tiered-kv-cache/) | Main line |
| T08 | [MoE, expert parallelism and DeepEP](https://llm-d-series.vercel.app/en/03-components/T08-moe-expert-parallelism/) | Must-read topic |
| T09 | [LeaderWorkerSet](https://llm-d-series.vercel.app/en/03-components/T09-leaderworkerset/) | Topic, Kubernetes only |
| M11 | [Wide EP: serving large MoE models](https://llm-d-series.vercel.app/en/03-components/M11-wide-ep/) | Main line |
| T10 | [KEDA](https://llm-d-series.vercel.app/en/03-components/T10-keda/) | Must-read topic, Kubernetes only |
| M12 | [Autoscaling on EPP signals with KEDA](https://llm-d-series.vercel.app/en/03-components/M12-autoscaling/) | Main line |
| M13 | [Requests that can wait: async and batch](https://llm-d-series.vercel.app/en/03-components/M13-async-and-batch/) | Main line |

### Part 4 In Practice

| Code | Title | Type |
|---|---|---|
| T11 | [Faster model loading and cold starts](https://llm-d-series.vercel.app/en/04-practice/T11-model-loading/) | Topic |
| M14 | [Well-lit paths in practice](https://llm-d-series.vercel.app/en/04-practice/M14-well-lit-paths/) | Main line |

### Part 5 Operations and Ecosystem

| Code | Title | Type |
|---|---|---|
| T12 | [Prometheus and OpenTelemetry](https://llm-d-series.vercel.app/en/05-operations/T12-prometheus-opentelemetry/) | Topic |
| M15 | [Observability](https://llm-d-series.vercel.app/en/05-operations/M15-observability/) | Main line |
| M16 | [Ecosystem tools and community](https://llm-d-series.vercel.app/en/05-operations/M16-ecosystem/) | Main line |

## How to read it

- **Just want the big picture**: read the six articles in Parts 1 and 2 (T00, M01, M02, T01, T02, M03).
- **Interested in one component**: jump to its main-line article. The "Prerequisites" line at the top tells you which topic to read first.
- **Getting ready to deploy**: read M03, then M14.

## Baseline and deployment model

- The series is written against the main branch of each llm-d repository as of 2026-11-21. All code links are pinned to specific commits. llm-d moves fast, so component boundaries and configuration may have changed by the time you read this. The upstream repositories are the source of truth.
- llm-d does not run only on Kubernetes. The articles separate the logical components from how they are realized on Kubernetes, and describe the non-Kubernetes equivalent.
{% endraw %}

{% include llm-d-series-nav.html %}
