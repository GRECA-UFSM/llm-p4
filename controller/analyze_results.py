#!/usr/bin/env python3
"""
analyze_results.py — Aggregate experiment results across repeats.

Scans the results/ directory for run_summary.json files, groups by
scenario × model × strategy, and produces per-scenario statistics with
confidence intervals suitable for paper tables.

Reads seed from manifest.json in each run directory.

Usage:
    python3 analyze_results.py                        # default results/
    python3 analyze_results.py --results-dir results/  # explicit path
    python3 analyze_results.py --csv                   # also write CSV
"""

import argparse, json, math, os, sys
from collections import defaultdict
from pathlib import Path


# ── helpers ──────────────────────────────────────────────────────────

def ci95(values):
    """Mean and 95% CI (t-based for small n, z-based for n>=30)."""
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0, 0.0
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    se = math.sqrt(var / n)
    t_crit = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776, 6: 2.571,
              7: 2.447, 8: 2.365, 9: 2.306, 10: 2.262}
    t = t_crit.get(n, 1.96)
    margin = t * se
    return mean, margin, se


def fmt_ci(mean, margin, pct=False):
    if pct:
        return f"{mean*100:.1f}% \u00b1 {margin*100:.1f}%"
    return f"{mean:.2f} \u00b1 {margin:.2f}"


def fmt_pct(mean, margin):
    return fmt_ci(mean, margin, pct=True)


# ── load results ─────────────────────────────────────────────────────

def load_results(results_dir):
    """Walk results_dir, find all run_summary.json, return list of dicts."""
    runs = []
    rdir = Path(results_dir)
    if not rdir.exists():
        print(f"ERROR: {results_dir} not found"); sys.exit(1)

    for d in sorted(rdir.iterdir()):
        if not d.is_dir() or d.name.startswith("_"):
            continue
        sf = d / "run_summary.json"
        if not sf.exists():
            continue
        with open(sf) as f:
            s = json.load(f)

        # Load seed and num_ctx from manifest.json
        mf = d / "manifest.json"
        if mf.exists():
            with open(mf) as f:
                manifest = json.load(f)
            s["_seed"] = manifest.get("seed", "?")
            s["_num_ctx"] = manifest.get("num_ctx", "?")
            # Backfill context/window_size if not in run_summary (older runs)
            if "context" not in s:
                s["context"] = manifest.get("context", "SO")
            if "window_size" not in s:
                s["window_size"] = manifest.get("window_size", "3")
        else:
            s["_seed"] = "?"
            s["_num_ctx"] = "?"

        s["_dir"] = str(d)
        s["_dirname"] = d.name
        runs.append(s)
    return runs


def load_ledger_details(run_dir):
    """Load per-decision details from ledger for FP analysis."""
    ledger_path = os.path.join(run_dir, "ledger.jsonl")
    if not os.path.exists(ledger_path):
        return []
    entries = []
    with open(ledger_path) as f:
        for line in f:
            if line.strip():
                e = json.loads(line)
                if e.get("phase_type") == "operational":
                    entries.append(e)
    return entries


# ── analysis ─────────────────────────────────────────────────────────

