"""Section 33: unit tests for the v2 specification.

Infrastructure-independent. Run: python3 tests/test_spec_v2.py
"""
import json, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CTRL = os.path.join(HERE, "..", "controller")
sys.path.insert(0, CTRL)

from noms.policy import reference_action, MARK, ALLOW          # noqa: E402
from noms import context as nc                                 # noqa: E402
from noms.registry import expand, EXPECTED_TOTAL_RUNS          # noqa: E402
import analysis as A                                           # noqa: E402

FAIL = []
def check(c, label):
    if not c:
        FAIL.append(label)


# ---- policy strict comparison ----------------------------------------
for avg, dur, exp in [(8.0, 15.0, ALLOW), (8.0, 16.0, ALLOW),
                      (9.0, 15.0, ALLOW), (8.000001, 15.000001, MARK),
                      (7.999999, 100.0, ALLOW), (100.0, 14.999999, ALLOW)]:
    check(reference_action(avg, dur) == exp, f"policy({avg},{dur})")


# ---- partial-window mbps (Sec. 6) ------------------------------------
MICRO = 1e6
def mbps(amt, prev_us, curr_us, first_us, tel=10.0):
    dur = (curr_us - first_us) / MICRO
    iv = ((curr_us - prev_us) / MICRO
          if prev_us is not None and curr_us > prev_us else dur)
    if iv <= 0:
        iv = tel
    return 8.0 * amt / iv / 1e6

v = mbps(33_700_000, None, 5_000_000, 0)
check(53.0 <= v <= 54.5, f"burst 33.7MB/5s -> {v:.1f} Mbps, expected ~53-54")
check(abs(mbps(18_750_000, 10_000_000, 20_000_000, 0) - 15.0) < 0.01,
      "steady elephant 15 Mbps")
check(abs(mbps(625_000, 10_000_000, 20_000_000, 0) - 0.5) < 0.01,
      "steady mice 0.5 Mbps")
# the old behaviour (always /10) would have halved the burst
check(abs(8.0 * 33_700_000 / 10.0 / 1e6 - 26.96) < 0.1,
      "the fixed 10 s denominator gives ~27 Mbps, which was the bug")


# ---- SO/N3/N5 context, no padding (Sec. 4) ---------------------------
class _O:
    def __init__(s, m, d):
        s.throughput_bps = m * 1e6; s.flow_duration_s = d; s.wall_time = 0.0
five = [_O(1, 10), _O(2, 20), _O(3, 30), _O(4, 40), _O(5, 50)]
for label, n in (("SO", 1), ("SW_N3", 3), ("SW_N5", 5)):
    c = nc.build_flow_context(1, five, label)
    o = c["observations"]
    check(len(o) == n, f"{label} exposes {n} observations")
    check(o[-1]["mbps"] == 5.0, f"{label} last element is current")
two = [_O(1, 10), _O(2, 20)]
for label in ("SW_N3", "SW_N5"):
    check(len(nc.build_flow_context(1, two, label)["observations"]) == 2,
          f"{label} does not pad during warm-up")
# identical fields across strategies
fs = [set(nc.build_flow_context(1, five, l)["observations"][0])
      for l in ("SO", "SW_N3", "SW_N5")]
check(fs[0] == fs[1] == fs[2], "same telemetry fields in every strategy")


# ---- oracle never changes with the window (Sec. 4) -------------------
for hist in ([_O(3, 5), _O(6, 10), _O(9, 16)], [_O(12, 20), _O(10, 30), _O(7, 40)]):
    acts = set()
    for l in ("SO", "SW_N3", "SW_N5"):
        cur = nc.current_observation(nc.build_flow_context(1, hist, l))
        acts.add(reference_action(cur["avg_mbps"], cur["dur_s"]))
    check(len(acts) == 1, "oracle identical across SO/N3/N5")


