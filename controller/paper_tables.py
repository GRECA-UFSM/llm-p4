#!/usr/bin/env python3
"""RETIRED — do not use for the final campaign (Sec. 14).

This script predates the canonical pipeline and reads its own aggregate, so
it can disagree with the tables and figures on denominators. Everything the
paper reports now comes from:

    decisions.jsonl + cycles.jsonl -> controller/analysis.py
                                   -> analysis/canonical_analysis.csv
                                   -> derived CSVs, tables, figures

Kept only so earlier result directories remain readable.
"""

import argparse
import csv
import glob
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from noms.aggregate import percentile_linear                 # noqa: E402

TEMPORAL = ("D_burst_short", "E_sequential", "F_alternating")


def _ensure_parent(path):
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)


def read_run(d):
    """Return (summary, decisions, cycles) for one run directory."""
    sp = os.path.join(d, "run_summary.json")
    summary = {}
    if os.path.exists(sp):
        try:
            summary = json.load(open(sp))
        except Exception:                                    # noqa: BLE001
            summary = {}
    def jl(name):
        p = os.path.join(d, name)
        out = []
        if os.path.exists(p):
            for line in open(p):
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        return out
    return summary, jl("decisions.jsonl"), jl("cycles.jsonl")


def collect(root, include_invalid=False):
    runs, excluded = [], []
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        if not os.path.isdir(d):
            continue
        s, dec, cyc = read_run(d)
        if not dec:
            continue
        if s.get("run_valid") is False and not include_invalid:
            excluded.append((os.path.basename(d),
                             s.get("run_invalid_reason")))
            continue
        runs.append({"dir": d, "summary": s, "decisions": dec, "cycles": cyc})
    return runs, excluded


def key_of(dec, summary):
    return (dec.get("model") or summary.get("model_id"),
            dec.get("strategy_label"),
            dec.get("serialization"),
            dec.get("scenario") or summary.get("scenario_id"))


def pool(decisions):
    """Counts first, rates derived. Never the mean of percentages."""
    n = len(decisions)
    correct = sum(1 for d in decisions if d.get("error_type") == "correct")
    fp = sum(1 for d in decisions if d.get("error_type") == "fp_mark")
    fn = sum(1 for d in decisions if d.get("error_type") == "fn")
    cand_tot = [d for d in decisions
                if d.get("candidate_action_correct") is not None]
    cand_ok = sum(1 for d in cand_tot if d["candidate_action_correct"])
    timely = [d for d in decisions if d.get("timely_decision")]
    timely_ok = sum(1 for d in timely if d.get("effective_correct"))
    return {
        "n_decisions": n,
        "overall_accuracy": round(correct / n, 4) if n else None,
        "fp_rate": round(fp / n, 4) if n else None,
        "fn_rate": round(fn / n, 4) if n else None,
        "candidate_accuracy": (round(cand_ok / len(cand_tot), 4)
                               if cand_tot else None),
        "timely_accuracy": (round(timely_ok / len(timely), 4)
                            if timely else None),
        "deadline_miss_decisions": n - len(timely),
    }


def lat(cycles):
    seen, v = set(), []
    for c in cycles:
        k = (c.get("run_id"), c.get("cycle_id"))
        if k in seen:
            continue
        seen.add(k)
        x = c.get("cycle_latency_ms")
        if isinstance(x, (int, float)):
            v.append(float(x))
    if not v:
        return {"n_cycles": 0, "latency_mean_ms": None, "latency_p95_ms": None}
    return {"n_cycles": len(v),
            "latency_mean_ms": round(statistics.mean(v), 1),
            "latency_p95_ms": round(percentile_linear(v, 0.95), 1)}


def so_stats(decisions):
    def avg(field):
        v = [d[field] for d in decisions
             if isinstance(d.get(field), (int, float))]
        return round(statistics.mean(v), 4) if v else None
    return {"p_allow_mean": avg("p_allow"), "p_mark_mean": avg("p_mark"),
            "systemone_confidence_mean": avg("systemone_confidence")}