def analyze(runs):
    """Group by (scenario, model, strategy, context), compute aggregated stats."""
    groups = defaultdict(list)
    for r in runs:
        key = (r.get("scenario_id", "?"), r.get("model_id", "?"),
               r.get("strategy", "S1"), r.get("context", "SO"))
        groups[key].append(r)

    results = []
    for (scenario, model, strategy, context), group in sorted(groups.items()):
        n = len(group)
        correct_rates = [r["correct_rate"] for r in group if r.get("correct_rate") is not None]
        fp_rates = [r["fp_rate"] for r in group if r.get("fp_rate") is not None]
        fn_rates = [r["fn_rate"] for r in group if r.get("fn_rate") is not None]
        fp_counts = [r.get("fp_mark", 0) for r in group]
        fn_counts = [r.get("fn", 0) for r in group]
        total_decisions = [r.get("valid_outputs", 0) for r in group]
        rules_installed = [r.get("rules_installed", 0) for r in group]
        init_lats = [r.get("init_policy_latency_ms", 0) for r in group]
        seeds = [r.get("_seed", "?") for r in group]

        cycle_means = []
        for r in group:
            cl = r.get("cycle_latency", {})
            if cl.get("trimmed_mean"):
                cycle_means.append(cl["trimmed_mean"])

        # Per-run detail with seed
        per_run = []
        for r in group:
            per_run.append({
                "run_id": r.get("run_id", "?"),
                "seed": r.get("_seed", "?"),
                "num_ctx": r.get("_num_ctx", "?"),
                "correct_rate": r.get("correct_rate"),
                "fp_mark": r.get("fp_mark", 0),
                "fn": r.get("fn", 0),
                "valid_outputs": r.get("valid_outputs", 0),
                "invalid_outputs": r.get("invalid_outputs", 0),
                "rules_installed": r.get("rules_installed", 0),
                "cycle_latency_mean": r.get("cycle_latency", {}).get("trimmed_mean"),
                "init_latency_ms": r.get("init_policy_latency_ms"),
            })

        # Per-cycle FP/FN breakdown from ledgers
        fp_by_phase = defaultdict(int)
        fp_detail = []
        fn_detail = []
        total_evaluated = 0
        for r in group:
            for entry in load_ledger_details(r["_dir"]):
                if entry.get("ground_truth_action") is not None:
                    total_evaluated += 1
                if entry.get("error_type") == "fp_mark":
                    phase = entry.get("scenario_phase", "?")
                    cycle = entry.get("cycle_id", "?")
                    feat = entry.get("features_current", {})
                    fp_by_phase[phase] += 1
                    fp_detail.append({
                        "run": r.get("run_id", "?"),
                        "seed": r.get("_seed", "?"),
                        "cycle": cycle, "phase": phase,
                        "flow_id": entry.get("flow_id"),
                        "dur_s": feat.get("dur_s"),
                        "avg_mbps": feat.get("avg_mbps"),
                        "action": entry.get("parsed_action"),
                        "gt": entry.get("ground_truth_action"),
                    })
                elif entry.get("error_type") == "fn":
                    phase = entry.get("scenario_phase", "?")
                    cycle = entry.get("cycle_id", "?")
                    feat = entry.get("features_current", {})
                    fn_detail.append({
                        "run": r.get("run_id", "?"),
                        "seed": r.get("_seed", "?"),
                        "cycle": cycle, "phase": phase,
                        "flow_id": entry.get("flow_id"),
                        "dur_s": feat.get("dur_s"),
                        "avg_mbps": feat.get("avg_mbps"),
                        "action": entry.get("parsed_action"),
                        "gt": entry.get("ground_truth_action"),
                    })

        cr_mean, cr_ci, _ = ci95(correct_rates)
        fp_mean, fp_ci, _ = ci95(fp_rates)
        fn_mean, fn_ci, _ = ci95(fn_rates)
        lat_mean, lat_ci, _ = ci95(cycle_means)
        init_mean, init_ci, _ = ci95(init_lats)

        results.append({
            "scenario": scenario,
            "model": model,
            "strategy": strategy,
            "context": context,
            "n_runs": n,
            "seeds": seeds,
            "total_decisions": sum(total_decisions),
            "total_evaluated": total_evaluated,
            "correct_rate": {"mean": cr_mean, "ci95": cr_ci, "values": correct_rates},
            "fp_rate": {"mean": fp_mean, "ci95": fp_ci, "values": fp_rates},
            "fn_rate": {"mean": fn_mean, "ci95": fn_ci, "values": fn_rates},
            "fp_total": sum(fp_counts),
            "fn_total": sum(fn_counts),
            "fp_by_phase": dict(fp_by_phase),
            "fp_detail": fp_detail,
            "fn_detail": fn_detail,
            "per_run": per_run,
            "rules_installed": {"values": rules_installed},
            "cycle_latency_ms": {"mean": lat_mean, "ci95": lat_ci, "values": cycle_means},
            "init_latency_ms": {"mean": init_mean, "ci95": init_ci, "values": init_lats},
        })

    return results


# ── output ───────────────────────────────────────────────────────────