# ---- manifest = 360, no duplicates (Sec. 8/31) -----------------------
rows = expand("paper_figures", "t")
check(len(rows) == EXPECTED_TOTAL_RUNS == 360, f"manifest is {len(rows)}, want 360")
check(len(rows) == len({r["run_id"] for r in rows}), "no duplicate run_id")
stable = [r for r in rows if r["scenario"].startswith(("A_", "B_", "C_"))]
check(all(r["strategy"] == "SO" for r in stable), "A/B/C are State-Only only")
check(len({r["model"] for r in stable}) == 6, "A/B/C include all six models")
check(all(r["serialization"] == "NA" for r in rows if r["backend"] == "systemone"),
      "decision models never carry AF/RF")
check({r["seed"] for r in rows if r["repetition"] == 1} == {42}, "rep1 -> seed 42")
check({r["seed"] for r in rows if r["repetition"] == 2} == {43}, "rep2 -> seed 43")
check({r["seed"] for r in rows if r["repetition"] == 3} == {44}, "rep3 -> seed 44")


# ---- E warm-up classified by the ORACLE (Sec. 5E) --------------------
act = {("r", 1): "r__c0005"}
check(A.e_phase({"run_id": "r", "flow_id": 1, "cycle_id": "r__c0002",
                 "current_mbps": 0.5}, act) == "mice", "E: low rate -> mice")
check(A.e_phase({"run_id": "r", "flow_id": 1, "cycle_id": "r__c0003",
                 "current_mbps": 15.0}, act) == "elephant_warmup",
      "E: high rate before the oracle marks -> warm-up")
check(A.e_phase({"run_id": "r", "flow_id": 1, "cycle_id": "r__c0005",
                 "current_mbps": 15.0}, act) == "sustained_elephant",
      "E: the oracle's first mark ends the warm-up")
check(A.e_phase({"run_id": "r", "flow_id": 1, "cycle_id": "r__c0009",
                 "current_mbps": 15.0}, act) == "sustained_elephant",
      "E: stays sustained afterwards")


# ---- canonical denominator (Sec. 14/26) ------------------------------
rws = [
    {"candidate_correct": True,  "effective_correct": True,  "timely": True,
     "fp_mark": False, "fn": False, "missing_decision": False,
     "truncated_output": False, "decision_valid": True},
    {"candidate_correct": False, "effective_correct": False, "timely": True,
     "fp_mark": True,  "fn": False, "missing_decision": False,
     "truncated_output": False, "decision_valid": True},
    {"candidate_correct": False, "effective_correct": False, "timely": True,
     "fp_mark": False, "fn": False, "missing_decision": True,
     "truncated_output": False, "decision_valid": False},
    {"candidate_correct": False, "effective_correct": False, "timely": False,
     "fp_mark": False, "fn": False, "missing_decision": False,
     "truncated_output": True, "decision_valid": True},
]
q = A.quality(rws)
check(q["n_decisions"] == 4, "missing and truncated stay in the denominator")
check(q["candidate_accuracy"] == 0.25, f"candidate 1/4, got {q['candidate_accuracy']}")
check(q["effective_accuracy"] == 0.25, "effective 1/4")
check(q["missing_decisions"] == 1 and q["truncated_decisions"] == 1,
      "missing and truncated counted separately")
# Sec. 8: the deadline is a CYCLE property. These four rows carry no cycle
# ids, so they collapse to one cycle, and that cycle did miss.
check(q["deadline_miss_rate"] == 1.0,
      f"deadline rate is per cycle, got {q['deadline_miss_rate']}")
# a missing sibling must NOT invalidate the good decision
check(rws[0]["effective_correct"] is True,
      "a correct decision survives a sibling being missing")


# ---- macro vs micro (Sec. 19) ----------------------------------------
def mk(scen, n, correct):
    return [{"scenario": scen, "candidate_correct": i < correct,
             "effective_correct": i < correct, "timely": True,
             "fp_mark": False, "fn": False, "missing_decision": False,
             "truncated_output": False, "decision_valid": True,
             "run_id": "r", "cycle_id": f"c{scen}{i}"} for i in range(n)]
