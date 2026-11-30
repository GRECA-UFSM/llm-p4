#!/usr/bin/env bash
# Technical smoke test. NOT a result: it checks that the pipeline works
# end to end, including the paths the long campaign depends on.
#
#   generative run  -> prompt, strict parser, enforcement
#   Tev1 / Nimble   -> /v1/systemone, choice, probabilities, usage tokens
#   register reset  -> reset + readback, abort on failure
#
# Run with the Mininet topology already up, from the repo root.
set -uo pipefail
cd "$(dirname "$0")"

OLLAMA_URL="${OLLAMA_URL:-http://10.0.2.2:11434}"
# Fresh directory per invocation: run_experiment.py refuses to append to a
# populated run dir, so a fixed path makes the smoke fail on the 2nd run.
STAMP="$(date +%Y%m%d_%H%M%S)"
RESULTS="${RESULTS:-results/smoke_$STAMP}"
SMOKE_TAG="smoke_$STAMP"
POLICY=controller/operator_policy.json
SCEN=E_sequential            # has at least one expected mark
FAILED=0

FAILED_STEPS=""
STEP=""
note() { STEP="$1"; printf '\n== %s ==\n' "$1"; }
verdict() {
  if [ "$1" -eq 0 ]; then echo "  PASS"
  else
    echo "  FAIL (exit $1)"
    FAILED_STEPS="${FAILED_STEPS}
       - ${STEP} (exit $1)"
    case "$1" in
      2) echo "       -> preflight/ack: Ollama unreachable or model missing" ;;
      3) echo "       -> dataplane reset not verified" ;;
      5) echo "       -> no run_summary.json produced" ;;
      6) echo "       -> run_valid=false; see run_invalid_reason below" ;;
    esac
    for _d in "$RESULTS"/*/; do
      [ -f "$_d/run_summary.json" ] && python3 - "$_d" <<'PY'
import json, os, sys
d = sys.argv[1]
j = json.load(open(os.path.join(d, "run_summary.json")))
if not j.get("run_valid", True):
    print(f"       {os.path.basename(d.rstrip('/'))}: "
          f"{j.get('run_invalid_reason')}")
PY
    done
    FAILED=1
  fi
}

note "0a. testbed preflight"
# Without the topology there is no BMv2 and no namespaces, so steps 0b, 1 and
# 4 all fail for the same reason. Say it once, here.
_PF=0
_hosts=$(pgrep -a bash 2>/dev/null | grep -o 'mininet:[A-Za-z0-9_]*' \
          | cut -d: -f2 | sort -u | tr '\n' ' ' || true)
# note: the list includes the switch namespace (s1) alongside h1/h2/h3
if [ -z "$_hosts" ]; then
  echo "  [x] no Mininet host namespaces"
  echo "      start the topology first, in another terminal:"
  echo "          cd src && sudo make run"
  _PF=1
else
  echo "  [ok] Mininet hosts: $_hosts"
fi
if ! command -v simple_switch_CLI >/dev/null 2>&1; then
  echo "  [x] simple_switch_CLI not on PATH"; _PF=1
else
  # Positive test: the CLI must actually report an entry count. Grepping for
  # the absence of an error string is unreliable, because the CLI prints
  # several banner lines and only one of them carries the failure message.
  _cli_out=$(echo "table_num_entries MyIngress.dscp_marking" \
             | simple_switch_CLI --thrift-port 9090 2>&1 || true)
  if echo "$_cli_out" | grep -qi "could not connect\|connection refused"; then
    echo "  [x] BMv2 Thrift refused the connection on 9090"
    echo "      is the switch running? try: cd src && sudo make run"
    _PF=1
  elif echo "$_cli_out" | grep -qE "RuntimeCmd: *-?[0-9]+"; then
    echo "  [ok] BMv2 Thrift reachable on 9090"
  else
    echo "  [x] BMv2 Thrift answered, but table_num_entries was not understood"
    echo "      raw CLI output follows, so the cause is visible:"
    echo "$_cli_out" | sed 's/^/        /' | tail -8
    _PF=1
  fi
fi
if [ $_PF -ne 0 ]; then
  echo ""
  echo "  ABORTING: the testbed is not up. Nothing below would be meaningful."
  echo "  SMOKE FAILED"
  exit 1
fi
verdict 0

note "0. offline tests"
python3 tests/test_noms_core.py        >/dev/null && \
python3 tests/test_noms_corrections.py >/dev/null && \
python3 tests/test_spec_v2.py          >/dev/null && \
python3 tests/test_http500.py          >/dev/null && \
python3 tests/audit.py                 >/dev/null
verdict $?

note "0b. enforcement round-trip on BMv2 (mark -> allow)"
# Model-independent. This is the reversion path F_alternating depends on and
# that E_sequential alone never exercises.
python3 - <<'PY'
import sys
sys.path.insert(0, "controller")
from llm_controller import Enforcer
e = Enforcer(9090)
ok = True
if not e.clear() or e.num_entries() != 0:
    print("    cannot start from an empty table"); sys.exit(1)
added, cmd = e.mark("10.0.1.1", "10.0.2.2", 9001, 5001)
n1 = e.num_entries()
print(f"    after mark   : added={added} entries={n1} handle={e.handles.get(('10.0.1.1','10.0.2.2',9001,5001))}")
ok &= bool(added) and n1 == 1
removed, cmd = e.unmark("10.0.1.1", "10.0.2.2", 9001, 5001)
n2 = e.num_entries()
print(f"    after unmark : removed={removed} entries={n2}  ({cmd})")
ok &= bool(removed) and n2 == 0
sys.exit(0 if ok else 1)
PY
verdict $?

note "1. generative end-to-end (qwen3.5:4b, SO, RF)"
sudo python3 controller/run_experiment.py \
    --scenarios-file controller/scenarios.json --scenario "$SCEN" \
    --model qwen3.5:4b --ollama-url "$OLLAMA_URL" \
    --context SO --strategy S2 --num-ctx 4096 --seed 42 \
    --num-cycles 9 --timeout 140 \
    --operator-policy-file "$POLICY" --results-base "$RESULTS" \
    --run-id ${SMOKE_TAG}__qwen3_5_4b__SO__RF__${SCEN}__r01 \
    --campaign-id "$SMOKE_TAG" --repetition 1
verdict $?

note "2. enforcement and reset evidence"
python3 - "$RESULTS" <<'PY'
import glob, json, os, sys
ok = True
dirs = [d for d in sorted(glob.glob(os.path.join(sys.argv[1], "*")))
        if os.path.exists(os.path.join(d, "run_summary.json"))]
if not dirs:
    print("    no run produced a run_summary.json: nothing to verify")
    sys.exit(1)          # an empty loop must never count as PASS
for d in dirs:
    rs = os.path.join(d, "run_summary.json")
    j = json.load(open(rs))
    print(f"  {os.path.basename(d)}")
    for k in ("enforcement_attempted", "rules_install_success_count",
              "enforcement_errors", "n_cycles", "policy_version",
              "ground_truth_source", "seed"):
        print(f"    {k} = {j.get(k)}")
    # Whether a rule gets installed depends on the MODEL choosing to mark.
    # A run where the model never marked is valid experimental data, not an
    # infrastructure failure, so enforcement_attempted is reported but not
    # required here. Step 0b already proves the enforcement path works
    # independently of any model.
    if not j.get("enforcement_attempted"):
        print("    -> note: model never marked, so enforcement was not "
              "exercised in this run (0b covers that path)")
    if j.get("enforcement_errors"):
        print("    -> enforcement errors"); ok = False
    if not j.get("n_cycles"):
        print("    -> no cycles recorded"); ok = False
    if j.get("run_valid") is False:
        print(f"    -> run_valid=false: {j.get('run_invalid_reason')}")
        ok = False
    if not j.get("state_reset_ok"):
        print("    -> dataplane reset not verified"); ok = False
    if j.get("ground_truth_source") != "observed_telemetry":
        print(f"    -> wrong oracle: {j.get('ground_truth_source')}")
        ok = False
sys.exit(0 if ok else 1)
PY
verdict $?

note "3. System One preflight (needs Ollama >= 0.35)"
python3 - "$OLLAMA_URL" <<'PY'
import sys
sys.path.insert(0, "controller")
from noms.backends import preflight_systemone
pf = preflight_systemone(sys.argv[1], ["tev1:4b", "nimble:9b"])
print("   ", pf)
sys.exit(0 if pf["ok"] else 1)
PY
SO_OK=$?
SKIPPED=0
if [ $SO_OK -ne 0 ]; then
    echo "  SKIPPED_ENVIRONMENT (Ollama < 0.35 or models absent)"
    echo "  -> decision models NOT proven; this is not a full pass"
    SKIPPED=1
else
    verdict 0
    for M in tev1:4b nimble:9b; do
        # D_burst_short has burst + background, so a cycle carries TWO flows:
        # this is the only scenario here that exercises multi-question
        # requests and the largest SW_N5 payload.
        note "4. $M via /v1/systemone (D_burst_short, SW_N5, multi-flow)"
        sudo python3 controller/run_experiment.py \
            --scenarios-file controller/scenarios.json --scenario D_burst_short \
            --model "$M" --ollama-url "$OLLAMA_URL" \
            --context SW --window-size 5 --seed 42 \
            --num-cycles 9 --timeout 140 \
            --operator-policy-file "$POLICY" --results-base "$RESULTS" \
            --run-id "${SMOKE_TAG}__$(echo $M | tr ':.' '__')__SW_N5__NA__D_burst_short__r01" \
            --campaign-id "$SMOKE_TAG" --repetition 1
        verdict $?

        note "4b. $M System One field evidence"
        python3 - "$RESULTS" "$M" <<'PY'
import glob, json, os, sys
res, model = sys.argv[1], sys.argv[2]
tag = model.replace(":", "_").replace(".", "_")
ok = True
dirs = glob.glob(os.path.join(res, f"*{tag}*"))
if not dirs:
    print(f"    no run directory for {model}: nothing to verify")
    sys.exit(1)          # an empty loop must never count as PASS
for d in dirs:
    rs = os.path.join(d, "run_summary.json")
    if os.path.exists(rs):
        j = json.load(open(rs))
        print(f"    run_valid={j.get('run_valid')} "
              f"reason={j.get('run_invalid_reason')!r} "
              f"cycles={j.get('observed_cycles')}/{j.get('expected_cycles')}")
        ok &= bool(j.get("run_valid"))
    cyc = os.path.join(d, "cycles.jsonl")
    seen_two = False
    for line in open(cyc) if os.path.exists(cyc) else []:
        c = json.loads(line)
        if c.get("http_status") not in (200, None):
            print(f"    http_status={c.get('http_status')}"); ok = False
        ti = c.get("usage_input_tokens")
        if ti is None:
            print("    usage_input_tokens missing"); ok = False
        elif ti >= 2050:
            print(f"    input_tokens {ti} >= Tev1 context 2050"); ok = False
        if c.get("n_active_flows", 0) >= 2:
            seen_two = True
        if c.get("n_decisions", 0) and c.get("systemone_schema_valid") is not True:
            print(f"    systemone_schema_valid={c.get('systemone_schema_valid')} "
                  f"on a cycle with decisions"); ok = False
    if not seen_two:
        print("    no multi-flow cycle observed"); ok = False
    led = os.path.join(d, "ledger.jsonl")
    got = {"p_allow": False, "p_mark": False, "systemone_confidence": False}
    for line in open(led) if os.path.exists(led) else []:
        r = json.loads(line)
        for k in got:
            if r.get(k) is not None:
                got[k] = True
    for k, v in got.items():
        if not v:
            print(f"    {k} never recorded"); ok = False
    print(f"    fields present: {got}")
sys.exit(0 if ok else 1)
PY
        verdict $?
    done
fi

note "RESULT"
# Say WHICH steps failed: scrolling back through a long log to find them
# wastes time, and the last visible step is often not the one that failed.
if [ -n "$FAILED_STEPS" ]; then
    echo "  failed steps:$FAILED_STEPS"
fi
echo "  results: $RESULTS"
if [ $FAILED -ne 0 ]; then
    echo "  SMOKE FAILED"
    exit 1
elif [ "${SKIPPED:-0}" -ne 0 ]; then
    echo "  SMOKE INCOMPLETE - decision models were skipped"
    echo "  PRECAMPAIGN STATUS: NOT READY"
    exit 2
else
    echo "  SMOKE PASSED"
    # Record the preflight stamp, bound to THIS environment. The campaign
    # runner refuses to start unless the fingerprint still matches.
    if [ -n "${CAMPAIGN_ID:-}" ]; then
        _PFDIR="results/$CAMPAIGN_ID"
        mkdir -p "$_PFDIR"
        python3 - "$_PFDIR" "$OLLAMA_URL" <<'PY'
import json, os, sys
sys.path.insert(0, "controller")
from environment import collect
from noms.registry import PAPER_MODELS, DECISION_MODELS
env = collect(sys.argv[2], list(PAPER_MODELS) + list(DECISION_MODELS))
out = os.path.join(sys.argv[1], "PREFLIGHT_OK.json")
json.dump({"environment_fingerprint": env["environment_fingerprint"],
           "code_config_hash": env["code"].get("code_config_hash"),
           "ollama_version": env["ollama"]["version"],
           "models": {m: d.get("digest") for m, d in env["models"].items()},
           "smoke": "passed"}, open(out, "w"), indent=2)
print(f"  preflight recorded: {out} "
      f"(fingerprint {env['environment_fingerprint']})")
PY
    else
        echo "  (set CAMPAIGN_ID=<id> to record the preflight stamp)"
    fi
    echo "  run artefacts are under: $RESULTS"
    echo "  inspect one with:"
    echo "    R=\$(ls -dt $RESULTS/*qwen3_5* | head -1)"
    echo "    ls \$R/raw | head; head -1 \$R/decisions.jsonl"
    exit 0
fi
