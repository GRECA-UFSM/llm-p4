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

from __future__ import annotations
import argparse, csv, glob, json, os, re, sys
from collections import defaultdict
from typing import Dict, List, Optional, Tuple


def _ensure_parent(path):
    """Create the parent directory of an output path before writing it."""
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)



# ── phase → episode mapping ────────────────────────────────────────
EPISODE_RE = re.compile(r"_(\d+)$")

def episode_of(phase: str) -> Optional[int]:
    """Extract episode number from phase name suffix (_1, _2, ...).
    Returns None for phases without an episode suffix (e.g. recovery)."""
    if not phase:
        return None
    m = EPISODE_RE.search(phase)
    if m:
        return int(m.group(1))
    return None


def phase_kind(phase: str) -> str:
    """Classify phase into a coarse kind for FP/FN scoping."""
    if not phase:
        return "unknown"
    p = phase.lower()
    if p.startswith("sustained_elephant") or p == "sustained":
        return "elephant_sustained"
    if p.startswith("warmup") or p == "elephant_warmup":
        return "warmup"
    if p.startswith("mice") or p == "mice_only":
        return "mice"
    if p.startswith("recovery"):
        return "recovery"
    if p.startswith("burst") or p.startswith("post_burst"):
        return "burst"
    return "other"


# ── ledger loading ─────────────────────────────────────────────────
def load_ledger(run_dir: str) -> Tuple[List[dict], dict]:
    """Return (operational_records_sorted_by_timestamp, manifest_dict)."""
    lp = os.path.join(run_dir, "ledger.jsonl")
    if not os.path.exists(lp):
        return [], {}
    recs = []
    with open(lp) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("phase_type") != "operational":
                continue
            if r.get("flow_id") is None:
                continue
            recs.append(r)
    recs.sort(key=lambda r: (r.get("timestamp", 0), r.get("cycle_id", 0)))
    mf = os.path.join(run_dir, "manifest.json")
    manifest = {}
    if os.path.exists(mf):
        with open(mf) as f:
            manifest = json.load(f)
    return recs, manifest


