#!/usr/bin/env python3
"""Canonical analysis: ONE source of truth for every table and figure (Sec. 26).

    decisions.jsonl + cycles.jsonl
              |
              v
      canonical_analysis.csv
              |
              +--> tables, figures, paper CSVs

Every output below reads canonical_analysis.csv, so no two artefacts can use
different denominators or different interpretations of missing, invalid,
truncated, deadline-missed, candidate-correct or effective-correct.

Definitions, applied identically everywhere:

  candidate_correct  the model's action equals the oracle, regardless of the
                     deadline and regardless of schema problems elsewhere in
                     the response
  effective_correct  candidate_correct AND decision_valid AND timely
  denominator        every decision opportunity, including missing, invalid
                     and truncated ones. They are wrong, not absent.

    python3 controller/analysis.py results/<campaign> --out-dir analysis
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
STABLE = ("A_elephant_only", "B_mice_only", "C_mixed")
STRATEGIES = ("SO", "SW_N3", "SW_N5")
F_PHASES = ("mice_1", "elephant_1_warmup", "elephant_1", "mice_2",
            "elephant_2_warmup", "elephant_2", "mice_3", "recovery")


def _ensure_parent(path):
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)


def jl(path):
    out = []
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


# ------------------------------------------------------------ canonical
def build_canonical(root, include_invalid=False):
    """One row per decision opportunity, with its cycle's latency attached."""
    rows, excluded, cycles_all = [], [], []
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        if not os.path.isdir(d):
            continue
        sp = os.path.join(d, "run_summary.json")
        summary = {}
        if os.path.exists(sp):
            try:
                summary = json.load(open(sp))
            except Exception:                                # noqa: BLE001
                pass
        if summary.get("run_valid") is False and not include_invalid:
            excluded.append((os.path.basename(d),
                             summary.get("run_invalid_reason")))
            continue
        cyc = {c.get("cycle_id"): c for c in jl(os.path.join(d, "cycles.jsonl"))}
        cycles_all.extend(cyc.values())
        for dec in jl(os.path.join(d, "decisions.jsonl")):
            c = cyc.get(dec.get("cycle_id"), {})
            latency = c.get("cycle_latency_ms")
            # Sec. 8: the deadline is a CYCLE property. Read it from the
            # cycle, never recompute it per decision row.
            cycle_miss = c.get("deadline_miss")
            if cycle_miss is None:
                cycle_miss = (latency is not None and latency > 10_000)
            timely = not cycle_miss
            cand = dec.get("candidate_action_correct")
            valid = bool(dec.get("decision_valid"))
            rows.append({
                "run_id": dec.get("run_id"),
                "cycle_id": dec.get("cycle_id"),
                "decision_id": dec.get("decision_id"),
                "scenario": dec.get("scenario"),
                "phase": dec.get("phase"),
                "traffic_regime": dec.get("traffic_regime"),
                "flow_role": dec.get("flow_role"),
                "model": dec.get("model"),
                "backend": dec.get("backend"),
                "strategy": dec.get("strategy_label"),
                "serialization": dec.get("serialization"),
                "repetition": summary.get("repetition")
                              or dec.get("repetition"),
                "flow_id": dec.get("flow_id"),
                "current_mbps": dec.get("current_mbps"),
                "current_avg_mbps": dec.get("current_avg_mbps"),
                "current_dur_s": dec.get("current_dur_s"),
                "context_observation_count":
                    dec.get("context_observation_count"),
                "expected_action": dec.get("expected_action"),
                "candidate_action": dec.get("candidate_action"),
                "response_valid_json": dec.get("response_valid_json"),
                "response_schema_valid": dec.get("response_schema_valid"),
                "decision_schema_valid": dec.get("decision_schema_valid"),
                "decision_valid": valid,
                "field_order_valid": dec.get("field_order_valid"),
                "missing_decision": bool(dec.get("missing_decision")),
                "truncated_output": bool(dec.get("truncated_output")),
                "backend_error": dec.get("backend_error"),
                "candidate_correct": bool(cand),
                "timely": bool(timely),
                "effective_correct": bool(cand and valid and timely),
                "fp_mark": bool(dec.get("fp_mark")),
                "fn": bool(dec.get("fn")),
                "systemone_choice": dec.get("systemone_choice"),
                "p_allow": dec.get("p_allow"),
                "p_mark": dec.get("p_mark"),
                "systemone_confidence": dec.get("systemone_confidence"),
                "cycle_latency_ms": latency,
                "cycle_deadline_miss": bool(cycle_miss),
                "systemone_schema_valid_cycle": c.get("systemone_schema_valid"),
            })
    return rows, cycles_all, excluded


