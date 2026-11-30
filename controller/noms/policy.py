"""Reference control policy (noms_policy_v2).

Single pure definition of the operator policy, shared by the prompt builder,
the oracle used for evaluation, and the ledger. Section 2 of the execution
protocol requires exactly one such function so that SO, SW_N3 and SW_N5 are
compared under the SAME policy.

    expected_action = "mark" if avg_mbps > 8.0 and dur_s > 15.0 else "allow"

Comparisons are STRICT: equality at either threshold implies "allow".

Field semantics preserved from the original implementation:
  avg_mbps : TIME-WEIGHTED cumulative average since the flow's first packet,
             8 * total_flow_bytes / flow_age. NOT the arithmetic mean of the
             per-observation rates, NOT the current throughput, NOT the
             sliding-window mean, NOT a majority vote over the window.
  dur_s    : time since the flow's first packet, as reported by the P4
             register flow_first_seen_reg.

NOTE (documented divergence): dur_s is flow age. It does NOT represent time
spent above the throughput threshold. A flow may therefore satisfy dur_s
while its cumulative average is still below the rate threshold, and vice
versa. This is a property of the policy being evaluated, not an error.
"""
from typing import Final

POLICY_VERSION: Final[str] = "noms_policy_v2"
THR_MBPS: Final[float] = 8.0
THR_DUR_S: Final[float] = 15.0

ALLOW: Final[str] = "allow"
MARK: Final[str] = "mark"
ACTIONS: Final[frozenset] = frozenset({ALLOW, MARK})


def reference_action(avg_mbps: float, dur_s: float,
                     thr_mbps: float = THR_MBPS,
                     thr_dur_s: float = THR_DUR_S) -> str:
    """The oracle. Strict comparisons on both thresholds."""
    return MARK if (avg_mbps > thr_mbps and dur_s > thr_dur_s) else ALLOW


def cumulative_avg_mbps(total_bytes: float, elapsed_s: float) -> float:
    """avg_mbps: TIME-WEIGHTED cumulative average since the flow's first packet.

        avg_mbps = 8 * total_flow_bytes / (now - flow_first_seen)

    It is NOT the arithmetic mean of the per-observation rates. The two were
    equivalent only while every reporting interval had the same length; with
    partial windows they diverge, and the policy reads this field:
    54 Mbps for 5 s then 15 Mbps for 10 s is 28 Mbps, not 34.5.
    """
    return (8.0 * total_bytes / elapsed_s / 1e6) if elapsed_s > 0 else 0.0


def classify(expected: str, predicted: str) -> str:
    """Error taxonomy used for accuracy/FP/FN.

    Returns one of: correct | fp | fn.
    Callers must only pass a usable allow/mark predicted action; decisions
    without one are counted as n_unclassified and are NOT passed here
    (Section 7: never invent FP/FN).
    """
    if predicted not in ACTIONS:
        raise ValueError(f"predicted action not usable: {predicted!r}")
    if expected not in ACTIONS:
        raise ValueError(f"expected action not usable: {expected!r}")
    if predicted == expected:
        return "correct"
    return "fp" if predicted == MARK else "fn"


def classify_decision(action, expected, valid, missing=False):
    """candidate action -> oracle -> candidate correctness -> validity ->
    operational correctness.

    Returns (error_type, candidate_correct, effective_correct).

    Rules that must not regress:
      * an unusable action is NEVER turned into FP or FN;
      * a decision the controller would have discarded is not rewarded as
        correct in the closed-loop metric, but its candidate verdict is kept;
      * action may be None (a materialised missing decision) without raising.
    """
    act = str(action or "").lower()
    if act not in ACTIONS:
        return ("missing_decision" if missing else "unclassified"), None, False
    if act == expected:
        return ("correct" if valid else "unclassified_invalid"), True, bool(valid)
    if act == MARK:
        return ("fp_mark" if valid else "unclassified_invalid"), False, False
    return ("fn" if valid else "unclassified_invalid"), False, False


TELEMETRY_PERIOD_S = 10.0


def run_validity(expected_cycles, observed_cycles, windows_dropped,
                 enforcement_errors, state_reset_ok, table_reset_ok,
                 deadline_miss_count, n_cycles):
    """Structural validity, deadline misses and overload, kept separate.

    `deadline_miss_count` must be the number of CYCLES whose
    cycle_latency_ms exceeded the telemetry period. It is NOT the count of
    stale snapshots (`cycles_expired`): staleness is the enforcement
    suppression mechanism and measures something else.

    PROTOCOL AMENDMENT (recorded before the final campaign): a deadline miss
    does NOT invalidate a run. Runs in overload must not be used ON THEIR OWN
    as evidence that a configuration is operationally adequate for the 10 s
    loop, but their candidate decision quality is preserved and reportable.
    """
    valid = bool(state_reset_ok and table_reset_ok
                 and windows_dropped == 0
                 and enforcement_errors == 0
                 and observed_cycles == expected_cycles)
    reasons = []
    if not state_reset_ok:   reasons.append("state_reset_failed")
    if not table_reset_ok:   reasons.append("table_reset_failed")
    if windows_dropped:      reasons.append(f"windows_dropped={windows_dropped}")
    if enforcement_errors:   reasons.append(f"enforcement_errors={enforcement_errors}")
    if observed_cycles != expected_cycles:
        reasons.append(f"incomplete_cycles={observed_cycles}/{expected_cycles}")
    return {
        "run_valid": valid,
        "run_invalid_reason": ";".join(reasons),
        "deadline_miss_count": deadline_miss_count,
        "deadline_miss_rate": (round(deadline_miss_count / n_cycles, 6)
                               if n_cycles else 0.0),
        "overload_regime": deadline_miss_count > 0,
    }
