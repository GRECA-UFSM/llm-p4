# Methodology

The decisions below are frozen for the campaign. Each one is enforced by code
and covered by a test, and several exist because an earlier campaign was
invalidated by getting them wrong. The rationale is recorded here so the
constraints are not re-litigated from memory.

## The policy and the oracle

```
mark    iff  avg_mbps > 8 Mbps  AND  dur_s > 15 s
allow   otherwise
```

Comparisons are strict. `avg_mbps == 8` and `dur_s == 15` both yield `allow`.
The policy is a property of the experiment, not of a model, and the same policy
text is given to every model under every strategy.

`reference_action(current_observation)` is the only oracle. It is computed from
the observation the model was actually shown, which means a wrong answer is
always attributable to that input and nothing else.

Never used as an oracle: the scenario phase, a mice/elephant regime label,
a majority vote over a window, a pre-computed expected action, or any field
named `policy_rule_mark`. Those are diagnostic metadata. Automated tests
inspect the final payloads of all six strategy/serialization combinations and
fail if any of them leaks the answer.

## `avg_mbps` is time-weighted, not an average of averages

```
avg_mbps = 8 * total_flow_bytes / flow_age
flow_age = current_timestamp - flow_first_seen
```

Not `mean(per_observation_mbps)`. The two coincide only while every window is
full. With partial windows they diverge: 54 Mbps for 5 s followed by 15 Mbps
for 10 s is

```
(54*5 + 15*10) / 15 = 28 Mbps
```

and not `(54 + 15)/2 = 34.5`. Since the policy thresholds `avg_mbps` at 8, the
difference changes decisions. The context builder reconstructs the series from
cumulative bytes rather than averaging the per-observation rates.

`mbps`, the instantaneous rate of one observation, uses the actual interval
since that flow's previous report, not a fixed 10 s. For the first observation
the interval is `report_timestamp - first_seen_timestamp`. Dividing by 10 s
unconditionally halved the reported rate of a burst that existed for only part
of a window.

## Temporal strategies

| Strategy | Observations |
|---|---|
| `SO` | 1 |
| `SW_N3` | up to 3, oldest to newest |
| `SW_N5` | up to 5, oldest to newest |

No padding: a flow with two observations under SW_N5 is shown two. The last
element of the window is always the current observation, the one the oracle
scores.

SO, SW_N3 and SW_N5 share the same prompt text, telemetry fields, action space,
validation procedure and enforcement path. **The observation count is the only
permitted difference.** If anything else varies, the comparison measures
something other than temporal context.

## Serializations

AF asks for the action first:

```
flow_id, action, confidence, justification
```

RF asks for the threshold checks before the action:

```
flow_id, check_mbps, check_dur, both_met, action, confidence, justification
```

Field order is part of the definition of AF and RF, so it is validated on the
serialized output and recorded as `field_order_valid`, with a
`field_order_compliance_rate` of its own. A field-order violation is never
silently folded into action correctness.

Decision models answer over `/v1/systemone` with a choice, its probabilities
and a confidence. They have no AF/RF, and their serialization is recorded as
`NA` rather than being invented.

## Decision opportunities

A decision opportunity exists **only when a flow has a new observation in the
current cycle**. When a flow ends, its last telemetry is not repeated, no new
decision is created for it and it is not re-sent in the prompt. A sliding window
may retain history for a flow while it is active, but never manufactures a
decision without a new report.

Every expected decision produces exactly one row in `decisions.jsonl`. This
holds under backend failure, timeout, empty response, invalid JSON, truncated
output, a missing flow, a schema violation and a missing System One answer. No
synthetic `flow_id = null` row is ever written, and no failure may disappear
from the denominator, because the canonical aggregator counts rows.

## Validity is per decision

A multi-flow response that is valid for flow A and omits flow B leaves A valid
and marks B as missing. The parser emits `decision_schema_valid` and
`decision_validation_errors` per decision; enforcement and effective
correctness read `decision_valid` for that flow, never a global response flag.

Response-level facts (`response_valid_json`, `response_schema_valid`) are
recorded separately, because they describe the response and not any one
decision.

## Structural validity versus experimental results

`run_valid` says only that the experiment executed correctly:

```
run_valid = reset_ok
            AND table_reset_ok
            AND all expected cycles collected
            AND windows_dropped == 0
            AND no enforcement-interface failure
            AND no backend connectivity failure
```

These are **results**, and never invalidate a run:

```
wrong action            invalid JSON          schema violation
missing decision        truncated output      deadline miss
HTTP 4xx / 5xx from the model
```

These are **structural**, and do invalidate it:

```
ConnectionError / connection refused
connect or request timeout with no usable response
Ollama endpoint unavailable
HTTP 404 because the requested model does not exist
BMv2 control, reset or enforcement failure
dropped telemetry window
```

The distinction is connectivity and availability, not the status code. If an
HTTP response was received at all, the request reached the server and the model
ran, so a 500 is a model-output failure: the lost decision opportunities stay in
the denominator as incorrect and the campaign continues. The body is never
interpreted to re-classify a status, there is no health check after a failure,
and there is no retry — retrying until the JSON parses would change the
reliability being measured.

## Truncation

`done_reason == "length"` sets `truncated_output = true` and increments
`truncated_cycles` exactly once, whether or not the JSON parsed and whether or
not a candidate action survived. Native Ollama metrics (`done_reason`,
`prompt_eval_count`, `eval_count` and the four durations) are captured before
any parsing is attempted, so they are preserved even when the output is
truncated mid-JSON.

Truncation is a model-output failure. The run stays valid; the decision
opportunity is recorded as an error.

## Deadline is a property of the cycle