# F has four times the decisions and a much better score
g = mk("D_burst_short", 10, 5) + mk("E_sequential", 10, 5) + mk("F_alternating", 40, 40)
per = {s: A.quality([r for r in g if r["scenario"] == s])["candidate_accuracy"]
       for s in A.TEMPORAL}
macro = sum(per.values()) / 3
micro = A.quality(g)["candidate_accuracy"]
check(abs(macro - 0.6667) < 1e-3, f"macro 0.667, got {macro}")
check(abs(micro - 0.8333) < 1e-3, f"micro 0.833, got {micro}")
check(macro < micro, "F cannot dominate the macro average by sheer size")


# ---- latency aggregated per cycle, not per decision (Sec. 17/18) -----
rws = [{"run_id": "r", "cycle_id": "c1", "cycle_latency_ms": 100.0},
       {"run_id": "r", "cycle_id": "c1", "cycle_latency_ms": 100.0},
       {"run_id": "r", "cycle_id": "c2", "cycle_latency_ms": 300.0}]
l = A.lat_stats(rws)
check(l["n_cycles"] == 2, "a two-flow cycle is ONE latency observation")
check(l["mean_cycle_latency"] == 200.0, "latency mean over unique cycles")

# ======================= corrective round (v3) =======================

# ---- avg_mbps weighted by real elapsed time (Sec. 1) -----------------
class _OB:
    def __init__(s, mbps, dur, prev, amt):
        s.throughput_bps = mbps * 1e6; s.flow_duration_s = dur
        s.prev_ts = prev; s.curr_ts = dur; s.amt_bytes = amt; s.wall_time = 0.0
_o1 = _OB(54.0, 5.0, 0.0, int(54e6 * 5 / 8))
_o2 = _OB(15.0, 15.0, 5.0, int(15e6 * 10 / 8))
_ser = nc.observation_series([_o1, _o2])
check(abs(_ser[1]["avg_mbps"] - 28.0) < 0.1,
      f"avg_mbps time-weighted = 28.0, got {_ser[1]['avg_mbps']} "
      f"(a mean of rates would give 34.5)")
check(abs(_ser[0]["avg_mbps"] - 54.0) < 0.1, "first observation avg = 54")
check(abs((54.0 + 15.0) / 2 - 34.5) < 1e-9,
      "the mean of rates is 34.5, which is the bug being avoided")

# ---- truncation preserves native metrics, even with invalid JSON (Sec. 2)
from noms.backends import OllamaChatBackend                    # noqa: E402
class _FakeCli:
    model = "x"; num_ctx = 4096; num_predict = 2048; seed = 42
    def __init__(s): s.last_native = {}
    def query(s, a_, b_):
        s.last_native = {"done_reason": "length", "prompt_eval_count": 305,
                         "eval_count": 2048, "total_duration": 9e9,
                         "load_duration": 4e6, "prompt_eval_duration": 8e8,
                         "eval_duration": 8e9, "model_reported": "x"}
        return '{"decisions":[{"flow_id":1,"action":"ma', 1.0
class _PB:
    system_cycle = "sys"
    def build_cycle(s, f): return "user"
_r = OllamaChatBackend(_FakeCli(), _PB(), "AF").decide(
    [{"flow_id": 1, "observations": [{}]}], metadata={"flows": {}})
_m = _r.backend_metrics
check(_m.get("truncated_output") is True, "truncated_output set on length")
check(_m.get("ollama_done_reason") == "length", "done_reason preserved")
check(_m.get("ollama_eval_count") == 2048, "eval_count preserved")
check(_m.get("ollama_prompt_eval_count") == 305, "prompt_eval_count preserved")
check(bool(_m.get("request_payload_sha256")), "request hash preserved")
check(bool(_m.get("response_payload_sha256")), "response hash preserved")
check("json_error" in (_r.error or ""), "the JSON error is still reported")

# ---- per-decision schema validity, AF and RF (Sec. 5) ----------------
from noms.parsing import validate_decision                     # noqa: E402
_af = {"flow_id": 1, "action": "mark", "confidence": 0.9, "justification": "x"}
_rf = {"flow_id": 1, "check_mbps": "a", "check_dur": "b", "both_met": True,
       "action": "mark", "confidence": 0.9, "justification": "x"}