CANON_COLS = ["run_id", "cycle_id", "decision_id", "scenario", "phase",
              "traffic_regime", "flow_role", "model", "backend", "strategy",
              "serialization", "repetition", "flow_id", "current_mbps",
              "current_avg_mbps", "current_dur_s",
              "context_observation_count", "expected_action",
              "candidate_action", "response_valid_json",
              "response_schema_valid", "decision_schema_valid",
              "decision_valid", "field_order_valid", "missing_decision",
              "truncated_output", "backend_error", "candidate_correct",
              "timely", "effective_correct", "fp_mark", "fn",
              "systemone_choice", "p_allow", "p_mark",
              "systemone_confidence", "cycle_latency_ms",
              "cycle_deadline_miss", "systemone_schema_valid_cycle"]


# ------------------------------------------------------------- helpers
def rate(num, den):
    return round(num / den, 4) if den else None


def quality(rows):
    n = len(rows)
    return {
        "n_decisions": n,
        "candidate_accuracy": rate(sum(1 for r in rows if r["candidate_correct"]), n),
        "effective_accuracy": rate(sum(1 for r in rows if r["effective_correct"]), n),
        "fp": sum(1 for r in rows if r["fp_mark"]),
        "fn": sum(1 for r in rows if r["fn"]),
        "fp_rate": rate(sum(1 for r in rows if r["fp_mark"]), n),
        "fn_rate": rate(sum(1 for r in rows if r["fn"]), n),
        "missing_decisions": sum(1 for r in rows if r["missing_decision"]),
        "truncated_decisions": sum(1 for r in rows if r["truncated_output"]),
        # Sec. 8: computed over unique cycles, not decision rows.
        "deadline_miss_rate": _cycle_miss_rate(rows),
    }


def _cycle_miss_rate(rows):
    """Deadline misses over unique cycles (Sec. 8).

    A cycle counts as missed when ANY of its rows says so. Taking the first
    row of each cycle would make the verdict depend on row order.
    """
    per_cycle = {}
    for r in rows:
        k = (r.get("run_id"), r.get("cycle_id"))
        missed = bool(r.get("cycle_deadline_miss")) or not r.get("timely", True)
        per_cycle[k] = per_cycle.get(k, False) or missed
    return rate(sum(1 for v in per_cycle.values() if v), len(per_cycle))


def lat_stats(rows):
    seen, v = set(), []
    for r in rows:
        k = (r["run_id"], r["cycle_id"])
        if k in seen:
            continue
        seen.add(k)
        if isinstance(r.get("cycle_latency_ms"), (int, float)):
            v.append(float(r["cycle_latency_ms"]))
    if not v:
        return {"n_cycles": 0, "median_cycle_latency": None,
                "p95_cycle_latency": None, "mean_cycle_latency": None,
                "std_cycle_latency": None, "p99_cycle_latency": None}
    return {"n_cycles": len(v),
            "mean_cycle_latency": round(statistics.mean(v), 1),
            "median_cycle_latency": round(statistics.median(v), 1),
            "std_cycle_latency": round(statistics.pstdev(v), 1) if len(v) > 1 else 0.0,
            "p95_cycle_latency": round(percentile_linear(v, 0.95), 1),
            "p99_cycle_latency": round(percentile_linear(v, 0.99), 1)}


def group(rows, *keys):
    out = {}
    for r in rows:
        out.setdefault(tuple(r.get(k) for k in keys), []).append(r)
    return out


def write(path, rows, cols):
    _ensure_parent(path)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"  {os.path.basename(path):<36} {len(rows)} rows")