def write_csv(path, rows, cols):
    _ensure_parent(path)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"  {path}  ({len(rows)} rows)")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root", help="results/<campaign_id>")
    p.add_argument("--out-dir", default="tables")
    p.add_argument("--decision-only", action="store_true",
                   help="restrict to serialization=NA (Tev1/Nimble)")
    p.add_argument("--include-invalid", action="store_true")
    a = p.parse_args()

    runs, excluded = collect(a.root, a.include_invalid)
    if not runs:
        print(f"no usable run directories under {a.root}", file=sys.stderr)
        return 1
    print(f"{len(runs)} run(s) read, {len(excluded)} excluded as invalid")
    for name, why in excluded:
        print(f"  excluded {name}: {why}")

    by_ms, by_mss, by_phase = {}, {}, {}
    cyc_ms, cyc_mss = {}, {}
    for r in runs:
        s = r["summary"]
        for d in r["decisions"]:
            model, stg, ser, scen = key_of(d, s)
            if a.decision_only and ser != "NA":
                continue
            if scen not in TEMPORAL:
                continue
            by_ms.setdefault((model, stg), []).append(d)
            by_mss.setdefault((model, stg, scen), []).append(d)
            if scen == "F_alternating":
                ph = d.get("phase") or "unknown"
                by_phase.setdefault((model, stg, ph), []).append(d)
        first = r["decisions"][0]
        model, stg, ser, scen = key_of(first, s)
        if a.decision_only and ser != "NA":
            continue
        if scen in TEMPORAL:
            cyc_ms.setdefault((model, stg), []).extend(r["cycles"])
            cyc_mss.setdefault((model, stg, scen), []).extend(r["cycles"])

    rows = []
    for (model, stg), decs in sorted(by_ms.items(), key=lambda x: str(x[0])):
        rows.append({"model": model, "strategy_label": stg,
                     **pool(decs), **lat(cyc_ms.get((model, stg), [])),
                     **so_stats(decs),
                     "input_tokens_total": sum(
                         c.get("usage_input_tokens") or 0
                         for c in cyc_ms.get((model, stg), [])),
                     "output_tokens_total": sum(
                         c.get("usage_output_tokens") or 0
                         for c in cyc_ms.get((model, stg), []))})
    write_csv(os.path.join(a.out_dir, "paper_decision_models_temporal.csv"),
              rows, ["model", "strategy_label", "n_decisions",
                     "overall_accuracy", "fp_rate", "fn_rate",
                     "candidate_accuracy", "timely_accuracy",
                     "deadline_miss_decisions", "n_cycles",
                     "latency_mean_ms", "latency_p95_ms",
                     "p_allow_mean", "p_mark_mean",
                     "systemone_confidence_mean",
                     "input_tokens_total", "output_tokens_total"])

    rows = [{"model": m, "strategy_label": st, "scenario": sc,
             **pool(d), **lat(cyc_mss.get((m, st, sc), []))}
            for (m, st, sc), d in sorted(by_mss.items(), key=lambda x: str(x[0]))]
    write_csv(os.path.join(a.out_dir, "paper_decision_models_by_scenario.csv"),
              rows, ["model", "strategy_label", "scenario", "n_decisions",
                     "overall_accuracy", "fp_rate", "fn_rate",
                     "candidate_accuracy", "timely_accuracy",
                     "n_cycles", "latency_mean_ms", "latency_p95_ms"])

    rows = [{"model": m, "strategy_label": st, "phase": ph, **pool(d)}
            for (m, st, ph), d in sorted(by_phase.items(), key=lambda x: str(x[0]))]
    write_csv(os.path.join(a.out_dir, "paper_decision_models_F_phases.csv"),
              rows, ["model", "strategy_label", "phase", "n_decisions",
                     "overall_accuracy", "fp_rate", "fn_rate",
                     "candidate_accuracy", "timely_accuracy"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
