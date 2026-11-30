#!/usr/bin/env bash
# Single entry point for the unified LLM-P4 project.
#
# The temporal-context strategy is a PARAMETER, not a separate source tree:
#
#   ./run.sh --context SO                  State-Only
#   ./run.sh --context SW --window-size 3  Sliding Window, N=3  (SW_N3)
#   ./run.sh --context SW --window-size 5  Sliding Window, N=5  (SW_N5)
#
# Everything is forwarded verbatim to controller/run_experiment.py, so any
# flag that runner accepts also works here. Run from anywhere: the script
# resolves its own directory and uses relative paths only (no venv needed).
set -euo pipefail
cd "$(dirname "$0")"

usage() {
  cat <<'EOF'
Usage: ./run.sh [options]

Temporal context (the main experimental factor)
  --context SO|SW|EM         context strategy                 (default: SO)
  --window-size N            observations in the window, SW   (default: 3)
  --strategy S1|S2           output serialization: S1=AF, S2=RF (default: S1)

Scenario
  --scenario NAME            one scenario from scenarios.json
  --all-scenarios            run every scenario in the file
  --scenarios-file PATH      scenario definitions     (default: scenarios.json)

Model / inference
  --model TAG                Ollama model tag
  --ollama-url URL           inference endpoint  (default: http://10.0.2.2:11434)
  --num-ctx N                context window                (default: 2048)
  --num-predict N            generation budget            (default: 2048)
  --seed N                   decoding seed                 (default: 42)

Policy thresholds
  --elephant-bps N           rate threshold in bps     (default: 8000000)
  --elephant-duration S      duration threshold in s   (default: 15.0)
  --operator-policy-file P   policy JSON

Telemetry / loop
  --tel-window S             telemetry period      (default: 10.0)
  --aggr-window S            aggregation window    (default: 0.5)
  --num-cycles N             max decision cycles   (default: 10)
  --timeout S                run deadline          (default: 300)
  --iface NAME               collector interface   (default: s1-eth3)
  --switch-thrift PORT       BMv2 Thrift port      (default: 9090)

Output
  --results-base DIR         results root          (default: results)
  --repeats N                repetitions           (default: 1)

Other
  --self-test                run the offline core tests and exit
  --check                    check the testbed prerequisites and exit
  -h | --help                this message

Examples
  ./run.sh --context SO --scenario E_sequential --model qwen3.5:4b --strategy S1
  ./run.sh --context SW --window-size 5 --scenario F_alternating --strategy S2
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then usage; exit 0; fi

if [[ "${1:-}" == "--self-test" ]]; then
  echo "offline core tests (no Mininet/BMv2/Ollama required)"
  python3 tests/test_noms_core.py || exit 1
  python3 tests/test_noms_corrections.py || exit 1
  python3 tests/test_spec_v2.py || exit 1
  python3 tests/test_http500.py || exit 1
  exec python3 tests/audit.py
fi

# --- preflight: the runner does NOT start Mininet, it attaches to a running
# topology. Fail with something actionable instead of "ERROR: No Mininet".
if [[ "${1:-}" == "--check" ]]; then CHECK=1; shift; else CHECK=0; fi

preflight() {
  local ok=0
  echo "preflight"

  if ! command -v pgrep >/dev/null 2>&1; then
    echo "  [x] pgrep not found - discover_pids() cannot work"; ok=1
  fi

  local hosts
  hosts=$(pgrep -a bash 2>/dev/null | grep -o 'mininet:[A-Za-z0-9_]*' | cut -d: -f2 | sort -u | tr '\n' ' ' || true)
  if [[ -z "$hosts" ]]; then
    echo "  [x] no Mininet host namespaces found"
    echo ""
    echo "      The runner attaches to a topology that is ALREADY UP."
    echo "      Start it first, in another terminal:"
    echo ""
    echo "          cd src && sudo make run"
    echo ""
    echo "      Leave that Mininet CLI open, then re-run this command here."
    ok=1
  else
    echo "  [ok] Mininet hosts: $hosts"
  fi

  if ! command -v simple_switch_CLI >/dev/null 2>&1; then
    echo "  [!] simple_switch_CLI not on PATH - rule enforcement will fail"
  fi

  if [[ $EUID -ne 0 ]] && ! sudo -n true 2>/dev/null; then
    echo "  [!] sudo will prompt for a password"
  fi

  return $ok
}

if [[ $CHECK -eq 1 ]]; then preflight; exit $?; fi
if ! preflight; then exit 1; fi

# Surface the two facts that most often cause a silently wrong run.
for ((i = 1; i <= $#; i++)); do
  if [[ "${!i}" == "--context" ]]; then
    j=$((i + 1)); CTX="${!j:-}"
    if [[ "$CTX" != "SO" && "$CTX" != "SW" && "$CTX" != "EM" ]]; then
      echo "error: --context must be SO, SW or EM (got '${CTX}')" >&2; exit 2
    fi
  fi
done

exec sudo python3 controller/run_experiment.py "$@"