def print_report(results):
    """Pretty-print analysis to terminal."""
    print()
    print("=" * 90)
    print("  LLM-P4 EXPERIMENT RESULTS — AGGREGATED ANALYSIS")
    print("=" * 90)

    for r in results:
        cr = r["correct_rate"]
        fp = r["fp_rate"]
        fn = r["fn_rate"]
        lat = r["cycle_latency_ms"]
        init = r["init_latency_ms"]

        print(f"\n{'─' * 90}")
        print(f"  {r['scenario']}  ×  {r['model']}  [{r['strategy']}+{r['context']}]   ({r['n_runs']} runs, "
              f"{r['total_decisions']} decisions, {r['total_evaluated']} evaluated)")
        print(f"  Seeds: {r['seeds']}")
        print(f"{'─' * 90}")

        print(f"  Correct rate:    {fmt_pct(cr['mean'], cr['ci95']):>20s}   "
              f"per-run: {[f'{v:.2f}' for v in cr['values']]}")
        print(f"  FP rate:         {fmt_pct(fp['mean'], fp['ci95']):>20s}   "
              f"total FPs: {r['fp_total']}")
        print(f"  FN rate:         {fmt_pct(fn['mean'], fn['ci95']):>20s}   "
              f"total FNs: {r['fn_total']}")
        print(f"  Rules installed: {r['rules_installed']['values']}")
        print(f"  Cycle latency:   {fmt_ci(lat['mean'], lat['ci95']):>20s} ms   "
              f"per-run: {[f'{v:.0f}' for v in lat['values']]}")
        print(f"  Init latency:    {fmt_ci(init['mean'], init['ci95']):>20s} ms")

        # Per-run detail
        print(f"  Per-run detail:")
        for pr in r["per_run"]:
            rid_short = pr["run_id"][-25:] if len(pr["run_id"]) > 25 else pr["run_id"]
            cr_val = pr['correct_rate'] if pr['correct_rate'] is not None else 0
            print(f"    seed={str(pr['seed']):>3s} cr={cr_val:.2f} "
                  f"FP={pr['fp_mark']} FN={pr['fn']} "
                  f"dec={pr['valid_outputs']}+{pr['invalid_outputs']}inv "
                  f"rules={pr['rules_installed']} "
                  f"lat={pr['cycle_latency_mean']:.0f}ms "
                  f"  {rid_short}")

        if r["fp_by_phase"]:
            print(f"  FP by phase:     {dict(r['fp_by_phase'])}")

        if r["fp_detail"]:
            print(f"  FP detail:")
            for d in r["fp_detail"]:
                print(f"    seed={str(d['seed']):>3s} C{d['cycle']} "
                      f"phase={d['phase']:>20s} "
                      f"flow={d['flow_id']} dur={d['dur_s']}s "
                      f"mbps={d['avg_mbps']} => {d['action']} (gt={d['gt']})")

        if r["fn_detail"] and len(r["fn_detail"]) <= 10:
            print(f"  FN detail:")
            for d in r["fn_detail"]:
                print(f"    seed={str(d['seed']):>3s} C{d['cycle']} "
                      f"phase={d['phase']:>20s} "
                      f"flow={d['flow_id']} dur={d['dur_s']}s "
                      f"mbps={d['avg_mbps']} => {d['action']} (gt={d['gt']})")
        elif r["fn_detail"]:
            print(f"  FN detail: {len(r['fn_detail'])} FNs (showing first 5)")
            for d in r["fn_detail"][:5]:
                print(f"    seed={str(d['seed']):>3s} C{d['cycle']} "
                      f"phase={d['phase']:>20s} "
                      f"flow={d['flow_id']} dur={d['dur_s']}s "
                      f"mbps={d['avg_mbps']} => {d['action']} (gt={d['gt']})")

    # Summary table
    print(f"\n{'=' * 110}")
    print("  SUMMARY TABLE (for paper)")
    print(f"{'=' * 110}")
    print(f"  {'Scenario':<20s} {'Model':<20s} {'Str':>3s} {'N':>3s} {'Seeds':<12s} "
          f"{'Correct':>16s} {'FP rate':>16s} {'FN rate':>16s} "
          f"{'Lat (ms)':>14s}")
    print(f"  {'─'*20} {'─'*20} {'─'*3} {'─'*3} {'─'*12} "
          f"{'─'*16} {'─'*16} {'─'*16} {'─'*14}")
    for r in results:
        cr = r["correct_rate"]
        fp = r["fp_rate"]
        fn = r["fn_rate"]
        lat = r["cycle_latency_ms"]
        seeds_str = ",".join(str(s) for s in r["seeds"])
        print(f"  {r['scenario']:<20s} {r['model']:<20s} {r['strategy']:>3s} {r['n_runs']:>3d} "
              f"{seeds_str:<12s} "
              f"{fmt_pct(cr['mean'], cr['ci95']):>16s} "
              f"{fmt_pct(fp['mean'], fp['ci95']):>16s} "
              f"{fmt_pct(fn['mean'], fn['ci95']):>16s} "
              f"{fmt_ci(lat['mean'], lat['ci95']):>14s}")
    print()


