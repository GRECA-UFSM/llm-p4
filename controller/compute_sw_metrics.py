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
import argparse, csv, json, os, statistics, sys
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

def _ensure_parent(path):
    """Create the parent directory of an output path.

    Writing only at the end of a long job and failing because the directory
    does not exist throws away the work.
    """
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)



# ── per-scenario phase ground-truth start times for delay metrics ────
# When the ground truth flips from allow → mark (activation), or from
# mark → allow (reversion), we need the EXPECTED transition time.
# These are derived from scenarios.json. Times are in seconds since
# the experiment's traffic start (which the controller marks via the
# `_ready_for_traffic` file; we approximate it as ledger t0).
# The key is the scenario_id; the value is a list of transitions:
#   {"t_s": <expected ground-truth-flip time>, "to": "mark"|"allow",
#    "phase_target": <the phase inside which the first flip is expected>}
SCENARIO_TRANSITIONS = {
    "D_burst_short":   [],  # no allow→mark expected (burst is too short)
    "E_sequential":    [
        # mice 30s → elephant 70s. Ground truth flips to "mark" once the
        # elephant has run long enough to satisfy thr_dur_s (~45s mark
        # depending on phases.json). We keep this as None and let the
        # ledger drive: activation = first_correct_mark - first_phase_with_gt_mark
        {"to": "mark"},
    ],
    "F_alternating":   [
        {"to": "mark"},   # ep1 activation
        {"to": "allow"},  # ep1 reversion
        {"to": "mark"},   # ep2 activation
        {"to": "allow"},  # ep2 reversion
    ],
    "G_recurring_elephant": [
        {"to": "mark"},
        {"to": "allow"},
        {"to": "mark"},
        {"to": "allow"},
    ],
}


def load_cycles(run_dir: str) -> List[dict]:
    """One record per telemetry cycle. This is the ONLY source of cycle
    latency: aggregating the per-decision rows would count a two-flow cycle
    twice and would measure the backend HTTP call, not the controller cycle."""
    cp = os.path.join(run_dir, "cycles.jsonl")
    out = []
    if not os.path.exists(cp):
        return out
    with open(cp) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def cycle_latency_stats(cycles: List[dict]) -> dict:
    seen, lat = set(), []
    for c in cycles:
        key = (c.get("run_id"), c.get("cycle_id"))
        if key in seen:
            continue
        seen.add(key)
        v = c.get("cycle_latency_ms")
        if isinstance(v, (int, float)):
            lat.append(float(v))
    if not lat:
        return {"n_cycles": 0, "latency_mean_ms": None, "latency_std_ms": None,
                "latency_median_ms": None, "latency_p95_ms": None,
                "latency_p99_ms": None}
    return {
        "n_cycles": len(lat),
        "latency_mean_ms": round(statistics.mean(lat), 1),
        "latency_std_ms": round(statistics.pstdev(lat), 1) if len(lat) > 1 else 0.0,
        "latency_median_ms": round(statistics.median(lat), 1),
        "latency_p95_ms": round(percentile(lat, 0.95), 1),
        "latency_p99_ms": round(percentile(lat, 0.99), 1),
    }


def load_run(run_dir: str) -> Tuple[List[dict], dict]:
    lp = os.path.join(run_dir, "ledger.jsonl")
    if not os.path.exists(lp):
        return [], {}
    recs = []
    with open(lp) as f:
        for line in f:
            line = line.strip()
            if not line: continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("phase_type") != "operational": continue
            if r.get("flow_id") is None: continue
            recs.append(r)
    recs.sort(key=lambda r: (r.get("timestamp", 0), r.get("cycle_id", 0)))
    mf = os.path.join(run_dir, "manifest.json")
    manifest = {}
    if os.path.exists(mf):
        with open(mf) as f:
            manifest = json.load(f)
    return recs, manifest


def derive_strategy_label(rec: dict, manifest: dict) -> str:
    """Prefer the in-record value (new runs) → manifest → reconstruct.
    WA is NOT a supported context: any record claiming context=WA is
    treated as legacy and gets a 'LEGACY_WA' label so it can be filtered
    out, never silently merged with SO/SW/EM results."""
    sl = rec.get("strategy_label") or manifest.get("strategy_label")
    if sl: return sl
    ctx = rec.get("context_impl") or rec.get("context") or manifest.get("context")
    ws = rec.get("window_size") or manifest.get("window_size")
    mk = rec.get("memory_k") or manifest.get("memory_k")
    if ctx == "SW": return f"SW_N{ws}"
    if ctx == "EM": return f"EM_K{mk}"
    if ctx == "WA": return f"LEGACY_WA_N{ws}"
    return "SO"


