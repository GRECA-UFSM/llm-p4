#!/usr/bin/env python3
"""
run_experiment.py — Orchestration for event-driven two-phase controller.

Protocol:
  1. Discover Mininet hosts, verify connectivity
  2. Start iperf servers on h2
  3. Launch controller → Phase 1 (policy init + stabilization, no traffic)
  4. Wait for _ready_for_traffic marker
  5. Start traffic → P4 generates telemetry → controller reacts
  6. Controller auto-stops after num_cycles or timeout
"""
import argparse, json, os, signal, subprocess, sys, threading, time
from datetime import datetime

TRAFFIC_GEN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "traffic_gen.py")

def discover_pids():
    pids = {}
    try:
        r = subprocess.run("pgrep -a bash", shell=True, capture_output=True, text=True)
        for line in r.stdout.strip().split("\n"):
            if "mininet:" in line:
                parts = line.split(); pid = int(parts[0])
                for p in parts:
                    if p.startswith("mininet:"): pids[p.split(":")[1]] = pid
    except Exception as e:
        # Do not swallow this: an empty pids dict and a crashed pgrep look
        # identical downstream, and the result is the generic "No Mininet".
        print(f"  [WARN] host discovery failed: {type(e).__name__}: {e}",
              file=sys.stderr)
    return pids