# -------------------------------------------------------------- outputs
def out_temporal(rows, od):
    """Sec. 19/27: per scenario, then macro (equal weight) and micro."""
    sc = [r for r in rows if r["scenario"] in TEMPORAL]
    per = []
    for (m, ser, stg, scen, rep), g in sorted(
            group(sc, "model", "serialization", "strategy", "scenario",
                  "repetition").items(), key=lambda x: str(x[0])):
        per.append({"model": m, "serialization": ser, "strategy": stg,
                    "scenario": scen, "repetition": rep,
                    **quality(g), **lat_stats(g)})
    write(os.path.join(od, "temporal_by_scenario.csv"), per,
          ["model", "serialization", "strategy", "scenario", "repetition",
           "n_decisions", "candidate_accuracy", "effective_accuracy",
           "fp", "fn", "deadline_miss_rate", "median_cycle_latency",
           "p95_cycle_latency"])

    macro = []
    for (m, ser, stg), g in sorted(
            group(sc, "model", "serialization", "strategy").items(),
            key=lambda x: str(x[0])):
        per_scen = {s: quality([r for r in g if r["scenario"] == s])
                    for s in TEMPORAL}
        cands = [v["candidate_accuracy"] for v in per_scen.values()
                 if v["candidate_accuracy"] is not None]
        effs = [v["effective_accuracy"] for v in per_scen.values()
                if v["effective_accuracy"] is not None]
        micro = quality(g)
        macro.append({
            "model": m, "serialization": ser, "strategy": stg,
            # Sec. 19: equal weight per scenario, so F cannot dominate just
            # by having twice the decisions.
            "macro_candidate_accuracy": round(statistics.mean(cands), 4) if cands else None,
            "macro_effective_accuracy": round(statistics.mean(effs), 4) if effs else None,
            "micro_candidate_accuracy": micro["candidate_accuracy"],
            "micro_effective_accuracy": micro["effective_accuracy"],
            "n_decisions": micro["n_decisions"],
            "n_scenarios": len(cands),
            **{f"{s}_candidate_accuracy": per_scen[s]["candidate_accuracy"]
               for s in TEMPORAL},
        })
    write(os.path.join(od, "temporal_macro.csv"), macro,
          ["model", "serialization", "strategy", "macro_candidate_accuracy",
           "macro_effective_accuracy", "micro_candidate_accuracy",
           "micro_effective_accuracy", "n_decisions", "n_scenarios"]
          + [f"{s}_candidate_accuracy" for s in TEMPORAL])


