#!/usr/bin/env python3
"""Runtime screening of candidate models (paper Section IV-A).

The paper states: "Each candidate was executed ten times using the baseline
State-Only configuration. Completion behavior, valid JSON generation, warm
inference latency, and latency stability were considered in this initial
screening."

The previous script (bench_ollama.sh) did NOT do that: it used /api/generate
with num_ctx 1024, an invented prompt with a three-action space including
drop, and a `target` field that the experiment does not have. Its CSV is
therefore not a screening of the configuration actually evaluated.

This script uses the real State-Only prompt built by PromptBuilder, the real
policy, the real action space and the real num_ctx, so the screening measures
the configuration the campaign will run. It is a feasibility filter only, not
a ranking of models.

    python3 controller/screening.py --ollama-url http://10.0.2.2:11434 \
        --models qwen3.5:2b qwen3.5:4b ministral-3:3b granite4:3b
"""
import argparse
import csv
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from noms import context as noms_context                      # noqa: E402
from noms import parsing as noms_parsing                      # noqa: E402
from noms.policy import reference_action, THR_MBPS, THR_DUR_S  # noqa: E402
from noms.registry import spec                                 # noqa: E402

def _ensure_parent(path):
    """Create the parent directory of an output path.

    Writing only at the end of a long job and failing because the directory
    does not exist throws away the work.
    """
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)



class _Obs:
    """One telemetry observation, as the collector would produce it."""
    def __init__(self, mbps, dur):
        self.throughput_bps = mbps * 1e6
        self.flow_duration_s = dur
        self.wall_time = 0.0


class _Flow:
    def __init__(self, obs):
        self.observations = obs
        self.five_tuple = ("10.0.1.1", 9001, "10.0.2.2", 5001, 17)

    @property
    def curr(self):
        return self.observations[-1]

    @property
    def prev(self):
        return self.observations[-2] if len(self.observations) > 1 else None

    @property
    def duration(self):
        return self.curr.flow_duration_s

    @property
    def avg_throughput(self):
        return sum(o.throughput_bps for o in self.observations) / len(self.observations)


