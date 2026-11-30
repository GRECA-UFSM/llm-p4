"""Model backend abstraction (Section 4).

    Controller -> ContextBuilder -> ModelBackend -> {chat, systemone}

Both backends return the SAME normalised result, so the rest of the controller
keeps working with "allow"/"mark" regardless of which model answered.
"""
import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from . import parsing as noms_parsing
from . import systemone as noms_systemone
from .registry import spec


# ------------------------------------------------- failure classification
# Structural validity depends on CONNECTIVITY/AVAILABILITY, never on a 5xx.
# If an HTTP response was received at all, the request reached the server and
# the run is structurally fine: the failure belongs to the model output and
# the lost decision opportunities stay in the denominator as incorrect.
# The body is NOT interpreted, there is no health check and there is no retry.
#
# Structural: ConnectionError, connection refused, connect/request timeout
# with no usable response, endpoint unavailable, HTTP 404 (model missing),
# and BMv2/control/reset failures (handled by the controller, not here).
def classify_http_status(status):
    """Return (error_class, structural_failure) from the status ALONE."""
    if status == 404:
        return "infrastructure_failure", True
    return "model_output_http_error", False


@dataclass
class BackendResult:
    decisions: List[dict] = field(default_factory=list)
    valid: bool = False
    raw: str = ""
    error: str = ""
    usage_input_tokens: Optional[int] = None
    usage_output_tokens: Optional[int] = None
    backend_metrics: Dict[str, Any] = field(default_factory=dict)
    wall_ms: float = 0.0
    http_status: Optional[int] = None
    model_reported: Optional[str] = None
    error_class: str = ""          # model_output_http_error | infrastructure_failure
    # These four are never None: the controller's abort decision reads
    # structural_failure directly and must never see a missing value.
    structural_failure: bool = False
    model_output_failure: bool = False
    backend_unreachable: bool = False
    # Exactly what went out and what came back, for the raw dumps. Kept as
    # text so the dump is byte-faithful rather than re-serialised.
    request_text: str = ""      # exact JSON sent over HTTP
    response_text: str = ""     # exact JSON received
    content_text: str = ""      # message.content handed to the parser


class ModelBackend:
    api = ""
    needs_policy_ack = True

    def decide(self, context, policy=None, metadata=None) -> BackendResult:
        raise NotImplementedError


class OllamaChatBackend(ModelBackend):
    """Existing generative path. Behaviour is deliberately unchanged."""
    api = "/api/chat"
    needs_policy_ack = True

    def __init__(self, client, prompts, serialization: str):
        self.client = client
        self.prompts = prompts
        self.serialization = serialization

    def decide(self, context, policy=None, metadata=None) -> BackendResult:
        flows = (metadata or {}).get("flows")
        user_prompt = self.prompts.build_cycle(flows)
        t0 = time.perf_counter_ns()
        raw, llm_ms = self.client.query(self.prompts.system_cycle, user_prompt)
        wall = (time.perf_counter_ns() - t0) / 1e6
        # Sec. 1: copy the real payload and the complete response from the
        # client. Reconstructing them here produced a file and a hash that
        # did not describe the actual HTTP exchange.
        request_raw = getattr(self.client, "last_request_raw", b"") or b""
        response_raw = getattr(self.client, "last_response_raw", b"") or b""
        if not response_raw and raw:
            # A client that does not expose the full JSON still must not be
            # recorded as a zero-byte response: fall back to the content.
            response_raw = raw.encode("utf-8")
        res = BackendResult(raw=raw or "", wall_ms=wall,
                            request_text=request_raw.decode("utf-8", "replace"))
        if getattr(self.client, "last_transport_error", ""):
            # No HTTP response at all: connection refused, connect/request
            # timeout, endpoint unavailable. This is the structural case.
            res.error = f"transport:{self.client.last_transport_error}"
            res.error_class = "infrastructure_failure"
            res.structural_failure = True
            res.model_output_failure = False
            res.backend_unreachable = True
            res.backend_metrics.update({
                "error_class": "infrastructure_failure",
                "structural_failure": True,
                "model_output_failure": False,
                "backend_unreachable": True})
        res.response_text = response_raw.decode("utf-8", "replace")
        res.content_text = getattr(self.client, "last_content", "") or ""
        # Sec. 2: capture metrics, raw text and hashes BEFORE attempting to
        # parse. Returning early on a JSON error used to discard done_reason,
        # which is exactly the field that distinguishes truncation from a
        # model emitting bad JSON.
        nat = getattr(self.client, "last_native", {}) or {}
        res.backend_metrics.update({f"ollama_{k}": v for k, v in nat.items()})
        res.usage_input_tokens = nat.get("prompt_eval_count")
        res.usage_output_tokens = nat.get("eval_count")
        res.model_reported = nat.get("model_reported")
        res.backend_metrics["truncated_output"] = (
            nat.get("done_reason") == "length")
        res.backend_metrics["request_payload_sha256"] = hashlib.sha256(
            request_raw).hexdigest()
        res.backend_metrics["response_payload_sha256"] = hashlib.sha256(
            response_raw).hexdigest()
        res.backend_metrics["prompt_chars"] = len(user_prompt)
        res.backend_metrics["request_bytes"] = len(request_raw)
        res.backend_metrics["response_bytes"] = len(response_raw)

        st = getattr(self.client, "last_http_status", None)
        res.http_status = st
        if st is not None and st >= 400:
            body = getattr(self.client, "last_error_body", "") or ""
            # A response was received, so the status alone decides. No body
            # interpretation, no health check, no retry.
            cls, structural = classify_http_status(st)
            res.error = f"http_{st}: {body[:300]}"
            res.error_class = cls
            res.structural_failure = structural
            res.model_output_failure = not structural
            res.backend_unreachable = False
            res.response_text = body
            res.content_text = body
            res.backend_metrics.update({
                "error_body": body[:1000], "error_class": cls,
                "structural_failure": structural,
                "model_output_failure": not structural,
                "backend_unreachable": False})
            return res
        if not raw:
            res.error = "empty_response"
            return res
        ok_json, obj, why = noms_parsing.parse_strict(raw)
        if not ok_json:
            res.error = why
            res.backend_metrics["valid_json"] = False
            return res
        req_ids = [c["flow_id"] for c in context] if context else []
        schema_ok, decs, errs = noms_parsing.validate_response(
            obj, req_ids, self.serialization)
        res.decisions = decs
        res.valid = schema_ok
        # Sec. 4: UPDATE, never replace. Assigning a fresh dict here wiped
        # the native metrics and hashes captured before parsing, so a VALID
        # response lost done_reason and the token counts.
        res.backend_metrics.update({"schema_errors": errs,
                                    "valid_json": True,
                                    "schema_valid": schema_ok})
        if errs:
            res.error = ";".join(errs[:4])
        return res