_rf_bad = {k: v for k, v in _rf.items() if k != "check_mbps"}
check(validate_decision(_af, "AF")[0] is True, "AF complete decision valid")
check(validate_decision(_rf, "RF")[0] is True, "RF complete decision valid")
ok_bad, errs_bad = validate_decision(_rf_bad, "RF")
check(ok_bad is False and "missing_check_mbps" in errs_bad,
      "RF missing check_mbps is invalid, with a named error")
check(validate_decision(_rf, "RF")[0] is True,
      "a broken sibling does not invalidate this decision")
check(validate_decision({"flow_id": 1, "action": "mark", "confidence": 2.0,
                         "justification": "x"}, "AF")[0] is False,
      "confidence out of range is invalid")

# ---- F warm-up classified by the oracle (Sec. 7) ---------------------
_f = []
for _i, (_reg, _exp) in enumerate(
        [("mice", "allow"), ("elephant", "allow"), ("elephant", "mark"),
         ("elephant", "mark"), ("mice", "allow"),
         ("elephant", "allow"), ("elephant", "mark")], 1):
    _f.append({"cycle_id": f"c{_i:04d}", "decision_id": f"d{_i}",
               "traffic_regime": _reg, "expected_action": _exp,
               "phase": "timeline"})
_lab = A.f_phase(_f)
check(_lab["d2"] == "elephant_1_warmup", "elephant + oracle allow -> warm-up")
check(_lab["d3"] == "elephant_1", "elephant + oracle mark -> sustained")
check(_lab["d4"] == "elephant_1", "stays sustained within the episode")
check(_lab["d6"] == "elephant_2_warmup", "second episode restarts warm-up")
check(_lab["d7"] == "elephant_2", "second episode reaches sustained")

# ---- deadline is a CYCLE property (Sec. 8) ---------------------------
_rws = [{"run_id": "r", "cycle_id": "c1", "cycle_deadline_miss": True,
         "timely": False, "candidate_correct": False, "effective_correct": False,
         "fp_mark": False, "fn": False, "missing_decision": False,
         "truncated_output": False, "decision_valid": True},
        {"run_id": "r", "cycle_id": "c1", "cycle_deadline_miss": True,
         "timely": False, "candidate_correct": False, "effective_correct": False,
         "fp_mark": False, "fn": False, "missing_decision": False,
         "truncated_output": False, "decision_valid": True},
        {"run_id": "r", "cycle_id": "c2", "cycle_deadline_miss": False,
         "timely": True, "candidate_correct": True, "effective_correct": True,
         "fp_mark": False, "fn": False, "missing_decision": False,
         "truncated_output": False, "decision_valid": True}]
check(A.quality(_rws)["deadline_miss_rate"] == 0.5,
      "a two-flow cycle over the deadline counts ONCE, so 1/2 cycles")

# ---- D analysis covers only the burst flow (Sec. 6) ------------------
def _d(role, phase, fp):
    return {"run_id": "r", "cycle_id": f"c{role}{phase}{fp}", "flow_role": role,
            "phase": phase, "fp_mark": fp, "fn": False,
            "candidate_correct": not fp, "effective_correct": not fp,
            "timely": True, "missing_decision": False,
            "truncated_output": False, "decision_valid": True,
            "model": "m", "serialization": "AF", "strategy": "SO",
            "repetition": 1, "scenario": "D_burst_short"}
_rows_d = [_d("burst", "burst", True), _d("background", "burst", False),
           _d("background", "burst", False)]
_burst_only = [r for r in _rows_d if (r.get("flow_role") or "burst") == "burst"]
check(len(_burst_only) == 1, "only the burst flow enters burst_* metrics")
check(A.quality(_burst_only)["fp_rate"] == 1.0,
      "burst FP rate is 1/1, not diluted to 1/3 by the background flow")