def out_stable(rows, od):
    st = [r for r in rows if r["scenario"] in STABLE]
    res = []
    for (m, ser, scen), g in sorted(
            group(st, "model", "serialization", "scenario").items(),
            key=lambda x: str(x[0])):
        row = {"model": m, "serialization": ser, "scenario": scen, **quality(g)}
        if scen == "A_elephant_only":
            # Sec. 10: per RUN first, then aggregate. Taking the first mark
            # across all repetitions pooled would report the luckiest run.
            per_run = []
            for _rid, rg in group(g, "run_id").items():
                marks = sorted((r for r in rg
                                if r["expected_action"] == "mark"
                                and r["candidate_action"] == "mark"),
                               key=lambda r: str(r["cycle_id"]))
                cyc = (int(marks[0]["cycle_id"].rsplit("__c", 1)[-1])
                       if marks else None)
                after = [r for r in rg if r["expected_action"] == "mark"]
                per_run.append({
                    "cycle": cyc,
                    "acc": quality(after)["candidate_accuracy"] if after else None})
            cycles_ok = [x["cycle"] for x in per_run if x["cycle"] is not None]
            accs = [x["acc"] for x in per_run if x["acc"] is not None]
            row["n_runs"] = len(per_run)
            row["runs_with_mark"] = len(cycles_ok)
            row["first_correct_mark_cycle_mean"] = (
                round(statistics.mean(cycles_ok), 2) if cycles_ok else None)
            row["first_correct_mark_cycle_std"] = (
                round(statistics.pstdev(cycles_ok), 2) if len(cycles_ok) > 1 else 0.0)
            row["first_correct_mark_cycle_min"] = min(cycles_ok) if cycles_ok else None
            row["first_correct_mark_cycle_max"] = max(cycles_ok) if cycles_ok else None
            row["first_correct_mark_time_s_mean"] = (
                round(statistics.mean(cycles_ok) * 10.0, 1) if cycles_ok else None)
            row["post_activation_accuracy_mean"] = (
                round(statistics.mean(accs), 4) if accs else None)
            row["post_activation_accuracy_std"] = (
                round(statistics.pstdev(accs), 4) if len(accs) > 1 else 0.0)
        if scen == "C_mixed":
            eleph = [r for r in g if r["traffic_regime"] == "elephant"]
            mice = [r for r in g if r["traffic_regime"] == "mice"]
            row["elephant_accuracy"] = quality(eleph)["candidate_accuracy"]
            row["mice_accuracy"] = quality(mice)["candidate_accuracy"]
            byc = group(g, "run_id", "cycle_id")
            joint = [all(x["candidate_correct"] for x in v)
                     for v in byc.values() if len(v) >= 2]
            row["joint_cycle_accuracy"] = rate(sum(joint), len(joint))
        res.append(row)
    write(os.path.join(od, "stable_baseline.csv"), res,
          ["model", "serialization", "scenario", "n_decisions",
           "candidate_accuracy", "effective_accuracy", "fp_rate", "fn_rate",
           "n_runs", "runs_with_mark", "first_correct_mark_cycle_mean",
           "first_correct_mark_cycle_std", "first_correct_mark_cycle_min",
           "first_correct_mark_cycle_max", "first_correct_mark_time_s_mean",
           "post_activation_accuracy_mean", "post_activation_accuracy_std",
           "elephant_accuracy", "mice_accuracy", "joint_cycle_accuracy"])


def out_d(rows, od):
    d = [r for r in rows if r["scenario"] == "D_burst_short"]
    res = []
    for (m, ser, stg, rep), g in sorted(
            group(d, "model", "serialization", "strategy", "repetition").items(),
            key=lambda x: str(x[0])):
        # Sec. 6: burst_* metrics cover ONLY the burst flow. Including the
        # background mice in the denominator would dilute the false-positive
        # rate the scenario exists to measure.
        # Sec. 8: STRICT. A missing flow_role must never be read as burst —
        # that would quietly put the background mice in the burst denominator.
        bf = [r for r in g if r.get("flow_role") == "burst"]
        _norole = [r for r in g if not r.get("flow_role")]
        if _norole:
            print(f"  WARNING: {len(_norole)} D decision(s) without flow_role; "
                  f"excluded from burst_* metrics", file=sys.stderr)
        bg = [r for r in g if r.get("flow_role") == "background"]
        burst = [r for r in bf if r["phase"] == "burst"]
        # Sec. 5: the burst ends at 23 s and produces no further observations,
        # so a "post-burst" rate for the burst flow would describe an empty
        # set. Post-burst behaviour is a BACKGROUND property and is named so.
        post_bg = [r for r in bg if r["phase"] == "post_burst"]
        seq = sorted(bf, key=lambda r: str(r["cycle_id"]))
        run, best = 0, 0
        for r in seq:
            if r["fp_mark"]:
                run += 1; best = max(best, run)
            else:
                run = 0
        res.append({"model": m, "serialization": ser, "strategy": stg,
                    "repetition": rep,
                    "burst_decisions": len(burst),
                    "burst_fp": sum(1 for r in burst if r["fp_mark"]),
                    "burst_fp_rate": rate(sum(1 for r in burst if r["fp_mark"]),
                                          len(burst)),
                    "background_post_burst_fp": sum(
                        1 for r in post_bg if r["fp_mark"]),
                    "background_post_burst_fp_rate": rate(
                        sum(1 for r in post_bg if r["fp_mark"]), len(post_bg)),
                    "any_erroneous_mark": any(r["fp_mark"] for r in bf),
                    "max_consecutive_erroneous_marks": best,
                    "candidate_accuracy": quality(bf)["candidate_accuracy"],
                    "effective_accuracy": quality(bf)["effective_accuracy"],
                    "background_decisions": len(bg),
                    "background_fp_rate": quality(bg)["fp_rate"] if bg else None})
    write(os.path.join(od, "D_burst_analysis.csv"), res,
          ["model", "serialization", "strategy", "repetition",
           "burst_decisions", "burst_fp", "burst_fp_rate",
           "any_erroneous_mark",
           "max_consecutive_erroneous_marks", "candidate_accuracy",
           "effective_accuracy", "background_decisions",
           "background_fp_rate", "background_post_burst_fp",
           "background_post_burst_fp_rate"])


