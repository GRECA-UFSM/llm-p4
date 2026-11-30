"""Aggregation for the NOMS campaign (Section 7).

Two separate sampling units, deliberately kept apart:

  accuracy / FP / FN / accuracy_by_phase
      unit = expected flow decision.
      Aggregated by SUMMING COUNTS, never by averaging percentages and never
      by reconstructing counts from rounded rates.
          accuracy = sum(n_correct_r) / sum(n_decisions_r)

  cycle latency
      unit = CYCLE, identified by (run_id, cycle_id).
      One observation per cycle. A cycle carrying two flow decisions is NOT
      counted twice, and latency is NEVER weighted by n_decisions -- doing so
      changes the estimand away from "controller-side cycle latency".
          mean = sum(latencies) / n_cycles
          p95  = linear interpolation at position (n-1)*0.95 over the
                 CONCATENATED cycles of the group (never a mean of per-run p95)
"""
from typing import Iterable, Sequence, Mapping, Any, Dict, List


# --------------------------------------------------------------------- rates
def aggregate_counts(runs: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Sum decision counts over a group of runs and derive rates.

    Each run must supply integer counts: n_decisions, n_correct, n_fp, n_fn
    and optionally n_unclassified. Rates are NOT read from the runs.
    """
    n = nc = nfp = nfn = nun = 0
    k = 0
    for r in runs:
        k += 1
        n += int(r["n_decisions"]); nc += int(r["n_correct"])
        nfp += int(r["n_fp"]); nfn += int(r["n_fn"])
        nun += int(r.get("n_unclassified", 0))
    if n == 0:
        return {"n_runs": k, "n_decisions": 0, "n_correct": 0, "n_fp": 0,
                "n_fn": 0, "n_unclassified": nun, "overall_accuracy": None,
                "fp_rate": None, "fn_rate": None}
    return {"n_runs": k, "n_decisions": n, "n_correct": nc, "n_fp": nfp,
            "n_fn": nfn, "n_unclassified": nun,
            "overall_accuracy": nc / n, "fp_rate": nfp / n, "fn_rate": nfn / n}


def aggregate_phase_counts(runs: Iterable[Mapping[str, Any]],
                           phase: str) -> Dict[str, Any]:
    """Per-phase aggregation using that phase's own counts.

    Section 7: never give a phase the weight of the whole run.
    Each run supplies n_decisions_by_phase / n_correct_by_phase mappings.
    """
    n = nc = 0
    k = 0
    for r in runs:
        dec = r.get("n_decisions_by_phase") or {}
        cor = r.get("n_correct_by_phase") or {}
        if phase not in dec:
            continue
        k += 1
        n += int(dec[phase]); nc += int(cor.get(phase, 0))
    return {"phase": phase, "n_runs": k, "n_decisions": n, "n_correct": nc,
            "accuracy": (nc / n) if n else None}


# ------------------------------------------------------------------- latency
def percentile_linear(values: Sequence[float], q: float) -> float:
    """Percentile by linear interpolation at position (n-1)*q.

    Matches the definition fixed in Section 7 so that p95 is reproducible.
    """
    xs = sorted(float(v) for v in values)
    if not xs:
        raise ValueError("empty sample")
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] + (xs[hi] - xs[lo]) * frac


def aggregate_latency(cycles: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate cycle latency over a group.

    `cycles` yields one record per cycle with run_id, cycle_id and
    cycle_latency_ms. Duplicate (run_id, cycle_id) pairs are rejected rather
    than silently double-counted.
    """
    seen = set()
    lat: List[float] = []
    for c in cycles:
        key = (c["run_id"], c["cycle_id"])
        if key in seen:
            raise ValueError(f"duplicate cycle {key}: latency unit is the "
                             f"cycle, not the flow decision")
        seen.add(key)
        lat.append(float(c["cycle_latency_ms"]))
    if not lat:
        return {"n_cycles": 0, "latency_mean_ms": None, "latency_p95_ms": None}
    return {"n_cycles": len(lat),
            "latency_mean_ms": sum(lat) / len(lat),
            "latency_p95_ms": percentile_linear(lat, 0.95)}