# ── main computation ───────────────────────────────────────────────
def compute(recs: List[dict], manifest: dict) -> dict:
    """Compute all derived metrics for a single run."""
    if not recs:
        return {"empty": True}

    # Use the first operational timestamp as t0
    t0 = recs[0].get("timestamp", 0)
    ctx = manifest.get("context") or recs[0].get("context", "?")

    # Group records by elephant episode for activation_delay
    # Episode boundaries: first record per episode (entry into sustained_*)
    # First mark per episode:
    first_sustained_t: Dict[int, float] = {}   # episode → t when ground truth first becomes mark
    first_mark_t: Dict[Tuple[int, int], float] = {}  # (flow_id, episode) → t of first mark
    first_correct_mark_t: Dict[Tuple[int, int], float] = {}
    cycles_per_episode: Dict[int, set] = defaultdict(set)

    # Counters scoped by phase kind & episode
    per_episode_fn = defaultdict(int)
    per_episode_post_warmup_recs = defaultdict(int)
    per_episode_post_warmup_correct_mark = defaultdict(int)
    mice_total = 0; mice_fp = 0
    warmup_total = 0; warmup_fp = 0
    stale_mem_records = 0; stale_mem_fp = 0

    for r in recs:
        phase = r.get("scenario_phase", "")
        kind = phase_kind(phase)
        ep = episode_of(phase)
        gt = r.get("ground_truth_action")
        pred = r.get("parsed_action")
        flow_id = r.get("flow_id")
        ts = r.get("timestamp", 0)
        cyc = r.get("cycle_id", 0)
        em = r.get("em") or {}

        if ep is not None:
            cycles_per_episode[ep].add(cyc)

        # Track first time gt=mark per episode
        if gt == "mark" and kind == "elephant_sustained" and ep is not None:
            if ep not in first_sustained_t:
                first_sustained_t[ep] = ts

        # Track first mark prediction per (flow, episode)
        if pred == "mark" and ep is not None:
            key = (flow_id, ep)
            if key not in first_mark_t:
                first_mark_t[key] = ts
            # First CORRECT mark (gt also = mark)
            if gt == "mark" and key not in first_correct_mark_t:
                first_correct_mark_t[key] = ts

        # post_warmup metrics: only inside sustained_elephant_* with gt=mark
        if kind == "elephant_sustained" and gt == "mark" and ep is not None:
            per_episode_post_warmup_recs[ep] += 1
            if pred == "mark":
                per_episode_post_warmup_correct_mark[ep] += 1
            elif pred == "allow":
                per_episode_fn[ep] += 1

        # FP scopes
        if kind == "mice" and gt == "allow":
            mice_total += 1
            if pred == "mark":
                mice_fp += 1
        if kind == "warmup" and gt == "allow":
            warmup_total += 1
            if pred == "mark":
                warmup_fp += 1

        # stale_memory_fp: only for EM, only when prediction is mark inside
        # mice/warmup AND retrieved memory contained any "mark" previous_action
        if ctx == "EM" and kind in ("mice", "warmup") and gt == "allow":
            prev_actions = em.get("retrieved_previous_actions") or []
            if any(a == "mark" for a in prev_actions):
                stale_mem_records += 1
                if pred == "mark":
                    stale_mem_fp += 1

    # Activation delay per episode: time / windows from first gt=mark to first
    # CORRECT mark prediction. We pick the earliest correct mark across flows
    # in that episode (G has a single elephant flow, so this is unambiguous).
    activation = {}
    cycle_ids_sorted_per_ep = {ep: sorted(s) for ep, s in cycles_per_episode.items()}
    for ep, t_start in first_sustained_t.items():
        candidates = [t for (fid, e), t in first_correct_mark_t.items() if e == ep]
        if not candidates:
            activation[ep] = {"activation_delay_s": None,
                              "activation_delay_windows": None}
            continue
        t_first = min(candidates)
        delay_s = round(t_first - t_start, 2)
        # Windows = number of operational cycles from t_start (inclusive) to t_first
        # Use cycle_ids that fall inside [t_start, t_first]
        cycles_in_window = sum(1 for r in recs
                               if t_start <= r.get("timestamp", 0) <= t_first
                               and episode_of(r.get("scenario_phase","")) == ep)
        # cycles_in_window counts records, not unique cycles — convert
        unique_cycles = len({r.get("cycle_id") for r in recs
                             if t_start <= r.get("timestamp", 0) <= t_first
                             and episode_of(r.get("scenario_phase","")) == ep})
        activation[ep] = {
            "activation_delay_s": max(delay_s, 0.0),
            "activation_delay_windows": unique_cycles,
        }

    # Reactivation = activation for episode 2
    reactivation = activation.get(2, {"activation_delay_s": None,
                                       "activation_delay_windows": None})

    # Aggregate post_warmup metrics per episode + total
    post_warmup = {}
    for ep, total in per_episode_post_warmup_recs.items():
        if total == 0:
            continue
        fn = per_episode_fn[ep]
        cm = per_episode_post_warmup_correct_mark[ep]
        post_warmup[ep] = {
            "post_warmup_records": total,
            "post_warmup_fn_count": fn,
            "post_warmup_fn_rate": round(fn/total, 4),
            "post_warmup_correct_mark_rate": round(cm/total, 4),
        }
    total_recs = sum(per_episode_post_warmup_recs.values())
    total_fn = sum(per_episode_fn.values())
    total_cm = sum(per_episode_post_warmup_correct_mark.values())
    overall_post_warmup = {
        "post_warmup_records": total_recs,
        "post_warmup_fn_count": total_fn,
        "post_warmup_fn_rate": round(total_fn/total_recs, 4) if total_recs else None,
        "post_warmup_correct_mark_rate": round(total_cm/total_recs, 4) if total_recs else None,
    }

    return {
        "empty": False,
        "context": ctx,
        "strategy": manifest.get("strategy") or recs[0].get("strategy"),
        "model": manifest.get("model") or recs[0].get("model_id"),
        "scenario": recs[0].get("scenario_id"),
        "run_id": recs[0].get("run_id"),
        "memory_k": manifest.get("memory_k") if ctx == "EM" else None,
        "window_size": manifest.get("window_size") if ctx == "SW" else None,
        "first_sustained_at_s": {ep: round(t-t0, 2)
                                  for ep, t in first_sustained_t.items()},
        "activation": activation,
        "reactivation_delay_s": reactivation["activation_delay_s"],
        "reactivation_delay_windows": reactivation["activation_delay_windows"],
        "post_warmup_per_episode": post_warmup,
        "post_warmup_overall": overall_post_warmup,
        "mice_records": mice_total,
        "mice_fp": mice_fp,
        "mice_fp_rate": round(mice_fp/mice_total, 4) if mice_total else None,
        "warmup_records": warmup_total,
        "warmup_fp": warmup_fp,
        "warmup_fp_rate": round(warmup_fp/warmup_total, 4) if warmup_total else None,
        "stale_memory_records": stale_mem_records,
        "stale_memory_fp": stale_mem_fp,
        "stale_memory_fp_rate": (round(stale_mem_fp/stale_mem_records, 4)
                                  if stale_mem_records else None),
    }