class SystemOneBackend(ModelBackend):
    """Decision models (tev1, nimble) over POST /v1/systemone.

    One HTTP call per cycle, one choice question per flow. No AF/RF, and no
    Phase-1 policy acknowledgement: the policy lives in the criteria of every
    question, so inventing a chat handshake would not be the same experiment.
    """
    api = "/v1/systemone"
    needs_policy_ack = False

    def __init__(self, base_url: str, model: str, keep_alive: Any = None,
                 timeout: float = 120.0, context_limit: Optional[int] = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive
        self.timeout = timeout
        self.context_limit = (context_limit
                              if context_limit is not None
                              else spec(model).context_tokens)

    def decide(self, context, policy=None, metadata=None) -> BackendResult:
        body, qmap = noms_systemone.build_request(
            self.model, context, keep_alive=self.keep_alive)
        blob = json.dumps(body, separators=(",", ":")).encode()
        res = BackendResult(
            request_text=json.dumps(body, ensure_ascii=False,
                                    separators=(",", ":")))
        res.backend_metrics.update({"request_bytes": len(blob),
                               "n_questions": len(qmap),
                               "template_version":
                                   noms_systemone.SYSTEMONE_TEMPLATE_VERSION,
                               "template_sha256":
                                   noms_systemone.template_sha256()})
        if len(blob) > 64 * 1024:
            res.error = f"request_body_too_large:{len(blob)}"
            return res

        req = urllib.request.Request(
            f"{self.base_url}/v1/systemone", data=blob,
            headers={"Content-Type": "application/json"}, method="POST")
        t0 = time.perf_counter_ns()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                res.http_status = r.status
                raw = r.read().decode()
        except urllib.error.HTTPError as e:
            res.http_status = e.code
            body = e.read().decode(errors="replace")
            res.raw = body
            # The server explains the rejection in {"error": "..."}. Surface it:
            # without this a 400 looks like a silent failure.
            detail = body.strip()
            try:
                detail = json.loads(body).get("error", detail)
            except Exception:
                pass
            cls, structural = classify_http_status(e.code)
            res.error = f"http_{e.code}: {detail[:300]}"
            res.error_class = cls
            res.structural_failure = structural
            res.model_output_failure = not structural
            res.backend_unreachable = False
            res.backend_metrics.update({
                "error_class": cls, "structural_failure": structural,
                "model_output_failure": not structural,
                "backend_unreachable": False})
            res.backend_metrics["error_body"] = body[:1000]
            res.wall_ms = (time.perf_counter_ns() - t0) / 1e6
            return res
        except Exception as e:                       # noqa: BLE001
            res.error = f"transport:{type(e).__name__}"
            res.error_class = "infrastructure_failure"
            res.structural_failure = True
            res.model_output_failure = False
            res.backend_unreachable = True
            res.backend_metrics.update({
                "error_class": "infrastructure_failure",
                "structural_failure": True,
                "model_output_failure": False,
                "backend_unreachable": True})
            res.wall_ms = (time.perf_counter_ns() - t0) / 1e6
            # Even with no response, the request that was attempted stays
            # auditable, so the raw files and hashes are always consistent.
            res.backend_metrics["request_payload_sha256"] = hashlib.sha256(
                blob).hexdigest()
            res.backend_metrics["response_payload_sha256"] = hashlib.sha256(
                b"").hexdigest()
            res.backend_metrics["response_bytes"] = 0
            return res
        res.wall_ms = (time.perf_counter_ns() - t0) / 1e6
        res.raw = raw
        res.response_text = raw
        res.content_text = raw
        res.backend_metrics["response_bytes"] = len(raw.encode())
        res.backend_metrics["request_payload_sha256"] = hashlib.sha256(blob).hexdigest()
        res.backend_metrics["response_payload_sha256"] = hashlib.sha256(
            raw.encode()).hexdigest()

        ok_json, obj, why = noms_parsing.parse_strict(raw)
        if not ok_json:
            res.error = why
            return res
        res.model_reported = obj.get("model") if isinstance(obj, dict) else None
        decs, schema_ok, errs = noms_systemone.parse_response(obj, qmap)
        res.decisions = decs
        res.valid = any(d["decision_valid"] for d in decs)
        usage = obj.get("usage") if isinstance(obj, dict) else None
        if isinstance(usage, dict):
            res.usage_input_tokens = usage.get("input_tokens")
            res.usage_output_tokens = usage.get("output_tokens")
            # Sec. 44 of the brief: the smallest declared context governs the
            # design. Abort rather than truncate or shrink the payload.
            if (self.context_limit and res.usage_input_tokens
                    and res.usage_input_tokens > self.context_limit):
                res.error = (f"input_tokens {res.usage_input_tokens} exceeds "
                             f"{self.model} context {self.context_limit}")
        res.backend_metrics.update({
            "systemone_schema_valid": schema_ok,
            "systemone_errors": errs,
            "request_payload_sha256": hashlib.sha256(blob).hexdigest(),
            "response_payload_sha256": hashlib.sha256(raw.encode()).hexdigest()})
        return res


    def warmup(self) -> bool:
        """One real, discarded /v1/systemone inference (Sec. 6).

        Loads the model so cold-start does not land on the first measured
        cycle. The result is thrown away entirely: it reaches no cycle row,
        no decision row, no latency, token or deadline metric and no paper
        CSV. Returns True when the endpoint answered.
        """
        ctx = [{"flow_id": 999999, "observations": [
            {"flow_id": 999999, "mbps": 1.0, "avg_mbps": 1.0,
             "dur_s": 1.0, "obs": 1}]}]
        res = self.decide(ctx)
        return res.http_status == 200 and not res.error


def preflight_systemone(base_url: str, models: Sequence[str],
                        timeout: float = 10.0) -> Dict[str, Any]:
    """Version and model-availability gate. Never downloads anything."""
    out: Dict[str, Any] = {"ok": False, "ollama_version": None,
                           "missing_models": [], "errors": []}
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/version",
                                    timeout=timeout) as r:
            out["ollama_version"] = json.loads(r.read().decode()).get("version")
    except Exception as e:                           # noqa: BLE001
        out["errors"].append(f"version_query_failed:{type(e).__name__}")
        return out
    if not noms_systemone.version_at_least(out["ollama_version"], "0.35.0"):
        out["errors"].append(
            f"Ollama {out['ollama_version']} < 0.35.0 required for "
            f"/v1/systemone. No fallback to /api/chat.")
        return out
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/tags",
                                    timeout=timeout) as r:
            have = {m.get("name") for m in
                    json.loads(r.read().decode()).get("models", [])}
    except Exception as e:                           # noqa: BLE001
        out["errors"].append(f"tags_query_failed:{type(e).__name__}")
        return out
    for m in models:
        if m not in have and f"{m}:latest" not in have:
            out["missing_models"].append(m)
    if out["missing_models"]:
        out["errors"].append("run: " + "; ".join(
            f"ollama pull {m}" for m in out["missing_models"]))
        return out
    out["ok"] = True
    return out