def e_phase(r, activated):
    """Sec. 5E: the ORACLE ends the warm-up, not a fixed timestamp."""
    if (r["run_id"], r["flow_id"]) in activated:
        first = activated[(r["run_id"], r["flow_id"])]
        if str(r["cycle_id"]) >= first:
            return "sustained_elephant"
    if r["current_mbps"] is not None and r["current_mbps"] >= 8.0:
        return "elephant_warmup"
    return "mice"


def out_e(rows, od):
    e = [r for r in rows if r["scenario"] == "E_sequential"]
    activated = {}
    for r in sorted(e, key=lambda x: str(x["cycle_id"])):
        k = (r["run_id"], r["flow_id"])
        if k not in activated and r["expected_action"] == "mark":
            activated[k] = str(r["cycle_id"])
    res = []
    for (m, ser, stg), g in sorted(
            group(e, "model", "serialization", "strategy").items(),
            key=lambda x: str(x[0])):
        for ph in ("mice", "elephant_warmup", "sustained_elephant"):
            sub = [r for r in g if e_phase(r, activated) == ph]
            if not sub:
                continue
            q = quality(sub)
            prem = sum(1 for r in sub if ph == "elephant_warmup"
                       and r["candidate_action"] == "mark")
            delays = []
            for k, first in activated.items():
                after = [r for r in g
                         if (r["run_id"], r["flow_id"]) == k
                         and str(r["cycle_id"]) >= first
                         and r["candidate_action"] == "mark"]
                if after:
                    a = int(sorted(str(x["cycle_id"]) for x in after)[0]
                            .rsplit("__c", 1)[-1])
                    delays.append(a - int(first.rsplit("__c", 1)[-1]))
            res.append({"model": m, "serialization": ser, "strategy": stg,
                        "phase": ph, **q,
                        "premature_mark_rate": rate(prem, len(sub)),
                        "activation_delay_cycles": (
                            round(statistics.mean(delays), 2) if delays else None),
                        "activation_delay_seconds": (
                            round(statistics.mean(delays) * 10.0, 1)
                            if delays else None)})
    write(os.path.join(od, "E_phase_analysis.csv"), res,
          ["model", "serialization", "strategy", "phase", "n_decisions",
           "candidate_accuracy", "effective_accuracy", "fp", "fn",
           "premature_mark_rate", "activation_delay_cycles",
           "activation_delay_seconds"])


def f_phase(rows_for_run):
    """Sec. 7: oracle-aware warm-up inside each elephant episode of F.

    An episode starts when the regime turns elephant. While the oracle still
    says allow it is elephant_N_warmup; from the episode's first observation
    where the oracle says mark it is elephant_N. Mice phases keep their
    traffic-timeline label. traffic_regime stays diagnostic; the oracle alone
    decides the boundary.
    """
    out, episode, marked = {}, 0, False
    prev = None
    for r in sorted(rows_for_run, key=lambda x: str(x["cycle_id"])):
        reg = r.get("traffic_regime")
        if reg == "elephant" and prev != "elephant":
            episode += 1; marked = False
        if reg == "elephant":
            if r["expected_action"] == "mark":
                marked = True
            out[r["decision_id"]] = (f"elephant_{episode}"
                                     if marked else
                                     f"elephant_{episode}_warmup")
        else:
            out[r["decision_id"]] = r.get("phase") or "mice"
        prev = reg
    return out


