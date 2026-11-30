#!/usr/bin/env python3
"""
run_batch.py — Run all scenarios for multiple models.

Orchestrates a complete experimental campaign:
  For each model × each scenario → run experiment → collect results.

Usage:
    sudo python3 run_batch.py \
        --models "phi3,qwen2.5:3b" \
        --scenarios "A_elephant_only,C_mixed" \
        --ollama-url http://10.0.2.2:11434

    # Or run everything:
    sudo python3 run_batch.py \
        --all-models --all-scenarios \
        --ollama-url http://10.0.2.2:11434

Results are organized as:
    results/
    ├── A_elephant_only_phi3_20260320_190000/
    ├── A_elephant_only_qwen2.5_3b_20260320_190200/
    ├── C_mixed_phi3_20260320_190500/
    ├── C_mixed_qwen2.5_3b_20260320_190700/
    ├── batch_manifest.json
    └── comparison_summary.csv
"""

import argparse
import csv
import json
import os
import subprocess
import sys
from datetime import datetime


DEFAULT_MODELS = ["phi3", "qwen2.5:3b"]


def main():
    p = argparse.ArgumentParser(description="Batch experiment runner")
    p.add_argument("--scenarios-file", default="scenarios.json")
    p.add_argument("--models", default=None, help="Comma-separated model list")
    p.add_argument("--all-models", action="store_true",
                   help=f"Run with all default models: {DEFAULT_MODELS}")
    p.add_argument("--scenarios", default=None, help="Comma-separated scenario list")
    p.add_argument("--all-scenarios", action="store_true")
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--iface", default="s1-eth3")
    p.add_argument("--switch-thrift", type=int, default=9090)
    p.add_argument("--interval", type=int, default=5,
                   help="Deprecated (unused). Kept for CLI compat.")
    p.add_argument("--elephant-duration", type=float, default=15.0)
    p.add_argument("--elephant-bps", type=int, default=8_000_000)
    p.add_argument("--operator-policy-file", default=None)
    p.add_argument("--strategy", default="S1", choices=["S1","S2"],
                   help="Prompt strategy: S1=action-first, S2=reason-first")
    p.add_argument("--context", default="SO", choices=["SO","SW","EM"],
                   help="Context mode: SO=state-only, SW=sliding-window (ordered), "
                        "EM=external-memory")
    p.add_argument("--window-size", type=int, default=3,
                   help="Window size N for SW (3 or 5)")
    p.add_argument("--memory-k", type=int, default=3,
                   help="EM: number of similar past states retrieved (default: 3)")
    p.add_argument("--memory-max-size", type=int, default=1000,
                   help="EM: max states stored per flow (default: 1000)")
    p.add_argument("--num-cycles", type=int, default=10)
    p.add_argument("--num-ctx", type=int, default=2048)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--tel-window", type=float, default=10.0)
    p.add_argument("--aggr-window", type=float, default=0.5)
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--repeats", type=int, default=1,
                   help="Repetitions per scenario (seeds auto-incremented)")
    p.add_argument("--results-base", default="results")
    p.add_argument("--forbid-drop", action="store_true")
    args = p.parse_args()

    # Determine models
    if args.models:
        models = [m.strip() for m in args.models.split(",")]
    elif args.all_models:
        models = DEFAULT_MODELS
    else:
        print("Specify --models or --all-models")
        sys.exit(1)

    # Determine scenarios
    with open(args.scenarios_file) as f:
        all_scenarios = list(json.load(f)["scenarios"].keys())

    if args.scenarios:
        scenarios = [s.strip() for s in args.scenarios.split(",")]
    elif args.all_scenarios:
        scenarios = all_scenarios
    else:
        print(f"Specify --scenarios or --all-scenarios")
        print(f"Available: {', '.join(all_scenarios)}")
        sys.exit(1)

    total = len(models) * len(scenarios)
    total_with_repeats = total * args.repeats
    print(f"\n{'#'*70}")
    print(f"  BATCH EXPERIMENT")
    print(f"  Models:    {models}")
    print(f"  Scenarios: {scenarios}")
    print(f"  Repeats:   {args.repeats} (seeds {args.seed}..{args.seed + args.repeats - 1})")
    print(f"  Total runs: {total} × {args.repeats} = {total_with_repeats}")
    print(f"{'#'*70}\n")

    run_results = []
    run_num = 0

    for model in models:
        for scenario in scenarios:
            run_num += 1
            print(f"\n>>> Run {run_num}/{total}: {scenario} × {model}")

            cmd = [
                sys.executable,
                os.path.join(os.path.dirname(__file__), "run_experiment.py"),
                "--scenarios-file", args.scenarios_file,
                "--scenario", scenario,
                "--model", model,
                "--ollama-url", args.ollama_url,
                "--iface", args.iface,
                "--switch-thrift", str(args.switch_thrift),
                "--elephant-duration", str(args.elephant_duration),
                "--elephant-bps", str(args.elephant_bps),
                "--num-cycles", str(args.num_cycles),
                "--num-ctx", str(args.num_ctx),
                "--seed", str(args.seed),
                "--tel-window", str(args.tel_window),
                "--aggr-window", str(args.aggr_window),
                "--timeout", str(args.timeout),
                "--repeats", str(args.repeats),
                "--strategy", args.strategy,
                "--context", args.context,
                "--window-size", str(args.window_size),
                "--memory-k", str(args.memory_k),
                "--memory-max-size", str(args.memory_max_size),
                "--results-base", args.results_base,
            ]
            if args.operator_policy_file:
                cmd.extend(["--operator-policy-file", args.operator_policy_file])

            per_run_timeout = int(args.timeout + 60) * args.repeats
            try:
                subprocess.run(cmd, timeout=per_run_timeout)
            except subprocess.TimeoutExpired:
                print(f"  [TIMEOUT] Scenario exceeded 5 minutes")
            except KeyboardInterrupt:
                print(f"\n  Batch interrupted at run {run_num}/{total}")
                break

            # Find the most recent result directory for this run
            if os.path.exists(args.results_base):
                dirs = sorted([
                    d for d in os.listdir(args.results_base)
                    if d.startswith(scenario) and model.replace(":", "_").replace("/", "_") in d
                    and os.path.isdir(os.path.join(args.results_base, d))
                ])
                if dirs:
                    latest = dirs[-1]
                    summary_path = os.path.join(args.results_base, latest, "run_summary.json")
                    if os.path.exists(summary_path):
                        with open(summary_path) as f:
                            s = json.load(f)
                        s["_scenario"] = scenario
                        s["_model"] = model
                        s["_output_dir"] = latest
                        run_results.append(s)

    # Generate comparison CSV
    if run_results:
        csv_path = os.path.join(args.results_base, "comparison_summary.csv")
        keys = ["_scenario", "_model", "_output_dir",
                "operational_cycles", "total_flows",
                "valid_outputs", "invalid_outputs",
                "correct", "correct_rate", "fp_mark", "fp_rate",
                "fn", "fn_rate",
                "enforcement_attempted", "enforcement_success", "enforcement_rate",
                "rules_installed",
                "init_policy_latency_ms"]
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for r in run_results:
                w.writerow(r)
        print(f"\nComparison CSV: {csv_path}")

    print(f"\n{'#'*70}")
    print(f"  BATCH COMPLETE: {len(run_results)}/{total} successful runs")
    print(f"{'#'*70}\n")


if __name__ == "__main__":
    main()
