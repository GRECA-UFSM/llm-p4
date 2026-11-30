# Running the campaign

Full operational procedure for the 360-run campaign of *"From P4 Telemetry to
LLM-Based Network Control: The Role of Temporal Context"*.

This document assumes the code has already been validated elsewhere. The work
here is to **execute and collect**, not to debug. For what the experiment
measures and why each decision is frozen, see
[METHODOLOGY.md](METHODOLOGY.md).

---

## 1. Preparation

### 1.1 Code

```bash
cd llm-p4
chmod +x run.sh smoke_test.sh
./run.sh --self-test
```

Five suites must report zero failures, ending in
`AUDIT: 0 failures, 0 warnings`. This confirms only that the code arrived
intact; it tests nothing about the testbed.

### 1.2 Inference endpoint

Ollama must be **0.35 or newer** — the decision models do not exist before that
version. On the inference host:

```bash
ollama --version
ollama list
```

All six models must appear. If any is missing:

```bash
ollama pull qwen3.5:2b && ollama pull qwen3.5:4b
ollama pull ministral-3:3b && ollama pull granite4:3b
ollama pull tev1:4b && ollama pull nimble:9b
```

Start the server with the experiment's configuration and **leave this terminal
open**:

```bash
cd llm-p4
source controller/ollama_benchmark_env.sh
export OLLAMA_KEEP_ALIVE=10m
ollama serve
```

If the Ollama desktop application is running, close it first: it holds port
11434 and listens on loopback only.

### 1.3 Topology

In a second terminal, **left open for the whole campaign**:

```bash
cd llm-p4/src && sudo make run
```

This opens the Mininet CLI. If it closes, the campaign stops.

### 1.4 Endpoint address

```bash
export OLLAMA_URL=http://localhost:11434
```

Use `http://10.0.2.2:11434` when Mininet runs in a NAT'd VirtualBox VM and
Ollama runs on the host. In that case Ollama must have been started with
`OLLAMA_HOST=0.0.0.0:11434`, otherwise it accepts local connections only.

---

## 2. Validation before executing

### 2.1 Provenance

When Ollama runs on Windows and the controller in a VM, the VM cannot see the
GPU. Register the host first, from a PowerShell in the `llm-p4` folder. This
writes `host_env.json`, which must sit at the root of the project the VM uses.
Repeat it whenever the GPU, driver, CPU or RAM changes, and redo the smoke:

```powershell
powershell -ExecutionPolicy Bypass -File controller\capture_host_env.ps1
```

Then, in the VM:

```bash
python3 controller/environment.py --ollama-url $OLLAMA_URL --out /tmp/env.json
```

**Check that the GPU, driver and CUDA fields are populated.** This goes into
Section IV-A of the paper and cannot be reconstructed afterwards. If they come
back null, `nvidia-smi` is not reachable and that must be resolved first.

Check the model digests too: they are the exact identity of what was executed,
and tags can be republished under the same name.

### 2.2 Screening (Section IV-A)

```bash
python3 controller/screening.py --ollama-url $OLLAMA_URL \
    --models qwen3.5:2b qwen3.5:4b ministral-3:3b granite4:3b
```

Ten requests per model with the real State-Only prompt. Reports valid-JSON rate,
schema-valid rate, warm latency and its dispersion.

This is a **feasibility filter, not a ranking**. A model that cannot reliably
produce valid JSON does not enter the campaign. A model with low accuracy
**enters normally** — that is a result, not an exclusion criterion. The script
reports `action_agreement` only for completeness; using it to choose models
would be selecting after seeing the outcome.

Decision models are not screened here; their availability is checked by the
System One preflight inside the smoke.

### 2.3 Smoke

```bash
CAMPAIGN_ID=noms2027_final OLLAMA_URL=$OLLAMA_URL ./smoke_test.sh
```