def out_f(rows, od):
    # Sec. 9: only the PRIMARY flow. The background mice is concurrent load,
    # not part of the stress test: it is mice with oracle allow in every
    # cycle, so including it would inflate "aligned" and dilute the phases.
    _all_f = [r for r in rows if r["scenario"] == "F_alternating"]
    f = [r for r in _all_f if r.get("flow_role") == "primary"]
    _bg = [r for r in _all_f if r.get("flow_role") == "background"]
    if _bg:
        print(f"  F: {len(_bg)} background decision(s) excluded from phase "
              f"and alignment analysis", file=sys.stderr)
    # reclassify the elephant episodes per run+flow, from the oracle
    for (_run, _flow), g in group(f, "run_id", "flow_id").items():
        lab = f_phase(g)
        for r in g:
            r["phase_oracle"] = lab.get(r["decision_id"], r.get("phase"))
    res = []
    for (m, ser, stg, ph), g in sorted(
            group(f, "model", "serialization", "strategy", "phase_oracle").items(),
            key=lambda x: str(x[0])):
        res.append({"model": m, "serialization": ser, "strategy": stg,
                    "phase": ph, "phase_oracle": ph, **quality(g)})
    write(os.path.join(od, "F_phase_analysis.csv"), res,
          ["model", "serialization", "strategy", "phase", "phase_oracle",
           "n_decisions",
           "candidate_accuracy", "effective_accuracy", "fp", "fn"])

    # Sec. 5F: alignment is diagnostic. traffic_regime NEVER replaces the oracle.
    al = []
    for (m, ser, stg), g in sorted(
            group(f, "model", "serialization", "strategy").items(),
            key=lambda x: str(x[0])):
        for kind in ("aligned", "conflict"):
            sub = []
            for r in g:
                reg, exp = r["traffic_regime"], r["expected_action"]
                is_al = ((reg == "mice" and exp == "allow")
                         or (reg == "elephant" and exp == "mark"))
                if (kind == "aligned") == is_al:
                    sub.append(r)
            if sub:
                al.append({"model": m, "serialization": ser, "strategy": stg,
                           "alignment": kind, **quality(sub)})
    write(os.path.join(od, "F_alignment_analysis.csv"), al,
          ["model", "serialization", "strategy", "alignment", "n_decisions",
           "candidate_accuracy", "effective_accuracy", "fp", "fn"])


def out_latency(rows, od):
    res = []
    for (m, ser, stg, scen), g in sorted(
            group(rows, "model", "serialization", "strategy", "scenario").items(),
            key=lambda x: str(x[0])):
        res.append({"model": m, "serialization": ser, "strategy": stg,
                    "scenario": scen, **lat_stats(g),
                    "deadline_miss_rate": quality(g)["deadline_miss_rate"]})
    write(os.path.join(od, "latency_analysis.csv"), res,
          ["model", "serialization", "strategy", "scenario", "n_cycles",
           "mean_cycle_latency", "median_cycle_latency", "std_cycle_latency",
           "p95_cycle_latency", "p99_cycle_latency", "deadline_miss_rate"])


def _cycle_so_rate(rows):
    seen, ok, tot = set(), 0, 0
    for r in rows:
        k = (r.get("run_id"), r.get("cycle_id"))
        if k in seen:
            continue
        seen.add(k)
        v = r.get("systemone_schema_valid_cycle")
        if v is None:
            continue
        tot += 1
        if v in (True, "True", "true", 1):
            ok += 1
    return rate(ok, tot)


