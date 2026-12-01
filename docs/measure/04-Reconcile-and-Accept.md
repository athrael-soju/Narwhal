---
description: Reconcile client offers with the Narwhal router journal and record deployment acceptance.
---

# Reconciling and accepting

## Joining client offers to the router journal

`requests.jsonl` holds one terminal record per scheduled offer, identified by request sequence and `client_rid`.

A scheduling miss records `sent: false` and outcome `client_schedule_miss`. A sent offer records these at termination:

- its scheduled and actual starts
- the HTTP status
- the output count and input count
- time to first token (TTFT) and time per output token (TPOT)
- any error detail

A response is complete when:

- every output-bearing stream event carries identified token IDs
- the stream reaches a length finish and `[DONE]`
- the completed output length equals the requested output length
- final usage matches the observed token counts

`token_events` counts stream events that carry at least one token.

`batched_token_events` counts stream events that carry more than one token under the helper's `stream_interval: 1`.

Client TTFT and TPOT follow the [measurement contract](01-Profile.md#defining-the-measurement-contract). Latency percentiles use complete responses.

The join key is `client_rid`. The client sends it as the offer's `x-request-id` header, and the router journal stores it from `x-request-id`. For runner points, the [benchmark evidence collector](06-Benchmark-Evidence.md) runs this join.

Deployment attainment is `within_candidate_limits / offered` from the client `summary.json`. The numerator counts completed responses within the TTFT limit and, for outputs over one token, the TPOT limit. The denominator counts every scheduled scored offer, including unsent scheduling misses.

- A timeout or disconnect after partial output counts as a miss.
- Scoring excludes the warmup in `warmup.json`.

## Checking throughput denominators and client limits

Each `summary.json` throughput divides its count by the elapsed time through the final response drain. Request throughput counts completed requests, output token throughput counts output tokens, and SLO-qualified throughput counts SLO-qualified requests.

Before assigning a serving throughput ceiling, compare:

- deployment-client CPU time, peak memory, and scheduling lag
- workstation interface counters from `network-before.json` and `network-after.json`
- router and engine metrics
- admission queues and resident work in `state-before.json`, `state-after-warmup.json`, and `state-after.json`

## Preserving run integrity

Each trial writes to a new directory with mode `0700` and creates its files with mode `0600`.

The trial `manifest.json` records the Narwhal version, the Git description when the client runs from a checkout, the package's source digest and the helper SHA-256. The router journal `meta` row records the installed router package version, Git description, and source digest.

## Confirming KV transfer after load

Run the post-load KV ring on the router's host with the fleet file that `fleet-limits` wrote, as in the [initial capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial):

```bash
narwhal-check --fleet <fleet-limits fleet> --ring
```

`runs/deployment/fleet.json` is the fleet before `finalize-fleet` and `fleet-limits`. With it, the ring edges pass but the `profile` gate fails on every engine, and the command exits 1.

## Recording deployment acceptance

Record the highest tested offered rate that met the candidate client target, with:

- request shape
- SSH route
- preflight revision
- artifact paths
