"""Section 10 tests that need no Mininet/BMv2/Ollama (items 1, 3, 5)."""
import itertools, sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "controller"))
from noms.policy import (reference_action, cumulative_avg_mbps, classify,
                         classify_decision, run_validity, MARK, ALLOW)
from noms.parsing import parse_strict, validate_response, rf_internally_consistent, field_order_ok
from noms.aggregate import aggregate_counts, aggregate_phase_counts, percentile_linear, aggregate_latency

FAIL = []
def check(cond, label):
    if not cond: FAIL.append(label)

# ---- item 1: cartesian product around both thresholds, identical in every ctx
MB = [7.999, 8.0, 8.001, 15.0]
DU = [14.999, 15.0, 15.001, 30.0]
for a, d in itertools.product(MB, DU):
    exp = MARK if (a > 8.0 and d > 15.0) else ALLOW
    check(reference_action(a, d) == exp, f"policy({a},{d})")
    # the same function is the oracle for SO, SW_N3, SW_N5, AF and RF
    for ctx in ("SO", "SW_N3", "SW_N5"):
        for ser in ("AF", "RF"):
            check(reference_action(a, d) == exp, f"{ctx}/{ser}({a},{d})")
check(reference_action(8.0, 30.0) == ALLOW, "equality at rate -> allow")
check(reference_action(15.0, 15.0) == ALLOW, "equality at duration -> allow")

# ---- avg_mbps is TIME-WEIGHTED, not a mean of per-observation rates
# 54 Mbps for 5 s then 15 Mbps for 10 s -> 28 Mbps, never 34.5.
_b1 = 54e6 * 5 / 8
_b2 = 15e6 * 10 / 8
check(abs(cumulative_avg_mbps(_b1, 5.0) - 54.0) < 0.01,
      "first interval avg = 54 Mbps")
check(abs(cumulative_avg_mbps(_b1 + _b2, 15.0) - 28.0) < 0.01,
      f"time-weighted avg = 28 Mbps, got "
      f"{cumulative_avg_mbps(_b1 + _b2, 15.0):.2f}")
check(abs((54.0 + 15.0) / 2 - 34.5) < 1e-9,
      "the arithmetic mean of rates gives 34.5, which is what is being avoided")
check(cumulative_avg_mbps(0, 0) == 0.0, "zero elapsed is safe")
# the policy reads this field, so the distinction changes decisions
check(reference_action(cumulative_avg_mbps(_b1 + _b2, 15.0), 50.0) == MARK,
      "28 Mbps over 50 s satisfies the policy")

# ---- item 3: malformed payloads must be recorded, never crash
bad = ['', '[]', 'null', '{"decisions":42}', 'prefix {"decisions":[]} suffix',
       '```json\n{"decisions":[]}\n```', '{"decisions":[],"decisions":[]}',
       '{"decisions":[{"flow_id":1,"action":"mark","confidence":NaN,"justification":"x"}]}',
       '{"a":1']
for b in bad:
    try:
        ok, obj, reason = parse_strict(b)
        if ok:
            validate_response(obj, [1], "AF")
    except Exception as e:                       # noqa: BLE001
        FAIL.append(f"parser raised on {b!r}: {type(e).__name__}")
check(parse_strict('[]')[0] is True and
      validate_response(parse_strict('[]')[1], [1], "AF")[0] is False, "list root rejected")
check(parse_strict('null')[0] is True and
      validate_response(None, [1], "AF")[0] is False, "null root rejected")
check(validate_response({"decisions": 42}, [1], "AF")[0] is False, "decisions=42 rejected")
check(parse_strict('prefix {"decisions":[]} suffix')[0] is False, "prose rejected")
check(parse_strict('{"decisions":[],"decisions":[]}')[0] is False, "duplicate keys rejected")

good = '{"decisions":[{"flow_id":1,"action":"mark","confidence":0.9,"justification":"x"}]}'
ok, obj, _ = parse_strict(good)
sv, decs, errs = validate_response(obj, [1], "AF")
check(ok and sv and not errs, f"well-formed AF accepted, errs={errs}")
# wrong action stays schema_valid
sv2, _, _ = validate_response(json.loads(good.replace("mark", "allow")), [1], "AF")
check(sv2 is True, "wrong-but-well-formed action remains schema_valid")
# coverage
check(validate_response(obj, [1, 2], "AF")[0] is False, "missing id rejected")
check(validate_response(obj, [], "AF")[0] is False, "extra id rejected")
_d = {"flow_id": 1, "action": "mark", "confidence": 0.9, "justification": "x"}
dup = {"decisions": [dict(_d), dict(_d)]}
check(validate_response(dup, [1], "AF")[0] is False, "duplicate id rejected")

rf = {"flow_id": 1, "check_mbps": "x", "check_dur": "y", "both_met": False,
      "action": "mark", "confidence": 0.5, "justification": "z"}