def derive_serialization(rec: dict, manifest: dict) -> str:
    s = rec.get("serialization") or manifest.get("serialization")
    if s: return s
    return "AF" if (rec.get("strategy") or manifest.get("strategy")) == "S1" else "RF"


def derive_context_version(rec: dict, manifest: dict) -> str:
    """Distinguish old-SW (mean) from new-SW (sequence). For runs where
    this field is absent, default to 'unknown' so analysis pipelines can
    filter them out — never silently merge with new SW."""
    cv = rec.get("context_version") or manifest.get("context_version")
    return cv or "unknown"


# ── CSV columns (per-cycle raw) ─────────────────────────────────────
RAW_COLS = [
    "run_id", "scenario", "model",
    "context_impl", "context_version", "strategy_label",
    "serialization", "window_size", "memory_k",
    "cycle_id", "timestamp_s", "flow_id", "phase",
    "current_mbps", "mbps_window", "dur_s",
    "thr_mbps", "thr_dur_s",
    # ── Pre-computed boolean checks (NEW)
    "current_above_thr", "dur_above_thr", "above_thr_window",
    "window_sustained", "policy_rule_mark",
    "expected_action", "predicted_action",
    "correct", "error_type",
    # ── Policy-consistency between LLM action and policy_rule_mark (NEW; SW only)
    "policy_consistent", "error_subtype",
    "latency_ms", "valid_json", "schema_valid",
]


def to_raw_row(rec: dict, manifest: dict, t0: float) -> dict:
    sl = derive_strategy_label(rec, manifest)
    ctx = rec.get("context_impl") or rec.get("context") or manifest.get("context")
    ser = derive_serialization(rec, manifest)
    cv = derive_context_version(rec, manifest)
    fc = rec.get("features_current") or {}
    mw = rec.get("mbps_window_oldest_to_newest") or (rec.get("sw") or {}).get(
        "sw_window_mbps_oldest_to_newest")
    cur_mbps = rec.get("current_mbps") if rec.get("current_mbps") is not None else fc.get("mbps")
    raw_resp = rec.get("llm_raw_response") or ""
    valid_json = bool(raw_resp) and rec.get("parsed_action") is not None
    schema_valid = bool(rec.get("validation_passed"))
    return {
        "run_id": rec.get("run_id"),
        "scenario": rec.get("scenario_id"),
        "model": rec.get("model_id"),
        "context_impl": ctx,
        "context_version": cv,
        "strategy_label": sl,
        "serialization": ser,
        "window_size": rec.get("window_size") or manifest.get("window_size"),
        "memory_k": rec.get("memory_k") or manifest.get("memory_k"),
        "cycle_id": rec.get("cycle_id"),
        "timestamp_s": round(rec.get("timestamp", 0) - t0, 2),
        "flow_id": rec.get("flow_id"),
        "phase": rec.get("scenario_phase"),
        "current_mbps": cur_mbps,
        "mbps_window": json.dumps(mw) if mw is not None else "",
        "dur_s": fc.get("dur_s"),
        "thr_mbps": rec.get("thr_mbps_policy"),
        "thr_dur_s": rec.get("thr_dur_s_policy"),
        # Pre-computed boolean checks (may be absent in legacy ledgers)
        "current_above_thr": rec.get("current_above_thr"),
        "dur_above_thr":     rec.get("dur_above_thr"),
        "above_thr_window":  json.dumps(rec.get("above_thr_window"))
                             if rec.get("above_thr_window") is not None else "",
        "window_sustained":  rec.get("window_sustained"),
        "policy_rule_mark":  rec.get("policy_rule_mark"),
        "expected_action": rec.get("ground_truth_action"),
        "predicted_action": rec.get("parsed_action"),
        "correct": rec.get("is_correct"),
        "error_type": rec.get("error_type"),
        "policy_consistent": rec.get("policy_consistent"),
        "error_subtype": rec.get("error_subtype") or "",
        "latency_ms": rec.get("llm_latency_ms"),
        "valid_json": valid_json,
        "schema_valid": schema_valid,
    }