def mn_bg(pids, host, cmd):
    pid = pids.get(host)
    if not pid: print(f"  [ERR] {host} not found"); return
    subprocess.Popen(f"nsenter -t {pid} -n -- bash -c '{cmd}' &",
                     shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def mn_exec(pids, host, cmd):
    pid = pids.get(host)
    if not pid: return ""
    try:
        r = subprocess.run(f"nsenter -t {pid} -n -- bash -c '{cmd}'",
                           shell=True, capture_output=True, text=True, timeout=10)
        return r.stdout.strip()
    except: return ""

def mn_kill(pids, host, proc="iperf"):
    mn_exec(pids, host, f"killall {proc} 2>/dev/null")

def stop_traffic_gen():
    """Stop traffic_gen.py, matching its full path so nothing else is hit.

    The controller finishes before the traffic schedule does (100 s of traffic
    yields 9 cycles), so a surviving generator would write to the registers
    while the next run resets them, and that run would abort.
    """
    subprocess.run(["pkill", "-f", TRAFFIC_GEN],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def start_traffic_iperf(pids, tdef, t0):
    """Launch a single iperf UDP stream (no fixed source port)."""
    wait = t0 + tdef["start_s"] - time.time()
    if wait > 0: time.sleep(wait)
    h, dst, port = tdef["host"], tdef["dst"], tdef["port"]
    rate, dur = tdef["rate"], tdef["duration_s"]
    cmd = f"iperf -c {dst} -u -p {port} -b {rate} -t {dur}"
    if "pkt_len" in tdef: cmd += f" -l {tdef['pkt_len']}"
    print(f"  [{time.time()-t0:.0f}s] Traffic: {h}->{dst}:{port} {rate} {dur}s")
    mn_bg(pids, h, cmd)

def start_traffic_gen(pids, host, dst, dport, sport, phases_json, t0):
    """Launch traffic_gen.py with multi-phase schedule on a fixed 5-tuple.

    A single invocation maintains one socket across all phases, preserving
    the 5-tuple and therefore the P4 flow_id throughout.
    Phases are passed via a temp file to avoid shell quoting issues.
    No receiver needed on h2 — P4 counts bytes regardless.
    """
    wait = t0 - time.time()
    if wait > 0: time.sleep(wait)

    # Write phases to a temp file to avoid shell escaping nightmares
    phases_file = f"/tmp/tgen_phases_{dport}_{sport}.json"
    with open(phases_file, "w") as f:
        json.dump(phases_json, f)

    cmd = (f"python3 {TRAFFIC_GEN} --dst {dst} --dport {dport} --sport {sport} "
           f"--phases-file {phases_file}")
    print(f"  [0s] TrafficGen: {host}->{dst}:{dport} sport={sport} "
          f"({len(phases_json)} phases)")
    mn_bg(pids, host, cmd)

def group_cport_traffic(traffic):
    """Group traffic entries with 'cport' by (port, cport) into phase lists.

    Returns:
        cport_groups: dict of (port, cport) -> list of phases for traffic_gen.py
        iperf_entries: list of traffic entries without cport (use iperf)
    """
    from collections import defaultdict
    groups = defaultdict(list)
    iperf_entries = []

    for t in traffic:
        if "cport" in t:
            key = (t["port"], t["cport"])
            groups[key].append(t)
        else:
            iperf_entries.append(t)

    # Convert groups to phase lists, sorted by start_s, with idle gaps
    cport_groups = {}
    for key, entries in groups.items():
        entries.sort(key=lambda t: t["start_s"])
        phases = []
        cursor = 0.0
        for t in entries:
            start = t["start_s"]
            gap = start - cursor
            if gap > 0.5:
                phases.append({
                    "rate": "0", "duration": gap,
                    "label": f"idle_{cursor:.0f}s-{start:.0f}s"
                })
            rate = t["rate"]
            dur = t["duration_s"]
            phase = {
                "rate": rate, "duration": dur,
                "label": f"{rate}_{start:.0f}s-{start+dur:.0f}s"
            }
            if "pkt_len" in t:
                phase["pkt_size"] = t["pkt_len"]
            phases.append(phase)
            cursor = start + dur
        cport_groups[key] = {
            "host": entries[0]["host"],
            "dst": entries[0]["dst"],
            "phases": phases
        }

    return cport_groups, iperf_entries

def wait_for_marker(path, timeout=120):
    t0 = time.time()
    while time.time()-t0 < timeout:
        if os.path.exists(path): return True
        time.sleep(0.5)
    return False

def run_scenario(name, scenario, args, pids, base):
    # The manifest row IS the identity of the run. Falling back to a
    # timestamp would break manifest -> output-directory traceability and
    # make the campaign non-resumable.
    if getattr(args, "run_id", None):
        run_id = args.run_id
    else:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        msafe = args.model.replace(":","_").replace("/","_")
        run_id = f"{name}_{msafe}_{args.strategy}_{args.context}_{ts}"
    out = os.path.join(base, run_id)
    # Ledger opens in append mode and cycles.jsonl is rewritten, so reusing a
    # populated directory would silently produce a hybrid dataset.
    if os.path.isdir(out) and any(
            os.path.exists(os.path.join(out, f))
            for f in ("ledger.jsonl", "run_summary.json", "cycles.jsonl")):
        if getattr(args, "resume", False):
            _rs = os.path.join(out, "run_summary.json")
            if os.path.exists(_rs):
                try:
                    _ok = bool(json.load(open(_rs)).get("run_valid"))
                except Exception:
                    _ok = False
                if _ok:
                    print(f"  [resume] already complete and valid, "
                          f"skipping: {run_id}")
                    return run_id, out, 0
                # Invalid: must be redone, never silently skipped.
                raise RuntimeError(
                    f"run directory {out} holds an INVALID previous run; "
                    f"remove or archive it before re-running")
        raise RuntimeError(
            f"run directory already contains data: {out}\n"
            f"refusing to append. Use --resume to skip completed runs, or "
            f"choose another --campaign-id.")
    os.makedirs(out, exist_ok=True)

    traffic = scenario.get("traffic",[])
    traffic_dur = scenario.get("traffic_duration_s", 100)
    stab = scenario.get("stabilization_s", 5)

    print(f"\n{'='*70}")
    print(f"SCENARIO: {name} — {scenario.get('description','')}")
    print(f"  Model: {args.model} | Run: {run_id}")
    print(f"{'='*70}")

    pf = os.path.join(out,"_phases.json"); gf = os.path.join(out,"_gt.json")
    with open(pf,"w") as f: json.dump(scenario.get("phases",[]),f)
    with open(gf,"w") as f: json.dump(scenario.get("ground_truth",{}),f)
    with open(os.path.join(out,"scenario.json"),"w") as f:
        json.dump({"name":name,**scenario},f,indent=2)

    ports = list(set(t["port"] for t in traffic))
    hosts = list(set(t["host"] for t in traffic))
    cport_groups, iperf_entries = group_cport_traffic(traffic)

    # 1. iperf servers (only for non-cport flows)
    print("\n[1] Servers...")
    stop_traffic_gen()  # in case an interrupted run left one behind
    mn_kill(pids, "h2"); mn_kill(pids, "h2", "socat"); time.sleep(0.5)
    iperf_ports = set(t["port"] for t in iperf_entries)
    for port in iperf_ports:
        mn_bg(pids, "h2", f"iperf -s -u -p {port}")
        print(f"  h2 listening on {port} (iperf)")
    for (dport, sport), grp in cport_groups.items():
        print(f"  h2:{dport} (traffic_gen, {len(grp['phases'])} phases, "
              f"sport={sport})")
    time.sleep(1)

    # 2. Controller (Phase 1 runs inside, no traffic yet)
    print("[2] Controller starting (Phase 1: policy + stabilization)...")
    ready_marker = os.path.join(out, "_ready_for_traffic")
    if os.path.exists(ready_marker): os.remove(ready_marker)

    ctrl_cmd = [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "llm_controller.py"),
        "--iface", args.iface, "--switch-thrift", str(args.switch_thrift),
        "--ollama-url", args.ollama_url, "--model", args.model,
        "--num-cycles", str(args.num_cycles),
        "--stabilization", str(stab),
        "--tel-window", str(args.tel_window),
        "--aggr-window", str(args.aggr_window),
        "--timeout", str(args.timeout),
        "--num-ctx", str(args.num_ctx), "--seed", str(args.seed),
        "--num-predict", str(args.num_predict),
        "--elephant-bps", str(args.elephant_bps),
        "--elephant-duration", str(args.elephant_duration),
        "--run-id", run_id, "--scenario-id", name,
        "--scenario-phase-file", pf, "--ground-truth-file", gf,
        "--output-dir", out,
        "--strategy", args.strategy,
        "--context", args.context,
        "--window-size", str(args.window_size),
        "--memory-k", str(args.memory_k),
        "--memory-max-size", str(args.memory_max_size),
    ]
    if args.operator_policy_file:
        ctrl_cmd.extend(["--operator-policy-file", args.operator_policy_file])

    log_f = open(os.path.join(out,"controller.log"),"w")
    ctrl = subprocess.Popen(ctrl_cmd, stdout=log_f, stderr=subprocess.STDOUT,
                            preexec_fn=os.setsid)
    print(f"  PID: {ctrl.pid}")

    # 3. Wait for Phase 1 to complete (no traffic during this time)
    print("[3] Waiting for Phase 1 completion (no traffic yet)...")
    if not wait_for_marker(ready_marker, timeout=120):
        # The controller aborts (SystemExit 3/4) when the P4 register reset
        # cannot be verified or the payload exceeds the model context. Starting
        # traffic anyway would produce a run that LOOKS successful with no
        # controller behind it.
        rc = ctrl.poll()
        if rc is not None:
            log_f.close()
            raise RuntimeError(
                f"controller exited before becoming ready, rc={rc} "
                f"(see {os.path.join(out, 'controller.log')})")
        log_f.close()
        try:
            os.killpg(os.getpgid(ctrl.pid), signal.SIGINT)
        except Exception:
            pass
        raise RuntimeError(
            "controller never signalled _ready_for_traffic within 120s; "
            "refusing to start traffic for a run whose Phase 1 did not "
            "confirm readiness")
    else:
        print("  Controller ready for traffic.")

    # 4. Start traffic ONLY NOW
    n_iperf = len(iperf_entries)
    n_tgen = len(cport_groups)
    print(f"[4] Starting traffic ({n_iperf} iperf + {n_tgen} traffic_gen streams, "
          f"{traffic_dur}s)...")
    t0 = time.time()
    threads = []

    # Launch traffic_gen.py for each cport group (one socket per group)
    for (dport, sport), grp in cport_groups.items():
        t = threading.Thread(target=start_traffic_gen,
                             args=(pids, grp["host"], grp["dst"],
                                   dport, sport, grp["phases"], t0))
        t.start(); threads.append(t)

    # Launch iperf for non-cport entries
    for tdef in iperf_entries:
        t = threading.Thread(target=start_traffic_iperf, args=(pids, tdef, t0))
        t.start(); threads.append(t)

    # 5. Wait for controller to finish
    total_wait = args.timeout + 30
    print(f"[5] Waiting up to {total_wait:.0f}s for controller to finish...")
    try:
        ctrl.wait(timeout=total_wait)
    except subprocess.TimeoutExpired:
        print("  Timeout — stopping controller")
        os.killpg(os.getpgid(ctrl.pid), signal.SIGINT)
        try: ctrl.wait(timeout=10)
        except: ctrl.kill()
    except KeyboardInterrupt:
        os.killpg(os.getpgid(ctrl.pid), signal.SIGINT)
        try: ctrl.wait(timeout=10)
        except: ctrl.kill()
    log_f.close()
    ctrl_rc = ctrl.returncode
    if ctrl_rc not in (0, None):
        print(f"  [ERROR] controller exited with rc={ctrl_rc}")
    else:
        # A clean exit is not enough: the run must also be scientifically
        # usable. Otherwise the campaign records an invalid run as success.
        _rs = os.path.join(out, "run_summary.json")
        if not os.path.exists(_rs):
            print("  [ERROR] no run_summary.json produced")
            ctrl_rc = 5
        else:
            try:
                _j = json.load(open(_rs))
            except Exception as _e:
                print(f"  [ERROR] unreadable run_summary.json: {_e}")
                ctrl_rc = 5
            else:
                if _j.get("run_valid") is False:
                    print(f"  [ERROR] run_valid=false: "
                          f"{_j.get('run_invalid_reason')}")
                    ctrl_rc = 6
                else:
                    print(f"  run_valid=true "
                          f"(cycles {_j.get('observed_cycles')}/"
                          f"{_j.get('expected_cycles')})")

    for t in threads: t.join(timeout=5)
    # Cleanup: kill only the traffic processes that THIS run launched.
    # WARNING: Mininet hosts share the root PID namespace (only network
    # namespace is virtualized). A `killall python3` inside an `nsenter -n`
    # would kill EVERY python3 on the real system — including the `mn`
    # controller itself, tearing down the whole topology and forcing the
    # next run to fail with "ERROR: No Mininet". So we only kill the
    # binaries we actually launched: iperf, iperf3, socat. traffic_gen.py is
    # a python3 process, so it is matched by its full script path instead.
    stop_traffic_gen()
    mn_kill(pids, "h2"); mn_kill(pids, "h2", "socat")
    mn_kill(pids, "h2", "iperf3")
    for h in hosts:
        mn_kill(pids, h)              # iperf
        mn_kill(pids, h, "iperf3")    # iperf3 client used by cport flows
    time.sleep(1)

    # 6. Report
    print(f"\n{'='*70}")
    print(f"RESULTS: {out}/")
    for fname in sorted(os.listdir(out)):
        fp = os.path.join(out, fname)
        if os.path.isfile(fp):
            print(f"  {fname:45s} {os.path.getsize(fp):>8d} bytes")

    sp = os.path.join(out,"run_summary.json")
    if os.path.exists(sp):
        with open(sp) as f: s = json.load(f)
        print(f"\n  METRICS:")
        for k in ["init_policy_latency_ms","operational_cycles","total_flows",
                   "valid_outputs","correct_rate","fp_rate","fn_rate",
                   "rules_installed"]:
            print(f"    {k:30s} {s.get(k,'?')}")
        cl = s.get("cycle_latency",{})
        if cl:
            print(f"    {'cycle_lat_trimmed_mean':30s} {cl.get('trimmed_mean','?')}ms")
            print(f"    {'cycle_lat_trimmed_median':30s} {cl.get('trimmed_median','?')}ms")
            print(f"    {'cycle_lat_original_min':30s} {cl.get('original_min','?')}ms")
            print(f"    {'cycle_lat_original_max':30s} {cl.get('original_max','?')}ms")
    print(f"{'='*70}\n")
    return run_id, out, ctrl_rc

def main():
    p = argparse.ArgumentParser(description="Event-driven experiment runner")
    p.add_argument("--scenarios-file", default="scenarios.json")
    p.add_argument("--scenario", default=None)
    p.add_argument("--all-scenarios", action="store_true")
    p.add_argument("--iface", default="s1-eth3")
    p.add_argument("--switch-thrift", type=int, default=9090)
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--model", default="netpolicy1.5:latest")
    p.add_argument("--num-ctx", type=int, default=2048)
    # 512, not 256: measured output for the RF format with two concurrent
    # flows reaches 282 tokens (ministral-3:3b) and 267 (qwen3.5:4b), so 256
    # truncated valid responses mid-JSON. Truncation is an output-budget
    # failure, not a model result, and 512 is ~1.8x the largest measurement.
    # 2048 (Sec. 11). 256 truncated RF responses with two concurrent flows
    # (measured: 282 tokens for ministral-3:3b, 267 for qwen3.5:4b). 2048
    # leaves room for every model and serialization; truncation that still
    # happens is recorded as a model output failure, not a run failure.
    p.add_argument("--num-predict", type=int, default=2048)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--elephant-bps", type=int, default=8_000_000)
    p.add_argument("--elephant-duration", type=float, default=15.0)
    p.add_argument("--tel-window", type=float, default=10.0)
    p.add_argument("--aggr-window", type=float, default=0.5)
    p.add_argument("--num-cycles", type=int, default=10)
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--operator-policy-file", default=None)
    p.add_argument("--strategy", default="S1", choices=["S1","S2"],
                   help="Prompt strategy: S1=action-first, S2=reason-first (CoT)")
    p.add_argument("--resume", action="store_true",
                   help="skip runs that already have a run_summary.json "
                        "instead of failing on a populated directory")
    p.add_argument("--run-id", default=None,
                   help="exact run_id from campaign_manifest.csv; keeps the "
                        "manifest row and the output directory traceable")
    p.add_argument("--campaign-id", default=None)
    p.add_argument("--repetition", type=int, default=None)
    p.add_argument("--context", default="SO", choices=["SO","SW","EM"],
                   help="Context mode: SO=state-only, SW=sliding-window (ordered), "
                        "EM=external-memory")
    p.add_argument("--window-size", type=int, default=3,
                   help="Window size N for SW (3 or 5)")
    p.add_argument("--memory-k", type=int, default=3,
                   help="EM: number of similar past states retrieved (default: 3)")
    p.add_argument("--memory-max-size", type=int, default=1000,
                   help="EM: max states stored per flow (default: 1000)")
    p.add_argument("--repeats", type=int, default=1,
                   help="Number of repetitions per scenario (default: 1). "
                        "Seeds are incremented per repeat: seed, seed+1, seed+2, ...")
    p.add_argument("--results-base", default="results")
    args = p.parse_args()

    print("Discovering Mininet...")
    pids = discover_pids()
    if not pids: print("ERROR: No Mininet"); sys.exit(1)
    print(f"  Hosts: {pids}")

    r = mn_exec(pids, "h1", "ping -c1 -W2 10.0.2.2 2>&1")
    if "1 received" not in r: print(f"WARN: h1->h2 ping failed: {r[:100]}")

    sf = args.scenarios_file
    if not os.path.exists(sf): sf = os.path.join(os.path.dirname(__file__), sf)
    with open(sf) as f: scenarios = json.load(f)["scenarios"]

    names = [args.scenario] if args.scenario else list(scenarios.keys()) if args.all_scenarios else []
    if not names:
        print(f"Specify --scenario or --all-scenarios. Available: {list(scenarios.keys())}")
        sys.exit(1)

    results = []
    base_seed = args.seed
    total_runs = len(names) * args.repeats
    run_num = 0
    failures = 0

    for n in names:
        if n not in scenarios: print(f"ERR: {n} not found"); continue
        for rep in range(args.repeats):
            run_num += 1
            args.seed = base_seed + rep
            rep_label = f" (repeat {rep+1}/{args.repeats}, seed={args.seed})" if args.repeats > 1 else ""
            print(f"\n>>> Run {run_num}/{total_runs}: {n}{rep_label}")
            try:
                rid, od, crc = run_scenario(n, scenarios[n], args, pids,
                                            args.results_base)
                results.append({"scenario":n,"run_id":rid,"output":od,
                                "repeat":rep+1,"seed":args.seed,
                                "controller_rc":crc})
                if crc not in (0, None):
                    failures += 1
            except Exception as e:
                print(f"ERR in {n} rep {rep+1}: {e}")
                import traceback; traceback.print_exc()
                failures += 1

    with open(os.path.join(args.results_base,"batch.json"),"w") as f:
        json.dump({"ts":datetime.now().isoformat(),"model":args.model,
                   "repeats":args.repeats,"base_seed":base_seed,
                   "runs":results},f,indent=2)

    print(f"\n{'#'*70}")
    print(f"  COMPLETE: {len(results)}/{total_runs} runs ({args.repeats} repeat(s) per scenario)")
    for r in results: print(f"    {r['scenario']:30s} r{r.get('repeat',1)} seed={r.get('seed',base_seed)} -> {r['output']}")
    print(f"{'#'*70}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main() or 0)
