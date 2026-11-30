#!/usr/bin/env python3
"""
traffic_gen.py — UDP traffic generator with fixed 5-tuple and phase scheduling.

Sends UDP packets at a controlled rate using standard sockets with bind()
to fix the source port. This ensures the same 5-tuple (and therefore the
same P4 flow_id) is maintained across traffic phases with different rates.

Usage:
    # Single constant stream:
    python3 traffic_gen.py --dst 10.0.2.2 --dport 5001 --sport 9001 \
        --rate 15M --duration 60

    # Phase-based schedule (scenario F style):
    python3 traffic_gen.py --dst 10.0.2.2 --dport 5001 --sport 9001 \
        --phases '[{"rate":"500K","duration":30},{"rate":"15M","duration":40},
                   {"rate":"500K","duration":30},{"rate":"15M","duration":40},
                   {"rate":"500K","duration":30}]'

    # From scenario JSON file:
    python3 traffic_gen.py --scenario-file scenarios.json \
        --scenario F_alternating --flow-port 5001

Rates: supports K (Kbps), M (Mbps), G (Gbps), or raw bps.
"""
from __future__ import annotations
import argparse
import json
import os
import socket
import sys
import time


def parse_rate(s: str) -> float:
    """Parse rate string like '15M', '500K', '1G' into bits per second."""
    s = s.strip().upper()
    multipliers = {"K": 1e3, "M": 1e6, "G": 1e9}
    for suffix, mult in multipliers.items():
        if s.endswith(suffix):
            return float(s[:-1]) * mult
    return float(s)


def run_phase(sock: socket.socket, dst: tuple, rate_bps: float,
              duration_s: float, pkt_size: int = 1400, phase_label: str = ""):
    """Send UDP packets at target rate for the given duration.

    Uses a token-bucket approach: compute inter-packet interval from
    target rate and packet size, then busy-wait/sleep to maintain timing.
    """
    if rate_bps <= 0 or duration_s <= 0:
        return

    bits_per_pkt = pkt_size * 8
    pps = rate_bps / bits_per_pkt  # packets per second
    interval = 1.0 / pps if pps > 0 else 1.0

    payload = os.urandom(pkt_size)
    t0 = time.time()
    deadline = t0 + duration_s
    sent = 0
    next_send = t0

    rate_label = f"{rate_bps/1e6:.1f}Mbps" if rate_bps >= 1e6 else f"{rate_bps/1e3:.0f}Kbps"
    print(f"  [{phase_label}] Sending {rate_label} for {duration_s:.0f}s "
          f"(pps={pps:.0f}, pkt={pkt_size}B)", flush=True)

    while True:
        now = time.time()
        if now >= deadline:
            break

        if now >= next_send:
            try:
                sock.sendto(payload, dst)
            except OSError:
                pass
            sent += 1
            next_send += interval
            # If we fell behind, skip ahead (don't burst)
            if next_send < now - 0.1:
                next_send = now + interval
        else:
            # Sleep for a fraction of the interval to reduce CPU usage
            sleep_time = min(next_send - now, 0.001)
            if sleep_time > 0.0001:
                time.sleep(sleep_time)

    elapsed = time.time() - t0
    actual_bps = (sent * bits_per_pkt) / elapsed if elapsed > 0 else 0
    print(f"  [{phase_label}] Done: {sent} pkts in {elapsed:.1f}s "
          f"({actual_bps/1e6:.2f} Mbps actual)", flush=True)


