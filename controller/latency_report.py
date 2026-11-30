#!/usr/bin/env python3
"""Break controller-side cycle latency into its measured parts.

Answers, from data rather than speculation, where a slow cycle goes:
model load, prompt evaluation, token generation, or controller-side work.
Ollama reports its own durations in nanoseconds; the controller records them
per cycle in cycles.jsonl.

    python3 controller/latency_report.py results/<campaign>/<run>/
    python3 controller/latency_report.py results/smoke_*/*/
"""
import glob
import json
import os
import statistics
import sys

TEL_WINDOW_MS = 10_000.0


def load(run_dir):
    p = os.path.join(run_dir, "cycles.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    for line in open(p):
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def ms(v):
    return None if v in (None, 0) else v / 1e6


def report(run_dir):
    cyc = load(run_dir)
    name0 = os.path.basename(run_dir.rstrip("/"))
    if not cyc:
        print(f"{name0}: no cycles.jsonl")
        return
    if not any(k.startswith("ollama_") for c in cyc for k in c):
        print(f"\n{name0}")
        print("  no ollama_* fields: this run predates the native-timing "
              "capture. Re-run to get the load/prompt-eval/generation split.")
    name = os.path.basename(run_dir.rstrip("/"))
    tot = [c.get("cycle_latency_ms") for c in cyc if c.get("cycle_latency_ms")]
    over = [t for t in tot if t > TEL_WINDOW_MS]
    print(f"\n{name}")
    print(f"  cycles={len(cyc)}  mean={statistics.mean(tot):.0f}ms  "
          f"max={max(tot):.0f}ms  over {TEL_WINDOW_MS:.0f}ms: "
          f"{len(over)}/{len(tot)}")

    def agg(key, conv=lambda x: x):
        vals = [conv(c[key]) for c in cyc
                if c.get(key) not in (None, "") and conv(c[key]) is not None]
        return (statistics.mean(vals), max(vals), len(vals)) if vals else None

    rows = [
        ("context build", agg("context_build_ms")),
        ("backend wall", agg("backend_wall_ms")),
        ("  ollama load", agg("ollama_load_duration", ms)),
        ("  ollama prompt eval", agg("ollama_prompt_eval_duration", ms)),
        ("  ollama generation", agg("ollama_eval_duration", ms)),
        ("  ollama total", agg("ollama_total_duration", ms)),
        ("parse + validation", agg("parse_validation_ms")),
        ("enforcement", agg("enforcement_ms")),
    ]
    print(f"  {'phase':<22}{'mean':>10}{'max':>10}{'n':>5}")
    for label, a in rows:
        if a:
            print(f"  {label:<22}{a[0]:>9.0f}ms{a[1]:>9.0f}ms{a[2]:>5}")

    ntok = agg("ollama_prompt_eval_count")
    otok = agg("ollama_eval_count")
    if ntok:
        print(f"  prompt tokens mean={ntok[0]:.0f} max={ntok[1]:.0f}")
    if otok:
        print(f"  output tokens mean={otok[0]:.0f} max={otok[1]:.0f}")
        gen = agg("ollama_eval_duration", ms)
        if gen and otok[0]:
            print(f"  -> {otok[0] / (gen[0] / 1000):.1f} tok/s during generation")

    loads = [c.get("ollama_load_duration") for c in cyc
             if c.get("ollama_load_duration")]
    reloaded = [l for l in loads if l / 1e6 > 100]
    if reloaded:
        print(f"  WARNING: {len(reloaded)} cycle(s) reloaded the model "
              f"(load > 100ms). keep_alive may not be holding it warm.")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    dirs = []
    for a in args:
        dirs.extend(sorted(glob.glob(a)) if any(c in a for c in "*?[") else [a])
    seen = 0
    for d in dirs:
        if os.path.isdir(d):
            report(d); seen += 1
        else:
            # Never skip silently: a path that does not exist looks exactly
            # like a run with nothing to report.
            print(f"not a directory: {d}")
    if seen == 0:
        print("\nNo run directory was read. Results are deleted when the "
              "project is reinstalled with 'rm -rf llm-p4'; move results/ "
              "aside first, or produce a fresh run.")
        return 1
    print("\nbackend wall is what the controller waited on; the ollama_* lines "
          "are what the server reports for the same call.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
