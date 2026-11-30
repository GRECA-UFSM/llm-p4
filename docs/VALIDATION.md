# Validation record

What is checked before a campaign is allowed to run, and the measurements that
set the frozen parameters. The reasoning behind the methodology itself is in
[METHODOLOGY.md](METHODOLOGY.md).

## Offline suites

Run them all with `./run.sh --self-test`. No testbed, no GPU and no Ollama is
required; the HTTP transport is mocked where a backend is involved.

| Suite | Covers |
|---|---|
| `tests/test_noms_core.py` | policy boundary cases, strict comparisons, parsing, counts-based aggregation, p95 by linear interpolation |
| `tests/test_noms_corrections.py` | oracle identity across strategies, leakage over the final serialized payload, context construction, SO vs SW field sets |
| `tests/test_spec_v2.py` | time-weighted `avg_mbps`, partial-window `mbps`, per-decision validity, flow roles, oracle-aware E/F phases, cycle-level deadline, manifest expansion, canonical denominator |
| `tests/test_http500.py` | the failure taxonomy end to end: mocked `requests.post` through the real client, backend, controller error path, run validity and the campaign fail-fast decision |
| `tests/audit.py` | cross-cutting source invariants, including that every command documented in `README.md`, `docs/*.md` and the shell scripts uses flags the tools actually accept |

The leakage check covers SO/SW_N3/SW_N5 × AF/RF and asserts that none of

```
policy_rule_mark  expected_action   ground_truth    should_mark
policy_met        oracle            is_elephant     phase_expected
current_above_thr dur_above_thr     above_thr_window
window_sustained  scenario          phase           strategy_label
```

appears in the serialized telemetry sent to the model.

## Hardware gate

`smoke_test.sh` is the gate between the offline suites and a campaign. It
checks register reset with readback, table clear, the `mark -> allow`
round-trip through a captured BMv2 handle, one complete generative run, the
System One preflight, and Tev1 and Nimble on `D_burst_short` with SW_N5 —
multi-flow, so two questions share one request. It verifies the resulting
fields rather than the exit code alone: `run_valid`, `systemone_schema_valid`,
`usage_input_tokens` under the model's limit, `p_allow`, `p_mark` and
`systemone_confidence`.

On success it writes `PREFLIGHT_OK.json` bound to the environment fingerprint.
A changed Ollama version, model digest, GPU, code or configuration invalidates
it and the campaign runner refuses to start.

## Request sizes, measured

Measured directly against a live server with two simultaneous flows, the worst
case of the campaign. Earlier estimates in this project were wrong twice —
tokens first estimated as bytes/4, off by 3.5×, then one model's token counts
applied to the other's context limit — so these are measurements, not
extrapolations.

**tev1:4b — context 2 050 tokens, the binding model**

| Strategy | bytes | input_tokens | tok/byte | share of context | headroom |
|---|---|---|---|---|---|
| SO | 1 496 | 628 | 0.42 | 30.6% | 1 422 |
| SW_N3 | 1 745 | 958 | 0.55 | 46.7% | 1 092 |
| SW_N5 | 1 989 | **1 278** | 0.64 | **62.3%** | **772** |

**nimble:9b — context 8 192 tokens**

| Strategy | bytes | input_tokens | tok/byte | share of context | headroom |
|---|---|---|---|---|---|
| SO | 1 498 | 1 090 | 0.73 | 13.3% | 7 102 |
| SW_N3 | 1 747 | 1 428 | 0.82 | 17.4% | 6 764 |
| SW_N5 | 1 991 | **1 756** | 0.88 | 21.4% | 6 436 |

Tokens grow faster than bytes because the API re-counts the shared state for
every question scored separately, so the count scales with the number of flows
and not only with the window length. Tev1 is more token-efficient than Nimble
on the same payload, so despite its much smaller context the worst case sits at
62.3% of it, with 772 tokens of headroom. A third simultaneous flow would be
the risk, and none of the six scenarios has one. The backend aborts the run
rather than truncating if `usage.input_tokens` ever exceeds the limit.

The same payload is sent to both decision models. Neither gets a shortened or
model-specific variant.

## Output budget

`num_predict = 2048`. The value is set by measurement, not by preference: a
previous campaign ran at 256 and stopped with `JSONDecodeError` on a response
cut mid-JSON. Re-sending that prompt with a large budget across seeds 42/43/44
gave complete responses (`done_reason = stop`) needing

| Model | output tokens |
|---|---|
| `ministral-3:3b` | 282 |
| `qwen3.5:4b` | 267 |
| `qwen3.5:2b` | 252 |
| `granite4:3b` | 197–198 |

RF emits threshold checks and a justification per flow, so the output grows
with the number of concurrent flows, and `C_mixed` has two. 2 048 is well
clear of the largest measurement.

`output_tokens` is 0 for every System One response: their cost is dominated by
input evaluation, the opposite of the chat backend, where RF is slower
precisely because it emits more fields.

## Throughput: stable within a session, variable between sessions

Twelve identical requests to `qwen3.5:4b`, straight at Ollama:

```
tok/s   mean 14.9    sd 0.4    cv 2.9%   spread 1.10x
wall    mean 4953ms  sd 325    cv 6.6%   spread 1.30x
```

Within a session the machine is stable, so the latency figure does measure the
models. Across sessions the same configuration has given 34.7, 14.9 and
11.7 tok/s — a threefold range. This is why the whole campaign runs in one
uninterrupted session: splitting it would place different throughput regimes on
different strategies and corrupt the latency comparison.

Prompt evaluation drops from 1 279 ms on the first request to about 208 ms
afterwards, because Ollama caches the prompt prefix. The campaign reuses one
system prompt per configuration, so this is paid once rather than per cycle.

## Notes from bringing the environment up

- Both decision models initially failed with HTTP 400,
  `"downloaded in a format that is no longer supported"`. They had been pulled
  under a pre-release Ollama. Re-pulling fixed it, and the digests actually used
  are recorded in `environment.json`.
- `/v1/systemone` is not served before Ollama 0.35, so the preflight gates on
  that version. The published campaign ran on 0.40.15.
- When Ollama runs on a different machine from the controller, the controller's
  host cannot see the GPU. `controller/capture_host_env.ps1` records the
  inference host separately and `environment.py` prefers that record, so the
  provenance names the machine that actually served the inference.

## The published campaign

`results/noms2027_final_v5.5/` was collected on 2026-11-15 with
`code_config_hash = 3b6dea3d1e5cb8e4…` and
`environment_fingerprint = abb3998ac3c67508`, on Ollama 0.40.15 with an
RTX 5070 Ti (driver 610.88). It expanded to 360 runs and produced 6 210
decision opportunities, with every manifest row stamped with that same hash.
