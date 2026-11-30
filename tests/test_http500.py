#!/usr/bin/env python3
"""End-to-end: an HTTP 500 from Ollama must NOT stop the campaign.

This test deliberately crosses every layer the field failure crossed:

    mock requests.post
        -> OllamaClient.query()
        -> OllamaChatBackend.decide()
        -> Controller.run_cycle()        (the real error path)
        -> Controller._finalize()        (the real run_valid expression)
        -> run_summary.json
        -> the campaign fail-fast predicate

A unit test on BackendResult alone would have passed in v5.2 and v5.3 while
the campaign still aborted, because the real abort came from
raise_for_status() upstream of the classification. Only the full path proves
the fix.

Structural cases (connection refused, timeout with no response, HTTP 404 for
a missing model) are asserted here too, so the distinction cannot regress in
either direction.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "controller"))

# scapy is only needed for packet sniffing; stub it so the controller imports
# in a plain Python environment.
if "scapy" not in sys.modules:
    _sc = types.ModuleType("scapy")
    _al = types.ModuleType("scapy.all")

    class _Pk:
        fields_desc = []

        def __init__(self, *a, **k):
            pass

    for _n in ("Packet", "Ether", "IP", "UDP"):
        setattr(_al, _n, type(_n, (_Pk,), {}))
    for _n in ("BitField", "ShortField", "IntField", "LongField", "ByteField",
               "XByteField", "IPField", "FieldLenField", "PacketListField",
               "StrLenField", "ConditionalField"):
        setattr(_al, _n, type(_n, (), {"__init__": lambda s, *a, **k: None}))
    _al.sniff = lambda *a, **k: None
    _al.bind_layers = lambda *a, **k: None
    sys.modules["scapy"] = _sc
    sys.modules["scapy.all"] = _al

import llm_controller as L                                      # noqa: E402
from noms import backends as noms_backends                      # noqa: E402

FAIL = []


def check(cond, label):
    if cond:
        print(f"  [ok] {label}")
    else:
        print(f"  [FAIL] {label}")
        FAIL.append(label)


# --------------------------------------------------------------- fixtures
class FakeHTTPResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, status_code, body_obj=None, body_text=None):
        self.status_code = status_code
        if body_obj is not None:
            self.text = json.dumps(body_obj)
        else:
            self.text = body_text or ""
        self.content = self.text.encode("utf-8")

    def raise_for_status(self):
        # Present so that any code still calling it would raise, which the
        # grep below forbids. The production path must read status_code.
        if self.status_code >= 400:
            raise RuntimeError(f"HTTPError {self.status_code}")

    def json(self):
        return json.loads(self.text)


def post_500(url, data=None, headers=None, json=None, timeout=None):
    return FakeHTTPResponse(
        500, body_obj={"error": "json: cannot unmarshal string into Go "
                                "value of type api.ChatResponse"})


def post_404(url, data=None, headers=None, json=None, timeout=None):
    return FakeHTTPResponse(
        404, body_obj={"error": "model 'ministral-3:3b' not found"})


def post_refused(url, data=None, headers=None, json=None, timeout=None):
    raise L.requests.exceptions.ConnectionError(
        "HTTPConnectionPool: Connection refused")


def post_timeout(url, data=None, headers=None, json=None, timeout=None):
    raise L.requests.exceptions.ReadTimeout("Read timed out")


def make_args(outdir, num_cycles=1):
    scen = os.path.join(outdir, "scenario.json")
    with open(scen, "w") as f:
        json.dump({"name": "C_mixed", "flow_roles": {"5001": "elephant",
                                                     "5002": "mice"}}, f)
    phases = os.path.join(outdir, "_phases.json")
    with open(phases, "w") as f:
        json.dump([{"start_s": 0, "phase": "mixed"}], f)
    gt = os.path.join(outdir, "_gt.json")
    with open(gt, "w") as f:
        json.dump({"mixed": {"expected_action": "allow"}}, f)
    return argparse.Namespace(
        run_id="http500test", scenario_id="C_mixed",
        model="ministral-3:3b", strategy="S2", context="SO", window_size=3,
        output_dir=outdir, operator_policy_file=None,
        iface="lo", aggr_window=10, tel_window=10,
        elephant_bps=8_000_000, elephant_duration=15, switch_id=1,
        switch_thrift=9090, ollama_url="http://127.0.0.1:11434",
        num_predict=2048, num_ctx=4096, seed=42, timeout=120,
        num_cycles=num_cycles, stabilization=0,
        scenario_phase_file=phases, ground_truth_file=gt,
        scenario_file=scen, keep_alive="10m",
        memory_k=3, memory_max_size=1000)


def make_snapshot(n_flows=2):
    """Two flows, each with one fresh observation in this window."""
    flows, arrivals = {}, []
    now = 1000.0
    for i in range(n_flows):
        fid = i + 1
        dport = 5001 + i
        fs = L.FlowState(flow_id=fid,
                         five_tuple=("10.0.1.1", "10.0.2.2", 9000 + i, dport, 6))
        obs = L.FlowObs(switch_id=1, flow_id=fid, amt_bytes=100_000_000,
                        prev_ts=now - 10.0, curr_ts=now,
                        throughput_bps=16_000_000.0, wall_time=now,
                        flow_duration_s=50.0)
        fs.add_obs(obs)
        flows[fid] = fs
        arrivals.append(L.TelemetryArrival(
            wall_time=now, flow_id=fid, switch_id=1,
            amt_bytes=obs.amt_bytes, flow_duration_s=50.0,
            throughput_bps=16_000_000.0, window_id=2))
    return L.WindowSnapshot(window_id=2, close_time=now, flows=flows,
                            arrivals=arrivals)


def run_one_cycle(poster, num_cycles=1):
    """Drive the REAL controller through one cycle with a mocked transport."""
    outdir = tempfile.mkdtemp(prefix="http500_")
    orig = L.requests.post
    L.requests.post = poster
    try:
        ctrl = L.Controller(make_args(outdir, num_cycles))
        # Structural preconditions that this test is not about: the BMv2
        # reset and the table clear are asserted by the smoke, not here.
        ctrl.state_reset_ok = True
        ctrl.start_time = 1000.0 - 50.0
        ctrl.run_cycle(make_snapshot())
        bres_cycle = ctrl.cycle_records[-1] if ctrl.cycle_records else {}
        ctrl._finalize()
        with open(os.path.join(outdir, "run_summary.json")) as f:
            summary = json.load(f)
        with open(os.path.join(outdir, "decisions.jsonl")) as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        return ctrl, summary, rows, bres_cycle, outdir
    finally:
        L.requests.post = orig


# ============================ 1. HTTP 500 ==============================
print("\n== HTTP 500: model output failure, campaign continues ==")

# --- the backend object itself, through the real client -----------------
_orig = L.requests.post
L.requests.post = post_500
try:
    _client = L.OllamaClient("http://127.0.0.1:11434", "ministral-3:3b",
                             num_predict=2048, num_ctx=4096, seed=42)
    _prompts = L.PromptBuilder(8_000_000, 15, {}, strategy="S2",
                               context="SO", window_size=3)
    _backend = noms_backends.OllamaChatBackend(_client, _prompts, "RF")
    result = _backend.decide([{"flow_id": 1, "observations": []}],
                             metadata={"flows": {}})
finally:
    L.requests.post = _orig

# Exactly the asserts named in the specification.
assert result.structural_failure is False, "structural_failure must be False"
assert result.model_output_failure is True, "model_output_failure must be True"
assert result.http_status == 500, f"http_status is {result.http_status!r}"

check(result.http_status == 500, "http_status == 500")
check(result.model_output_failure is True, "model_output_failure is True")
check(result.structural_failure is False, "structural_failure is False")
check(result.backend_unreachable is False, "backend_unreachable is False")
check(result.error_class == "model_output_http_error",
      f"error_class == model_output_http_error (got {result.error_class!r})")
for _field in ("http_status", "model_output_failure", "structural_failure",
               "backend_unreachable"):
    check(getattr(result, _field) is not None, f"{_field} is not None")
check("500" in (result.error or ""), "the error text carries the status")
check(result.request_text.startswith("{"),
      "provenance: the request payload was preserved")
check("unmarshal" in result.response_text,
      "provenance: the raw error body was preserved")
check(result.backend_metrics.get("request_payload_sha256"),
      "provenance: the request hash was computed before the decision")

# --- the full controller path ------------------------------------------
ctrl, summary, rows, cyc, outdir = run_one_cycle(post_500)

assert summary["run_valid"] is True, f"run_valid is {summary['run_valid']!r}"
campaign_should_abort = summary["run_valid"] is not True
assert campaign_should_abort is False, "the campaign must not abort"

check(summary["run_valid"] is True, "run_summary run_valid is True")
check(summary.get("backend_unreachable") is False,
      "run_summary backend_unreachable is False")
check(campaign_should_abort is False, "campaign_should_abort is False")
check(ctrl.backend_unreachable is False,
      "the controller never set backend_unreachable")
check(cyc.get("http_status") == 500, "cycles.jsonl records http_status=500")
check(cyc.get("structural_failure") is False,
      "cycles.jsonl records structural_failure=False")

# N expected flows + HTTP 500 -> N decision rows, each an error.
check(len(rows) == 2, f"two expected flows give two decision rows (got {len(rows)})")
for r in rows:
    check(r.get("decision_valid") is False, f"flow {r.get('flow_id')}: decision_valid False")
    check(r.get("candidate_action") is None, f"flow {r.get('flow_id')}: candidate_action null")
    check(r.get("candidate_action_correct") is False,
          f"flow {r.get('flow_id')}: candidate_correct False")
    check(r.get("effective_correct") is False,
          f"flow {r.get('flow_id')}: effective_correct False")
    check(r.get("error_type") == "model_output_http_error",
          f"flow {r.get('flow_id')}: error_type is {r.get('error_type')!r}")
    check(r.get("http_status") == 500, f"flow {r.get('flow_id')}: http_status 500")
    check(r.get("structural_failure") is False,
          f"flow {r.get('flow_id')}: structural_failure False")
shutil.rmtree(outdir, ignore_errors=True)

# ====================== 2. structural failures =========================
print("\n== connection refused: structural, campaign aborts ==")
ctrl, summary, rows, cyc, outdir = run_one_cycle(post_refused)
check(cyc.get("structural_failure") is True, "structural_failure True")
check(ctrl.backend_unreachable is True, "backend_unreachable True")
check(summary["run_valid"] is False, "run_valid False")
check(summary["run_valid"] is not True, "campaign aborts")
check(len(rows) == 2, "the lost decision opportunities are still recorded")
shutil.rmtree(outdir, ignore_errors=True)

print("\n== read timeout with no response: structural ==")
ctrl, summary, rows, cyc, outdir = run_one_cycle(post_timeout)
check(cyc.get("structural_failure") is True, "structural_failure True")
check(summary["run_valid"] is False, "run_valid False")
shutil.rmtree(outdir, ignore_errors=True)

print("\n== HTTP 404, model missing: structural ==")
ctrl, summary, rows, cyc, outdir = run_one_cycle(post_404)
check(cyc.get("http_status") == 404, "http_status 404 recorded")
check(cyc.get("structural_failure") is True, "structural_failure True")
check(summary["run_valid"] is False, "run_valid False")
shutil.rmtree(outdir, ignore_errors=True)

# ============ 3. HTTP 500 during phase1_init_policy() ==================
# The policy acknowledgement is a chat call like any other. A 5xx there means
# the endpoint answered and the model was reached, so it is a model-output
# failure of initialization: SystemExit(2) is reserved for no response at
# all, a transport failure, or HTTP 404 for a missing model.
print("\n== HTTP 500 in phase1_init_policy: no SystemExit, phase2 continues ==")


def run_phase1(poster):
    outdir = tempfile.mkdtemp(prefix="http500p1_")
    orig = L.requests.post
    L.requests.post = poster
    try:
        ctrl = L.Controller(make_args(outdir))
        # Phase 1 starts with the BMv2 reset, which has no switch here. Only
        # the acknowledgement path is under test, so the verified reset is
        # stubbed out; the smoke covers the real reset.
        ctrl.enforcer.clear = lambda: True
        ctrl.enforcer.table_is_empty = lambda: True
        ctrl.enforcer.reset_registers = lambda: (
            True, {"readback": {}, "reset_ok": True,
                   "registers_reset_count": len(L.Enforcer.P4_REGISTERS)})
        ctrl.collector.reset = lambda: None
        ctrl.collector.start = lambda: None
        ctrl.stabilization = 0
        exc = None
        try:
            ctrl.phase1_init_policy()
        except BaseException as e:                           # noqa: BLE001
            exc = e
        return ctrl, exc, outdir
    finally:
        L.requests.post = orig


_ctrl, _exc, _outdir = run_phase1(post_500)
assert not isinstance(_exc, SystemExit), (
    f"HTTP 500 in phase 1 raised SystemExit({getattr(_exc, 'code', None)})")
check(_exc is None, f"no exception raised (got {_exc!r})")
check(not isinstance(_exc, SystemExit), "no SystemExit on HTTP 500")
check(_ctrl.ollama.last_http_status == 500, "the 500 was recorded, not swallowed")
check(_ctrl.state_reset_ok is True, "phase 1 completed past the reset gate")
check(_ctrl.run_valid is True, "run stays valid after a failed acknowledgement")
# Phase 2 can continue: nothing structural was flagged.
check(_ctrl.backend_unreachable is False, "backend_unreachable still False")
_led = [json.loads(ln) for ln in
        open(os.path.join(_outdir, "ledger.jsonl")) if ln.strip()]
_init = [r for r in _led if r.get("phase_type") == "initialization"]
check(len(_init) == 1, "the initialization row was written anyway")
if _init:
    check(_init[0].get("init_http_status") == 500, "ledger records http 500")
    check(_init[0].get("init_ack_failed") is True, "ledger records the failed ack")
    check(_init[0].get("init_structural_failure") is False,
          "ledger records it as non-structural")
# phase2_run() is reachable: the controller was not torn down.
check(_ctrl.cycle == 0 and _ctrl.cycle_records == [],
      "phase 2 has not run yet and is still reachable")
shutil.rmtree(_outdir, ignore_errors=True)

print("\n== phase1: structural cases still exit 2 ==")
for _name, _poster in (("connection refused", post_refused),
                       ("read timeout", post_timeout),
                       ("HTTP 404 model missing", post_404)):
    _c, _e, _o = run_phase1(_poster)
    check(isinstance(_e, SystemExit) and _e.code == 2,
          f"{_name}: SystemExit(2) (got {_e!r})")
    shutil.rmtree(_o, ignore_errors=True)

# ================= 4. no second path can turn 500 structural ===========
print("\n== source invariants ==")
_ctrl_src = open(os.path.join(ROOT, "controller", "llm_controller.py")).read()
_bk_src = open(os.path.join(ROOT, "controller", "noms", "backends.py")).read()
check("raise_for_status" not in _ctrl_src,
      "llm_controller.py no longer calls raise_for_status()")
check("raise_for_status" not in _bk_src,
      "backends.py does not call raise_for_status()")
check("max_retries" not in _bk_src and "for _attempt" not in _bk_src,
      "no retry loop in the backend")
check("ollama_health_ok" not in _bk_src,
      "the post-failure health check is gone")
# backend_unreachable is set in exactly one place in the controller, and only
# from structural_failure.
_sets = [ln.strip() for ln in _ctrl_src.splitlines()
         if "self.backend_unreachable = True" in ln]
check(len(_sets) == 1,
      f"backend_unreachable is assigned True in one place (found {len(_sets)})")
check("if bres.structural_failure:" in _ctrl_src,
      "the abort decision reads backend_result.structural_failure")
for _bad in ("http_status >= 500", "status_code >= 500", "HTTPError)",
             "5 <= status", "status >= 500"):
    check(_bad not in _ctrl_src,
          f"no status-based structural inference in the controller: {_bad!r}")

print(f"\n{'FAILED' if FAIL else 'PASSED'}: {len(FAIL)} failures")
for f in FAIL:
    print("   -", f)
sys.exit(1 if FAIL else 0)
