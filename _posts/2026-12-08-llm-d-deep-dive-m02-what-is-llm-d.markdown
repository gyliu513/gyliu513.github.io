---
layout: post
title: 'llm-d Deep Dive M02: What llm-d is'
date: 2026-12-08 18:15:00 -0500
categories:
- llm-d-series
tags:
- llm-d
- llm-d-deep-dive
- llm-inference
permalink: /llm-d-series/m02-what-is-llm-d/
series: llm-d Deep Dive
series_id: M02
series_part: Part 1 Background
description: llm-d is a distributed inference orchestration layer that sits between the model servers and the gateway; this article pins down where it sits in the stack, how it divides work with vLLM, the Gateway API Inference Extension, Dynamo and AIBrix, and how its repositories are organized.
---

{% include llm-d-series-header.html %}

{% raw %}
> Read first: [M01 Why LLM serving is hard](/llm-d-series/m01-why-inference-is-hard/)
>
> In one sentence: llm-d is a distributed inference orchestration layer that sits between the model servers and the gateway; this article pins down where it sits in the stack, how it divides work with vLLM, the Gateway API Inference Extension, Dynamo and AIBrix, and how its repositories are organized.

## The problem: we already have vLLM, so why llm-d?

Picture a platform team that already serves Qwen3-32B with vLLM: 8 replicas, 2 GPUs each, behind a plain round-robin load balancer. Once real traffic arrives they hit the problems from [M01](/llm-d-series/m01-why-inference-is-hard/). Turns of the same multi-turn conversation land on different replicas, so the prefix cache almost never hits. A long prompt's prefill stalls the decode steps of everything else on that replica, so TTFT (Time To First Token) and TPOT (Time Per Output Token) both jitter. At peak there is no notion of priority, so interactive requests queue behind offline batch work. Autoscaling can only look at GPU utilization, which says almost nothing useful about LLM serving.

None of these problems live inside a single vLLM instance. vLLM's job is to keep one instance's GPUs busy: continuous batching, PagedAttention, tensor parallelism. The problems above are about making a fleet of instances behave like one service. That is the layer llm-d was written for. Its [README](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/README.md) cites production numbers such as roughly 3x output throughput and 2x better TTFT from prefix-cache-aware routing versus round robin, for Llama 3.1 70B on 4 AMD MI300X GPUs. Those figures come from partner blogs and their exact conditions matter, but the direction is clear: on the same GPUs, getting scheduling right is worth multiples.

The first questions people ask about llm-d are predictable. How does it relate to vLLM? Is it the same thing as the Kubernetes Gateway API Inference Extension? Don't NVIDIA Dynamo and AIBrix already do this? Does it only run on Kubernetes? This article answers each in turn.

## The idea: which layer is llm-d?

### Positioning in one picture

![Where llm-d sits in the inference stack](/images/llm-d-series/m02-what-is-llm-d/stack-layers.svg)

Read Figure 1 from the bottom. Accelerators and networks at the base. Above them the runtime, which can be Kubernetes, or Docker, systemd, Slurm or Ray. Then the model servers: vLLM by default, with SGLang and TensorRT-LLM also supported. Gateway and applications at the top. llm-d's own code is concentrated in the middle layer:

- **llm-d Router**: the intelligent entry point. Its core is the EPP (Endpoint Picker), which plugs into a proxy such as Envoy through ext_proc (External Processing) and picks a backend pod for every request. Flow control, the P/D (prefill/decode) disaggregation sidecar and the E/P/D coordinator also live in this repository.
- **IPP** (Inference Payload Processor): reads the request body and decides which model and which pool should serve it.
- **KV cache management**: a global prefix index (now part of llm-d-router) and tiered offload connectors (in llm-d-kv-cache).
- **Latency prediction**: online-trained models that predict TTFT and TPOT for each candidate pod.
- **Scaling signals**: the EPP exports queue depth, saturation and similar metrics, which KEDA (Kubernetes Event-driven Autoscaling) reads to drive replica counts.
- **Async and batch**: llm-d-async pulls requests from message queues; llm-d-batch-gateway serves an OpenAI-compatible Batch API.

Note the difference between the two brackets on the right. The code llm-d writes lives only in the middle layer, but the well-lit path recipes it publishes span everything from the gateway down to the runtime: which proxy, which vLLM flags, how pods are orchestrated, all as a tested combination. That is what [PROJECT.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/PROJECT.md) means by a "well-lit path": not another inference engine, but existing good components assembled in a validated way.