# ── output formatting ──────────────────────────────────────────────
def print_summary(metrics: dict, run_dir: str):
    if metrics.get("empty"):
        print(f"  {run_dir}: empty ledger"); return
    ctx = metrics["context"]; strat = metrics["strategy"]; mdl = metrics["model"]
    print(f"\n=== {run_dir} ===")
    print(f"  scenario={metrics['scenario']} ctx={ctx} strat={strat} model={mdl}")
    if ctx == "EM":
        print(f"  memory_k={metrics['memory_k']}")
    elif ctx == "SW":
        print(f"  window_size={metrics['window_size']}")

    print(f"  first sustained_elephant onsets (s from t0): "
          f"{metrics['first_sustained_at_s']}")
    for ep, a in metrics["activation"].items():
        print(f"  episode {ep}: activation_delay={a['activation_delay_s']}s "
              f"({a['activation_delay_windows']} windows)")
    print(f"  REACTIVATION (ep 2): {metrics['reactivation_delay_s']}s "
          f"/ {metrics['reactivation_delay_windows']} windows")
    print(f"  post_warmup overall: "
          f"FN={metrics['post_warmup_overall']['post_warmup_fn_count']}/"
          f"{metrics['post_warmup_overall']['post_warmup_records']} "
          f"(rate={metrics['post_warmup_overall']['post_warmup_fn_rate']}), "
          f"correct_mark_rate="
          f"{metrics['post_warmup_overall']['post_warmup_correct_mark_rate']}")
    for ep, pw in metrics["post_warmup_per_episode"].items():
        print(f"    ep {ep}: FN={pw['post_warmup_fn_count']}/"
              f"{pw['post_warmup_records']} (rate={pw['post_warmup_fn_rate']})")
    print(f"  mice_fp_rate    = {metrics['mice_fp_rate']} "
          f"({metrics['mice_fp']}/{metrics['mice_records']})")
    print(f"  warmup_fp_rate  = {metrics['warmup_fp_rate']} "
          f"({metrics['warmup_fp']}/{metrics['warmup_records']})")
    if ctx == "EM":
        print(f"  stale_mem_fp_rate = {metrics['stale_memory_fp_rate']} "
              f"({metrics['stale_memory_fp']}/{metrics['stale_memory_records']})")


CSV_COLUMNS = [
    "run_id", "scenario", "context", "strategy", "model",
    "memory_k", "window_size",
    "ep1_activation_delay_s", "ep1_activation_delay_windows",
    "ep2_activation_delay_s", "ep2_activation_delay_windows",
    "reactivation_delay_s", "reactivation_delay_windows",
    "post_warmup_records", "post_warmup_fn_count", "post_warmup_fn_rate",
    "post_warmup_correct_mark_rate",
    "ep1_post_warmup_fn_rate", "ep2_post_warmup_fn_rate",
    "mice_records", "mice_fp", "mice_fp_rate",
    "warmup_records", "warmup_fp", "warmup_fp_rate",
    "stale_memory_records", "stale_memory_fp", "stale_memory_fp_rate",
]