def out_decision_models(rows, od):
    """Sec. 25: never report generative JSON metrics for System One."""
    dm = [r for r in rows if r["serialization"] == "NA"]
    res = []
    for (m, stg, scen), g in sorted(
            group(dm, "model", "strategy", "scenario").items(),
            key=lambda x: str(x[0])):
        conf = [r["systemone_confidence"] for r in g
                if isinstance(r.get("systemone_confidence"), (int, float))]
        q, l = quality(g), lat_stats(g)
        res.append({"model": m, "strategy": stg, "scenario": scen,
                    "n_decisions": q["n_decisions"],
                    "candidate_accuracy": q["candidate_accuracy"],
                    "effective_accuracy": q["effective_accuracy"],
                    "median_cycle_latency": l["median_cycle_latency"],
                    "p95_cycle_latency": l["p95_cycle_latency"],
                    "deadline_miss_rate": q["deadline_miss_rate"],
                    # Sec. 9: from the CYCLE's own System One verdict, not
                    # from per-decision schema validity. The two measure
                    # different things and must not be conflated.
                    "systemone_schema_valid_rate": _cycle_so_rate(g),
                    "decision_schema_valid_rate": rate(
                        sum(1 for r in g if r["decision_schema_valid"]), len(g)),
                    "confidence_mean": round(statistics.mean(conf), 4) if conf else None,
                    "confidence_median": round(statistics.median(conf), 4) if conf else None,
                    # Sec. 25: these are generative-only. NA, never 1.0.
                    "valid_json_rate": "NA", "schema_valid_rate": "NA"})
    write(os.path.join(od, "decision_models_analysis.csv"), res,
          ["model", "strategy", "scenario", "n_decisions",
           "candidate_accuracy", "effective_accuracy",
           "median_cycle_latency", "p95_cycle_latency", "deadline_miss_rate",
           "systemone_schema_valid_rate", "decision_schema_valid_rate",
           "confidence_mean",
           "confidence_median", "valid_json_rate", "schema_valid_rate"])

    gen = [r for r in rows if r["serialization"] in ("AF", "RF")]
    gres = []
    for (m, ser), g in sorted(group(gen, "model", "serialization").items(),
                              key=lambda x: str(x[0])):
        fo = [r for r in g if r["field_order_valid"] is not None]
        gres.append({"model": m, "serialization": ser, "n_decisions": len(g),
                     "valid_json_rate": rate(
                         sum(1 for r in g if r["response_valid_json"]), len(g)),
                     "schema_valid_rate": rate(
                         sum(1 for r in g if r["decision_schema_valid"]), len(g)),
                     "field_order_compliance_rate": rate(
                         sum(1 for r in fo if r["field_order_valid"]), len(fo)),
                     "truncated_rate": rate(
                         sum(1 for r in g if r["truncated_output"]), len(g))})
    write(os.path.join(od, "generative_output_quality.csv"), gres,
          ["model", "serialization", "n_decisions", "valid_json_rate",
           "schema_valid_rate", "field_order_compliance_rate",
           "truncated_rate"])


def out_paired(rows, od):
    sc = [r for r in rows if r["scenario"] in TEMPORAL]
    res = []
    for (m, ser, scen, rep), g in sorted(
            group(sc, "model", "serialization", "scenario", "repetition").items(),
            key=lambda x: str(x[0])):
        acc = {}
        for stg in STRATEGIES:
            sub = [r for r in g if r["strategy"] == stg]
            acc[stg] = quality(sub)["candidate_accuracy"] if sub else None

        def delta(a, b):
            return (round(acc[a] - acc[b], 4)
                    if acc.get(a) is not None and acc.get(b) is not None else None)
        row = {"model": m, "serialization": ser, "scenario": scen,
               "repetition": rep,
               "accuracy_SO": acc["SO"], "accuracy_N3": acc["SW_N3"],
               "accuracy_N5": acc["SW_N5"],
               "delta_N3_SO": delta("SW_N3", "SO"),
               "delta_N5_SO": delta("SW_N5", "SO"),
               "delta_N5_N3": delta("SW_N5", "SW_N3")}
        if scen == "E_sequential":
            wu = {}
            for stg in STRATEGIES:
                sub = [r for r in g if r["strategy"] == stg
                       and r["current_mbps"] is not None
                       and r["current_mbps"] >= 8.0
                       and r["expected_action"] == "allow"]
                wu[stg] = quality(sub)["candidate_accuracy"] if sub else None
            row["warmup_delta_N3_SO"] = (
                round(wu["SW_N3"] - wu["SO"], 4)
                if wu.get("SW_N3") is not None and wu.get("SO") is not None else None)
            row["warmup_delta_N5_SO"] = (
                round(wu["SW_N5"] - wu["SO"], 4)
                if wu.get("SW_N5") is not None and wu.get("SO") is not None else None)
        if scen == "F_alternating":
            # Sec. 4: primary only, so these deltas agree with
            # F_alignment_analysis.csv instead of being diluted by background.
            g = [r for r in g if r.get("flow_role") == "primary"]
            for kind in ("aligned", "conflict"):
                k = {}
                for stg in STRATEGIES:
                    sub = []
                    for r in g:
                        if r["strategy"] != stg:
                            continue
                        is_al = ((r["traffic_regime"] == "mice"
                                  and r["expected_action"] == "allow")
                                 or (r["traffic_regime"] == "elephant"
                                     and r["expected_action"] == "mark"))
                        if (kind == "aligned") == is_al:
                            sub.append(r)
                    k[stg] = quality(sub)["candidate_accuracy"] if sub else None
                row[f"{kind}_delta_N3_SO"] = (
                    round(k["SW_N3"] - k["SO"], 4)
                    if k.get("SW_N3") is not None and k.get("SO") is not None else None)
        res.append(row)
    write(os.path.join(od, "paired_deltas.csv"), res,
          ["model", "serialization", "scenario", "repetition", "accuracy_SO",
           "accuracy_N3", "accuracy_N5", "delta_N3_SO", "delta_N5_SO",
           "delta_N5_N3", "warmup_delta_N3_SO", "warmup_delta_N5_SO",
           "aligned_delta_N3_SO", "conflict_delta_N3_SO"])


