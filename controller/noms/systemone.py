"""System One backend for decision models (Sections 6-9).

Direct HTTP to POST {base}/v1/systemone. No SDK dependency: the experiment
must control the exact payload, timing, raw response and errors.

One HTTP call per TELEMETRY CYCLE, never one per flow. All active flows go in
a single `state`; each flow gets one `choice` question. This keeps the
experimental unit identical to the generative controller: one control decision
per telemetry window.

The template is frozen. Tev1 and Nimble receive byte-identical state and
questions; there is no per-model prompt tuning.
"""
import hashlib
import json
from typing import Any, Dict, List, Sequence, Tuple

from .policy import THR_MBPS, THR_DUR_S, ALLOW, MARK

SYSTEMONE_TEMPLATE_VERSION = "systemone_policy_v1"

# Option order is fixed and never randomised. allow first, mark second.
CHOICE_ORDER: Tuple[str, str] = (ALLOW, MARK)

INSTRUCTIONS = (
    "Select the traffic-treatment action required for flow_id {flow_id}. "
    "The decision applies to the latest observation in that flow's "
    "observations list. Earlier observations are temporal context. "
    "Apply the fixed policy exactly. Threshold comparisons are strict."
)
CRITERIA = {
    ALLOW: ("Select allow when avg_mbps is less than or equal to "
            f"{THR_MBPS:g} Mbps OR dur_s is less than or equal to "
            f"{THR_DUR_S:g} seconds for the latest observation. "
            "Equality to either threshold means allow."),
    MARK: (f"Select mark only when avg_mbps is greater than {THR_MBPS:g} Mbps "
           f"AND dur_s is greater than {THR_DUR_S:g} seconds for the latest "
           "observation."),
}


def template_sha256() -> str:
    """Stable hash of the frozen template. Changing it invalidates prior runs."""
    norm = json.dumps({"version": SYSTEMONE_TEMPLATE_VERSION,
                       "instructions": INSTRUCTIONS,
                       "criteria": CRITERIA,
                       "order": list(CHOICE_ORDER)},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(norm.encode()).hexdigest()


def build_request(model: str, flow_contexts: Sequence[Dict[str, Any]],
                  keep_alive: Any = None) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Build one System One request for a whole cycle.

    Returns (request_body, question_id -> flow_id).
    The mapping is kept OUTSIDE the payload: the model is told which flow to
    judge through the instruction text, never through the question id.
    """
    if not flow_contexts:
        raise ValueError("no active flows: nothing to ask")
    if len(flow_contexts) > 64:
        raise ValueError(f"{len(flow_contexts)} flows exceeds the 64-question limit")

    state = {"flows": [
        {"flow_id": str(fc["flow_id"]), "observations": [
            {"flow_id": str(fc["flow_id"]), "mbps": o["mbps"],
             "avg_mbps": o["avg_mbps"], "dur_s": o["dur_s"], "obs": o["obs"]}
            for o in fc["observations"]]}
        for fc in flow_contexts]}

    questions: Dict[str, Any] = {}
    qmap: Dict[str, int] = {}
    for i, fc in enumerate(flow_contexts):
        qid = f"q{i:03d}"
        qmap[qid] = fc["flow_id"]
        questions[qid] = {
            "type": "choice",
            "instructions": INSTRUCTIONS.format(flow_id=fc["flow_id"]),
            # dict order is preserved in JSON: allow then mark, always
            "criteria": {k: CRITERIA[k] for k in CHOICE_ORDER},
        }

    body: Dict[str, Any] = {"model": model, "state": state,
                            "questions": questions}
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    return body, qmap


def parse_response(obj: Any, qmap: Dict[str, int]) -> Tuple[List[dict], bool, List[str]]:
    """Normalise a System One response.

    Returns (decisions, systemone_schema_valid, errors).
    A decision is usable when `choice` is allow/mark. Missing secondary
    metadata is recorded as null and never invented; it does not by itself
    discard an otherwise usable choice.
    """
    errs: List[str] = []
    if not isinstance(obj, dict):
        return [], False, ["root_not_object"]
    answers = obj.get("answers")
    if not isinstance(answers, dict):
        return [], False, ["missing_answers"]

    out: List[dict] = []
    for qid, fid in qmap.items():
        a = answers.get(qid)
        if not isinstance(a, dict):
            errs.append(f"{qid}_missing_answer")
            out.append({"flow_id": fid, "question_id": qid, "action": None,
                        "systemone_choice": None, "p_allow": None,
                        "p_mark": None, "systemone_confidence": None,
                        "decision_valid": False})
            continue
        if a.get("type") != "choice":
            errs.append(f"{qid}_type_not_choice")
        choice = a.get("choice")
        if choice not in (ALLOW, MARK):
            errs.append(f"{qid}_choice_invalid:{choice!r}")
            choice = None
        probs = a.get("probabilities")
        if not isinstance(probs, dict):
            errs.append(f"{qid}_missing_probabilities"); probs = {}
        p_allow, p_mark = probs.get(ALLOW), probs.get(MARK)
        for nm, v in (("p_allow", p_allow), ("p_mark", p_mark)):
            if v is not None and not isinstance(v, (int, float)):
                errs.append(f"{qid}_{nm}_not_numeric")
        conf = a.get("confidence")
        if conf is not None and not isinstance(conf, (int, float)):
            errs.append(f"{qid}_confidence_not_numeric"); conf = None
        out.append({
            "flow_id": fid, "question_id": qid,
            # The decision IS `choice`. Never argmax over probabilities,
            # never threshold on confidence (Sec. 8 and 34).
            "action": choice, "systemone_choice": choice,
            "p_allow": p_allow if isinstance(p_allow, (int, float)) else None,
            "p_mark": p_mark if isinstance(p_mark, (int, float)) else None,
            "systemone_confidence": conf,
            "decision_valid": choice in (ALLOW, MARK),
        })
    extra = set(answers) - set(qmap)
    if extra:
        errs.append(f"unexpected_answers:{sorted(extra)}")
    return out, (len(errs) == 0), errs


def version_at_least(found: str, required: str = "0.35.0") -> bool:
    def parts(v):
        out = []
        for chunk in str(v).split("+")[0].split("-")[0].split("."):
            out.append(int("".join(c for c in chunk if c.isdigit()) or 0))
        return out + [0] * (3 - len(out))
    return parts(found) >= parts(required)
