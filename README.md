# LLM-P4 — From P4 Telemetry to LLM-Based Network Control

Artifact for the paper *"From P4 Telemetry to LLM-Based Network Control: The
Role of Temporal Context"*, submitted to IEEE/IFIP NOMS 2027.

A BMv2 switch running a P4 program exports per-flow telemetry every 10 s. An
external controller turns each report into a structured prompt, asks a locally
served language model which action to apply to every active flow, validates the
answer and only then installs the rule back into the switch. The closed loop is
real: the model's decision becomes a DSCP marking table entry.

The experimental variable is **how much recent history the model is shown**,
while everything else — policy, prompt text, telemetry fields, oracle,
validation and enforcement — is held identical. The question the campaign
answers is under which traffic conditions explicit recent context improves,
preserves or degrades control decisions when the current telemetry state
already carries accumulated temporal information.

```
                     +----------------------------+
                     |  Controller (this repo)     |
                     |  collector -> prompt ->     |
                     |  model -> validate ->       |
                     |  enforce                    |
                     +----+-------------------+----+
       mirrored telemetry |                   | Thrift :9090
       (clone I2E, s1-eth3)                   | table_add / table_delete
                          |                   v
   h1 ------------------- +--- [ s1: BMv2 simple_switch_grpc ] --- h2
   traffic source                   main_static_llm.p4                sink
                                    static INT + DSCP marking
                                           |
                                           h3
                                    (unused in A-F)

                     Inference endpoint (Ollama >= 0.35)
                       /api/chat        generative models
                       /v1/systemone    decision models
```

## The policy

Frozen for the whole campaign, and never shown to the model as an answer:

```
mark    iff  avg_mbps > 8 Mbps  AND  dur_s > 15 s
allow   otherwise
```

Comparisons are strict, so a value equal to a threshold does not satisfy the
condition: `avg_mbps == 8` and `dur_s == 15` both yield `allow`.

`avg_mbps` is cumulative over the life of the flow, weighted by real elapsed
time — `8 * total_flow_bytes / flow_age`, not the arithmetic mean of the
per-observation rates. The two differ once windows are partial: 54 Mbps for 5 s
followed by 15 Mbps for 10 s is 28 Mbps, not 34.5.

Ground truth is computed only from the observation the model was shown. Scenario
phase labels, mice/elephant regime labels and traffic timelines are diagnostic
metadata and are never used as an oracle.

## Temporal strategies

| Strategy | Observations exposed |
|---|---|
| `SO` | 1 — the current observation only |
| `SW_N3` | up to 3, oldest to newest |
| `SW_N5` | up to 5, oldest to newest |

No padding. The last observation of the window is always the current one, the
same one the oracle scores.

## Models

Four generative models, answering in JSON over `/api/chat`, each with two output
serializations — AF (`action` first) and RF (the threshold checks before the
action):

```
qwen3.5:2b   qwen3.5:4b   ministral-3:3b   granite4:3b
```

Two purpose-built decision models, answering over `/v1/systemone` with a choice,
its probabilities and a confidence. They have no AF/RF, so their serialization
is recorded as `NA`:

```
tev1:4b   nimble:9b
```

Inference parameters are frozen at `num_ctx=4096`, `num_predict=2048`,
`temperature=0`, `keep_alive=10m`. The two Qwen 3.5 models run with
`think: false`: with reasoning enabled they spend the generation budget thinking
and return empty content. The setting lives in `controller/noms/registry.py` and
is recorded in every run's `manifest.json`.

## Installation

Testbed prerequisites, which this repository does not vendor:

- [p4lang/behavioral-model](https://github.com/p4lang/behavioral-model) with
  `simple_switch_grpc` and `simple_switch_CLI`
- [p4lang/p4c](https://github.com/p4lang/p4c)
- Mininet
- [Ollama](https://ollama.com) **0.35 or newer** — the decision models do not
  exist before that version

Python dependencies:

```bash
pip3 install -r requirements.txt
```

On a BMv2 development VM, where Mininet is installed from source and the
interpreter is externally managed, `setup_deps.sh` does the same job with the
pins that image needs. It expects Mininet's source at `/home/p4/src/mininet`;
adjust that path for your image.

Pull the models on the inference host:

```bash
ollama pull qwen3.5:2b && ollama pull qwen3.5:4b
ollama pull ministral-3:3b && ollama pull granite4:3b
ollama pull tev1:4b && ollama pull nimble:9b
```

Check the code without any testbed:

```bash
./run.sh --self-test
```

Five suites must report zero failures, ending in `AUDIT: 0 failures, 0 warnings`.

## Reproduce the paper evaluation

The campaign is 360 runs and takes many hours. `docs/RUNNING.md` is the full
operational procedure; this is the short path.

```bash
# terminal 1 — inference endpoint, leave open
source controller/ollama_benchmark_env.sh && OLLAMA_KEEP_ALIVE=10m ollama serve

# terminal 2 — topology, leave open
cd src && sudo make run

# terminal 3
export OLLAMA_URL=http://localhost:11434
python3 controller/environment.py --ollama-url $OLLAMA_URL --out /tmp/env.json
python3 controller/screening.py --ollama-url $OLLAMA_URL \
    --models qwen3.5:2b qwen3.5:4b ministral-3:3b granite4:3b
CAMPAIGN_ID=noms2027_final OLLAMA_URL=$OLLAMA_URL ./smoke_test.sh
python3 controller/campaign_runner.py --profile paper_all \
    --campaign-id noms2027_final --ollama-url $OLLAMA_URL --require-preflight
```

The smoke must end in `SMOKE PASSED` and write
`results/noms2027_final/PREFLIGHT_OK.json`; without that stamp
`--require-preflight` refuses to start. The campaign stops at the first
structurally invalid run, on purpose.

Then the analysis, from the raw ledgers to the figures:

| Paper result | Command | Output |
|---|---|---|
| canonical table, all derived CSVs | `python3 controller/analysis.py` | `analysis/*.csv` |
| overall SO accuracy, context gain, temporal scope, latency | `python3 figures/temporal_figures.py --in-dir analysis --out figures/out` | `overall-so-accuracy`, `temporal-context-gain`, `f3-temporal-scope`, `latency` |
| per-scenario and phase panels, alignment/conflict | `python3 figures/temporal_panels.py --in-dir analysis --out figures/out` | `temporal-analysis`, `f3-alignment-conflict` |
| SO vs SW_N3, SW_N3 vs SW_N5, accuracy/latency | `python3 figures/figures.py --src campaign_agg.csv --out figures/out` | `stateonly-sw3`, `sw3-sw5`, `accuracy-latency` |
| testbed and architecture diagrams | `python3 figures/testbed.py` and `python3 figures/architecture.py` | `figures/diagrams/` |

`docs/ANALYSIS.md` explains what each derived CSV contains and which claim it
supports.

### Expected outcomes

A complete campaign expands to exactly 360 runs with no duplicate `run_id`:

| Split | Counts |
|---|---|
| Scenario | A, B, C = 30 each; D, E, F = 90 each |
| Strategy | SO = 180; SW_N3 = 90; SW_N5 = 90 |
| Serialization | AF = 144; RF = 144; NA = 72 |
| Repetition | 120 each, seeds 42 / 43 / 44 |
| Backend | `ollama_chat` = 288; `systemone` = 72 |

Confirm the expansion without running anything:

```bash
python3 controller/campaign_runner.py --profile paper_all \
    --campaign-id check --dry-run
```

`figures.py` prints the empty cells it found at the end. On a complete campaign
that list must be empty; anything in it means runs were lost.

## Running a single experiment by hand

`run.sh` forwards every flag to `controller/run_experiment.py`, so any option
that runner accepts works here too. `--strategy S1` is AF and `--strategy S2` is
RF.

```bash
./run.sh --context SO                                  # State-Only
./run.sh --context SW --window-size 3                  # SW_N3
./run.sh --context SW --window-size 5                  # SW_N5
./run.sh --check                                       # testbed prerequisites
./run.sh --help                                        # every parameter
```

A fully specified single run, the form the campaign runner uses:

```bash
sudo python3 controller/run_experiment.py \
  --scenarios-file controller/scenarios.json \
  --scenario C_mixed --model ministral-3:3b \
  --ollama-url http://localhost:11434 \
  --context SO --window-size 3 --strategy S2 \
  --num-cycles 9 --timeout 140 \
  --num-ctx 4096 --num-predict 2048 --seed 42 \
  --run-id demo__ministral-3_3b__SO__RF__C_mixed__r01 \
  --campaign-id demo --repetition 1 \
  --operator-policy-file controller/operator_policy.json \
  --results-base results/demo
```

The runner attaches to a topology that is already up; it does not start Mininet.

## The six scenarios

| Scenario | Traffic | What it isolates |
|---|---|---|
| `A_elephant_only` | 15 Mbps for 100 s | stable high-rate regime; false negatives, cycles to the first correct mark |
| `B_mice_only` | 0.5 Mbps for 100 s | stable low-rate regime; false positives |
| `C_mixed` | 15 Mbps and 0.5 Mbps concurrently | different decisions in the same cycle; joint-cycle accuracy |
| `D_burst_short` | background mice plus a ~50 Mbps burst from 15 s to 23 s | short-flow transient robustness: the burst never satisfies the duration condition |
| `E_sequential` | one five-tuple, mice until 30 s then 15 Mbps | regime transition followed by a stable regime; the main temporal-benefit scenario |
| `F_alternating` | repeated mice/elephant changes to 200 s | stress test where recent traffic and the cumulative-policy state can disagree |

A/B/C run State-Only only, with all six models. D/E/F run all three strategies.

The burst in D deliberately starts at 15 s rather than on a 10 s window
boundary: a flow whose first packet lands exactly on the boundary exports
`dur_s = 0`, which the collector discards, and the burst would end before the
next window and never be observed at all.

In E and F the warm-up and sustained phases are defined by the oracle, not by
fixed timestamps. An elephant episode is in warm-up while
`reference_action(current_observation) == allow`, and becomes sustained from the
first observation where it turns to `mark`.

## Repository structure

```
llm-p4/
├── run.sh                       single parameterised entry point
├── smoke_test.sh                hardware smoke and preflight gate
├── setup_deps.sh                dependency install for a BMv2 VM image
├── requirements.txt
├── controller/
│   ├── llm_controller.py        the control loop: collector, prompts,
│   │                            parsing, enforcement, ledgers
│   ├── run_experiment.py        one run: traffic, controller, teardown
│   ├── campaign_runner.py       manifest expansion, provenance, fail-fast
│   ├── analysis.py              canonical pipeline -> derived CSVs
│   ├── environment.py           GPU, Ollama, model digests, config hashes
│   ├── screening.py             feasibility screening (Sec. IV-A)
│   ├── traffic_gen.py           UDP generator with a fixed source port
│   ├── scenarios.json           the six scenario definitions
│   ├── operator_policy.json     the operator policy text
│   └── noms/                    testbed-free core
│       ├── policy.py            the single reference policy and oracle
│       ├── context.py           SO / SW_N3 / SW_N5 context builder
│       ├── parsing.py           strict parsing, per-decision validation
│       ├── backends.py          /api/chat and /v1/systemone backends
│       ├── registry.py          models, profiles, seeds, the 360-run matrix
│       └── aggregate.py         counts-based aggregation
├── src/                         P4 program, topologies, mirror sessions
├── utils/                       P4Runtime and Mininet helpers (p4lang)
├── testing/                     telemetry headers and traffic fixtures
├── tests/                       offline suites, run by ./run.sh --self-test
├── figures/                     figure and diagram scripts
├── examples/                    frozen request/response payloads per strategy
├── docs/
│   ├── RUNNING.md               full operational procedure
│   ├── METHODOLOGY.md           frozen decisions and their rationale
│   ├── ANALYSIS.md              the canonical pipeline and every CSV
│   └── VALIDATION.md            pre-campaign validation record
└── results/noms2027_final_v5.5/ the published campaign
```

## How the loop works

**Telemetry.** `main_static_llm.p4` keeps per-flow byte and packet counters and
a global 10 s window. The first packet of a flow after a window expires triggers
an export, cloned I2E on mirror session 500 to port 3, which the controller
reads on `s1-eth3`. With 100 s of traffic this produces reports at roughly
10, 20, …, 90 s, so a scenario yields 9 cycles — 19 for the 200 s `F_alternating`.

**Decision opportunities.** A decision opportunity exists only when a flow has a
new observation in the current cycle. A finished flow is not re-sent and its
last telemetry is never reused. Every expected decision produces exactly one row
in `decisions.jsonl`, including when the backend fails, the response is empty,
the JSON is invalid, the output is truncated or a flow is missing from an
otherwise valid response.

**Validity is per decision, not per response.** A multi-flow answer that is
correct for flow A and omits flow B leaves A valid and marks B
`missing_decision`. Enforcement and effective correctness read the per-decision
flag, never a global response flag.

**Structural validity versus experimental results.** `run_valid` says only that
the experiment executed correctly: dataplane reset verified, DSCP table cleared,
all expected cycles collected, no dropped telemetry window, no enforcement-
interface error and no connectivity failure. A wrong action, invalid JSON, a
schema violation, a missing decision, a truncated output, an HTTP error from the
model and a deadline miss are **results**, not run failures, and never abort the
campaign. Only a loss of connectivity, a missing model (HTTP 404) or a
BMv2/control failure is structural.

**Deadline is a property of the cycle.** `deadline_miss` is
`cycle_latency_ms > 10000`, counted once per cycle however many flows it
carried. It does not invalidate a run; it is recorded as `deadline_miss_count`,
`deadline_miss_rate` and `overload_regime`. A late decision is still suppressed
before enforcement by the staleness check. Quality is reported twice:
`candidate_correct` for what the model produced, and `effective_correct` for a
decision that was valid, timely and right.

**Provenance.** Every cycle writes the exact request and response bytes to
`raw/`, with SHA-256 of each. `environment.json` records the GPU, driver, Ollama
version, every model digest and a `code_config_hash` over the source files,
scenario definitions, operator policy, P4 program and experimental parameters.
`PREFLIGHT_OK.json` binds a smoke to that fingerprint, and the campaign refuses
to start if anything changed.

## Published results

`results/noms2027_final_v5.5/` is the campaign the paper reports: 360 runs,
6 210 decision opportunities, collected on 2026-11-15.

```
environment.json          fingerprint abb3998ac3c67508
                          code_config_hash 3b6dea3d1e5cb8e4…
                          Ollama 0.40.15, RTX 5070 Ti (driver 610.88)
campaign_manifest.csv     the 360 rows, each stamped with that hash
analysis/                 canonical_analysis.csv and the 12 derived CSVs
figures/                  the rendered figures and their input CSVs
```

The per-run ledgers (`cycles.jsonl`, `decisions.jsonl`, `ledger.jsonl` and the
raw per-cycle dumps) are several gigabytes and are not tracked here.

## Limitations

- Single switch, single bottleneck. The P4 program marks DSCP; it does not
  rate-limit or reroute, so the loop is observed as a marking decision and not
  as a throughput outcome.
- BMv2 is a software switch. Absolute latencies are dominated by inference, and
  forwarding performance is not a result of this work.
- The three repetitions share one deterministic workload and differ only in the
  inference seed. They are repeats under different decoding seeds, not three
  random traffic realizations.
- Inference throughput varies between Ollama sessions by a factor of about
  three on the same configuration, which is why the whole campaign is run in a
  single session.
- Six models at one point in time, served by one runtime on one GPU. Nothing
  here generalizes to larger hosted models.

## Citation

The paper is under submission; this entry will be updated on acceptance.

```bibtex
@misc{llmp4_2027,
  title  = {From P4 Telemetry to LLM-Based Network Control:
            The Role of Temporal Context},
  note   = {Submitted to IEEE/IFIP NOMS 2027},
  year   = {2027}
}
```

## Acknowledgements

The P4Runtime and Mininet helpers under `utils/`, and the `Makefile` targets
they depend on, come from the [p4lang
tutorials](https://github.com/p4lang/tutorials). The telemetry design follows
DINT (Brum et al., NetSoft 2023).