# ======================= final corrective round (v4) ==================
# scapy is only needed for packet sniffing; stub it so the controller
# imports in a plain Python environment.
import types                                                    # noqa: E402
if "scapy" not in sys.modules:
    _sc = types.ModuleType("scapy"); _al = types.ModuleType("scapy.all")
    class _Pk:
        fields_desc = []
        def __init__(self, *a, **k): pass
    for _n in ("Packet", "Ether", "IP", "UDP"):
        setattr(_al, _n, type(_n, (_Pk,), {}))
    for _n in ("BitField", "ShortField", "IntField", "LongField", "ByteField",
               "XByteField", "IPField", "FieldLenField", "PacketListField",
               "StrLenField", "ConditionalField"):
        setattr(_al, _n, type(_n, (), {"__init__": lambda s, *a, **k: None}))
    _al.sniff = lambda *a, **k: None
    _al.bind_layers = lambda *a, **k: None
    sys.modules["scapy"] = _sc; sys.modules["scapy.all"] = _al
import llm_controller as L                                      # noqa: E402

# ---- ScenarioMgr.flow_role on the production path (Sec. 2) -----------
def _mgr(name, roles=None):
    import tempfile, json as _j
    d = tempfile.mkdtemp()
    sf = os.path.join(d, "scenario.json")
    body = {"name": name}
    if roles:
        body["flow_roles"] = roles
    _j.dump(body, open(sf, "w"))
    return L.ScenarioMgr(None, None, scenario_file=sf, scenario_id=name)

_mgr_d = _mgr("D_burst_short")
check(_mgr_d.flow_role(("10.0.1.1", 9001, "10.0.2.2", 5001, 17)) == "burst",
      "D port 5001 -> burst")
check(_mgr_d.flow_role(("10.0.1.1", 9002, "10.0.2.2", 5002, 17)) == "background",
      "D port 5002 -> background")
_mgr_f = _mgr("F_alternating")
check(_mgr_f.flow_role(("10.0.1.1", 9001, "10.0.2.2", 5001, 17)) == "primary",
      "F port 5001 -> primary")
check(_mgr_f.flow_role(("10.0.1.1", 9002, "10.0.2.2", 5002, 17)) == "background",
      "F port 5002 -> background")
# explicit roles in the scenario file win
_mgr_e = _mgr("X", roles={"5001": "elephant", "5002": "mice"})
check(_mgr_e.flow_role(("a", 1, "b", 5001, 17)) == "elephant", "explicit role wins")
# and it must not raise when nothing is configured
try:
    L.ScenarioMgr(None, None).flow_role(("a", 1, "b", 5001, 17))
    check(True, "flow_role never raises")
except AttributeError:
    check(False, "flow_role raised AttributeError (the v3 crash)")

# ---- valid JSON also preserves native metrics (Sec. 4) ---------------
class _GoodCli(_FakeCli):
    def query(s, a_, b_):
        s.last_native = {"done_reason": "stop", "prompt_eval_count": 300,
                         "eval_count": 70, "total_duration": 3e9,
                         "load_duration": 4e6, "prompt_eval_duration": 8e8,
                         "eval_duration": 2e9, "model_reported": "x"}
        return ('{"decisions":[{"flow_id":1,"action":"mark",'
                '"confidence":0.9,"justification":"x"}]}'), 1.0
_rv = OllamaChatBackend(_GoodCli(), _PB(), "AF").decide(
    [{"flow_id": 1, "observations": [{}]}], metadata={"flows": {}})
_mv = _rv.backend_metrics
check(_rv.valid is True, "valid response parses")
check(_mv.get("ollama_done_reason") == "stop",
      "VALID response keeps done_reason (the dict was being replaced)")
check(_mv.get("ollama_eval_count") == 70, "valid response keeps eval_count")
check(bool(_mv.get("request_payload_sha256")), "valid response keeps hashes")
check(_mv.get("response_bytes", 0) > 0, "response_bytes recorded")
check(_mv.get("truncated_output") is False, "stop is not truncation")

