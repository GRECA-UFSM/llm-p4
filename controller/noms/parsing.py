"""Strict parsing and validation of model responses (Section 5).

Design rules taken from the protocol:
  * Never raise inside the decision loop. Every rejection is a recorded
    outcome, not an exception.
  * Reject prose/fences, invalid JSON, NaN/Infinity, duplicate keys, wrong
    container types and wrong field types.
  * Require exactly one decision per requested flow id: no missing, no extra,
    no duplicates.
  * Keep the three verdicts separate:
        valid_json      - the payload is strictly valid JSON
        schema_valid    - structure, types, enums and required fields are right
        policy_consistent - the emitted action equals the oracle
    A well-formed but WRONG action stays schema_valid. The oracle must never
    be used to invalidate it or remove it from the accuracy denominator.
  * RF internal contradiction (both_met disagreeing with action) blocks
    enforcement but does NOT alter the candidate action that gets recorded.
"""
import json
import math
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .policy import ACTIONS

AF_FIELDS = ("flow_id", "action", "confidence", "justification")
RF_FIELDS = ("flow_id", "check_mbps", "check_dur", "both_met", "action",
             "confidence", "justification")


def _no_duplicate_keys(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise ValueError(f"duplicate key: {k}")
        seen[k] = v
    return seen


def _no_nan(obj):
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        raise ValueError("NaN/Infinity not allowed")
    if isinstance(obj, dict):
        for v in obj.values():
            _no_nan(v)
    elif isinstance(obj, list):
        for v in obj:
            _no_nan(v)
    return obj


def parse_strict(text: Any) -> Tuple[bool, Any, str]:
    """Parse the FULL content strictly. Returns (valid_json, obj, reason)."""
    if not isinstance(text, str):
        return False, None, "content_not_string"
    s = text.strip()
    if not s:
        return False, None, "empty_content"
    try:
        obj = json.loads(s, object_pairs_hook=_no_duplicate_keys,
                         parse_constant=lambda c: (_ for _ in ()).throw(
                             ValueError(f"constant {c}")))
        _no_nan(obj)
    except Exception as e:                       # noqa: BLE001 - recorded, not raised
        return False, None, f"json_error:{type(e).__name__}"
    return True, obj, ""


def validate_response(obj: Any, requested_ids: Sequence[int],
                      serialization: str) -> Tuple[bool, List[Dict], List[str]]:
    """Validate structure/types/coverage. Returns (schema_valid, decisions, errors).

    `decisions` are returned even when schema_valid is False, so that the
    campaign can record what the model actually emitted.
    """
    errs: List[str] = []
    fields = AF_FIELDS if serialization == "AF" else RF_FIELDS

    if not isinstance(obj, dict):
        return False, [], ["root_not_object"]
    if "decisions" not in obj:
        return False, [], ["missing_decisions"]
    dec = obj["decisions"]
    if not isinstance(dec, list):
        return False, [], ["decisions_not_list"]

    out: List[Dict] = []
    seen_ids: List[Any] = []
    for i, d in enumerate(dec):
        if not isinstance(d, dict):
            errs.append(f"decision[{i}]_not_object")
            continue
        for f in fields:
            if f not in d:
                errs.append(f"decision[{i}]_missing_{f}")
        fid = d.get("flow_id")
        if not isinstance(fid, int) or isinstance(fid, bool):
            errs.append(f"decision[{i}]_flow_id_type")
        else:
            seen_ids.append(fid)
        act = d.get("action")
        if not isinstance(act, str) or act.lower() not in ACTIONS:
            errs.append(f"decision[{i}]_action_invalid")
        conf = d.get("confidence")
        if not isinstance(conf, (int, float)) or isinstance(conf, bool) \
                or not (0.0 <= float(conf) <= 1.0):
            errs.append(f"decision[{i}]_confidence_invalid")
        if serialization == "RF" and not isinstance(d.get("both_met"), bool):
            errs.append(f"decision[{i}]_both_met_type")
        out.append(d)

    req = list(requested_ids)
    missing = [i for i in req if i not in seen_ids]
    extra = [i for i in seen_ids if i not in req]
    dups = [i for i in set(seen_ids) if seen_ids.count(i) > 1]
    if missing:
        errs.append(f"missing_ids:{sorted(missing)}")
    if extra:
        errs.append(f"extra_ids:{sorted(set(extra))}")
    if dups:
        errs.append(f"duplicate_ids:{sorted(dups)}")

    return (len(errs) == 0), out, errs


def validate_decision(d: Any, serialization: str) -> Tuple[bool, List[str]]:
    """Validate ONE decision on its own (Sec. 5).

    Returns (decision_schema_valid, decision_validation_errors). A broken
    sibling must never invalidate this decision, so nothing here looks at the
    rest of the response, and the caller must not infer per-flow validity by
    string-matching a global error list.
    """
    errs: List[str] = []
    fields = AF_FIELDS if serialization == "AF" else RF_FIELDS
    if not isinstance(d, dict):
        return False, ["decision_not_object"]
    for f in fields:
        if f not in d:
            errs.append(f"missing_{f}")
    fid = d.get("flow_id")
    if not isinstance(fid, int) or isinstance(fid, bool):
        errs.append("flow_id_type")
    act = d.get("action")
    if not isinstance(act, str) or act.lower() not in ACTIONS:
        errs.append("action_invalid")
    conf = d.get("confidence")
    if not isinstance(conf, (int, float)) or isinstance(conf, bool) \
            or not (0.0 <= float(conf) <= 1.0):
        errs.append("confidence_invalid")
    if serialization == "RF" and not isinstance(d.get("both_met"), bool):
        errs.append("both_met_type")
    return (len(errs) == 0), errs


def rf_internally_consistent(d: Mapping[str, Any]) -> bool:
    """both_met must agree with the emitted action. Blocks enforcement only."""
    bm = d.get("both_met")
    act = str(d.get("action", "")).lower()
    if not isinstance(bm, bool) or act not in ACTIONS:
        return False
    return (act == "mark") == bm


def field_order_ok(raw_decision_text: str, serialization: str) -> bool:
    """Check field ORDER in the original serialized object, before normalizing.

    Section 2 item 3: order must be verified on the response as received.
    """
    fields = AF_FIELDS if serialization == "AF" else RF_FIELDS
    pos = []
    for f in fields:
        i = raw_decision_text.find(f'"{f}"')
        if i < 0:
            return False
        pos.append(i)
    return pos == sorted(pos)