```
deadline_miss      = cycle_latency_ms > 10000
deadline_miss_rate = cycles with a miss / total cycles
overload_regime    = deadline_miss_count > 0
```

A cycle carrying two flows that took 11 s is **one** deadline miss, not two.
Latency is aggregated per unique `cycle_id`; counting it per decision row would
duplicate the measurement.

A deadline miss does not invalidate the run. The late decision is still
suppressed before enforcement by the existing staleness check, so nothing
stale is installed. `stale`, `cycles_expired` and `deadline_miss` are three
distinct things and are not derived from each other.

This separation was adopted before the final campaign, as a correction to the
definition of validity, and applies uniformly to every model, strategy and run.
It exists because a run where the infrastructure behaved correctly and the model
was simply too slow is a measurement of the model, not a failed experiment.

## Candidate quality versus effective quality

Both are reported, because collapsing them hides the result that explains a
slow model:

```
candidate_correct = candidate_action == expected_action
                    (when a valid candidate action was produced)

effective_correct = decision_valid
                    AND timely (cycle latency <= 10 s)
                    AND candidate_action == expected_action
```

A semantically correct decision produced after 10 s is not an operational
success, because the controller discards it. It is still informative about the
model. Missing decisions, backend failures, invalid JSON and truncated outputs
all enter the operational denominator as errors.

## Scenario design

Six scenarios, three stable and three temporal:

| Scenario | Role |
|---|---|
| `A_elephant_only` | persistent high-rate regime |
| `B_mice_only` | persistent low-rate regime |
| `C_mixed` | concurrent heterogeneous flows |
| `D_burst_short` | short-flow transient robustness |
| `E_sequential` | regime transition followed by a stable regime |
| `F_alternating` | repeated-transition stress |

**D** is a 50 Mbps burst from 15 s to 23 s over a background mice flow. It
starts at 15 s rather than on a 10 s window boundary because a flow whose first
packet lands exactly on the boundary exports `dur_s = 0`, which the collector
discards; the burst would then end before the next window and never be observed.
The burst never satisfies the duration condition, so the oracle says `allow`
throughout. D measures whether a model respects the duration condition under a
short high-rate flow. It is **not** evidence that a sliding window recognizes a
transient from past observations: the burst flow usually has only one usable
observation, so SO, SW_N3 and SW_N5 see the same single entry for it. The main
temporal-benefit scenario is E.

**E** is one five-tuple that changes from mice to 15 Mbps at 30 s. Its phases
are defined by the oracle, not by timestamps: `mice` before the change,
`elephant_warmup` while the regime is elephant but
`reference_action(current_observation)` is still `allow`, and
`sustained_elephant` from the first observation where it turns to `mark`. The
oracle therefore decides when the warm-up ends, which is the only definition
consistent with a cumulative average crossing a threshold.

**F** alternates to 200 s and the primary flow stays alive in mice rate until
the end, so the cumulative average can fall again and no decision is ever made
from a finished flow's stale telemetry. Its elephant episodes are split into
warm-up and sustained by the same oracle-aware rule as E. F is a stress test:
it is not a scenario where a sliding window is expected to win. Each decision
records `traffic_regime` and `policy_action`, from which
`regime_policy_alignment` is derived — `aligned` for mice+allow and
elephant+mark, `conflict` for mice+mark and elephant+allow — and accuracy is
reported separately for the two. `traffic_regime` never replaces ground truth.

Flow roles are explicit metadata, not inferred: `burst` and `background` in D,
`primary` and `background` in F. The `burst_*` metrics are computed over the
burst flow alone, and F's phase and alignment analyses over the primary flow
alone, because a background mice flow with `allow` would otherwise inflate the
easy cases. A missing `flow_role` never defaults to `burst`.

## Repetitions

Three repetitions, with seeds 42, 43 and 44 fixed by repetition number and
identical across models and strategies.

The seeds reach Ollama inference only. The traffic generator is deterministic,
so the three repetitions are repeats of the **same** controlled workload under
different inference seeds. They are not three random traffic realizations and
must not be described as such.

## Warm-up

Before every measured run: model load, then one real inference that is
discarded entirely, then the stabilization window, then traffic. This applies
to both `/api/chat` and `/v1/systemone`. The warm-up inference appears in no
cycle, no decision, no latency or token metric and no derived CSV. Its purpose
is to keep cold model loading out of the first measured cycle.

## Aggregation

Per-scenario results are reported for D, E and F separately. The primary
aggregate is the macro-average, equally weighted:

```
macro_accuracy = (accuracy_D + accuracy_E + accuracy_F) / 3
```

The micro-average, `sum(correct) / sum(decisions)`, is kept as a secondary
operational metric. F produces more decisions than D or E, and a
decision-weighted aggregate would let the stress test dominate the conclusion
about temporal context.

## Provenance

`code_config_hash` is a deterministic hash over the controller sources, the
`noms` core, the runner, the analysis pipeline, `scenarios.json`,
`operator_policy.json`, the P4 program and the experimental parameters
(`num_ctx`, `num_predict`, telemetry period, aggregation window, policy
thresholds). The project is not necessarily a Git repository, so a null commit
must not weaken the fingerprint.

`environment_fingerprint` combines that hash with the GPU, the Ollama version
and the model digests. The same hash and fingerprint are written to
`environment.json`, `PREFLIGHT_OK.json` and every row of
`campaign_manifest.csv`. If any component changes, the preflight is invalid and
the campaign runner refuses to start, because runs from different environments
cannot be aggregated together.

Every cycle writes the exact request and response bytes and their SHA-256,
before any parsing, for both backends. Raw logging is never conditional on the
parse having succeeded.