It checks, in order: the offline suites; rule installation and removal on BMv2;
one complete generative run; dataplane reset and absence of enforcement errors;
the System One preflight; and Tev1 and Nimble on `D_burst_short` with SW_N5,
verifying probabilities, confidence and input tokens.

It must end in **`SMOKE PASSED`** and write
`results/noms2027_final/PREFLIGHT_OK.json`. Without that stamp the campaign
refuses to start. On failure the last line lists which steps failed.

Two things worth reading in the smoke output even when it passes:
`windows_dropped`, which must be 0, and `snap_age` in the controller log, which
should be near zero. A non-zero `snap_age` means the controller is processing
backlogged telemetry, and a dropped window invalidates a run.

---

## 3. Execution

### 3.1 Check the matrix

```bash
python3 controller/campaign_runner.py --profile paper_all \
    --campaign-id noms2027_final --ollama-url $OLLAMA_URL --dry-run
```

Must print 360 runs, 288 on the `ollama_chat` backend and 72 on `systemone`,
with no duplicate `run_id`. `--dry-run` executes nothing.

### 3.2 Run

This takes many hours. Use `tmux`, otherwise the campaign dies with the SSH
session:

```bash
tmux new -s noms
python3 controller/campaign_runner.py --profile paper_all \
    --campaign-id noms2027_final --ollama-url $OLLAMA_URL --require-preflight
```

`Ctrl+B` then `D` detaches; `tmux attach -t noms` returns.

The campaign **stops at the first structurally invalid run**, deliberately: a
structural failure would repeat across the remaining runs. After resolving it:

```bash
python3 controller/campaign_runner.py --profile paper_all \
    --campaign-id noms2027_final --ollama-url $OLLAMA_URL \
    --require-preflight --resume
```

`--resume` skips only runs that finished **and** were valid. An invalid run is
archived with a timestamp and redone from scratch, never appended to.

### 3.3 One session only

Inference throughput varies substantially between Ollama sessions — a factor of
about three was measured on the same configuration. Because the latency figure
reports mean latency per strategy, splitting the campaign across sessions would
place different performance regimes on different strategies.

**Run it all at once.** If you must interrupt, prefer resuming without
restarting `ollama serve`.

---

## 4. Collection

The canonical pipeline reads the raw ledgers and produces every table and
figure input, so no two outputs can disagree on a denominator:

```bash
python3 controller/analysis.py results/noms2027_final --out-dir analysis

mkdir -p figures/out
python3 figures/temporal_figures.py --in-dir analysis --out figures/out
python3 figures/temporal_panels.py --in-dir analysis --out figures/out
```

The figures that take the aggregate CSV instead of the canonical directory:

```bash
python3 controller/compute_sw_metrics.py --batch results/noms2027_final \
    --agg-csv campaign_agg.csv --raw-csv campaign_raw.csv
python3 figures/figures.py --src campaign_agg.csv --out figures/out
```

Latency decomposition for one run or a set of runs:

```bash
python3 controller/latency_report.py results/noms2027_final/*/ | tail -40
```

### What to watch

`analysis.py` prints how many decision opportunities and cycles it read and how
many runs it excluded as structurally invalid. On a complete campaign the
exclusion count is 0; anything more than a handful must be investigated before
the numbers are used.

`figures.py` lists the **empty cells** at the end. On a complete campaign that
list must be empty; entries mean runs were lost.

### What to take back

```
analysis/                          every derived CSV
figures/out/                       the rendered figures and their input CSVs
campaign_manifest.csv
results/noms2027_final/environment.json
results/noms2027_final/PREFLIGHT_OK.json
```

Keep the full `results/` on the machine that produced it. It is large because of
the per-cycle raw dumps, and it is what makes any number in the paper auditable.

---

## 5. What not to do

These constraints exist because an earlier campaign was invalidated by
violating them.

**Do not adjust anything after seeing results.** The prompt, policy,
thresholds, scenarios, repetition count and model set are frozen from the smoke
onward. A bad result is still a result.