def write_csv(results, path):
    """Write results as CSV for import into LaTeX/Excel."""
    import csv
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["scenario", "model", "strategy", "n_runs", "seeds",
                     "total_decisions",
                     "correct_mean", "correct_ci95",
                     "fp_mean", "fp_ci95", "fp_total",
                     "fn_mean", "fn_ci95", "fn_total",
                     "cycle_lat_mean", "cycle_lat_ci95",
                     "init_lat_mean", "init_lat_ci95",
                     "fp_phases"])
        for r in results:
            seeds_str = ";".join(str(s) for s in r["seeds"])
            w.writerow([
                r["scenario"], r["model"], r["strategy"],
                r["n_runs"], seeds_str, r["total_decisions"],
                f"{r['correct_rate']['mean']:.4f}", f"{r['correct_rate']['ci95']:.4f}",
                f"{r['fp_rate']['mean']:.4f}", f"{r['fp_rate']['ci95']:.4f}", r["fp_total"],
                f"{r['fn_rate']['mean']:.4f}", f"{r['fn_rate']['ci95']:.4f}", r["fn_total"],
                f"{r['cycle_latency_ms']['mean']:.1f}", f"{r['cycle_latency_ms']['ci95']:.1f}",
                f"{r['init_latency_ms']['mean']:.1f}", f"{r['init_latency_ms']['ci95']:.1f}",
                json.dumps(r["fp_by_phase"]),
            ])
    print(f"  CSV written to {path}")


def write_json(results, path):
    """Write full results as JSON including per-run seed detail."""
    clean = []
    for r in results:
        c = dict(r)
        c.pop("fp_detail", None)
        c.pop("fn_detail", None)
        for key in ["correct_rate", "fp_rate", "fn_rate", "cycle_latency_ms", "init_latency_ms"]:
            if key in c and "values" in c[key]:
                c[key]["n"] = len(c[key]["values"])
                c[key]["min"] = min(c[key]["values"]) if c[key]["values"] else None
                c[key]["max"] = max(c[key]["values"]) if c[key]["values"] else None
        clean.append(c)
    with open(path, "w") as f:
        json.dump(clean, f, indent=2)
    print(f"  JSON written to {path}")


# ── main ─────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Analyze LLM-P4 experiment results")
    p.add_argument("--results-dir", default="results",
                   help="Directory containing run result folders")
    p.add_argument("--csv", action="store_true",
                   help="Write aggregated_results.csv")
    p.add_argument("--json", action="store_true",
                   help="Write aggregated_results.json")
    args = p.parse_args()

    print(f"Loading results from {args.results_dir}/...")
    runs = load_results(args.results_dir)
    if not runs:
        print("No run_summary.json found."); sys.exit(1)
    print(f"  Found {len(runs)} runs.")

    # Show seed distribution
    seeds = [r.get("_seed", "?") for r in runs]
    seed_counts = defaultdict(int)
    for s in seeds:
        seed_counts[s] += 1
    print(f"  Seeds: {dict(seed_counts)}")

    results = analyze(runs)
    print_report(results)

    if args.csv:
        write_csv(results, os.path.join(args.results_dir, "aggregated_results.csv"))
    if args.json:
        write_json(results, os.path.join(args.results_dir, "aggregated_results.json"))

    # Always write JSON
    write_json(results, os.path.join(args.results_dir, "aggregated_results.json"))


if __name__ == "__main__":
    main()