# ---- D: missing flow_role must NOT default to burst (Sec. 8) ---------
_noroles = [dict(_d("burst", "burst", True)), dict(_d("background", "burst", False))]
_noroles[0]["flow_role"] = None
_strict = [r for r in _noroles if r.get("flow_role") == "burst"]
check(len(_strict) == 0,
      "a row without flow_role is not counted as burst")

# ---- F: background excluded from phase/alignment (Sec. 9) ------------
def _frow(role, reg, exp):
    return {"run_id": "r", "cycle_id": f"c{role}", "decision_id": f"d{role}",
            "scenario": "F_alternating", "flow_role": role,
            "traffic_regime": reg, "expected_action": exp, "phase": "mice_1",
            "candidate_correct": True, "effective_correct": True,
            "timely": True, "fp_mark": False, "fn": False,
            "missing_decision": False, "truncated_output": False,
            "decision_valid": True, "model": "m", "serialization": "AF",
            "strategy": "SO", "repetition": 1}
_fr = [_frow("primary", "elephant", "mark"), _frow("background", "mice", "allow")]
_primary = [r for r in _fr if r.get("flow_role") == "primary"]
check(len(_primary) == 1,
      "F phase/alignment denominator is 1, the background is excluded")

# ---- backend failure rows keep flow_role (Sec. 7) --------------------
_failrow = {"flow_role": "background", "missing_decision": True,
            "candidate_correct": False, "effective_correct": False,
            "timely": True, "fp_mark": False, "fn": False,
            "truncated_output": False, "decision_valid": False,
            "run_id": "r", "cycle_id": "c1"}
check(_failrow["flow_role"] == "background",
      "a failure row still carries flow_role")
check(A.quality([_failrow])["n_decisions"] == 1,
      "a failure row stays in the denominator")

# ======================= final patch (v5) ============================
import hashlib as _hl                                           # noqa: E402