**Do not give the policy's answer to the model.** The model receives observed
telemetry only. Any field stating the correct action — `policy_rule_mark`,
`expected_action`, `ground_truth`, a phase label — invalidates the experiment.
Automated tests check this on the final payloads; do not disable them.

**Do not change the prompt for one strategy only.** SO, SW_N3 and SW_N5 use the
same text. The only permitted difference is how many observations the list
contains.

**Do not drop models for low accuracy.** Screening filters on technical
feasibility, not performance.

**Do not mix environments.** Runs from different machines, Ollama versions or
model digests cannot be aggregated together. `environment_fingerprint` exists to
detect this and the preflight refuses to start when something changed.

**Do not delete invalid runs.** They are recorded with their reason and excluded
from aggregation automatically.

---

## 6. Common problems

| Symptom | Cause |
|---|---|
| `ERROR: No Mininet` | the topology is not up; `cd src && sudo make run` and leave it open |
| `Could not connect to thrift client on port 9090` | BMv2 is not running, same cause |
| latency of ~1 ms and no valid output | Ollama unreachable; test `curl $OLLAMA_URL/api/version`. The desktop app holds the port on loopback only |
| `model ... was downloaded in a format that is no longer supported` | re-pull that model. Seen with Tev1 and Nimble |
| `REFUSING TO START: preflight was recorded for fingerprint ...` | the environment changed since the smoke: Ollama version, a model digest, GPU, code or configuration. Run the smoke again |
| `run directory already contains data` | a run with that `run_id` exists. Use `--resume` or another `--campaign-id` |
| `run_valid=false: incomplete_cycles=8/9` | the run ended before collecting every expected cycle, usually by timeout |
| `run_valid=false: windows_dropped=1` | the controller fell behind and a closed telemetry window was discarded with the queue full. Structural: the host is too slow for the 10 s period |
| `deadline_miss_count` high | the model exceeded the 10 s period in several cycles. **This does not invalidate the run**: it is recorded as `deadline_miss_rate` and `overload_regime`, and the aggregate separates `candidate_accuracy` from effective accuracy. A result, not an error |
| `Ollama HTTP 500` followed by `model output failure ..., run stays valid` | the model broke structured output and the server answered 500. A model-output failure: the run stays valid and the campaign continues |

---

## 7. Diagnostics

```bash
./run.sh --check
./run.sh --self-test
python3 controller/systemone_probe.py --model tev1:4b
python3 controller/throughput_check.py --model qwen3.5:4b --runs 12
python3 controller/latency_report.py results/noms2027_final/<run_id>/
```

`systemone_probe` sends five request variants, from the documented example to
the experiment's own payload, and prints the server's error for each. The first
one that fails localizes the problem.

`throughput_check` repeats an identical request N times and measures the
dispersion — useful to know whether the machine is stable.

`latency_report` decomposes the cycle into model load, prompt evaluation,
generation, parsing and enforcement, using the timings Ollama itself reports.

---

## 8. Result layout

```
results/<campaign_id>/
├── environment.json          GPU, driver, Ollama, digests, commit, hashes
├── PREFLIGHT_OK.json         the smoke stamp, bound to that fingerprint
└── <run_id>/
    ├── run_summary.json      validity, cycles, enforcement, deadline misses
    ├── manifest.json         the exact parameters of this run
    ├── cycles.jsonl          ONE line per cycle — the source of latency
    ├── decisions.jsonl       ONE line per flow decision opportunity
    ├── ledger.jsonl          the detailed per-decision record
    ├── controller.log
    └── raw/
        ├── cycle_0001_request.json
        ├── cycle_0001_response.json
        └── cycle_0001_content.txt
```

`run_id` is `<campaign_id>__<model>__<strategy>__<serialization>__<scenario>__r<NN>`.

Latency always comes from `cycles.jsonl`, aggregated by unique `cycle_id`. A
cycle with two flows is **one** latency measurement and **two** decisions;
counting latency per decision would double-count it.