# ── aggregated metrics ──────────────────────────────────────────────
def percentile(xs: List[float], p: float) -> Optional[float]:
    if not xs: return None
    xs = sorted(xs)
    k = (len(xs)-1) * p
    f, c = int(k), min(int(k)+1, len(xs)-1)
    if f == c: return xs[f]
    return xs[f] + (xs[c]-xs[f]) * (k-f)


def aggregate_run(recs: List[dict], manifest: dict) -> Optional[dict]:
    if not recs:
        return None
    t0 = recs[0].get("timestamp", 0)
    scenario = recs[0].get("scenario_id")
    sl = derive_strategy_label(recs[0], manifest)
    ser = derive_serialization(recs[0], manifest)
    cv = derive_context_version(recs[0], manifest)
    ctx = recs[0].get("context_impl") or recs[0].get("context") or manifest.get("context")

    by_phase = defaultdict(lambda: {"total": 0, "correct": 0, "fp": 0, "fn": 0,
                                     "policy_total": 0, "policy_consistent": 0,
                                     "policy_inconsistent_mark": 0,
                                     "policy_inconsistent_allow": 0})
    latencies, valid_jsons, schema_valids = [], [], []
    overall = {"total": 0, "correct": 0, "fp": 0, "fn": 0}
    # Policy-consistency counters (only populated where the ledger has policy_consistent)
    pc_total = 0
    pc_consistent = 0
    pc_inconsistent_mark = 0
    pc_inconsistent_allow = 0

    # For activation/reversion delays: per-flow timeline of (t_rel, gt, pred)
    timelines: Dict[int, List[Tuple[float, str, str, str]]] = defaultdict(list)
    cand_ok = cand_tot = timely_ok = timely_tot = dl_miss = 0

    for r in recs:
        ph = r.get("scenario_phase") or "unknown"
        gt = r.get("ground_truth_action")
        # An action the controller rejected cannot end an activation or
        # reversion delay: operationally it never took effect.
        pred = (r.get("parsed_action")
                if r.get("validation_passed", True) else None)
        et = r.get("error_type")
        lat = None   # cycle latency comes from cycles.jsonl, not per-decision rows
        rid = r.get("flow_id")
        ts = r.get("timestamp", 0) - t0

        # A row without ground truth is not a decision opportunity (e.g. a
        # synthetic empty-response row). Counting it inflates n_decisions.
        if gt is None:
            continue

        # Two independent qualities (protocol amendment):
        #   candidate: did the decision match the policy at all?
        #   timely   : was it also usable inside the telemetry period?
        _timely = r.get("timely_decision", True)
        _cand = r.get("candidate_action_correct")
        if _cand is not None:
            cand_tot += 1
            if _cand: cand_ok += 1
        if _timely:
            timely_tot += 1
            if r.get("effective_correct"): timely_ok += 1
        else:
            dl_miss += 1

        bp = by_phase[ph]
        bp["total"] += 1
        overall["total"] += 1
        # error_type emitted by the controller's ScenarioMgr.classify():
        #   "correct"      → action matches expected
        #   "fp_mark"      → predicted=mark, expected=allow
        #   "fn"           → predicted=allow, expected=mark
        #   "no_gt"        → no ground truth for this phase/flow
        #   "other_error"  → catch-all (rare; e.g. drop attempt)
        # Legacy traces may have used "FP"/"FN" — we accept both forms.
        if et == "correct":
            bp["correct"] += 1; overall["correct"] += 1
        elif et in ("fp_mark", "FP"):
            bp["fp"] += 1; overall["fp"] += 1
        elif et in ("fn", "FN"):
            bp["fn"] += 1; overall["fn"] += 1
        if lat is not None: latencies.append(lat)
        valid_jsons.append(bool(r.get("llm_raw_response")) and pred is not None)
        schema_valids.append(bool(r.get("validation_passed")))
        if rid is not None:
            timelines[rid].append((ts, gt, pred, ph))

        # Policy-consistency (SW only; absent for SO/EM)
        pc = r.get("policy_consistent")
        es = r.get("error_subtype") or ""
        if pc is not None:
            pc_total += 1
            bp["policy_total"] += 1
            if pc:
                pc_consistent += 1
                bp["policy_consistent"] += 1
            else:
                if es == "policy_inconsistent_mark":
                    pc_inconsistent_mark += 1
                    bp["policy_inconsistent_mark"] += 1
                elif es == "policy_inconsistent_allow":
                    pc_inconsistent_allow += 1
                    bp["policy_inconsistent_allow"] += 1

    # activation/reversion delays — compute per-transition.
    # Activation = first time pred=mark with gt=mark, after a window where gt
    # changed from allow to mark. Reversion = symmetric.
    activations, reversions = [], []
    for fid, tl in timelines.items():
        prev_gt = None
        pending = None  # ("mark"|"allow", t_flip)
        for (t, gt, pred, ph) in tl:
            if gt is None:
                continue
            if prev_gt is not None and gt != prev_gt:
                # ground-truth transition detected
                pending = (gt, t)
            if pending is not None:
                target_gt, t_flip = pending
                if pred == target_gt and gt == target_gt:
                    delay = t - t_flip
                    if target_gt == "mark":
                        activations.append(delay)
                    else:
                        reversions.append(delay)
                    pending = None
            prev_gt = gt

    # Per-phase rates
    accuracy_by_phase = {}
    fp_by_phase = {}
    fn_by_phase = {}
    policy_consistency_by_phase = {}
    policy_inconsistent_mark_by_phase = {}
    policy_inconsistent_allow_by_phase = {}
    for ph, bp in by_phase.items():
        n = bp["total"]
        if not n: continue
        accuracy_by_phase[ph] = round(bp["correct"]/n, 4)
        fp_by_phase[ph] = round(bp["fp"]/n, 4)
        fn_by_phase[ph] = round(bp["fn"]/n, 4)
        pn = bp["policy_total"]
        if pn:
            policy_consistency_by_phase[ph] = round(bp["policy_consistent"]/pn, 4)
            policy_inconsistent_mark_by_phase[ph] = round(bp["policy_inconsistent_mark"]/pn, 4)
            policy_inconsistent_allow_by_phase[ph] = round(bp["policy_inconsistent_allow"]/pn, 4)

    # Scenario-specific helpers
    burst_fp = post_burst_fp = None
    if scenario == "D_burst_short":
        burst_fp = fp_by_phase.get("burst")
        post_burst_fp = fp_by_phase.get("post_burst")
    elephant_sustained_fn = elephant_sustained_fn_rate = None
    first_mark_t = None
    if scenario == "E_sequential":
        bp = by_phase.get("elephant_sustained", {})
        if bp.get("total"):
            elephant_sustained_fn = bp["fn"]
            elephant_sustained_fn_rate = round(bp["fn"]/bp["total"], 4)
        for fid, tl in timelines.items():
            for (t, gt, pred, ph) in tl:
                if gt == "mark" and pred == "mark":
                    first_mark_t = t if first_mark_t is None else min(first_mark_t, t)
                    break

    n = overall["total"]
    return {
        "run_id": recs[0].get("run_id"),
        "scenario": scenario,
        "model": recs[0].get("model_id"),
        "context_impl": ctx,
        "context_version": cv,
        "strategy_label": sl,
        "serialization": ser,
        "window_size": recs[0].get("window_size") or manifest.get("window_size"),
        "memory_k": recs[0].get("memory_k") or manifest.get("memory_k"),
        "n_decisions": n,
        "overall_accuracy": round(overall["correct"]/n, 4) if n else None,
        "fp_rate": round(overall["fp"]/n, 4) if n else None,
        "fn_rate": round(overall["fn"]/n, 4) if n else None,
        "accuracy_by_phase": json.dumps(accuracy_by_phase),
        "fp_by_phase": json.dumps(fp_by_phase),
        "fn_by_phase": json.dumps(fn_by_phase),
        "activation_count": len(activations),
        "activation_delay_mean_s": round(statistics.mean(activations), 3) if activations else None,
        "activation_delay_std_s": round(statistics.pstdev(activations), 3) if len(activations) > 1 else None,
        "reversion_count": len(reversions),
        "reversion_delay_mean_s": round(statistics.mean(reversions), 3) if reversions else None,
        "reversion_delay_std_s": round(statistics.pstdev(reversions), 3) if len(reversions) > 1 else None,
        # latency filled in from cycles.jsonl by the caller
        "latency_mean_ms": None, "latency_std_ms": None,
        "latency_median_ms": None, "latency_p95_ms": None,
        "latency_p99_ms": None, "n_cycles": 0,
        "candidate_accuracy": (round(cand_ok / cand_tot, 4) if cand_tot else None),
        "candidate_decisions": cand_tot,
        "timely_accuracy": (round(timely_ok / timely_tot, 4) if timely_tot else None),
        "timely_decisions": timely_tot,
        "deadline_miss_decisions": dl_miss,
        "valid_json_rate": round(sum(valid_jsons)/len(valid_jsons), 4) if valid_jsons else None,
        "schema_valid_rate": round(sum(schema_valids)/len(schema_valids), 4) if schema_valids else None,
        # ── Policy consistency (NEW; SW only — None for SO/EM)
        "policy_decisions_total": pc_total,
        "policy_consistency_rate": round(pc_consistent/pc_total, 4) if pc_total else None,
        "policy_inconsistent_mark_count": pc_inconsistent_mark,
        "policy_inconsistent_allow_count": pc_inconsistent_allow,
        "policy_inconsistent_mark_rate": round(pc_inconsistent_mark/pc_total, 4) if pc_total else None,
        "policy_inconsistent_allow_rate": round(pc_inconsistent_allow/pc_total, 4) if pc_total else None,
        "policy_consistency_by_phase": json.dumps(policy_consistency_by_phase),
        "policy_inconsistent_mark_by_phase": json.dumps(policy_inconsistent_mark_by_phase),
        "policy_inconsistent_allow_by_phase": json.dumps(policy_inconsistent_allow_by_phase),
        # Scenario-specific
        "D_burst_fp_rate": burst_fp,
        "D_post_burst_fp_rate": post_burst_fp,
        "E_elephant_sustained_fn": elephant_sustained_fn,
        "E_elephant_sustained_fn_rate": elephant_sustained_fn_rate,
        "E_first_mark_time_s": first_mark_t,
    }


