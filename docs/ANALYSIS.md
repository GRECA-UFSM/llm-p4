# Analysis pipeline

Every table and every figure comes from one source, so no two outputs can
disagree on a denominator or on what counts as a failure:

```
results/<campaign>/<run>/decisions.jsonl + cycles.jsonl
                      |
                      v
         controller/analysis.py
                      |
                      v
          analysis/canonical_analysis.csv
                      |
          +-----------+-----------+
          |           |           |
      derived      figures      tables
       CSVs
```

```bash
python3 controller/analysis.py results/noms2027_final --out-dir analysis
```

It prints how many decision opportunities and cycles it read and how many runs
it excluded as structurally invalid. Structurally invalid runs are excluded by
default; `--include-invalid` keeps them, which is for debugging and not for the
paper.

Run it once. Everything below is read from its output, never from the raw
ledgers again.

## `canonical_analysis.csv`

One row per decision opportunity — 6 210 rows for a complete 360-run campaign —
with 39 columns. This is the denominator for everything: a decision that failed
is a row like any other, so a failure cannot vanish from a rate by being
filtered out upstream.

| Group | Columns |
|---|---|
| identity | `run_id`, `cycle_id`, `decision_id`, `flow_id` |
| experimental factors | `model`, `backend`, `strategy`, `serialization`, `repetition` |
| scenario context | `scenario`, `phase`, `traffic_regime`, `flow_role` |
| the input the model saw | `current_mbps`, `current_avg_mbps`, `current_dur_s`, `context_observation_count` |
| the answer | `expected_action`, `candidate_action` |
| response-level validity | `response_valid_json`, `response_schema_valid` |
| decision-level validity | `decision_schema_valid`, `decision_valid`, `field_order_valid`, `missing_decision`, `truncated_output`, `backend_error` |
| correctness | `candidate_correct`, `timely`, `effective_correct`, `fp_mark`, `fn` |
| decision models | `systemone_choice`, `p_allow`, `p_mark`, `systemone_confidence` |
| cycle properties | `cycle_latency_ms`, `cycle_deadline_miss`, `systemone_schema_valid_cycle` |

The three cycle columns are repeated on every decision row of that cycle for
convenience. They must be aggregated by unique `cycle_id`, never summed over
rows: a cycle with two flows is one latency measurement and one possible
deadline miss.

## Derived CSVs

| File | Rows | What it answers |
|---|---|---|
| `stable_baseline.csv` | 30 | Section V-A. A, B and C per model and serialization: accuracy, FP and FN rates; for A the cycle and time of the first correct mark and the accuracy after activation, computed **per run** and then aggregated over the three repetitions as mean/std/min/max; for C the elephant, mice and joint-cycle accuracies |
| `temporal_by_scenario.csv` | 90 | D, E and F kept separate, per model, serialization, strategy and repetition, with candidate and effective accuracy, FP, FN, deadline-miss rate and cycle latency |
| `temporal_macro.csv` | 30 | the primary aggregate: macro-average over D/E/F with equal weight per scenario, the micro-average beside it as a secondary metric, and each scenario's own accuracy |
| `paired_deltas.csv` | 30 | SO vs SW_N3 vs SW_N5 paired within model, serialization, scenario and repetition: `delta_N3_SO`, `delta_N5_SO`, `delta_N5_N3`, plus E's warm-up deltas and F's aligned/conflict deltas |
| `D_burst_analysis.csv` | 30 | burst FP rate, whether any erroneous mark occurred, the longest run of consecutive erroneous marks — all over the **burst flow only** — with the background flow's metrics named separately |
| `E_phase_analysis.csv` | 90 | `mice`, `elephant_warmup` and `sustained_elephant` per strategy, with premature-mark rate and activation delay in cycles and seconds |
| `F_phase_analysis.csv` | 240 | the eight oracle-aware phases of F, **primary flow only** |
| `F_alignment_analysis.csv` | 60 | `aligned` vs `conflict` accuracy, **primary flow only** |
| `latency_analysis.csv` | 120 | cycle-level latency per model, serialization, strategy and scenario: mean, median, std, p95, p99 and deadline-miss rate |
| `decision_models_analysis.csv` | 24 | Tev1 and Nimble: candidate and effective accuracy, median and p95 latency, deadline-miss rate, System One schema validity and confidence. `valid_json_rate` and `schema_valid_rate` are `NA` here by design |
| `generative_output_quality.csv` | 8 | the four generative models under AF and RF: valid-JSON rate, schema-valid rate, field-order compliance and truncation rate |
| `figure_input.csv` | 120 | the flat table `figures.py` consumes |

Two metrics that are easy to confuse and are kept apart on purpose:
`systemone_schema_valid_rate` is computed from the cycle-level
`systemone_schema_valid` recorded by the backend, while
`decision_schema_valid_rate` is computed from the per-decision flag. They
measure different things and are never derived from each other.

## Figures

```bash
mkdir -p figures/out
python3 figures/temporal_figures.py --in-dir analysis --out figures/out
python3 figures/temporal_panels.py  --in-dir analysis --out figures/out
```

| Script | Outputs | Reads |
|---|---|---|
| `temporal_figures.py` | `overall-so-accuracy`, `temporal-context-gain`, `f3-temporal-scope`, `latency` | the derived CSVs, general to specific |
| `temporal_panels.py` | `temporal-analysis` (per-scenario, macro, E phases, F phases), `f3-alignment-conflict` (AF, RF, decision models) | the derived CSVs |
| `figures.py` | `stateonly-sw3`, `sw3-sw5`, `accuracy-latency` | `campaign_agg.csv` |

Each writes a PDF, a PNG at 400 dpi and the CSV of the exact values plotted, so
a number in a figure can be traced without re-reading the campaign.

`figures.py` takes the aggregate CSV rather than the canonical directory:

```bash
python3 controller/compute_sw_metrics.py --batch results/noms2027_final \
    --agg-csv campaign_agg.csv --raw-csv campaign_raw.csv
python3 figures/figures.py --src campaign_agg.csv --out figures/out
```

It lists the empty cells it found at the end. On a complete campaign that list
must be empty.

The `f3-alignment-conflict` panel plots the change in candidate accuracy
relative to SO when recent traffic and the cumulative-policy oracle agree
(x-axis) against when they conflict (y-axis). It is the figure that shows
whether explicit history helps, hurts, or acts as a competing decision signal.

The testbed and architecture diagrams are drawn, not plotted, and do not read
the campaign at all:

```bash
python3 figures/testbed.py
python3 figures/architecture.py
```

Both write beside themselves, into `figures/`. Every value printed in the
testbed diagram is taken from the implementation — the topology JSON, the
scenario definitions, the mirror session, the collector interface, the Thrift
port and the endpoint default — and the script's docstring records where each
one comes from. The editable source of the composed paper figure is
`figures/diagrams/NOMS2027-LLM-P4.pptx`.

## Tables

```bash
python3 controller/paper_tables.py results/noms2027_final --out-dir tables
```

`--decision-only` restricts it to Tev1 and Nimble. It reads the same canonical
source, so its denominators match the figures by construction.

## Latency decomposition

```bash
python3 controller/latency_report.py results/noms2027_final/<run_id>/
```

Breaks a cycle into context build, model load, prompt evaluation, generation,
parsing and enforcement, using the timings Ollama itself reports alongside the
wall time the controller measured. Useful for explaining why RF costs more than
AF and how much of the cycle is actually generation.
