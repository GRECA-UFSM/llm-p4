"""Single temporal-context builder (Sections 3 and 43.1).

SO, SW_N3 and SW_N5 differ ONLY in how many recent observations are exposed.
They do not differ in policy, fields, oracle or action space. Both the
generative backend and the System One backend consume the output of this
module, so a chat model and a decision model receive the same temporal
information; only the interface changes.

Fields are exactly the ones the original controller already used:

    flow_id, mbps, avg_mbps, dur_s, obs

No deltas, no slopes, no mice/elephant labels, no phase, no expected_action,
no transition flags, no booleans derived from the policy. Anything computed by
applying the policy belongs to the controller, never to the model input.

Ordering is oldest -> newest; the LAST element is the current observation and
is the one the policy applies to. During warm-up the window is simply shorter:
there is no padding.
"""
from typing import Any, Dict, List, Sequence

STRATEGY_WINDOW = {"SO": 1, "SW_N3": 3, "SW_N5": 5}

# Keys that must never reach a model payload. Checked by the leakage tests.
FORBIDDEN_INPUT_KEYS = (
    "policy_rule_mark", "expected_action", "expected", "ground_truth",
    "should_mark", "policy_met", "oracle", "is_elephant",
    "phase_expected_action", "phase_expected", "scenario", "phase",
    "current_above_thr", "dur_above_thr", "above_thr_window",
    "window_sustained", "policy_rule_mark_so", "strategy_label",
)


def window_size_for(strategy_label: str) -> int:
    try:
        return STRATEGY_WINDOW[strategy_label]
    except KeyError:
        raise ValueError(
            f"unknown strategy_label {strategy_label!r}; "
            f"expected one of {sorted(STRATEGY_WINDOW)}") from None


def observation_series(observations: Sequence[Any],
                       round_mbps: int = 2,
                       round_dur: int = 1) -> List[Dict[str, Any]]:
    """Rebuild the per-observation view of a flow's whole history.

    For observation i the reported avg_mbps is the TIME-WEIGHTED cumulative
    average: total bytes so far divided by elapsed time since first_seen. It
    is NOT the arithmetic mean of the per-observation rates, which gives a
    different answer whenever the reporting intervals differ in length. This is what the flow actually looked like
    when that report arrived.
    """
    out: List[Dict[str, Any]] = []
    cum_bytes = 0
    for i, o in enumerate(observations):
        mbps = o.throughput_bps / 1e6
        cum_bytes += getattr(o, "amt_bytes", 0)
        # Sec. 1: avg_mbps is the TIME-WEIGHTED cumulative average, rebuilt
        # from cumulative bytes over elapsed time — never the arithmetic mean
        # of the per-observation rates, which diverges once intervals are
        # partial.
        elapsed = getattr(o, "flow_duration_s", 0.0)
        if elapsed <= 0:
            elapsed = getattr(o, "curr_ts", 0.0) - getattr(o, "prev_ts", 0.0)
        avg = (8.0 * cum_bytes / elapsed / 1e6) if elapsed > 0 else 0.0
        out.append({
            "mbps": round(mbps, round_mbps),
            "avg_mbps": round(avg, round_mbps),
            "dur_s": round(getattr(o, "flow_duration_s", 0.0), round_dur),
            "obs": i + 1,
        })
    return out


def build_flow_context(flow_id: int, observations: Sequence[Any],
                       strategy_label: str) -> Dict[str, Any]:
    """Context for one flow under the given strategy."""
    n = window_size_for(strategy_label)
    series = observation_series(observations)
    if not series:
        return {"flow_id": flow_id, "observations": []}
    window = series[-n:]                    # no padding during warm-up
    for item in window:
        item["flow_id"] = flow_id
    return {"flow_id": flow_id, "observations": window}


def build_context(flows: Dict[int, Any], strategy_label: str,
                  max_flows: int = 10) -> List[Dict[str, Any]]:
    """Context for every active flow, most intense flow first.

    The ordering key is the current throughput, which is already present in
    the payload; it introduces no new information.
    """
    ctx = []
    for fid, fs in flows.items():
        obs = getattr(fs, "observations", None)
        if not obs:
            continue
        ctx.append(build_flow_context(fid, obs, strategy_label))
    ctx.sort(key=lambda c: c["observations"][-1]["mbps"], reverse=True)
    return ctx[:max_flows]


def current_observation(flow_context: Dict[str, Any]) -> Dict[str, Any]:
    """The observation the policy applies to: the last one."""
    obs = flow_context.get("observations") or []
    if not obs:
        raise ValueError(f"flow {flow_context.get('flow_id')} has no observations")
    return obs[-1]


def assert_no_leakage(payload: Any, where: str = "payload") -> None:
    """Raise if any oracle-derived key appears anywhere in a model payload."""
    import json as _json
    blob = payload if isinstance(payload, str) else _json.dumps(payload)
    hits = [k for k in FORBIDDEN_INPUT_KEYS if k in blob]
    if hits:
        raise AssertionError(f"oracle leakage in {where}: {hits}")