AGG_COLS = [
    "run_id", "scenario", "model",
    "context_impl", "context_version", "strategy_label",
    "serialization", "window_size", "memory_k",
    "n_decisions", "overall_accuracy", "fp_rate", "fn_rate",
    "accuracy_by_phase", "fp_by_phase", "fn_by_phase",
    "activation_count", "activation_delay_mean_s", "activation_delay_std_s",
    "reversion_count", "reversion_delay_mean_s", "reversion_delay_std_s",
    "candidate_accuracy", "candidate_decisions", "timely_accuracy",
    "timely_decisions", "deadline_miss_decisions", "deadline_miss_count",
    "deadline_miss_rate", "overload_regime",
    "n_cycles", "latency_mean_ms", "latency_std_ms", "latency_median_ms",
    "latency_p95_ms", "latency_p99_ms", "valid_json_rate", "schema_valid_rate",
    # ── Policy consistency (NEW; SW only)
    "policy_decisions_total", "policy_consistency_rate",
    "policy_inconsistent_mark_count", "policy_inconsistent_allow_count",
    "policy_inconsistent_mark_rate", "policy_inconsistent_allow_rate",
    "policy_consistency_by_phase",
    "policy_inconsistent_mark_by_phase", "policy_inconsistent_allow_by_phase",
    # Scenario-specific
    "D_burst_fp_rate", "D_post_burst_fp_rate",
    "E_elephant_sustained_fn", "E_elephant_sustained_fn_rate", "E_first_mark_time_s",
]