In terms of the series [master overview diagram](/images/llm-d-series/common/llm-d-overview.svg), this article covers the boundary of the whole picture: which boxes are llm-d code (EPP, IPP, latency predictor, KV index, scaling signals, offline entry points) and which are upstream dependencies (gateway proxy, vLLM pods, KEDA). The later main-line articles take the boxes one at a time, following the M labels on the diagram.

### Origin, participants and CNCF status

The llm-d GitHub repository was created at the end of April 2025 and the project went public in May 2025. Its [founding proposal](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/proposals/llm-d.md) states the goal plainly: give anyone a well-lit path to serve LLMs at scale, with the fastest time to value and competitive cost per unit across most accelerators, while working deeply with vLLM to land new distributed inference protocols quickly.

According to the README, llm-d was founded by Red Hat, Google Cloud, IBM Research, CoreWeave and NVIDIA, with support from AMD, Cisco, Hugging Face, Intel, Lambda, Mistral AI, UC Berkeley and the University of Chicago. Current project leadership is listed in [MAINTAINERS.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/MAINTAINERS.md): one lead each from Google, IBM and Red Hat. PROJECT.md records that the three initial maintainers represented inference optimization research, the router, and vLLM. That mix says a lot about the project: it is where research results, the Kubernetes gateway ecosystem and the model server meet.

