---
layout: post
title: 'llm-d Deep Dive: what happens to an inference request'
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

## Baseline and deployment model

- The series is written against the main branch of each llm-d repository as of 2026-11-21. All code links are pinned to specific commits. llm-d moves fast, so component boundaries and configuration may have changed by the time you read this. The upstream repositories are the source of truth.
- llm-d does not run only on Kubernetes. The articles separate the logical components from how they are realized on Kubernetes, and describe the non-Kubernetes equivalent.
{% endraw %}

{% include llm-d-series-nav.html %}