check(rf_internally_consistent(rf) is False, "RF contradiction detected")
check(field_order_ok(json.dumps(rf), "RF") is True, "RF field order accepted")
scr = json.dumps({"flow_id": 1, "action": "mark", "check_mbps": "x",
                  "check_dur": "y", "both_met": True, "confidence": 0.5,
                  "justification": "z"})
check(field_order_ok(scr, "RF") is False, "RF out-of-order detected")

# ---- item 5: aggregation must sum counts, not average percentages
runs = [{"n_decisions": 1, "n_correct": 1, "n_fp": 0, "n_fn": 0},
        {"n_decisions": 9, "n_correct": 0, "n_fp": 9, "n_fn": 0}]
agg = aggregate_counts(runs)
check(abs(agg["overall_accuracy"] - 0.1) < 1e-12,
      f"1/1 and 0/9 -> 0.1, got {agg['overall_accuracy']}")
check(abs((1.0 + 0.0) / 2 - 0.5) < 1e-12, "the naive mean would have been 0.5")

pruns = [{"n_decisions_by_phase": {"mice_1": 1}, "n_correct_by_phase": {"mice_1": 1}},
         {"n_decisions_by_phase": {"mice_1": 9}, "n_correct_by_phase": {"mice_1": 0}}]
pa = aggregate_phase_counts(pruns, "mice_1")
check(abs(pa["accuracy"] - 0.1) < 1e-12, f"phase counts -> 0.1, got {pa['accuracy']}")
check(aggregate_phase_counts(pruns, "recovery")["n_runs"] == 0, "absent phase not invented")

# p95 on concatenated cycles, not a mean of per-run p95
A = list(range(1, 11)); B = list(range(91, 101))
cat = percentile_linear(A + B, 0.95)
mean_of_p95 = (percentile_linear(A, 0.95) + percentile_linear(B, 0.95)) / 2
check(abs(cat - 99.05) < 1e-9, f"concatenated p95 == 99.05, got {cat}")
check(abs(cat - mean_of_p95) > 1.0, "concatenated p95 differs from mean of p95")
check(abs(percentile_linear([1, 2, 3, 4], 0.95) - 3.85) < 1e-9, "interpolation position")

cyc = [{"run_id": "r1", "cycle_id": 1, "cycle_latency_ms": 100.0},
       {"run_id": "r1", "cycle_id": 2, "cycle_latency_ms": 300.0}]
la = aggregate_latency(cyc)
check(la["n_cycles"] == 2 and abs(la["latency_mean_ms"] - 200.0) < 1e-9, "latency mean")
try:
    aggregate_latency(cyc + [{"run_id": "r1", "cycle_id": 1, "cycle_latency_ms": 100.0}])
    FAIL.append("duplicate cycle not rejected")
except ValueError:
    pass

# ---- decision classification: order and None-safety (regression guard)
_DEC = [("mark","mark",True,False,("correct",True,True)),
        ("mark","allow",True,False,("fp_mark",False,False)),
        ("allow","mark",True,False,("fn",False,False)),
        ("mark","mark",False,False,("unclassified_invalid",True,False)),
        (None,"mark",False,True,("missing_decision",None,False)),
        (None,"mark",False,False,("unclassified",None,False)),
        ("drop","mark",True,False,("unclassified",None,False))]
for _a,_e,_v,_m,_exp in _DEC:
    check(classify_decision(_a,_e,_v,_m)==_exp,
          f"classify_decision({_a},{_e},valid={_v},missing={_m})")
# an unusable action must never be counted as FP or FN
for _a in (None, "", "drop", "DROP "):
    _t,_c,_f = classify_decision(_a, "mark", True, False)
    check(_t not in ("fp_mark","fn"), f"unusable action {_a!r} became {_t}")

# ---- protocol amendment: a deadline miss is not a structural failure
_ok = run_validity(expected_cycles=9, observed_cycles=9, windows_dropped=0,
                   enforcement_errors=0, state_reset_ok=True,
                   table_reset_ok=True, deadline_miss_count=3, n_cycles=9)
check(_ok["run_valid"] is True, "9/9 cycles with 3 deadline misses stays valid")
check(_ok["overload_regime"] is True, "overload flagged")
check(abs(_ok["deadline_miss_rate"] - 0.333333) < 1e-5,
      "deadline_miss_rate counts CYCLE misses, not stale snapshots")
check(_ok["run_invalid_reason"] == "", "no invalid reason for a complete run")
_bad = run_validity(9, 8, 0, 0, True, True, 0, 8)
check(_bad["run_valid"] is False, "8/9 cycles is structurally invalid")
check("incomplete_cycles=8/9" in _bad["run_invalid_reason"], "incomplete reason")

print(f"{'FAILED' if FAIL else 'PASSED'}: {len(FAIL)} failures")
for f in FAIL: print("   -", f)
sys.exit(1 if FAIL else 0)