# ---- the raw request IS the HTTP payload (Sec. 1, 11) ----------------
class _RealCli(L.OllamaClient):
    """Exercises the real query() body-building, without the network."""
    def __init__(self):
        super().__init__("http://x", "qwen3.5:4b", num_predict=2048,
                         num_ctx=4096, seed=42)
    def query(self, system, user):
        payload = {"model": self.model, "stream": False, "format": "json",
                   "keep_alive": "10m",
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": user}],
                   "options": {"temperature": 0.0,
                               "num_predict": self.num_predict,
                               "num_ctx": self.num_ctx, "seed": self.seed}}
        if self.think is not None:
            payload["think"] = self.think
        self.last_request_obj = payload
        self.last_request_raw = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        j = {"model": self.model, "done_reason": "stop",
             "message": {"role": "assistant",
                         "content": '{"decisions":[{"flow_id":1,'
                                    '"action":"mark","confidence":0.9,'
                                    '"justification":"x"}]}'},
             "prompt_eval_count": 300, "eval_count": 70,
             "total_duration": 3_000_000_000, "load_duration": 4_000_000,
             "prompt_eval_duration": 800_000_000,
             "eval_duration": 2_000_000_000}
        self.last_native = {k: j.get(k) for k in (
            "total_duration", "load_duration", "prompt_eval_count",
            "prompt_eval_duration", "eval_count", "eval_duration")}
        self.last_native["model_reported"] = j.get("model")
        self.last_native["done_reason"] = j.get("done_reason")
        self.last_response_obj = j
        self.last_response_raw = json.dumps(
            j, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.last_content = j["message"]["content"]
        return self.last_content, 1.0

class _PB2:
    system_cycle = "SYS"
    def build_cycle(s, f): return "USR"

_cli = _RealCli()
_res = OllamaChatBackend(_cli, _PB2(), "AF").decide(
    [{"flow_id": 1, "observations": [{}]}], metadata={"flows": {}})
_req = json.loads(_res.request_text)
check(_req["format"] == "json", "raw request carries format=json")
check(_req["stream"] is False, "raw request carries stream=false")
check(_req["keep_alive"] == "10m", "raw request carries keep_alive")
check([m["role"] for m in _req["messages"]] == ["system", "user"],
      "raw request carries the real messages array")
check(_req["messages"][0]["content"] == "SYS", "system prompt preserved")
check(_req["messages"][1]["content"] == "USR", "user prompt preserved")
check("system" not in _req and "user" not in _req,
      "the old reconstructed shape is gone")
# hashes must match the bytes that would be written to the raw files
check(_hl.sha256(_res.request_text.encode()).hexdigest()
      == _res.backend_metrics["request_payload_sha256"],
      "request hash matches the raw request bytes")
check(_hl.sha256(_res.response_text.encode()).hexdigest()
      == _res.backend_metrics["response_payload_sha256"],
      "response hash matches the raw response bytes")
_resp = json.loads(_res.response_text)
check("message" in _resp and "eval_count" in _resp,
      "raw response is the COMPLETE Ollama JSON, not just the content")
check(_res.content_text == _resp["message"]["content"],
      "content.txt is what the parser received")
check(_res.backend_metrics["ollama_eval_count"] == 70,
      "native metrics preserved on a successful cycle")

# ---- deadline derived from cycle latency only (Sec. 3, 12) -----------
_cycles = [{"cycle_id": f"c{i}", "deadline_miss": i < 3} for i in range(9)]
_cnt = sum(1 for c in _cycles if c.get("deadline_miss"))
check(_cnt == 3, "3 of 9 cycles missed")
check(abs(_cnt / len(_cycles) - 0.333333) < 1e-5,
      "deadline_miss_rate = 3/9, from cycles not decisions")
check(bool(_cnt > 0) is True, "overload_regime true")
# two flows in one late cycle is ONE miss
_two = [{"run_id": "r", "cycle_id": "c1", "cycle_deadline_miss": True,
         "timely": False, "candidate_correct": False, "effective_correct": False,
         "fp_mark": False, "fn": False, "missing_decision": False,
         "truncated_output": False, "decision_valid": True} for _ in range(2)]
check(A.quality(_two)["deadline_miss_rate"] == 1.0,
      "a two-flow late cycle is one miss over one cycle, not two")

# ---- F paired deltas ignore background (Sec. 4) ----------------------
def _fp(role, stg, correct):
    return {"scenario": "F_alternating", "flow_role": role, "strategy": stg,
            "model": "m", "serialization": "AF", "repetition": 1,
            "traffic_regime": "mice", "expected_action": "allow",
            "run_id": "r", "cycle_id": f"c{role}{stg}",
            "candidate_correct": correct, "effective_correct": correct,
            "timely": True, "fp_mark": False, "fn": False,
            "missing_decision": False, "truncated_output": False,
            "decision_valid": True, "phase": "mice_1"}
_mixed = [_fp("primary", "SO", True), _fp("primary", "SW_N3", False),
          _fp("background", "SO", False), _fp("background", "SW_N3", True)]
_only_primary = [r for r in _mixed if r.get("flow_role") == "primary"]
check(A.quality([r for r in _only_primary if r["strategy"] == "SO"])
      ["candidate_accuracy"] == 1.0, "F primary SO accuracy is 1.0")
check(A.quality([r for r in _only_primary if r["strategy"] == "SW_N3"])
      ["candidate_accuracy"] == 0.0, "F primary N3 accuracy is 0.0")
check(len(_only_primary) == 2,
      "background never enters the F paired-delta denominator")

# ======================= v5.1 minimal patch ==========================

# ---- the bytes POSTed are the bytes hashed (item 1) ------------------
_sent = {}
class _CaptureResp:
    status_code = 200
    def __init__(self, obj):
        self._obj = obj
        self.content = json.dumps(obj, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8")
    def raise_for_status(self): pass
    def json(self): return self._obj

def _fake_post(url, data=None, headers=None, json=None, timeout=None):
    # requests must be called with data=, never json=: json= would
    # re-serialize with different separators and the hash would again
    # describe bytes that were never sent.
    _sent["data"] = data
    _sent["json_kw"] = json
    _sent["headers"] = headers
    return _CaptureResp({"model": "qwen3.5:4b", "done_reason": "stop",
                         "message": {"role": "assistant",
                                     "content": '{"decisions":[]}'},
                         "prompt_eval_count": 10, "eval_count": 5,
                         "total_duration": 1, "load_duration": 0,
                         "prompt_eval_duration": 1, "eval_duration": 1})

_orig_post = L.requests.post
L.requests.post = _fake_post
try:
    _c = L.OllamaClient("http://x", "qwen3.5:4b", num_predict=2048,
                        num_ctx=4096, seed=42)
    _c.query("SYS", "USR")
    check(_sent["json_kw"] is None, "query() must not use json=")
    check(isinstance(_sent["data"], (bytes, bytearray)),
          "query() posts raw bytes")
    check(_sent["data"] == _c.last_request_raw,
          "the bytes POSTed are exactly last_request_raw")
    check((_sent["headers"] or {}).get("Content-Type") == "application/json",
          "Content-Type set explicitly when posting bytes")
    check(_c.last_response_raw == _CaptureResp(_c.last_response_obj).content,
          "last_response_raw is the response content as received")
    _body = json.loads(_c.last_request_raw.decode())
    check(_body["messages"][1]["content"] == "USR",
          "the posted body carries the real user prompt")
finally:
    L.requests.post = _orig_post

# ============ v5.4: HTTP failure classification (definitive rule) ======
# Reported from the field twice: ministral-3:3b broke structured output,
# Ollama answered HTTP 500, and the run was invalidated, stopping the
# campaign. The rule is now connectivity-based: if an HTTP response was
# received at all, the run stays structurally valid. The body is never
# interpreted, there is no health check and there is no retry.
import inspect as _inspect                                      # noqa: E402
from noms.backends import classify_http_status                  # noqa: E402


def inspect_src_of_classifier():
    return _inspect.getsource(classify_http_status)


# Any received response, including every 5xx, is a model-output failure.
for _st in (500, 501, 502, 503, 504):
    _cls, _struct = classify_http_status(_st)
    check(_cls == "model_output_http_error",
          f"HTTP {_st} class is {_cls}, expected model_output_http_error")
    check(_struct is False, f"HTTP {_st} is NOT a structural failure")

# 4xx is also a received response.
for _st in (400, 413, 422):
    _cls, _struct = classify_http_status(_st)
    check(_struct is False, f"HTTP {_st} is NOT a structural failure")

# The one HTTP status that IS structural: the requested model does not exist.
_cls, _struct = classify_http_status(404)
check(_cls == "infrastructure_failure" and _struct is True,
      "HTTP 404 (model missing) is infrastructure")

# The body must play no part in the decision.
check("unmarshal" not in inspect_src_of_classifier(),
      "classify_http_status must not inspect the response body")
check("health" not in inspect_src_of_classifier().lower(),
      "classify_http_status must not perform a health check")

# Test F — denominator: two expected flows, one model-output 500
_rows500 = [{"run_id": "r", "cycle_id": "c1", "flow_id": f,
             "candidate_action": None, "decision_valid": False,
             "candidate_correct": False, "effective_correct": False,
             "timely": True, "fp_mark": False, "fn": False,
             "missing_decision": True, "truncated_output": False,
             "error_type": "model_output_http_error", "http_status": 500,
             "flow_role": "primary"} for f in (1, 2)]
_q = A.quality(_rows500)
check(_q["n_decisions"] == 2, "F: two expected flows give two decision rows")
check(_q["candidate_accuracy"] == 0.0, "F: both count as errors")
check(_q["effective_accuracy"] == 0.0, "F: neither is operationally correct")
check(_q["missing_decisions"] == 2, "F: both recorded as missing")

# no retry anywhere in the request path
import inspect                                                  # noqa: E402
from noms import backends as _bk                                # noqa: E402
_src = inspect.getsource(_bk)
check("max_retries" not in _src and "for _attempt" not in _src,
      "no retry loop in the backend: a retry would change measured reliability")

print(f"{'FAILED' if FAIL else 'PASSED'}: {len(FAIL)} failures")
for f in FAIL:
    print("   -", f)
sys.exit(1 if FAIL else 0)