def create_socket(src_ip: str, src_port: int) -> socket.socket:
    """Create and bind a UDP socket to fix the source 5-tuple."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # SO_REUSEPORT if available (allows quick rebind after restart)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind((src_ip, src_port))
    return sock


def run_phases(src_ip: str, sport: int, dst_ip: str, dport: int,
               phases: list, pkt_size: int = 1400):
    """Execute a sequence of traffic phases on a single socket."""
    print(f"Traffic generator: {src_ip}:{sport} → {dst_ip}:{dport}")
    print(f"  {len(phases)} phase(s), pkt_size={pkt_size}")

    sock = create_socket(src_ip, sport)
    dst = (dst_ip, dport)

    try:
        for i, phase in enumerate(phases):
            rate_bps = parse_rate(str(phase["rate"]))
            dur = phase["duration"]
            psize = phase.get("pkt_size", pkt_size)
            label = phase.get("label", f"phase_{i+1}")
            run_phase(sock, dst, rate_bps, dur, psize, label)
    finally:
        sock.close()

    print("Traffic generator finished.")


def phases_from_scenario(scenario: dict, flow_port: int) -> list:
    """Extract phases for a given port from scenario traffic definition.

    Groups traffic entries for the target port in chronological order,
    inserting idle gaps between segments as needed.
    """
    entries = [t for t in scenario.get("traffic", []) if t["port"] == flow_port]
    entries.sort(key=lambda t: t["start_s"])

    phases = []
    cursor = 0.0  # current time position

    for t in entries:
        start = t["start_s"]
        # Insert idle phase if there's a gap
        gap = start - cursor
        if gap > 0.5:
            phases.append({
                "rate": "0",
                "duration": gap,
                "label": f"idle_{cursor:.0f}s-{start:.0f}s"
            })
        elif gap < -0.5:
            print(f"  [WARN] Overlapping traffic at {start}s (cursor={cursor:.1f}s)")

        rate = t["rate"]
        dur = t["duration_s"]
        pkt_size = t.get("pkt_len", 1400)
        label = f"{rate}_{start:.0f}s-{start+dur:.0f}s"
        phases.append({
            "rate": rate,
            "duration": dur,
            "pkt_size": pkt_size,
            "label": label
        })
        cursor = start + dur

    return phases


def main():
    p = argparse.ArgumentParser(
        description="UDP traffic generator with fixed 5-tuple and phase scheduling")
    p.add_argument("--src-ip", default="0.0.0.0",
                   help="Source IP to bind (default: 0.0.0.0)")
    p.add_argument("--dst", default="10.0.2.2",
                   help="Destination IP (default: 10.0.2.2)")
    p.add_argument("--sport", type=int, default=9001,
                   help="Source port — fixed across all phases (default: 9001)")
    p.add_argument("--dport", type=int, default=5001,
                   help="Destination port (default: 5001)")
    p.add_argument("--pkt-size", type=int, default=1400,
                   help="UDP payload size in bytes (default: 1400)")

    # Mode 1: single constant rate
    p.add_argument("--rate", default=None,
                   help="Constant rate (e.g. 15M, 500K). Use with --duration.")
    p.add_argument("--duration", type=float, default=None,
                   help="Duration in seconds for constant rate mode.")

    # Mode 2: explicit phases JSON (inline or file)
    p.add_argument("--phases", default=None,
                   help='JSON array of phases: [{"rate":"15M","duration":40}, ...]')
    p.add_argument("--phases-file", default=None,
                   help="Path to JSON file containing phases array")

    # Mode 3: from scenario file
    p.add_argument("--scenario-file", default=None,
                   help="Path to scenarios.json")
    p.add_argument("--scenario", default=None,
                   help="Scenario name (e.g. F_alternating)")
    p.add_argument("--flow-port", type=int, default=None,
                   help="Port to extract phases for from scenario traffic definition")

    args = p.parse_args()

    # Determine phases
    if args.scenario_file and args.scenario:
        with open(args.scenario_file) as f:
            scenarios = json.load(f)["scenarios"]
        if args.scenario not in scenarios:
            print(f"ERROR: scenario '{args.scenario}' not found")
            sys.exit(1)
        flow_port = args.flow_port or args.dport
        phases = phases_from_scenario(scenarios[args.scenario], flow_port)
        if not phases:
            print(f"ERROR: no traffic entries for port {flow_port} "
                  f"in scenario {args.scenario}")
            sys.exit(1)
    elif args.phases_file:
        with open(args.phases_file) as f:
            phases = json.load(f)
    elif args.phases:
        phases = json.loads(args.phases)
    elif args.rate and args.duration:
        phases = [{"rate": args.rate, "duration": args.duration,
                   "label": "constant"}]
    else:
        print("Specify one of:")
        print("  --rate + --duration (constant rate)")
        print("  --phases '[{...}]' (explicit phases)")
        print("  --scenario-file + --scenario (from scenario JSON)")
        sys.exit(1)

    run_phases(args.src_ip, args.sport, args.dst, args.dport,
               phases, args.pkt_size)


if __name__ == "__main__":
    main()