def to_csv_row(m: dict) -> dict:
    if m.get("empty"):
        return {}
    a = m["activation"]
    pw = m["post_warmup_per_episode"]
    pwo = m["post_warmup_overall"]
    def get(d, k, default=None):
        return d.get(k, default) if isinstance(d, dict) else default
    return {
        "run_id": m["run_id"], "scenario": m["scenario"],
        "context": m["context"], "strategy": m["strategy"], "model": m["model"],
        "memory_k": m["memory_k"], "window_size": m["window_size"],
        "ep1_activation_delay_s": get(a.get(1, {}), "activation_delay_s"),
        "ep1_activation_delay_windows": get(a.get(1, {}), "activation_delay_windows"),
        "ep2_activation_delay_s": get(a.get(2, {}), "activation_delay_s"),
        "ep2_activation_delay_windows": get(a.get(2, {}), "activation_delay_windows"),
        "reactivation_delay_s": m["reactivation_delay_s"],
        "reactivation_delay_windows": m["reactivation_delay_windows"],
        "post_warmup_records": pwo["post_warmup_records"],
        "post_warmup_fn_count": pwo["post_warmup_fn_count"],
        "post_warmup_fn_rate": pwo["post_warmup_fn_rate"],
        "post_warmup_correct_mark_rate": pwo["post_warmup_correct_mark_rate"],
        "ep1_post_warmup_fn_rate": get(pw.get(1, {}), "post_warmup_fn_rate"),
        "ep2_post_warmup_fn_rate": get(pw.get(2, {}), "post_warmup_fn_rate"),
        "mice_records": m["mice_records"], "mice_fp": m["mice_fp"],
        "mice_fp_rate": m["mice_fp_rate"],
        "warmup_records": m["warmup_records"], "warmup_fp": m["warmup_fp"],
        "warmup_fp_rate": m["warmup_fp_rate"],
        "stale_memory_records": m["stale_memory_records"],
        "stale_memory_fp": m["stale_memory_fp"],
        "stale_memory_fp_rate": m["stale_memory_fp_rate"],
    }


def main():
    ap = argparse.ArgumentParser(description="Compute EM/SW/SO derived metrics")
    ap.add_argument("paths", nargs="*",
                    help="Run directories (each must contain ledger.jsonl). "
                         "Globs are allowed.")
    ap.add_argument("--batch", default=None,
                    help="Walk a results/ root and process every subdir that "
                         "contains a ledger.jsonl")
    ap.add_argument("--csv", default=None,
                    help="Write rows to this CSV file (one row per run)")
    ap.add_argument("--json", default=None,
                    help="Write raw metrics list as JSON")
    args = ap.parse_args()

    targets = []
    if args.batch:
        for d in sorted(os.listdir(args.batch)):
            full = os.path.join(args.batch, d)
            if os.path.isdir(full) and os.path.exists(
                    os.path.join(full, "ledger.jsonl")):
                targets.append(full)
    for p in args.paths:
        if any(c in p for c in "*?["):
            targets.extend(sorted(glob.glob(p)))
        else:
            targets.append(p)
    targets = [t for t in targets if os.path.isdir(t)]

    if not targets:
        print("No run directories found.", file=sys.stderr)
        sys.exit(1)

    all_metrics = []
    rows = []
    for t in targets:
        recs, manifest = load_ledger(t)
        m = compute(recs, manifest)
        m["_run_dir"] = t
        all_metrics.append(m)
        print_summary(m, t)
        if not m.get("empty"):
            rows.append(to_csv_row(m))

    if args.csv and rows:
        _ensure_parent(args.csv)
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
            w.writeheader()
            for r in rows: w.writerow(r)
        print(f"\nCSV: {args.csv}")
    if args.json:
        _ensure_parent(args.json)
        with open(args.json, "w") as f:
            json.dump(all_metrics, f, indent=2, default=str)
        print(f"JSON: {args.json}")


if __name__ == "__main__":
    main()
