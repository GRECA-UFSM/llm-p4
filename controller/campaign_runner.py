#!/usr/bin/env python3
"""Campaign runner driven by the manifest (Sections 12, 59).

There is now ONE definition of the campaign. The manifest is not
documentation: it is the plan that gets executed, so Tev1 and Nimble cannot be
silently left out the way a hardcoded MODELS=(...) list did.

    python3 controller/campaign_runner.py --profile paper_all \\
        --campaign-id noms2027_final --dry-run
"""
import argparse
import csv
import json
import math
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from noms.registry import expand, write_manifest, spec           # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEL_WINDOW_S = 10.0


def cycles_for(scenario: str, scenarios_file: str) -> int:
    """Derive the cycle budget from the scenario's own duration.

    No '+N' slack: the P4 pipeline only closes a window when a packet arrives
    after the timer expires, so cycles beyond the end of traffic are not
    guaranteed to happen and would just stall the run until the timeout.
    """
    sc = json.load(open(scenarios_file))["scenarios"]
    dur = float(sc[scenario].get("traffic_duration_s", 100))
    # The P4 pipeline exports a window only when a packet arrives AFTER the
    # 10 s timer expires, and traffic_gen stops at the deadline without
    # sending a closing packet. So 100 s of traffic yields reports at
    # ~10,20,...,90 -> 9 cycles, and 200 s yields 19. Asking for 10/20 makes
    # every run sit waiting for a report that will never arrive.
    return max(1, int(dur // TEL_WINDOW_S) - 1)


def timeout_for(scenario: str, scenarios_file: str, grace: int) -> int:
    """Scenario duration plus a small grace, not a flat 400 s for everything.

    The P4 pipeline closes a window only when a packet arrives after the timer
    expires, so the last expected cycle may never materialise once traffic
    stops. The timeout is the safety net; num_cycles is the expectation.
    """
    sc = json.load(open(scenarios_file))["scenarios"]
    dur = float(sc[scenario].get("traffic_duration_s", 100))
    return int(dur + grace)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--profile", default="paper_all")
    p.add_argument("--campaign-id", required=True)
    p.add_argument("--manifest", default=os.path.join(ROOT, "campaign_manifest.csv"))
    p.add_argument("--scenarios-file", default=os.path.join(HERE, "scenarios.json"))
    p.add_argument("--operator-policy-file",
                   default=os.path.join(HERE, "operator_policy.json"))
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--results-base", default=os.path.join(ROOT, "results"))
    p.add_argument("--num-ctx", type=int, default=4096)
    p.add_argument("--grace", type=int, default=40,
                   help="seconds added to the scenario duration for the "
                        "controller deadline")
    p.add_argument("--only-backend", choices=["ollama_chat", "systemone"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--resume", action="store_true",
                   help="skip runs already completed with run_valid=true")
    p.add_argument("--continue-on-error", action="store_true",
                   help="keep going after a failed run (default: stop)")
    p.add_argument("--require-preflight", action="store_true",
                   help="refuse to start without a valid preflight for this "
                        "environment fingerprint")
    a = p.parse_args()

    rows = expand(a.profile, a.campaign_id)
    if a.only_backend:
        rows = [r for r in rows if r["backend"] == a.only_backend]
    write_manifest(rows, a.manifest)

    by_backend = {}
    for r in rows:
        by_backend[r["backend"]] = by_backend.get(r["backend"], 0) + 1
    print(f"profile={a.profile}  total_runs={len(rows)}")
    for k, v in sorted(by_backend.items()):
        print(f"  {k}: {v}")
    print(f"manifest written: {a.manifest}")

    # Sec. 31: validate the matrix before anything runs.
    from noms.registry import EXPECTED_TOTAL_RUNS, DECISION_MODELS
    problems = []
    if a.profile in ("paper_figures", "paper_all") and not a.only_backend:
        if len(rows) != EXPECTED_TOTAL_RUNS:
            problems.append(f"expected {EXPECTED_TOTAL_RUNS} runs, got {len(rows)}")
    ids = [r["run_id"] for r in rows]
    if len(ids) != len(set(ids)):
        problems.append("duplicate run_id")
    for r in rows:
        if r["model"] in DECISION_MODELS and r["serialization"] != "NA":
            problems.append(f"{r['run_id']}: decision model with "
                            f"serialization {r['serialization']}")
        if r["model"] not in DECISION_MODELS and r["serialization"] not in ("AF", "RF"):
            problems.append(f"{r['run_id']}: generative without AF/RF")
        if r["scenario"].startswith(("A_", "B_", "C_")) and r["strategy"] != "SO":
            problems.append(f"{r['run_id']}: stable scenario with {r['strategy']}")
        if r["seed"] != {1: 42, 2: 43, 3: 44}.get(r["repetition"]):
            problems.append(f"{r['run_id']}: seed {r['seed']} for rep "
                            f"{r['repetition']}")
    if problems:
        print("\nMATRIX INVALID:", file=sys.stderr)
        for x in problems[:10]:
            print(f"  {x}", file=sys.stderr)
        return 2
    print("matrix validated: counts, ids, serializations, strategies, seeds")

    # Provenance, captured BEFORE the first run: GPU, runtime, model digests
    # as actually served, git commit and config hashes. None of this can be
    # reconstructed afterwards.
    camp_dir = os.path.join(a.results_base, a.campaign_id)
    os.makedirs(camp_dir, exist_ok=True)
    from environment import collect as collect_env
    from noms.registry import PAPER_MODELS, DECISION_MODELS
    env = collect_env(a.ollama_url, list(PAPER_MODELS) + list(DECISION_MODELS))
    env_path = os.path.join(camp_dir, "environment.json")
    json.dump(env, open(env_path, "w"), indent=2)
    fp = env["environment_fingerprint"]
    print(f"environment: {env_path}  fingerprint={fp}  "
          f"ollama={env['ollama']['version']}")
    # stamp the fingerprint into the manifest rows
    # Sec. 14: environment.json, PREFLIGHT_OK.json and the manifest must all
    # reference the SAME code_config_hash and fingerprint.
    cch = env["code"].get("code_config_hash")
    for r in rows:
        r["environment_fingerprint"] = fp
        r["config_hash"] = cch
    write_manifest(rows, a.manifest)
    print(f"code_config_hash: {cch}")

    # Checked AFTER the manifest is stamped, so the manifest always records
    # the hash and fingerprint even when the run is refused (Sec. 14).
    absent = [m for m, d in env["models"].items() if not d["present"]]
    blocking = sorted(set(absent) & {r["model"] for r in rows})
    if blocking:
        print(f"\nREFUSING TO START: models not available: {blocking}",
              file=sys.stderr)
        for m in blocking:
            print(f"  ollama pull {m}", file=sys.stderr)
        return 2

    if a.require_preflight:
        pf = os.path.join(camp_dir, "PREFLIGHT_OK.json")
        if not os.path.exists(pf):
            print(f"\nREFUSING TO START: no valid preflight at {pf}",
                  file=sys.stderr)
            print("Run ./smoke_test.sh, then record the preflight for this "
                  "environment.", file=sys.stderr)
            return 2
        try:
            pfj = json.load(open(pf))
        except Exception as e:                               # noqa: BLE001
            print(f"\nREFUSING TO START: unreadable preflight: {e}",
                  file=sys.stderr)
            return 2
        # A preflight is only valid for the environment it was taken in.
        if pfj.get("code_config_hash") not in (None, cch):
            print(f"\nREFUSING TO START: preflight code_config_hash "
                  f"{pfj.get('code_config_hash')} != {cch}. Code or "
                  f"configuration changed since the smoke.", file=sys.stderr)
            return 2
        if pfj.get("environment_fingerprint") != fp:
            print(f"\nREFUSING TO START: preflight was recorded for "
                  f"fingerprint {pfj.get('environment_fingerprint')}, this "
                  f"environment is {fp}. GPU, Ollama version, model digests, "
                  f"code or config changed since.", file=sys.stderr)
            return 2
        print(f"preflight ok for fingerprint {fp}")

    if a.dry_run:
        print("\ndry run: nothing executed")
        return 0

    failures = 0
    for i, r in enumerate(rows, 1):
        ms = spec(r["model"])

        # Resume decision FIRST: a run only counts as done when it finished
        # AND was valid. Skipping an invalid run would turn the very run that
        # must be redone into a false success.
        run_dir = os.path.join(camp_dir, r["run_id"])
        rs = os.path.join(run_dir, "run_summary.json")
        if a.resume and os.path.exists(rs):
            try:
                _summary = json.load(open(rs))
            except Exception:
                _summary = {}
            if _summary.get("run_valid"):
                print(f"[{i}/{len(rows)}] skip (already valid): {r['run_id']}")
                continue
            # Invalid: do not append to it, replace it.
            stamp = time.strftime("%Y%m%d_%H%M%S")
            bad = f"{run_dir}__invalid_{stamp}"
            os.rename(run_dir, bad)
            print(f"[{i}/{len(rows)}] previous run invalid "
                  f"({_summary.get('run_invalid_reason')}); archived to "
                  f"{os.path.basename(bad)} and re-running")

        cmd = [
            "sudo", "python3", os.path.join(HERE, "run_experiment.py"),
            "--scenarios-file", a.scenarios_file,
            "--scenario", r["scenario"],
            "--model", r["model"],
            "--ollama-url", a.ollama_url,
            "--context", "SO" if r["strategy"] == "SO" else "SW",
            "--window-size", "3" if r["strategy"] in ("SO", "SW_N3") else "5",
            "--num-cycles", str(cycles_for(r["scenario"], a.scenarios_file)),
            "--timeout", str(timeout_for(r["scenario"], a.scenarios_file,
                                         a.grace)),
            "--num-ctx", str(a.num_ctx),
            "--seed", str(r["seed"]),
            # manifest row IS the run identity
            "--run-id", r["run_id"],
            "--campaign-id", a.campaign_id,
            "--repetition", str(r["repetition"]),
            "--operator-policy-file", a.operator_policy_file,
            "--results-base", camp_dir,
        ]
        # AF/RF only exists for generative models
        if ms.backend == "ollama_chat":
            cmd += ["--strategy", "S1" if r["serialization"] == "AF" else "S2"]

        print(f"\n[{i}/{len(rows)}] {r['run_id']}")
        t0 = time.time()
        try:
            rc = subprocess.run(cmd).returncode
        except FileNotFoundError as e:
            # e.g. sudo missing. Treat as a run failure so fail-fast applies
            # instead of killing the runner with a traceback.
            print(f"  cannot launch run: {e}", file=sys.stderr)
            rc = 127
        print(f"  exit={rc}  {time.time()-t0:.0f}s")
        if rc != 0:
            failures += 1
            if not a.continue_on_error:
                print("\nSTOPPING: run failed and --continue-on-error was not "
                      "given. A structural failure would otherwise repeat "
                      f"across the remaining {len(rows)-i} runs.",
                      file=sys.stderr)
                return 1
    print(f"\ncompleted: {len(rows)-failures} ok, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