def main():
    ap = argparse.ArgumentParser(description="SW/WA/SO/EM CSV exporters")
    ap.add_argument("paths", nargs="*",
                    help="Run directories (each must have ledger.jsonl)")
    ap.add_argument("--batch", default=None,
                    help="Walk a results/ root; process every subdir with a ledger")
    ap.add_argument("--raw-csv", default=None,
                    help="Per-cycle raw CSV output")
    ap.add_argument("--agg-csv", default=None,
                    help="Per-run aggregated CSV output")
    ap.add_argument("--scenarios", default=None,
                    help="Comma-separated filter, e.g. 'D_burst_short,E_sequential'")
    ap.add_argument("--include-legacy-wa", action="store_true",
                    help="Include legacy WA (mean-based) runs in the output. "
                         "By default they are skipped — WA is not part of the "
                         "experimental campaign and must not be mixed with "
                         "SO/SW/EM results.")
    args = ap.parse_args()

    targets = []
    if args.batch:
        for d in sorted(os.listdir(args.batch)):
            full = os.path.join(args.batch, d)
            if os.path.isdir(full) and os.path.exists(os.path.join(full, "ledger.jsonl")):
                targets.append(full)
    targets.extend([p for p in args.paths if os.path.isdir(p)])
    if not targets:
        print("No run directories found.", file=sys.stderr); sys.exit(1)

    scen_filter = set(args.scenarios.split(",")) if args.scenarios else None

    raw_rows: List[dict] = []
    agg_rows: List[dict] = []
    skipped_legacy = 0
    excluded_invalid = 0
    for t in targets:
        recs, manifest = load_run(t)
        if not recs:
            print(f"  skip empty: {t}", file=sys.stderr); continue
        # Skip WA legacy runs unless explicitly requested
        ctx = recs[0].get("context_impl") or recs[0].get("context") or manifest.get("context")
        cv = recs[0].get("context_version") or manifest.get("context_version") or ""
        is_legacy_wa = (ctx == "WA") or (cv == "legacy_avg")
        if is_legacy_wa and not args.include_legacy_wa:
            skipped_legacy += 1
            print(f"  skip legacy WA: {t}", file=sys.stderr)
            continue
        scen = recs[0].get("scenario_id")
        if scen_filter and scen not in scen_filter:
            continue
        t0 = recs[0].get("timestamp", 0)
        for r in recs:
            raw_rows.append(to_raw_row(r, manifest, t0))
        rs_path = os.path.join(t, "run_summary.json")
        if os.path.exists(rs_path):
            try:
                _rs = json.load(open(rs_path))
            except Exception:
                _rs = {}
            if _rs.get("run_valid") is False:
                excluded_invalid += 1
                print(f"  EXCLUDED (run_valid=false): {t} "
                      f"reason={_rs.get('run_invalid_reason')}", file=sys.stderr)
                continue
        agg = aggregate_run(recs, manifest)
        if agg:
            # Cycle latency comes from cycles.jsonl over unique
            # (run_id, cycle_id), never from the per-decision rows.
            agg.update(cycle_latency_stats(load_cycles(t)))
            _rsf = os.path.join(t, "run_summary.json")
            if os.path.exists(_rsf):
                try:
                    _rj = json.load(open(_rsf))
                except Exception:
                    _rj = {}
                for _k in ("deadline_miss_count", "deadline_miss_rate",
                           "overload_regime"):
                    agg[_k] = _rj.get(_k)
            agg_rows.append(agg)
            print(f"  {t}: {agg['scenario']} {agg['strategy_label']}/{agg['serialization']} "
                  f"acc={agg['overall_accuracy']} fp={agg['fp_rate']} fn={agg['fn_rate']} "
                  f"act={agg['activation_delay_mean_s']}s rev={agg['reversion_delay_mean_s']}s")

    if excluded_invalid:
        print(f"\n  {excluded_invalid} run(s) excluded for run_valid=false",
              file=sys.stderr)

    if args.raw_csv and raw_rows:
        _ensure_parent(args.raw_csv)
        with open(args.raw_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=RAW_COLS, extrasaction="ignore")
            w.writeheader()
            for r in raw_rows: w.writerow(r)
        print(f"\nRAW CSV: {args.raw_csv} ({len(raw_rows)} rows)")
    if args.agg_csv and agg_rows:
        _ensure_parent(args.agg_csv)
        with open(args.agg_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=AGG_COLS, extrasaction="ignore")
            w.writeheader()
            for r in agg_rows: w.writerow(r)
        print(f"AGG CSV: {args.agg_csv} ({len(agg_rows)} rows)")
    if skipped_legacy:
        print(f"NOTE: {skipped_legacy} legacy WA run(s) were skipped. "
              f"Pass --include-legacy-wa to include them.")


if __name__ == "__main__":
    main()