def out_figure_input(rows, od):
    """Sec. 14/26: the ONE input the figures read, derived from canonical.

    Figures used to read their own aggregate, which could disagree with the
    tables on denominators. This is the same data, reshaped.
    """
    res = []
    for (m, ser, stg, scen), g in sorted(
            group(rows, "model", "serialization", "strategy", "scenario").items(),
            key=lambda x: str(x[0])):
        q, l = quality(g), lat_stats(g)
        byph = {}
        for ph, pg in group(g, "phase_oracle" if any("phase_oracle" in r for r in g)
                            else "phase").items():
            if ph[0]:
                byph[str(ph[0])] = quality(pg)["candidate_accuracy"]
        res.append({"model": m, "serialization": ser, "strategy": stg,
                    "scenario": scen,
                    "n_decisions": q["n_decisions"],
                    # the figures' "accuracy" is candidate accuracy
                    "overall_accuracy": q["candidate_accuracy"],
                    "effective_accuracy": q["effective_accuracy"],
                    "fp_rate": q["fp_rate"], "fn_rate": q["fn_rate"],
                    "latency_mean_ms": l["mean_cycle_latency"],
                    "latency_p95_ms": l["p95_cycle_latency"],
                    "deadline_miss_rate": q["deadline_miss_rate"],
                    "accuracy_by_phase": json.dumps(byph),
                    "window_size": {"SO": 1, "SW_N3": 3, "SW_N5": 5}.get(stg)})
    write(os.path.join(od, "figure_input.csv"), res,
          ["model", "serialization", "strategy", "scenario", "window_size",
           "n_decisions", "overall_accuracy", "effective_accuracy",
           "fp_rate", "fn_rate", "latency_mean_ms", "latency_p95_ms",
           "deadline_miss_rate", "accuracy_by_phase"])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root")
    p.add_argument("--out-dir", default="analysis")
    p.add_argument("--include-invalid", action="store_true")
    a = p.parse_args()

    rows, cycles, excluded = build_canonical(a.root, a.include_invalid)
    if not rows:
        print(f"no decisions found under {a.root}", file=sys.stderr)
        return 1
    print(f"{len(rows)} decision opportunities, {len(cycles)} cycles, "
          f"{len(excluded)} run(s) excluded as structurally invalid")
    for name, why in excluded:
        print(f"  excluded {name}: {why}")

    write(os.path.join(a.out_dir, "canonical_analysis.csv"), rows, CANON_COLS)
    out_stable(rows, a.out_dir)
    out_temporal(rows, a.out_dir)
    out_d(rows, a.out_dir)
    out_e(rows, a.out_dir)
    out_f(rows, a.out_dir)
    out_latency(rows, a.out_dir)
    out_decision_models(rows, a.out_dir)
    out_paired(rows, a.out_dir)
    out_figure_input(rows, a.out_dir)
    print("\nEvery file above derives from canonical_analysis.csv, so tables "
          "and figures cannot disagree on denominators.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