In March 2026 llm-d became a CNCF (Cloud Native Computing Foundation) Sandbox project. The [llm-d/.project](https://github.com/llm-d/.project) repository, which CNCF automation uses to maintain project metadata, has a `maturity_log` entry in `project.yaml` with `phase: "sandbox"` dated 2026-03-12; CNCF's announcement went out on March 24. Sandbox is the first of CNCF's three maturity levels (Sandbox, Incubating, Graduated): the foundation hosts the project, but it has not yet gone through incubation-level due diligence. The `llm-d-CNCF` repository in the llm-d org tracks the work toward moving up. As of 2026-11-21 the sandbox entry is the only one in `maturity_log`. On the release side, v1.0 shipped in October 2026, graduating the configuration API to a stable v1 and adding multi-tenant quality of service, zero-downtime upgrades and agent-aware serving.

### Seven design principles

The seven principles in PROJECT.md explain most of llm-d's design trade-offs, and later articles come back to them again and again:

1. **Keep it simple**: users get running quickly along a few well-lit paths. llm-d does not aim to make everything configurable; it ships opinionated defaults.
2. **Composition is preferred to configurability**: components connect at API boundaries. EPP to proxy is ext_proc, EPP to model server is Prometheus metrics and KV events, autoscaling to EPP is metrics. Each piece can be swapped on its own.
3. **We move fast**: experimental code is welcome as long as it is opt-in and isolated when off. This is the reason the llm-d-incubation org exists.
4. **We respect our upstreams**: vLLM and the Kubernetes Inference Gateway are where changes start, with no forks. The founding proposal's non-goals also rule out forking upstream or carrying unmerged patches.
5. **We are shipping to production**: core code carries a high review, test and reliability bar.
6. **vLLM-first but not vLLM-only**: the architecture stays modular, and the project collaborates with others. SGLang is now part of the validation matrix.
7. **Hyrum's Law is real**: no regressions in published APIs and no breaking changes, only new APIs.

Principles 2 and 4 together explain why llm-d's router is an attached EPP rather than a home-grown HTTP proxy: the proxying is left to mature implementations like Envoy, and llm-d owns just one decision, which pod gets the request. Principle 3 explains why the code is split across two GitHub organizations.

## Division of labor with neighboring projects

![How llm-d relates to neighboring projects](/images/llm-d-series/m02-what-is-llm-d/ecosystem-relations.svg)

Solid lines in Figure 2 are code and API dependencies; the dashed box holds alternatives with overlapping scope. The table below aims to be fair. Each description comes from the project's own README or from the Alternatives section of llm-d's founding proposal.

| Project | What it is | Relationship to llm-d |
|---|---|---|
| [vLLM](https://github.com/vllm-project/vllm) | Single-instance inference engine, a PyTorch Foundation hosted project | llm-d's default backend. llm-d's needs go upstream first; [llm-d-api-extensions](https://github.com/llm-d/llm-d-api-extensions/blob/ef39afc0b28024347a420c513427ea1d706076b2/README.md) adds endpoints through vLLM's endpoint plugin mechanism (`vllm.endpoint_plugins`) without touching vLLM core |
| [Gateway API Inference Extension](https://github.com/kubernetes-sigs/gateway-api-inference-extension) (GAIE) | A Kubernetes SIG subproject that defines the `InferencePool` API and the Endpoint Picker Protocol | The closest relationship. The full EPP implementation and the `InferenceObjective` and `InferenceModelRewrite` APIs moved from GAIE into [llm-d-router](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/README.md); body-based routing (BBR) moved into llm-d-inference-payload-processor. GAIE keeps `InferencePool`, the protocol, a lightweight EPP and the conformance tests |
| [NVIDIA Dynamo](https://github.com/ai-dynamo/dynamo) | A datacenter-scale inference framework in Rust and Python with its own Frontend, Router, Planner and multi-tier KV cache | The largest overlap: P/D disaggregation, KV-aware routing, autoscaling. Dynamo's native path has its own Frontend process accept HTTP; it also ships an EPP plugin for GAIE gateways |
| [AIBrix](https://github.com/vllm-project/aibrix) | A Kubernetes inference control plane in the vllm-project org, originally from ByteDance | Overlaps on routing, LoRA, autoscaling and KV offloading. AIBrix is a platform made of its own CRDs and gateway plugins |

Some detail on each:

**GAIE: from "upstream plus extensions" to "API upstream, implementation in llm-d".** llm-d's scheduler originally sat on top of GAIE's EPP framework with llm-d plugins added. The two projects later agreed, in GAIE issue #2430, to move the EPP code wholesale into llm-d-router, and GAIE's README now says those packages accept no new code and will be archived. llm-d-router's `go.mod` still depends on `sigs.k8s.io/gateway-api-inference-extension v1.6.2` for API types such as `InferencePool`. So when you see "Inference Gateway" or "EPP" today on Kubernetes, the API belongs to GAIE and the implementation belongs to llm-d. Any gateway that implements `InferencePool` (Envoy Gateway, Istio, kgateway, agentgateway, GKE Gateway) can plug in llm-d's EPP. [T01](/llm-d-series/t01-gateway-api-inference-extension/) covers these APIs in depth.

**Dynamo: large overlap, different trade-offs.** The founding proposal's Alternatives section lists the differences as llm-d sees them: llm-d decides whether to disaggregate P/D inside the scheduler for precise control of placement and the latency/throughput trade-off; it uses RPC between prefill and decode rather than an async queue, for stronger cancellation semantics; and it keeps a clear operational boundary between in-memory prefix cache tiers and local or remote storage tiers. Architecturally, llm-d's data plane is a standard L7 proxy plus ext_proc, while Dynamo's native data plane is its own Frontend and Router. There is also common ground: NVIDIA is one of llm-d's founders, and NIXL, the KV transfer library llm-d uses for P/D disaggregation, comes from the Dynamo project. Performance comparisons shift with every release, so this article draws no conclusion there.

**AIBrix: platform versus components.** The founding proposal says llm-d prefers to adapt serving to the user's existing infrastructure rather than provide an opinionated serving platform, and prioritizes standardizing upstream APIs in the Kubernetes gateway ecosystem. AIBrix's README calls it a "Kubernetes control plane", and installing it brings in Envoy Gateway, KubeRay and a set of AIBrix CRDs. The target users overlap; the choice mostly comes down to whether you want a batteries-included platform or scheduling capabilities that plug into the gateway and orchestration you already run.

The founding proposal also compares KServe: KServe is a broad platform for many models and many teams, and llm-d's large-model optimizations are exposed to KServe users through KServe's `LLMInferenceService` CRD. That is a layering relationship, not competition.

## What a well-lit path is

![The three pillars of well-lit paths and the maturity ladder](/images/llm-d-series/m02-what-is-llm-d/well-lit-paths.svg)

"Well-lit path" is the most frequent phrase in llm-d's docs. [GUIDES-POLICY.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/GUIDES-POLICY.md) separates two ideas. A well-lit path is the concept: an opinionated way of running an inference pattern that the project has chosen and validated on specific infrastructure. A guide is the artifact that makes it executable: a directory under `guides/` with docs, kustomize manifests and a machine-readable `guide.yaml`. The test is strict: "If the answer is a parameter, it is a knob, not a guide." A different model name or one changed flag never justifies a new guide.

[docs/well-lit-paths](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/docs/well-lit-paths) organizes them into three pillars:

- **Foundations**: one capability each, such as optimized-baseline (the usual starting point), precise prefix-cache routing, tiered prefix cache, P/D disaggregation and wide EP (wide expert parallelism).
- **Models**: a fully tuned recipe for one model on one accelerator, such as DeepSeek-V4 on GB200 or GLM-5.2 on H200, composing several foundations and backed by benchmark results.
- **Operations**: fleet operations that apply to any deployment, such as autoscaling, flow control, multi-model routing, batch serving and rollouts.

Every guide claims a maturity tier from 0 to 5, and the ladder is strict and cumulative. Tier 2 means kustomize installs cleanly and passes the CI dry run; Tier 3 adds a nightly end-to-end test; Tier 4 needs a load run with reviewed numbers; Tier 5 needs a published blog post showing a win over the baseline. A tier holds only for the declared reference environment; for other accelerators, check the badge matrix. M14 walks through one in practice.

## Implementation: how the repositories are organized

### Core, ecosystem and incubation

![The llm-d repository map](/images/llm-d-series/m02-what-is-llm-d/repo-map.svg)

PROJECT.md splits the code into two GitHub organizations. `llm-d` holds code on a well-lit path to production; it follows the API change and deprecation process, and major changes need a proposal. `llm-d-incubation` holds experimental components with a low bar: experimentation is encouraged, each repo just needs a README explaining its purpose, and components move to `llm-d` when they graduate.

[COMPONENTS.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/COMPONENTS.md) further splits components in the `llm-d` org into two roles, using a single test: is it on the inference request path?

- **Core**: a well-lit path cannot serve requests without it, or it runs inline in the request or data path so that a failure degrades live inference. Core needs more than one active maintainer (ideally from more than one organization), ships on the llm-d release train with semantic versioning, and has a security policy and a high review bar.
- **Ecosystem**: maintained by the project but not needed to serve a request, for example design-time and deploy-time tools, benchmarking and simulators. A single maintainer is acceptable because it is off the hot path.

Graduation is not automatic. The maintainers open a pull request naming the role they want and showing how they meet the criteria; project maintainers decide by lazy consensus (accepted if nobody objects within a bounded window) with an explicit sign-off. The roster is reviewed regularly, and a component that stops meeting its bar can move to ecosystem or be archived.

One warning: the roster table at the bottom of COMPONENTS.md is out of date. Compared with `gh repo list` on 2026-11-21:

- `llm-d-routing-sidecar` in the roster is archived; the P/D sidecar is now `cmd/pd-sidecar` in llm-d-router.
- `llm-d-workload-variant-autoscaler` in the roster corresponds to today's `llm-d-autoscaling` repo, which holds KEDA manifest blueprints and an evaluation test bed. WVA (Workload Variant Autoscaler) itself is deprecated and lives only on that repo's release-0.9 branch.
- The KV indexer libraries in `llm-d-kv-cache` have moved to llm-d-router; what remains there is mainly the offload connectors and related code.
- `llm-d-planner`, `llm-d-inference-cost`, `hermes` and `llm-d-semantic-classifier`, listed as ecosystem in the roster, all still live in the `llm-d-incubation` org.
- `llm-d-inference-payload-processor`, `llm-d-api-extensions` and `llm-d-pd-utils` are in the `llm-d` org but missing from the roster. COMPONENTS.md says every graduated repo gets a `core` or `ecosystem` topic; none of these repos carries either topic yet.

So Figure 3 is this article's own classification using the "on the request path" test, with `*` marking repos the roster does not list. It leaves out archived repos and infrastructure repos such as `.project`, `llm-d.github.io`, `llm-d-infra`, the Go and Python templates, `llm-d-CNCF` and `llm-d-ci`. The incubation org also has an unarchived `coordinator` repo whose README says it has been merged into llm-d-router; it is not shown either. The twenty-odd incubation repos are grouped by purpose into four boxes, and M16 looks at several of them. Again: nothing in incubation comes with a stability promise.

### Deployment forms: Kubernetes and beyond

![Same logical components, two realizations](/images/llm-d-series/m02-what-is-llm-d/deployment-forms.svg)

Both the README and PROJECT.md describe llm-d as Kubernetes-native, and the reference deployments do run on Kubernetes: model servers are managed by Deployments or LWS (LeaderWorkerSet), and the EPP discovers endpoints through an `InferencePool`. But that is one realization. The [No-Kubernetes deployment doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md) lists common environments without a Kubernetes control plane: HPC (high-performance computing) schedulers like Slurm or LSF, Ray stacks running workers as actors, bare-metal inference farms, and a workstation with a couple of GPUs. The [non-kubernetes-mode proposal](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/proposals/non-kubernetes-mode.md) adds reinforcement learning training and benchmark platforms.

The middle column of Figure 4 is the logical components; the two sides are the two realizations. The only real difference is who discovers endpoints and who manages processes:

- **Endpoint discovery**: on Kubernetes the EPP watches pods matching the `InferencePool` selector. Without Kubernetes the EPP uses the [file-discovery plugin](https://github.com/llm-d/llm-d-router/blob/c01ba3994606ac4f0d312386f4b95a3992f81c66/pkg/epp/framework/plugins/datalayer/discovery/file/plugin.go) to read `endpoints.yaml` from disk; with `watchFile: true`, an atomic rename hot-reloads it.
- **Ingress proxy**: on Kubernetes, a Gateway API Gateway plus HTTPRoute, or the Envoy that standalone mode brings along. Without Kubernetes, a static `envoy.yaml` whose ext_proc points at `127.0.0.1:9002` and whose `ORIGINAL_DST` cluster forwards on the `x-gateway-destination-endpoint` header.
- **Process management and scaling**: on Kubernetes, controllers and KEDA. Without Kubernetes, Docker, systemd, Slurm and friends; your scheduler decides replica counts and you update `endpoints.yaml`.

EPP plugin configuration, scorer weights, the ext_proc protocol and vLLM flags are identical on both sides; the doc says "routing behaviour is identical". A few pieces are not available without Kubernetes: flow control driven by `InferenceObjective`, `InferenceModelRewrite` model-name rewriting, and `PodMonitor`-based Prometheus discovery. These depend on Kubernetes CRDs or operators, and later articles mark them with a `K8s` tag. P/D disaggregation works outside Kubernetes too: set `llm-d.ai/role: prefill` or `decode` in each endpoint's `labels`.

## Try it: one request path with no GPU and no Kubernetes

These steps come from [guides/no-kubernetes-deployment](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment), with vLLM swapped for [llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim/blob/887934bf10fe567d31bb0ba62e2544ba291bf879/README.md), which mimics vLLM's OpenAI API and a subset of its Prometheus metrics without a GPU. You need a Linux host with Docker (`--network host` behaves differently in Docker Desktop on macOS). The author has not run this exact sequence end to end; if something differs, the guide is authoritative.

```bash
git clone https://github.com/llm-d/llm-d.git && cd llm-d
git checkout 234d1c785fef0af582a1e0412ada6c8154b15899
source guides/env.sh      # provides ROUTER_EPP_IMAGE, ROUTER_EPP_VERSION
export ENVOY_IMAGE=docker.io/envoyproxy/envoy:distroless-v1.33.2

# 1. Stage the configs (same as the guide)
sudo mkdir -p /etc/epp /etc/envoy
sudo cp guides/no-kubernetes-deployment/router/epp/config.yaml    /etc/epp/config.yaml
sudo cp guides/no-kubernetes-deployment/router/envoy/envoy.yaml   /etc/envoy/envoy.yaml

# 2. Two simulator replicas instead of vLLM
for i in 0 1; do
  docker run -d --name sim-$i --network host \
    ghcr.io/llm-d/llm-d-inference-sim:v0.9.0 \
    --model Qwen/Qwen3-32B --port 800$i --mode random
done

# 3. endpoints.yaml lists both replicas (addresses must be literal IPv4)
sudo tee /etc/epp/endpoints.yaml >/dev/null <<'EOF'
endpoints:
  - name: sim-0
    address: 127.0.0.1
    port: "8000"
    labels:
      model: Qwen/Qwen3-32B
  - name: sim-1
    address: 127.0.0.1
    port: "8001"
    labels:
      model: Qwen/Qwen3-32B
EOF

# 4. EPP: in file-discovery mode --pool-name is just a label on metrics and logs
docker run -d --name epp --network host -v /etc/epp:/etc/epp:ro \
  "${ROUTER_EPP_IMAGE}:${ROUTER_EPP_VERSION}" \
  --config-file=/etc/epp/config.yaml \
  --pool-name=file-discovery --pool-namespace=default \
  --grpc-port=9002 --grpc-health-port=9003 --metrics-port=9090 \
  --secure-serving=false --health-checking=true --v=2

# 5. Envoy, listening on 8081
docker run -d --name envoy --network host \
  -v /etc/envoy/envoy.yaml:/etc/envoy/envoy.yaml:ro \
  "${ENVOY_IMAGE}" -c /etc/envoy/envoy.yaml

# 6. Verify: Envoy -> EPP -> one of the simulators
curl -s http://127.0.0.1:8081/v1/completions -H 'Content-Type: application/json' \
  -d '{"model":"Qwen/Qwen3-32B","prompt":"How are you today?"}'
curl -s http://127.0.0.1:9090/metrics | head
```

The `config.yaml` enables the optimized-baseline scorer mix: `prefix-cache-scorer` (weight 3), `queue-scorer`, `kv-cache-utilization-scorer` and `no-hit-lru-scorer` (weight 2 each), plus `file-discovery` and `metrics-data-source`. Send the same prompt several times and watch the two simulators' logs to see whether a repeated prefix tends to land on the same replica. Clean up with `docker rm -f envoy epp sim-0 sim-1`.

The point of the exercise is narrow: the logical components in the middle column of Figure 4 hold up without Kubernetes. Drop the same EPP config into Kubernetes and the only change is swapping `file-discovery` back to `InferencePool`.

## Limitations and where things are heading

- **Kubernetes is still the first-class target.** Features usually land and get validated on Kubernetes first. The non-Kubernetes path currently has one guide with plain YAML only, no Helm or kustomize, and gaps such as flow control. The non-kubernetes-mode proposal aims for parity, but it is not there yet.
- **The COMPONENTS.md roster lags reality.** To judge a repo's status, look at which GitHub org it is in, whether it is archived, and whether its README carries a migration notice, not just the roster.
- **Code is moving.** The EPP moved from GAIE into llm-d-router, the KV indexer from llm-d-kv-cache into llm-d-router, and the P/D sidecar and coordinator from standalone repos into llm-d-router. When an older blog or doc names a repo, check that the code is still there.
- **The neighbors move fast too.** Dynamo, AIBrix and llm-d are all iterating quickly and also cooperate (Dynamo ships a GAIE EPP plugin; NIXL is shared). The comparison above reflects each project's README as of 2026-11-21.

## Summary

- llm-d is the distributed inference orchestration layer above the model servers and below the gateway. Its own code is the Router (EPP), IPP, KV management, latency prediction, scaling signals, and async and batch.
- It was founded by Red Hat, Google Cloud, IBM Research, CoreWeave and NVIDIA, joined the CNCF Sandbox in March 2026, and released v1.0 in October 2026.
- The two principles that matter most are "composition over configurability" and "respect our upstreams": llm-d writes no proxy and forks no vLLM; it adds intelligence at API boundaries.
- With GAIE the split is "API upstream, EPP implementation in llm-d". Dynamo and AIBrix are alternatives with overlapping scope and different trade-offs.
- Code lives in two orgs, `llm-d` and `llm-d-incubation`; within `llm-d`, components are core or ecosystem depending on whether they are on the request path. The COMPONENTS.md roster is stale.
- Kubernetes and non-Kubernetes deployments share the same logical components; only endpoint discovery and process management differ.

## Further reading

- [llm-d README](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/README.md), [PROJECT.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/PROJECT.md), [COMPONENTS.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/COMPONENTS.md)
- [Founding proposal proposals/llm-d.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/proposals/llm-d.md), especially the Alternatives section
- [Architecture overview docs/architecture/README.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/architecture/README.md)
- [GUIDES-POLICY.md](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/guides/GUIDES-POLICY.md): the full definition of well-lit paths and tiers
- [No-Kubernetes deployment doc](https://github.com/llm-d/llm-d/blob/234d1c785fef0af582a1e0412ada6c8154b15899/docs/infrastructure/no-kubernetes-deployment.md) and [guide](https://github.com/llm-d/llm-d/tree/234d1c785fef0af582a1e0412ada6c8154b15899/guides/no-kubernetes-deployment)
- [llm-d/.project](https://github.com/llm-d/.project): CNCF project metadata
- [Gateway API Inference Extension](https://github.com/kubernetes-sigs/gateway-api-inference-extension), [NVIDIA Dynamo](https://github.com/ai-dynamo/dynamo), [AIBrix](https://github.com/vllm-project/aibrix)
{% endraw %}

{% include llm-d-series-nav.html %}