# TWO concurrent flows, as in C_mixed and D_burst_short. The screening used
# to send a single flow, which is the cheapest case: it reported 100% valid
# JSON for models whose RF output later overflowed num_predict with two flows
# and broke the campaign at run 52. A feasibility filter has to probe the
# largest output the campaign will actually ask for.
SCREEN_FLOWS = {20870: _Flow([_Obs(15.0, 10.0), _Obs(15.0, 20.0),
                              _Obs(15.0, 30.0)]),
                20871: _Flow([_Obs(0.5, 10.0), _Obs(0.5, 20.0),
                              _Obs(0.5, 30.0)])}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--models", nargs="+", required=True)
    p.add_argument("--runs", type=int, default=10)
    p.add_argument("--num-ctx", type=int, default=4096)
    # 512, not 256: measured output for the RF format with two concurrent
    # flows reaches 282 tokens (ministral-3:3b) and 267 (qwen3.5:4b), so 256
    # truncated valid responses mid-JSON. Truncation is an output-budget
    # failure, not a model result, and 512 is ~1.8x the largest measurement.
    # 2048 (Sec. 11). 256 truncated RF responses with two concurrent flows
    # (measured: 282 tokens for ministral-3:3b, 267 for qwen3.5:4b). 2048
    # leaves room for every model and serialization; truncation that still
    # happens is recorded as a model output failure, not a run failure.
    p.add_argument("--num-predict", type=int, default=2048)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--strategy", default="S1", choices=["S1", "S2"],
                   help="S1 = AF, the baseline used for screening")
    p.add_argument("--policy-file",
                   default=os.path.join(HERE, "operator_policy.json"))
    p.add_argument("--out", default="screening.csv")
    a = p.parse_args()

    import llm_controller as L                                # noqa: E402

    pol = json.load(open(a.policy_file))
    pol = pol["policies"][0] if "policies" in pol else pol

    rows = []
    for model in a.models:
        try:
            ms = spec(model)
        except ValueError:
            print(f"{model}: not in the registry, skipping", file=sys.stderr)
            continue
        if ms.backend != "ollama_chat":
            # Decision models have no AF/RF and are not screened through the
            # chat endpoint. Their availability is checked by the System One
            # preflight instead.
            print(f"{model}: decision model, screened by the System One "
                  f"preflight, not here")
            continue

        pb = L.PromptBuilder(int(THR_MBPS * 1e6), THR_DUR_S, pol,
                             strategy=a.strategy, context="SO", window_size=3)
        user = pb.build_cycle(SCREEN_FLOWS)
        client = L.OllamaClient(a.ollama_url, model, a.num_predict,
                                a.num_ctx, a.seed)
        if not client.health():
            print(f"{model}: UNAVAILABLE at {a.ollama_url}", file=sys.stderr)
            rows.append({"model": model, "status": "unavailable"})
            continue

        lat, json_ok, schema_ok, actions = [], 0, 0, []
        truncated = 0
        for i in range(a.runs):
            t0 = time.perf_counter_ns()
            raw, _ = client.query(pb.system_cycle, user)
            if (getattr(client, "last_native", {}) or {}).get(
                    "done_reason") == "length":
                truncated += 1
            wall = (time.perf_counter_ns() - t0) / 1e6
            if i > 0:                      # first call warms the model
                lat.append(wall)
            ok, obj, _why = noms_parsing.parse_strict(raw or "")
            if ok:
                json_ok += 1
                sv, decs, _errs = noms_parsing.validate_response(
                    obj, sorted(SCREEN_FLOWS),
                    "AF" if a.strategy == "S1" else "RF")
                if sv:
                    schema_ok += 1
                for d in decs:
                    actions.append(str(d.get("action") or "").lower())

        expected = reference_action(15.0, 30.0)      # mark
        rows.append({
            "model": model,
            "status": "ok",
            "runs": a.runs,
            "valid_json_rate": round(json_ok / a.runs, 3),
            # Overflowing the output budget and emitting bad JSON call for
            # opposite responses: raise num_predict, or exclude the model.
            "truncated_rate": round(truncated / a.runs, 3),
            "schema_valid_rate": round(schema_ok / a.runs, 3),
            "warm_latency_mean_ms": round(statistics.mean(lat), 1) if lat else None,
            "warm_latency_sd_ms": (round(statistics.pstdev(lat), 1)
                                   if len(lat) > 1 else 0.0),
            "warm_latency_min_ms": round(min(lat), 1) if lat else None,
            "warm_latency_max_ms": round(max(lat), 1) if lat else None,
            # Reported for completeness only. The screening is a feasibility
            # filter: it must not be read as decision quality, and it must not
            # be used to pick models by accuracy.
            "expected_action": expected,
            "action_agreement": (round(sum(1 for x in actions if x == expected)
                                       / len(actions), 3) if actions else None),
        })
        r = rows[-1]
        if r.get("truncated_rate"):
            print(f"{model:<18} TRUNCATED in {100*r['truncated_rate']:.0f}% of "
                  f"runs: this is an output-budget problem, not a JSON "
                  f"problem. Raise --num-predict.")
        print(f"{model:<18} json={r['valid_json_rate']} "
              f"trunc={r['truncated_rate']} "
              f"schema={r['schema_valid_rate']} "
              f"warm={r['warm_latency_mean_ms']}ms "
              f"sd={r['warm_latency_sd_ms']}ms")

    cols = ["model", "status", "runs", "valid_json_rate", "truncated_rate",
            "schema_valid_rate",
            "warm_latency_mean_ms", "warm_latency_sd_ms",
            "warm_latency_min_ms", "warm_latency_max_ms",
            "expected_action", "action_agreement"]
    _ensure_parent(a.out)
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c) for c in cols})
    print(f"\nwritten: {a.out}")
    print("Screening is a feasibility filter (completion behaviour, valid "
          "JSON, warm latency and its stability), not a model ranking.")


if __name__ == "__main__":
    sys.exit(main() or 0)
