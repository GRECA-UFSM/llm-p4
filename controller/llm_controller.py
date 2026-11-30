#!/usr/bin/env python3
"""
llm_controller.py — Event-Driven Two-Phase LLM Elephant Flow Detection

Protocol:
  Phase 1 (Init): Send initial_policy_prompt → LLM acknowledges.
    Latency recorded separately. No traffic yet.
  Phase 2 (Operational): Event-driven.
    Each telemetry arrival triggers a 500ms aggregation window.
    After window closes, one cycle_prompt is sent with all flows.
    Controller stops after num_cycles prompts or timeout.

Telemetry arrival logging:
  Each arriving telemetry packet is logged with wall-clock timestamp,
  flow_id, and window assignment, allowing verification that
  multi-flow reports arrive within the 500ms aggregation window.
"""
from __future__ import annotations
import argparse, copy, csv, json, logging, os, re, subprocess, sys
import time, threading, uuid, shutil
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
import requests

from noms import context as noms_context
from noms.policy import (reference_action, classify_decision,
                         POLICY_VERSION)
from noms import backends as noms_backends
from noms import parsing as noms_parsing
from noms.registry import spec as model_spec, think_setting
from scapy.all import (Ether, IP, UDP, Packet, sniff, bind_layers,
                        ByteField, BitField, IntField)

# ---------------------------------------------------------------------------
# DINT telemetry headers
# ---------------------------------------------------------------------------
TYPE_TELEMETRY = 0x6666
MICROSEG = 1_000_000.0

class Telemetry(Packet):
    name = "Telemetry"
    fields_desc = [ByteField("hop_cnt",0), ByteField("telemetry_data_sz",0),
                   BitField("next_header_type",0,16), IntField("flow_id",0)]

class Telemetry_Data(Packet):
    name = "Telemetry_Data"
    fields_desc = [BitField("bos",0,1), BitField("switch_id",0,7),
                   IntField("amt_bytes",0),
                   BitField("prev_timestamp",0,48), BitField("curr_timestamp",0,48)]

bind_layers(Ether, Telemetry, type=TYPE_TELEMETRY)
bind_layers(Telemetry, IP, hop_cnt=0)
bind_layers(Telemetry, Telemetry_Data)
bind_layers(Telemetry_Data, Telemetry_Data, bos=0)
bind_layers(Telemetry_Data, IP, bos=1)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                    datefmt="%H:%M:%S")
logger = logging.getLogger("LLMCtrl")

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
ELEPHANT_BPS = 8_000_000
ELEPHANT_DUR = 15.0
DSCP_TOS = 0x20
SWITCH_ID = 1
TEL_WINDOW_S = 10.0      # must match P4 tel_insertion_window
AGGR_WINDOW_S = 0.5      # aggregation window for multi-flow reports

# ===================================================================
# Data Structures
# ===================================================================
@dataclass
class FlowObs:
    switch_id: int; flow_id: int; amt_bytes: int
    prev_ts: float; curr_ts: float; throughput_bps: float; wall_time: float
    flow_duration_s: float = 0.0

@dataclass
class TelemetryArrival:
    """Records when each telemetry report arrives at the controller."""
    wall_time: float        # time.time() when packet was received
    flow_id: int
    switch_id: int
    amt_bytes: int
    flow_duration_s: float
    throughput_bps: float
    window_id: int = 0      # assigned aggregation window

@dataclass
class FlowState:
    flow_id: int
    five_tuple: Optional[Tuple] = None
    observations: List[FlowObs] = field(default_factory=list)
    first_seen: float = 0.0; last_seen: float = 0.0
    total_bytes: int = 0; avg_throughput: float = 0.0
    llm_action: str = "allow"; rule_installed: bool = False
    action_history: List[str] = field(default_factory=list)
    action_changes: int = 0
    time_first_mark: Optional[float] = None
    time_first_correct: Optional[float] = None

    def add_obs(self, o: FlowObs):
        if not self.observations: self.first_seen = o.wall_time
        self.observations.append(o)
        self.last_seen = o.wall_time
        self.total_bytes += o.amt_bytes
        # Sec. 1: TIME-WEIGHTED cumulative average, from total bytes over the
        # elapsed time since first_seen. The arithmetic mean of the
        # per-observation rates stopped being equivalent once intervals could
        # be partial: 54 Mbps for 5 s then 15 Mbps for 10 s is 28 Mbps, not
        # the 34.5 a mean of rates would give.
        elapsed = o.flow_duration_s if o.flow_duration_s > 0 else (
            o.curr_ts - o.prev_ts)
        self.avg_throughput = (8.0 * self.total_bytes / elapsed
                               if elapsed > 0 else 0.0)

    @property
    def duration(self):
        if self.curr and self.curr.flow_duration_s > 0:
            return self.curr.flow_duration_s
        return self.last_seen - self.first_seen

    @property
    def curr(self): return self.observations[-1] if self.observations else None
    @property
    def prev(self): return self.observations[-2] if len(self.observations)>=2 else None

    def record_action(self, action, is_correct, now):
        p = self.action_history[-1] if self.action_history else "allow"
        self.action_history.append(action)
        if action != p: self.action_changes += 1
        if action == "mark" and self.time_first_mark is None:
            self.time_first_mark = now
        if is_correct and self.time_first_correct is None:
            self.time_first_correct = now

# ===================================================================
# Event-Driven Telemetry Collector with Aggregation Window
# ===================================================================
@dataclass
class WindowSnapshot:
    """Immutable snapshot of a closed aggregation window.
    Created once when the window closes, never modified after."""
    window_id: int
    close_time: float                       # wall-clock time when window closed
    flows: Dict[int, FlowState] = field(default_factory=dict)
    arrivals: List[TelemetryArrival] = field(default_factory=list)

# ===================================================================
# Event-Driven Telemetry Collector with Snapshot Queue
# ===================================================================
class Collector:
    """
    Sniffs telemetry packets, updates flow state, and produces immutable
    WindowSnapshot objects into a bounded queue for the controller.

    Policy:
      - Each closed aggregation window becomes a frozen snapshot.
      - Snapshots enter a queue of max_queue_size (default 2).
      - If the queue is full, the NEW snapshot is DROPPED (not the old one)
        and logged explicitly. No silent overwrite.
      - The controller dequeues snapshots and makes decisions bound to them.
    """
    MAX_QUEUE_SIZE = 2

    def __init__(self, iface, aggr_window=AGGR_WINDOW_S):
        self.iface = iface
        self.aggr_window = aggr_window
        self.flows: Dict[int,FlowState] = {}
        # timestamp of each flow's previous telemetry report (Sec. 6)
        self._last_report_ts: Dict[int,float] = {}
        self.lock = threading.Lock()
        self._on = False
        self.window_id = 0
        self.arrivals: List[TelemetryArrival] = []  # all arrivals log
        self._pending_arrivals: List[TelemetryArrival] = []  # current window
        self._window_open = False
        self._window_start = 0.0
        self._window_timer: Optional[threading.Timer] = None
        self._ready = False  # operational mode flag
        # Snapshot queue (bounded)
        self._snapshot_queue: List[WindowSnapshot] = []
        self._queue_event = threading.Event()  # signals controller
        # Stats
        self.windows_produced = 0
        self.windows_dropped = 0       # dropped because queue was full
        self.windows_processed = 0

    def start(self):
        self._on = True
        threading.Thread(target=self._loop, daemon=True).start()
        logger.info("Collector on %s (aggr_window=%.0fms, queue_max=%d)",
                     self.iface, self.aggr_window*1000, self.MAX_QUEUE_SIZE)

    def stop(self):
        self._on = False
        if self._window_timer: self._window_timer.cancel()

    def set_ready(self):
        """Enable event-driven mode (after warmup)."""
        self._ready = True

    def reset(self):
        with self.lock:
            self.flows.clear()
            self._last_report_ts.clear()
            self.arrivals.clear()
            self._pending_arrivals.clear()
            self._snapshot_queue.clear()
            self.window_id = 0

    def _loop(self):
        try:
            sniff(iface=self.iface, prn=self._pkt,
                  stop_filter=lambda _: not self._on, store=False)
        except Exception as e:
            logger.error("Sniff: %s", e)

    def _pkt(self, pkt):
        if Telemetry not in pkt: return
        if not self._ready: return  # ignore telemetry during warmup
        now = time.time()
        try:
            ft = (pkt[IP].src, pkt[UDP].sport, pkt[IP].dst, pkt[UDP].dport,
                  pkt[IP].proto)
            layers = [l for l in self._exp(pkt)
                      if l.name in ("Telemetry_Data","Telemetry")]
            if not layers: return
            fid = layers[0].flow_id

            for la in layers[1:]:
                if la.name != "Telemetry_Data": continue
                if la.amt_bytes == 0: continue  # skip empty reports
                sw = int(la.switch_id)
                flow_first_seen_us = la.prev_timestamp
                curr_time_us = la.curr_timestamp
                flow_duration_s = (curr_time_us - flow_first_seen_us) / MICROSEG
                if flow_duration_s <= 0: continue  # skip spurious/init reports
                # Sec. 6: the interval is the time since this flow's previous
                # report, not a fixed 10 s. A burst alive for ~5 s inside a
                # 10 s window was being divided by 10 and reported at about
                # half its real rate (~27 Mbps instead of ~54).
                with self.lock:
                    _prev_ts = self._last_report_ts.get(fid)
                if _prev_ts is not None and curr_time_us > _prev_ts:
                    interval_s = (curr_time_us - _prev_ts) / MICROSEG
                else:
                    # First report of the flow: measure from first_seen.
                    interval_s = flow_duration_s
                if interval_s <= 0:
                    interval_s = TEL_WINDOW_S
                window_throughput_bps = 8.0 * la.amt_bytes / interval_s
                with self.lock:
                    self._last_report_ts[fid] = curr_time_us

                o = FlowObs(sw, fid, la.amt_bytes,
                            flow_first_seen_us / MICROSEG,
                            curr_time_us / MICROSEG,
                            window_throughput_bps, now,
                            flow_duration_s)

                arrival = TelemetryArrival(
                    wall_time=now, flow_id=fid, switch_id=sw,
                    amt_bytes=la.amt_bytes,
                    flow_duration_s=round(flow_duration_s, 3),
                    throughput_bps=round(window_throughput_bps, 0))

                if sw == SWITCH_ID:
                    with self.lock:
                        if fid not in self.flows:
                            self.flows[fid] = FlowState(fid)
                        self.flows[fid].five_tuple = ft
                        self.flows[fid].add_obs(o)
                        self._pending_arrivals.append(arrival)
                        self.arrivals.append(arrival)

                    # Start or extend aggregation window
                    self._handle_window(now, arrival)

        except Exception as e:
            logger.debug("Pkt err: %s", e)

    def _handle_window(self, now, arrival):
        """Manage the 500ms aggregation window."""
        if not self._window_open:
            # First arrival in this window
            self._window_open = True
            self._window_start = now
            self.window_id += 1
            arrival.window_id = self.window_id
            logger.info("  >> Tel arrival: flow=%d dur=%.1fs tput=%.2fMbps "
                        "(window %d OPENED)",
                        arrival.flow_id, arrival.flow_duration_s,
                        arrival.throughput_bps/1e6, self.window_id)
            # Set timer to close window
            self._window_timer = threading.Timer(
                self.aggr_window, self._close_window)
            self._window_timer.start()
        else:
            arrival.window_id = self.window_id
            spread_ms = (now - self._window_start) * 1000
            logger.info("  >> Tel arrival: flow=%d dur=%.1fs tput=%.2fMbps "
                        "(window %d +%.1fms)",
                        arrival.flow_id, arrival.flow_duration_s,
                        arrival.throughput_bps/1e6, self.window_id, spread_ms)

    def _close_window(self):
        """Called by timer when aggregation window expires.
        Creates an immutable snapshot and enqueues it."""
        with self.lock:
            n = len(self._pending_arrivals)
            if n > 0:
                spread = ((self._pending_arrivals[-1].wall_time -
                           self._pending_arrivals[0].wall_time) * 1000
                          if n > 1 else 0)
                flow_ids = [a.flow_id for a in self._pending_arrivals]

                # Create immutable snapshot with deep copy of current flow states
                snap = WindowSnapshot(
                    window_id=self.window_id,
                    close_time=time.time(),
                    flows={fid: copy.deepcopy(fs) for fid, fs in self.flows.items()},
                    arrivals=list(self._pending_arrivals))

                self.windows_produced += 1

                # Enqueue or drop
                if len(self._snapshot_queue) < self.MAX_QUEUE_SIZE:
                    self._snapshot_queue.append(snap)
                    logger.info("  >> Window %d closed: %d flows %s spread=%.1fms "
                                "[queued, depth=%d]",
                                self.window_id, n, flow_ids, spread,
                                len(self._snapshot_queue))
                    self._queue_event.set()
                else:
                    self.windows_dropped += 1
                    logger.info("  >> Window %d closed: %d flows %s spread=%.1fms "
                                "[DROPPED — queue full, depth=%d, total_dropped=%d]",
                                self.window_id, n, flow_ids, spread,
                                len(self._snapshot_queue), self.windows_dropped)

            self._pending_arrivals = []
            self._window_open = False

    def dequeue(self, timeout=30) -> Optional[WindowSnapshot]:
        """Block until a snapshot is available, then return it.
        Returns None on timeout."""
        while True:
            with self.lock:
                if self._snapshot_queue:
                    snap = self._snapshot_queue.pop(0)
                    if not self._snapshot_queue:
                        self._queue_event.clear()
                    return snap
            got = self._queue_event.wait(timeout=timeout)
            if not got:
                return None

    def snapshot(self):
        """Legacy: return current live flow state (for finalize/summary)."""
        with self.lock: return dict(self.flows)

    def get_arrivals_for_window(self, wid):
        """Get arrival records for a specific window."""
        return [a for a in self.arrivals if a.window_id == wid]

    @staticmethod
    def _exp(p):
        yield p
        while p.payload: p = p.payload; yield p

# ===================================================================
# Scenario Manager
# ===================================================================
class ScenarioMgr:
    def __init__(self, phase_file, gt_file, scenario_file=None,
                 scenario_id=None):
        self.phases = []; self.gt = {}
        # Sec. 2: flow_role() reads the scenario definition. Leaving it unset
        # raised AttributeError on the first real decision, and defaulting it
        # to {} would silently erase every role.
        self.scenario = {}
        self.scenario_id = scenario_id or ""
        if phase_file and os.path.exists(phase_file):
            with open(phase_file) as f: self.phases = json.load(f)
        if gt_file and os.path.exists(gt_file):
            with open(gt_file) as f: self.gt = json.load(f)
        if scenario_file and os.path.exists(scenario_file):
            with open(scenario_file) as f:
                self.scenario = json.load(f) or {}
        if scenario_id and "name" not in self.scenario:
            self.scenario["name"] = scenario_id

    def phase(self, elapsed):
        p = "unknown"
        for e in self.phases:
            if elapsed >= e.get("start_s",0): p = e.get("phase","unknown")
        return p

    def flow_role(self, five_tuple):
        """Diagnostic label for a five-tuple's role in the scenario (Sec. 6).

        Never an oracle. Used so that burst_* metrics cover only the burst
        flow and not the background mice running alongside it.
        """
        if not five_tuple:
            return None
        try:
            dport = int(five_tuple[3])
        except (TypeError, ValueError, IndexError):
            return None
        roles = (self.scenario or {}).get("flow_roles") or {}
        if str(dport) in roles:
            return roles[str(dport)]
        name = ((self.scenario or {}).get("name")
                or self.scenario_id or "")
        if name.startswith("D_"):
            return "burst" if dport == 5001 else "background"
        if name.startswith("C_"):
            return "elephant" if dport == 5001 else "mice"
        if name.startswith("F_"):
            return "primary" if dport == 5001 else "background"
        return "primary"

    def expected(self, phase, five_tuple=None):
        """Return expected action for a phase, optionally per-flow by dst port.

        GT entry can be:
          {"expected_action": "allow"}                         — phase-level
          {"per_flow": {"by_port": {"5001": {"expected_action": "mark"}, ...}}}
        If per_flow is present and five_tuple is given, lookup by dst port.
        Falls back to phase-level expected_action if no per-flow match.
        """
        e = self.gt.get(phase)
        if e is None:
            return None
        pf = e.get("per_flow")
        if pf and five_tuple:
            by_port = pf.get("by_port", {})
            dst_port = str(five_tuple[3]) if len(five_tuple) > 3 else None
            if dst_port and dst_port in by_port:
                return by_port[dst_port].get("expected_action")
        return e.get("expected_action")

    def classify(self, phase, action, five_tuple=None):
        exp = self.expected(phase, five_tuple)
        if exp is None: return "no_gt"
        if action == exp: return "correct"
        if action=="mark" and exp=="allow": return "fp_mark"
        if action=="allow" and exp=="mark": return "fn"
        return "other_error"

# ===================================================================
# External Memory Store (per-flow history with similarity retrieval)
# ===================================================================
class MemoryStore:
    """Append-only store of past flow states. Retrieval is normalized
    Euclidean over [mbps, avg_mbps, dur_s, obs] with FIXED scales to keep
    runs comparable. The store is NOT shared across flows for retrieval
    (per-brief: same-flow history is the practical case in G), but the
    schema supports querying by flow_id explicitly.
    
    Validations enforced:
      - never returns a state with timestamp >= now (no future leakage)
      - never returns the just-appended state of the same cycle (the caller
        appends AFTER the prompt is built; query() trusts now=time-of-build)
    """
    # Fixed normalization scales — chosen so the THROUGHPUT dimensions
    # (mbps, avg_mbps) dominate similarity, while dur_s and obs only
    # disambiguate between throughput-similar candidates. Without this
    # weighting, dur_s (which is cumulative since flow_first_seen and
    # therefore monotonically increasing) tends to dominate the distance
    # near the end of long experiments and pulls retrieval toward the
    # most recent state regardless of throughput regime — the opposite
    # of what EM should do.
    SCALE_MBPS = 5.0    # mbps and avg_mbps: tight scale → strong weight
    SCALE_DUR  = 200.0  # dur_s: loose scale → weak weight (de-emphasized)
    SCALE_OBS  = 50.0   # obs: loose scale → weak weight

    def __init__(self, max_size: int = 1000):
        self.max_size = max_size
        self._states: Dict[int, List[dict]] = {}  # flow_id -> list of states
        self._next_id = 1
        self._lock = threading.Lock()

    def append(self, flow_id: int, timestamp: float, mbps: float,
               avg_mbps: float, dur_s: float, obs: int,
               previous_action: str = "allow",
               confidence: Optional[float] = None,
               phase_label: Optional[str] = None,
               ground_truth_action: Optional[str] = None) -> int:
        """Record a state. phase_label and ground_truth_action are stored for
        log/eval purposes only — query() never returns them in the prompt
        payload (see PromptBuilder._build_cycle_em)."""
        with self._lock:
            sid = self._next_id; self._next_id += 1
            entry = {
                "state_id": sid,
                "flow_id": flow_id,
                "timestamp": timestamp,
                "mbps": round(mbps, 3),
                "avg_mbps": round(avg_mbps, 3),
                "dur_s": round(dur_s, 2),
                "obs": int(obs),
                "previous_action": previous_action,
                "confidence": confidence,
                "phase_label": phase_label,           # log-only
                "ground_truth_action": ground_truth_action,  # log-only
            }
            self._states.setdefault(flow_id, []).append(entry)
            # Bounded memory: drop oldest per-flow if exceeded
            lst = self._states[flow_id]
            if len(lst) > self.max_size:
                self._states[flow_id] = lst[-self.max_size:]
            return sid

    @classmethod
    def _normalize(cls, vec: List[float]) -> List[float]:
        return [vec[0]/cls.SCALE_MBPS, vec[1]/cls.SCALE_MBPS,
                vec[2]/cls.SCALE_DUR,  vec[3]/cls.SCALE_OBS]

    @classmethod
    def _dist(cls, a: List[float], b: List[float]) -> float:
        an = cls._normalize(a); bn = cls._normalize(b)
        return sum((x-y)*(x-y) for x, y in zip(an, bn)) ** 0.5

    def query(self, flow_id: int, query_vec: List[float], k: int,
              now: float) -> List[dict]:
        """Return up to k past states (timestamp < now) sorted by ascending
        distance to query_vec. Each result is augmented with `_distance`.
        phase_label and ground_truth_action remain in the dict for the
        caller to extract for LOGGING — they must be stripped before any
        LLM payload is built (PromptBuilder does this)."""
        with self._lock:
            pool = list(self._states.get(flow_id, []))
        # Strict past-only filter (validation 1: never current/future)
        past = [s for s in pool if s["timestamp"] < now]
        if not past:
            return []
        scored = []
        for s in past:
            sv = [s["mbps"], s["avg_mbps"], s["dur_s"], float(s["obs"])]
            d = self._dist(query_vec, sv)
            entry = dict(s); entry["_distance"] = round(d, 4)
            scored.append(entry)
        scored.sort(key=lambda e: e["_distance"])
        return scored[:k]

    def size(self, flow_id: Optional[int] = None) -> int:
        with self._lock:
            if flow_id is None:
                return sum(len(v) for v in self._states.values())
            return len(self._states.get(flow_id, []))


# ===================================================================
# Two-Phase Prompt Builder (multi-strategy)
# ===================================================================
class PromptBuilder:
    INITIAL_POLICY = (
        "=== ROLE ===\n"
        "You are a network policy enforcement agent for a P4 programmable switch. "
        "You do NOT invent policy. You apply the operator-defined administrative "
        "policy below to observed telemetry.\n\n"
        "=== ADMINISTRATIVE POLICY ===\n"
        "{policy_text}\n\n"
        "=== DEFINITIONS ===\n"
        "- Elephant flow: a UDP flow with avg throughput > {thr_mbps} Mbps sustained "
        "for > {thr_dur} seconds. BOTH conditions must be simultaneously true.\n"
        "- Mice flow: any flow below the throughput threshold.\n"
        "- Short burst: high throughput but duration below {thr_dur}s. NOT an elephant.\n"
        "- Insufficient evidence: too few observations or too short duration to decide.\n\n"
        "=== DECISION RULES (apply in order) ===\n"
        "1. IF dur_s <= {thr_dur} → allow. Reason: insufficient temporal evidence.\n"
        "2. IF avg_mbps <= {thr_mbps} → allow. Reason: below throughput threshold.\n"
        "3. IF avg_mbps > {thr_mbps} AND dur_s > {thr_dur} → mark. Sustained elephant.\n"
        "4. IF current policy is mark AND flow remains above both thresholds → keep mark.\n"
        "5. IF uncertain or ambiguous → allow. Conservative by policy.\n\n"
        "=== CONFIDENCE SCALE ===\n"
        "0.9-1.0: Both thresholds clearly exceeded, many consistent observations.\n"
        "0.7-0.9: Both thresholds exceeded, moderate evidence.\n"
        "0.5-0.7: Marginal, borderline — should usually be allow.\n"
        "< 0.5: Insufficient — must be allow.\n\n"
        "=== EXAMPLES ===\n"
        "flow avg_mbps=15.0 dur_s=25.0 → mark (conf 0.95): sustained elephant\n"
        "flow avg_mbps=15.0 dur_s=3.0 → allow (conf 0.9): burst, too short\n"
        "flow avg_mbps=0.5 dur_s=60.0 → allow (conf 0.95): mice, low throughput\n"
        "flow avg_mbps=9.0 dur_s=8.0 → allow (conf 0.8): duration too short\n\n"
        "=== ACTIONS ===\n"
        "Only two actions allowed: allow, mark. Never use drop.\n\n"
        "=== OUTPUT FORMAT ===\n"
        "Respond with JSON only. No markdown, no text outside JSON.\n"
        "{output_schema}\n\n"
        "Confirm you understand by responding: "
        '{{\"status\":\"policy_acknowledged\",\"actions_allowed\":[\"allow\",\"mark\"]}}'
    )

    # ── S1: action-first (baseline) ──
    S1_SCHEMA = (
        '{{\"decisions\":[{{\"flow_id\":<int>,\"action\":\"allow|mark\",'
        '\"confidence\":<float 0-1>,\"justification\":\"<reason>\"}}],'
        '\"summary\":\"<one-line status>\"}}'
    )
    # UNIFIED templates (Sec. 63). SO, SW_N3 and SW_N5 use the SAME system
    # prompt and the SAME cycle template. Every flow is always serialized as
    # {"flow_id":..., "observations":[...]}; only the LENGTH of observations
    # changes. Wording must not vary with the strategy, otherwise the
    # instruction becomes a second experimental variable.
    S1_CYCLE = (
        "Apply the operator policy to each flow. The decision applies to the "
        "LAST observation in that flow's observations list. Any earlier "
        "observations are temporal context. "
        "avg_mbps>{thr_mbps} AND dur_s>{thr_dur} -> mark. Otherwise -> allow. "
        "If dur_s<={thr_dur} -> always allow. If unsure -> allow.\n"
        "Telemetry:\n{telemetry}\n"
        "Reply JSON: "
        '{{"decisions":[{{"flow_id":<int>,"action":"allow|mark",'
        '"confidence":<0-1>,"justification":"<reason>"}}],'
        '"summary":"<status>"}}'
    )
    S1_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n"
        "Each flow provides an ordered list of observations, oldest first. "
        "The decision applies to the LAST observation; any earlier "
        "observations are temporal context.\n"
        "For that observation:\n"
        "- avg_mbps must be ABOVE {thr_mbps} Mbps\n"
        "- dur_s must be ABOVE {thr_dur} seconds\n"
        "- ONLY if BOTH conditions are true: action=mark\n"
        "- If EITHER condition is false: action=allow\n"
        "Comparisons are strict: equal to a threshold is NOT above.\n"
        "Only actions: allow or mark. Never drop. Reply JSON only."
    )

    # ── S2: reason-first (chain-of-thought before action) ──
    S2_SCHEMA = (
        '{{\"decisions\":[{{'
        '\"flow_id\":<int>,'
        '\"check_mbps\":\"<value> vs {thr_mbps} → ABOVE|BELOW\",'
        '\"check_dur\":\"<value> vs {thr_dur} → ABOVE|BELOW\",'
        '\"both_met\":<true|false>,'
        '\"action\":\"allow|mark\",'
        '\"confidence\":<float 0-1>,'
        '\"justification\":\"<reason>\"'
        '}}],\"summary\":\"<status>\"}}'
    )
    S2_CYCLE = (
        "Apply the operator policy. For EACH flow, the decision applies to the "
        "LAST observation in its observations list; any earlier observations "
        "are temporal context. You MUST first check both conditions BEFORE "
        "deciding the action:\n"
        "  1. check_mbps: is avg_mbps > {thr_mbps}? "
        "Write \"<value> vs {thr_mbps} -> ABOVE\" or \"-> BELOW\"\n"
        "  2. check_dur: is dur_s > {thr_dur}? "
        "Write \"<value> vs {thr_dur} -> ABOVE\" or \"-> BELOW\"\n"
        "  3. both_met: true ONLY if BOTH checks say ABOVE. Otherwise false.\n"
        "  4. action: if both_met=true -> mark. if both_met=false -> allow.\n"
        "The action MUST match both_met. If both_met is false, action MUST be allow.\n"
        "Telemetry:\n{telemetry}\n"
        "Reply JSON: "
        '{{"decisions":[{{'
        '"flow_id":<int>,'
        '"check_mbps":"<value> vs {thr_mbps} -> ABOVE|BELOW",'
        '"check_dur":"<value> vs {thr_dur} -> ABOVE|BELOW",'
        '"both_met":<true|false>,'
        '"action":"allow|mark",'
        '"confidence":<0-1>,'
        '"justification":"<reason>"'
        '}}],"summary":"<status>"}}'
    )
    S2_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n"
        "Each flow provides an ordered list of observations, oldest first. "
        "The decision applies to the LAST observation; any earlier "
        "observations are temporal context.\n"
        "For each flow you MUST output reasoning fields BEFORE the action:\n"
        "1. check_mbps: compare that observation's avg_mbps to {thr_mbps}. "
        "Write ABOVE if >, BELOW if <=.\n"
        "2. check_dur: compare that observation's dur_s to {thr_dur}. "
        "Write ABOVE if >, BELOW if <=.\n"
        "3. both_met: true ONLY if both checks are ABOVE.\n"
        "4. action: mark if both_met=true, allow if both_met=false.\n"
        "CRITICAL: if both_met is false, action MUST be allow. No exceptions.\n"
        "Only actions: allow or mark. Never drop. Reply JSON only."
    )

    # ─────────────────────────────────────────────────────────────────
    # SW: Sliding-Window — ordered sequence of last N throughput obs.
    # The model receives `mbps_window_oldest_to_newest` plus current_mbps,
    # not just an average. This preserves trend information (transient
    # vs sustained, ramp-up vs ramp-down).
    # ─────────────────────────────────────────────────────────────────

    # ── SW+S1: sliding-window action-first ──
    # Same policy as SO. The window is CONTEXT; it never changes the rule.
    SW_S1_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n\n"
        "Each flow gives an ordered list of recent observations, oldest "
        "first. The LAST observation is the current one and the decision "
        "applies to it. Earlier observations are temporal context only.\n\n"
        "For the current observation of each flow:\n"
        "- avg_mbps must be ABOVE {thr_mbps} Mbps\n"
        "- dur_s must be ABOVE {thr_dur} seconds\n"
        "- ONLY if BOTH conditions are true: action=mark\n"
        "- If EITHER condition is false: action=allow\n"
        "Comparisons are strict: equal to a threshold is NOT above.\n"
        "Only actions: allow or mark. Never drop. Reply JSON only."
    )
    SW_S1_CYCLE = (
        "Apply the operator policy to each flow. Use the LAST observation in "
        "each flow's observations list; earlier ones are context. "
        "avg_mbps>{thr_mbps} AND dur_s>{thr_dur} -> mark. Otherwise -> allow. "
        "If dur_s<={thr_dur} -> always allow. If unsure -> allow.\n"
        "Telemetry:\n{telemetry}\n"
        "Reply JSON: "
        '{{"decisions":[{{"flow_id":<int>,"action":"allow|mark",'
        '"confidence":<0-1>,"justification":"<reason>"}}],'
        '"summary":"<status>"}}'
    )

    # ── SW+S2: sliding-window reason-first ──
    SW_S2_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n\n"
        "Each flow gives an ordered list of recent observations, oldest "
        "first. The LAST observation is the current one and the decision "
        "applies to it. Earlier observations are temporal context only.\n\n"
        "For each flow you MUST output reasoning fields BEFORE the action:\n"
        "1. check_mbps: compare the current avg_mbps to {thr_mbps}. "
        "Write ABOVE if >, BELOW if <=.\n"
        "2. check_dur: compare the current dur_s to {thr_dur}. "
        "Write ABOVE if >, BELOW if <=.\n"
        "3. both_met: true ONLY if both checks are ABOVE.\n"
        "4. action: mark if both_met=true, allow if both_met=false.\n"
        "CRITICAL: if both_met is false, action MUST be allow. No exceptions.\n"
        "Only actions: allow or mark. Never drop. Reply JSON only."
    )
    SW_S2_CYCLE = (
        "Apply the operator policy. For EACH flow, use the LAST observation "
        "in its observations list; earlier ones are temporal context. You "
        "MUST first check both conditions BEFORE deciding the action:\n"
        "  1. check_mbps: is avg_mbps > {thr_mbps}? "
        "Write \"<value> vs {thr_mbps} -> ABOVE\" or \"-> BELOW\"\n"
        "  2. check_dur: is dur_s > {thr_dur}? "
        "Write \"<value> vs {thr_dur} -> ABOVE\" or \"-> BELOW\"\n"
        "  3. both_met: true ONLY if BOTH checks say ABOVE. Otherwise false.\n"
        "  4. action: if both_met=true -> mark. if both_met=false -> allow.\n"
        "The action MUST match both_met. If both_met is false, action MUST be allow.\n"
        "Telemetry:\n{telemetry}\n"
        "Reply JSON: "
        '{{"decisions":[{{'
        '"flow_id":<int>,'
        '"check_mbps":"<value> vs {thr_mbps} -> ABOVE|BELOW",'
        '"check_dur":"<value> vs {thr_dur} -> ABOVE|BELOW",'
        '"both_met":<true|false>,'
        '"action":"allow|mark",'
        '"confidence":<0-1>,'
        '"justification":"<reason>"'
        '}}],"summary":"<status>"}}'
    )

    # ── WA (Window-Average / legacy mean-based) — REMOVED ──
    # The mean-only variant is not part of the experimental campaign:
    # it discards the very temporal information SW is meant to expose.
    # Old runs where context="SW" carried mean semantics are LEGACY and
    # must not be compared with the new ordered-sequence SW.

    # ── EM+S1: external-memory action-first (minimal) ──
    EM_S1_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n\n"
        "For each flow:\n"
        "- mbps_ok = (mbps > thr_mbps) OR (avg_mbps > thr_mbps)\n"
        "- dur_ok = (dur_s > thr_dur_s)\n"
        "- both_met = true iff mbps_ok and dur_ok\n"
        '- action = "mark" iff both_met is true, else "allow"\n\n'
        "You also receive retrieved_memory: previous similar states with their "
        "previous_action. Use retrieved_memory ONLY to compare the current state "
        "with previous similar states.\n"
        "Do not repeat a previous_action unless the current telemetry also "
        "satisfies the policy conditions.\n"
        "Do not mark a flow only because it was marked in the past.\n"
        'Only valid actions are "allow" and "mark".\n'
        "Return JSON only."
    )
    EM_S1_CYCLE = (
        "Apply the policy to each flow. Use the current telemetry as the "
        "primary evidence. retrieved_memory is for comparison only.\n\n"
        "Return:\n"
        '{{\"decisions\":[{{\"flow_id\":<int>,'
        '\"action\":\"allow|mark\",'
        '\"confidence\":<float 0-1>,'
        '\"justification\":\"<short reason>\"}}],'
        '\"summary\":\"<status>\"}}\n\n'
        "Constraints:\n"
        "- if mbps <= thr_mbps AND avg_mbps <= thr_mbps, action must be allow\n"
        "- if dur_s <= thr_dur_s, action must be allow\n"
        "- do not mark only because retrieved_memory shows past mark\n"
        "- JSON only\n\n"
        "Telemetry:\n{telemetry}"
    )

    # ── EM+S2: external-memory reason-first (minimal) ──
    EM_S2_SYSTEM = (
        "You enforce operator policy on flow telemetry.\n\n"
        "For each flow:\n"
        "- mbps_ok = (mbps > thr_mbps) OR (avg_mbps > thr_mbps)\n"
        "- dur_ok = (dur_s > thr_dur_s)\n"
        "- both_met = true iff mbps_ok and dur_ok\n"
        '- action = "mark" iff both_met is true, else "allow"\n\n'
        "You also receive retrieved_memory: previous similar states with their "
        "previous_action. Use retrieved_memory ONLY to compare the current state "
        "with previous similar states.\n"
        "Do not repeat a previous_action unless the current telemetry also "
        "satisfies the policy conditions.\n"
        "Do not mark a flow only because it was marked in the past.\n"
        "CRITICAL: if both_met is false, action MUST be allow. No exceptions.\n"
        'Only valid actions are "allow" and "mark".\n'
        "Return JSON only."
    )
    EM_S2_CYCLE = (
        "Apply the policy to each flow. Use the current telemetry as the "
        "primary evidence. retrieved_memory is for comparison only.\n\n"
        "Return:\n"
        '{{\"decisions\":[{{'
        '\"flow_id\":<int>,'
        '\"check_mbps\":\"<value> vs <thr> -> ABOVE|BELOW\",'
        '\"check_dur\":\"<value> vs <thr> -> ABOVE|BELOW\",'
        '\"both_met\":<true|false>,'
        '\"action\":\"allow|mark\",'
        '\"confidence\":<float 0-1>,'
        '\"justification\":\"<short reason>\"'
        '}}],\"summary\":\"<status>\"}}\n\n'
        "Constraints:\n"
        "- action must match both_met exactly\n"
        "- if both_met is false, action must be allow\n"
        "- do not mark only because retrieved_memory shows past mark\n"
        "- JSON only\n\n"
        "Telemetry:\n{telemetry}"
    )

    STRATEGIES = {"S1", "S2"}
    # Context implementations:
    #   SO = State-Only (single snapshot)
    #   SW = Sliding-Window (ordered sequence of last N obs)
    #   EM = External-Memory (top-k similar past states)
    # Window-Average (mean-only) is NOT a supported context: it removes the
    # temporal information SW is meant to expose. Legacy runs where
    # context="SW" carried mean semantics must be treated as legacy and
    # not mixed with new SW results.
    CONTEXTS = {"SO", "SW", "EM"}

    # Friendly version tag emitted in the ledger so old vs new SW runs are
    # never silently mixed during analysis.
    CONTEXT_VERSION = {
        "SO": "state_only",
        "SW": "ordered_window",
        "EM": "external_memory",
    }

    def __init__(self, thr_bps, thr_dur, policy: dict, strategy: str = "S1",
                 context: str = "SO", window_size: int = 3,
                 memory_k: int = 3, memory_store=None):
        if strategy not in self.STRATEGIES:
            raise ValueError(f"Unknown strategy {strategy}. Use: {self.STRATEGIES}")
        if context not in self.CONTEXTS:
            raise ValueError(f"Unknown context {context}. Use: {self.CONTEXTS}")
        self.strategy = strategy
        self.context = context
        self.window_size = window_size
        self.memory_k = memory_k
        self.memory_store = memory_store
        self.thr_mbps = int(thr_bps/1e6)
        self.thr_dur = int(thr_dur)
        rules = policy.get("rules", [])
        pol_text = ("Goal: " + policy.get("goal","") + "\n" +
                    "\n".join(f"- {r}" for r in rules))

        if strategy == "S1":
            schema = self.S1_SCHEMA
            if context == "SW":
                # SW uses the SAME templates as SO (Sec. 63)
                self._cycle_tpl = self.S1_CYCLE
                self._system_tpl = self.S1_SYSTEM
            elif context == "EM":
                self._cycle_tpl = self.EM_S1_CYCLE
                self._system_tpl = self.EM_S1_SYSTEM
            else:
                self._cycle_tpl = self.S1_CYCLE
                self._system_tpl = self.S1_SYSTEM
        else:  # S2
            schema = self.S2_SCHEMA.format(thr_mbps=self.thr_mbps, thr_dur=self.thr_dur)
            if context == "SW":
                self._cycle_tpl = self.S2_CYCLE
                self._system_tpl = self.S2_SYSTEM
            elif context == "EM":
                self._cycle_tpl = self.EM_S2_CYCLE
                self._system_tpl = self.EM_S2_SYSTEM
            else:
                self._cycle_tpl = self.S2_CYCLE
                self._system_tpl = self.S2_SYSTEM

        # Per-context cycle builder
        if context == "SW":
            self._build_cycle_fn = self._build_cycle_sw
        elif context == "EM":
            self._build_cycle_fn = self._build_cycle_em
        else:
            self._build_cycle_fn = self._build_cycle_so

        # Per-cycle retrieval log (populated only by EM); kept here so the
        # Controller can read it after build_cycle() without conditional code.
        self.last_retrievals: Dict[int, List[dict]] = {}

        self.initial_prompt = self.INITIAL_POLICY.format(
            thr_mbps=self.thr_mbps, thr_dur=self.thr_dur,
            policy_text=pol_text, output_schema=schema)

        if context == "SW":
            # No SW-specific wording: the policy statement is identical for
            # SO, SW_N3 and SW_N5. Only the observation count differs.
            pass
        elif context == "EM":
            self.initial_prompt += (
                "\n\n=== EXTERNAL-MEMORY MODE ===\n"
                "Each cycle you receive: current telemetry + retrieved_memory "
                "(top-k previous similar states with their previous_action).\n"
                "Use the current telemetry as the primary evidence.\n"
                "Use retrieved_memory ONLY to compare the current state with "
                "previous similar states.\n"
                "Do not repeat a previous_action unless the current telemetry "
                "also satisfies the policy conditions.\n"
                "Do not mark a flow only because it was marked in the past.\n"
            )

        # Build system cycle prompt (no extra SW append needed — SW templates are self-contained)
        self.system_cycle = self._system_tpl.format(
            thr_mbps=self.thr_mbps, thr_dur=self.thr_dur)

    def build_initial(self) -> str:
        return self.initial_prompt

    def build_cycle(self, flows: Dict[int,FlowState]) -> str:
        return self._build_cycle_fn(flows)

    def _build_cycle_so(self, flows: Dict[int,FlowState]) -> str:
        """State-Only: exactly one observation per flow."""
        return self._build_from_context(flows, "SO")

    def _build_cycle_sw(self, flows: Dict[int,FlowState]) -> str:
        """Sliding-Window: last N observations per flow, oldest first.

        Identical policy and identical fields to SO. The ONLY difference is
        how many observations are exposed. No pre-computed policy booleans
        are sent: supplying the controller's own answer turned the task into
        "copy this boolean" instead of "infer the policy from telemetry".
        """
        label = "SW_N5" if int(self.window_size) >= 5 else "SW_N3"
        return self._build_from_context(flows, label)

    def _build_from_context(self, flows: Dict[int,FlowState], label: str) -> str:
        ctx = noms_context.build_context(flows, label)
        noms_context.assert_no_leakage(ctx, f"generative {label} telemetry")
        tel = json.dumps(ctx, separators=(",", ":"))
        return self._cycle_tpl.format(
            thr_mbps=self.thr_mbps, thr_dur=self.thr_dur, telemetry=tel)

    def _build_cycle_em(self, flows: Dict[int,FlowState]) -> str:
        """External-Memory: current snapshot + top-k similar previous states.
        Memory is queried from self.memory_store. The memory must contain only
        states whose timestamp < now (caller responsibility). Retrieved entries
        carry previous_action for comparison-only reasoning. phase_label and
        ground_truth NEVER enter the prompt."""
        now = time.time()
        # Per-flow retrieval log (full entries, including phase_label) — for
        # the controller to write to the ledger. Reset every cycle.
        self.last_retrievals: Dict[int, List[dict]] = {}
        flist = []
        for fid, fs in flows.items():
            c = fs.curr
            if not c: continue
            cur = {"flow_id": fid,
                   "mbps": round(c.throughput_bps/1e6, 2),
                   "avg_mbps": round(fs.avg_throughput/1e6, 2),
                   "dur_s": round(fs.duration, 1),
                   "obs": len(fs.observations)}
            # Build feature vector for similarity query
            qvec = [cur["mbps"], cur["avg_mbps"], cur["dur_s"], cur["obs"]]
            retrieved_full: List[dict] = []
            retrieved_prompt: List[dict] = []
            if self.memory_store is not None:
                hits = self.memory_store.query(fid, qvec, k=self.memory_k,
                                                now=now)
                for h in hits:
                    retrieved_full.append(h)
                    # Strip phase/ground_truth: prompt-safe payload only
                    retrieved_prompt.append({
                        "age_s": round(now - h["timestamp"], 1),
                        "mbps": h["mbps"],
                        "avg_mbps": h["avg_mbps"],
                        "dur_s": h["dur_s"],
                        "obs": h["obs"],
                        "previous_action": h.get("previous_action", "allow"),
                    })
            self.last_retrievals[fid] = retrieved_full
            flist.append({"current": cur,
                          "retrieved_memory": retrieved_prompt,
                          "thr_mbps": self.thr_mbps,
                          "thr_dur_s": self.thr_dur})
        flist.sort(key=lambda x: x["current"]["mbps"], reverse=True)
        tel = json.dumps(flist[:10], separators=(",",":"))
        return self._cycle_tpl.format(
            thr_mbps=self.thr_mbps, thr_dur=self.thr_dur, telemetry=tel)

# ===================================================================
# Ollama Client
# ===================================================================
class OllamaClient:
    def __init__(self, url, model, num_predict=128, num_ctx=1024, seed=42, timeout=90):
        self.url = url.rstrip("/"); self.model = model
        self.num_predict = num_predict; self.num_ctx = num_ctx
        self.seed = seed; self.timeout = timeout
        self.think = think_setting(model)
        self.last_native = {}
        # Sec. 1: the ACTUAL HTTP payload and the COMPLETE response, so the
        # raw files and their hashes describe what really went over the wire
        # rather than a reconstruction that happens to look equivalent.
        self.last_request_raw = b""
        self.last_request_obj = None
        self.last_response_raw = b""
        self.last_response_obj = None
        self.last_content = ""
        self.last_http_status = None
        self.last_error_body = ""
        self.last_transport_error = ""

    def health(self):
        try:
            r = requests.get(f"{self.url}/api/tags", timeout=5)
            for m in r.json().get("models",[]):
                if m["name"].startswith(self.model):
                    logger.info("Ollama OK: %s", m["name"]); return True
            logger.warning("Model %s not found", self.model); return False
        except: logger.error("Ollama unreachable"); return False

    def query(self, system: str, user: str) -> Tuple[str,float]:
        payload = {"model":self.model, "stream":False, "format":"json",
                   "keep_alive":"10m",
                   "messages":[{"role":"system","content":system},
                               {"role":"user","content":user}],
                   "options":{"temperature":0.0,"num_predict":self.num_predict,
                              "num_ctx":self.num_ctx,"seed":self.seed}}
        if self.think is not None:
            payload["think"] = self.think
        # Serialize the exact body about to be POSTed. No sort_keys: field
        # order is preserved so the file matches the request byte for byte.
        self.last_request_obj = payload
        self.last_request_raw = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.last_response_raw = b""
        self.last_response_obj = None
        self.last_content = ""
        self.last_http_status = None
        self.last_error_body = ""
        self.last_transport_error = ""
        t0 = time.time()
        try:
            # Send the exact bytes we hashed. `json=payload` would let
            # requests re-serialize with its own separators, so the body on
            # the wire would differ from last_request_raw and the hash would
            # again describe something that was never sent.
            r = requests.post(f"{self.url}/api/chat",
                              data=self.last_request_raw,
                              headers={"Content-Type": "application/json"},
                              timeout=self.timeout)
            # Read status_code explicitly. The requests helper that raises on
            # a 4xx/5xx turned every such response into an exception, so
            # last_http_status stayed
            # None and the error looked identical to a connection failure:
            # an HTTP 500 from a model that broke the JSON grammar was then
            # classified as infrastructure and stopped the whole campaign.
            self.last_http_status = r.status_code
            ms = (time.time()-t0)*1000
            if r.status_code >= 400:
                # Provenance first: status, bytes and body are preserved
                # before any decision about what the status means.
                self.last_response_raw = r.content
                try:
                    self.last_error_body = r.text[:2000]
                except Exception:                            # noqa: BLE001
                    self.last_error_body = ""
                self.last_native = {}
                logger.error("Ollama HTTP %s: %s", r.status_code,
                             self.last_error_body[:300])
                return "", ms
            # Keep the response bytes as received, not a re-serialization.
            self.last_response_raw = r.content
            j = r.json()
            # Ollama's own timings, in ns. Discarding them made it impossible
            # to tell whether a slow cycle is prompt evaluation, generation or
            # a model reload. Keep them: they cannot be recovered later.
            self.last_native = {k: j.get(k) for k in (
                "total_duration", "load_duration", "prompt_eval_count",
                "prompt_eval_duration", "eval_count", "eval_duration")}
            self.last_native["model_reported"] = j.get("model")
            # done_reason == "length" means the generation hit num_predict and
            # the JSON was cut mid-object. Without this, a truncated response
            # is indistinguishable from a model that emits bad JSON.
            self.last_native["done_reason"] = j.get("done_reason")
            self.last_response_obj = j
            self.last_content = j.get("message", {}).get("content", "")
            return self.last_content, ms
        except Exception as e:
            ms = (time.time()-t0)*1000
            logger.error("LLM err: %s", e)
            self.last_native = {}
            self.last_transport_error = type(e).__name__
            return "", ms

# ===================================================================
# Validator & Parser
# ===================================================================
class Validator:
    VALID = {"allow","mark"}
    def __init__(self, forbid_drop=True, strategy="S1", context="SO"):
        self.forbid_drop = forbid_drop
        self.strategy = strategy
        self.context = context
    def validate(self, d: dict) -> Tuple[bool, List[str]]:
        errs = []
        a = d.get("action","")
        if a.lower() not in self.VALID: errs.append("invalid_action")
        if "flow_id" not in d: errs.append("missing_flow_id")
        if self.forbid_drop and a.lower()=="drop": errs.append("drop_forbidden")
        # Confidence: required for SO, optional for SW/EM
        if self.context == "SO":
            c = d.get("confidence")
            if c is None: errs.append("missing_confidence")
            elif not (0<=float(c)<=1): errs.append("confidence_range")
            if not d.get("justification"): errs.append("missing_justification")
        # S2/SW/EM consistency: both_met must agree with action (when present)
        if self.strategy == "S2" or self.context in ("SW", "EM"):
            bm = d.get("both_met")
            if bm is not None:
                if bm is False and a.lower() == "mark":
                    errs.append("s2_consistency:both_met=false_but_action=mark")
                elif bm is True and a.lower() == "allow":
                    errs.append("s2_consistency:both_met=true_but_action=allow")
        return len(errs)==0, errs

class Parser:
    @staticmethod
    def parse(raw: str) -> Tuple[List[dict], str, Optional[str]]:
        if not raw.strip(): return [], "", "empty"
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```\w*\n?","",text); text = re.sub(r"\n?```$","",text)
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m: text = m.group(0)
        try: data = json.loads(text)
        except json.JSONDecodeError as e: return [], "", f"json:{e}"
        if "decisions" not in data:
            return [], data.get("summary",""), "no_decisions_key"
        return data.get("decisions",[]), data.get("summary",""), None

# ===================================================================
# Enforcer
# ===================================================================
class Enforcer:
    TABLE = "MyIngress.dscp_marking"

    def __init__(self, port=9090):
        self.port = port
        # match key -> entry handle returned by table_add. The bmv2 README
        # documents removal as `table_delete <table> <handle>`; table_delete_match
        # is not in the documented command set, so we never rely on it alone.
        self.handles = {}
    def clear(self):
        ok = self._cli("table_clear MyIngress.dscp_marking")
        if ok: logger.info("Cleared dscp_marking")
        return ok

    def table_is_empty(self):
        """Readback: the DSCP table must hold zero entries after clear."""
        self.handles.clear()
        return self.num_entries() == 0
    def mark(self, si, di, sp, dp, tos=DSCP_TOS):
        cmd = (f"table_add {self.TABLE} MyIngress.set_dscp "
               f"{si} {di} {sp} {dp} => {tos}")
        out = self._cli_output(cmd)
        ok = out is not None and "Error" not in out
        if ok:
            h = self._parse_handle(out)
            if h is not None:
                self.handles[(si, di, sp, dp)] = h
            else:
                logger.warning("table_add gave no handle; unmark will have to "
                               "fall back to table_delete_match")
            logger.info("CLI: %s (handle=%s)", cmd, h)
        else:
            logger.warning("CLI err: %s", (out or "").strip())
        return ok, cmd

    @staticmethod
    def _parse_handle(out):
        """bmv2 prints 'Entry has been added with handle N'."""
        m = re.search(r"handle\s+(\d+)", out or "")
        return int(m.group(1)) if m else None
    def unmark(self, si, di, sp, dp):
        """Remove a DSCP rule using the handle captured at install time.

        mark -> allow is the reversion path exercised by F_alternating. It must
        use the documented command; falling back to table_delete_match is only
        a last resort when no handle was captured.
        """
        key = (si, di, sp, dp)
        h = self.handles.get(key)
        if h is not None:
            cmd = f"table_delete {self.TABLE} {h}"
            ok = self._cli(cmd)
            if ok:
                self.handles.pop(key, None)
            return ok, cmd
        cmd = f"table_delete_match {self.TABLE} {si} {di} {sp} {dp}"
        logger.warning("no stored handle for %s; trying undocumented "
                       "table_delete_match", key)
        return self._cli(cmd), cmd

    @staticmethod
    def _cli_answer_int(out):
        """Last integer the CLI printed on a RuntimeCmd line.

        simple_switch_CLI answers like:
            Obtaining JSON from switch...
            Done
            Control utility for runtime P4 table manipulation
            RuntimeCmd: 0
            RuntimeCmd:
        Taking the FIRST numeric token anywhere is fragile, because the banner
        can carry numbers (a port, for instance). The answer is the last
        integer on a RuntimeCmd line.
        """
        if out is None:
            return None
        best = None
        for line in out.splitlines():
            m = re.findall(r"(-?\d+)\s*$", line.strip())
            if m and ("RuntimeCmd" in line or line.strip().isdigit()
                      or "=" in line):
                best = int(m[-1])
        return best

    def num_entries(self):
        return self._cli_answer_int(
            self._cli_output(f"table_num_entries {self.TABLE}"))
    # The six persistent telemetry registers declared in main_static_llm.p4.
    # Without resetting these, run N+1 inherits flow_first_seen, byte/packet
    # counters, the global window id and per-flow export history from run N.
    # name -> declared size in main_static_llm.p4. The two global registers
    # have size 1, so probing index 1 would be OUT OF BOUNDS and would make the
    # readback fail for a reset that actually worked.
    P4_REGISTERS = {
        "pres_byte_cnt_reg": 65536,
        "packets_cnt_reg": 65536,
        "global_window_start_reg": 1,
        "global_window_id_reg": 1,
        "flow_last_export_reg": 65536,
        "flow_first_seen_reg": 65536,
    }

    def reset_registers(self, probe_indices=(0, 1, 1024)):
        """Reset every telemetry register and READ BACK to prove it worked.

        Returns (ok, detail). The caller must abort the run when ok is False:
        a warning is not enough, because residual state silently corrupts
        avg_mbps and dur_s of the next run.
        """
        detail = {"reset_ok": {}, "readback": {}, "registers_reset_count": 0}
        all_ok = True
        for reg in self.P4_REGISTERS:
            ok = self._cli(f"register_reset {reg}")
            detail["reset_ok"][reg] = ok
            if ok:
                detail["registers_reset_count"] += 1
            else:
                all_ok = False
        # readback verification
        for reg, size in self.P4_REGISTERS.items():
            # register_reset zeroes the whole array; probing a few in-range
            # indices is enough evidence without reading 65536 entries.
            probes = [i for i in probe_indices if i < size] or [0]
            vals = []
            for idx in probes:
                out = self._cli_output(f"register_read {reg} {idx}")
                parsed = self._cli_answer_int(out)
                vals.append({"index": idx, "parsed": parsed,
                             "raw": (out or "").strip()[-200:]})
                # Log the actual readback. Deciding to abort a run without
                # showing what the switch answered leaves the operator with
                # no way to tell a dirty register from an unparsed answer.
                if out is None:
                    logger.error("readback %s[%d]: CLI gave no output", reg, idx)
                    all_ok = False
                elif parsed is None:
                    logger.error("readback %s[%d]: could not parse an integer "
                                 "from CLI output: %r", reg, idx,
                                 (out or "").strip()[-200:])
                    all_ok = False
                elif parsed != 0:
                    logger.error("readback %s[%d] = %s (expected 0): "
                                 "register not cleared", reg, idx, parsed)
                    all_ok = False
                else:
                    logger.debug("readback %s[%d] = 0", reg, idx)
            detail["readback"][reg] = vals
        return all_ok, detail

    @classmethod
    def _reads_zero(cls, out) -> bool:
        """register_read prints e.g. 'RuntimeCmd: reg[0]= 0'. Only zero passes."""
        v = cls._cli_answer_int(out)
        return v == 0

    def _cli_output(self, cmd):
        full = f'echo "{cmd}" | simple_switch_CLI --thrift-port {self.port}'
        try:
            # 30s, not 10s: resetting a 65536-entry register and reading
            # it back can take noticeably longer than a table operation, and
            # a timeout here is indistinguishable from a dirty register.
            r = subprocess.run(full, shell=True, capture_output=True,
                               text=True, timeout=30)
            if r.returncode != 0:
                logger.warning("CLI read failed (rc=%s): %s", r.returncode,
                               (r.stdout or "").strip()[-200:])
                return None
            return r.stdout
        except Exception as e:                       # noqa: BLE001
            logger.error("CLI read: %s", e)
            return None

    def _cli(self, cmd):
        full = f'echo "{cmd}" | simple_switch_CLI --thrift-port {self.port}'
        try:
            r = subprocess.run(full, shell=True, capture_output=True, text=True, timeout=5)
            if r.returncode==0 and "Error" not in r.stdout:
                logger.info("CLI: %s", cmd); return True
            logger.warning("CLI err: %s", r.stdout.strip()); return False
        except Exception as e: logger.error("CLI: %s", e); return False

# ===================================================================
# Ledger
# ===================================================================
class Ledger:
    def __init__(self, path):
        self.path = path; self._f = open(path, "a", buffering=1)
    def write(self, r): self._f.write(json.dumps(r, default=str)+"\n")
    def close(self): self._f.close()

# ===================================================================
# Summarizer
# ===================================================================
class Summarizer:
    @staticmethod
    def pct(v, p):
        if not v: return 0.0
        s=sorted(v); k=(len(s)-1)*p/100; f=int(k); c=min(f+1,len(s)-1)
        return s[f]+(k-f)*(s[c]-s[f])

    @staticmethod
    def trimmed_stats(values: List[float]) -> dict:
        n = len(values)
        if n <= 2:
            return {"trimmed_mean":0,"trimmed_median":0,"original_min":0,
                    "original_max":0,"trimmed_count":0,
                    "discarded_min_idx":None,"discarded_max_idx":None}
        s = sorted(values)
        trimmed = s[1:-1]
        return {
            "trimmed_mean": round(sum(trimmed)/len(trimmed),1),
            "trimmed_median": round(Summarizer.pct(trimmed,50),1),
            "original_min": round(s[0],1),
            "original_max": round(s[-1],1),
            "trimmed_count": len(trimmed),
            "discarded_min_idx": values.index(s[0]),
            "discarded_max_idx": values.index(s[-1]),
        }

    @staticmethod
    def generate(ledger_path, flows, out_dir, meta, init_lat, cycle_lats, arrivals):
        recs = []
        if os.path.exists(ledger_path):
            with open(ledger_path) as f:
                for ln in f:
                    if ln.strip(): recs.append(json.loads(ln))
        op = [r for r in recs if r.get("phase_type")=="operational"]
        wgt = [r for r in op if r.get("ground_truth_action") is not None]
        ng = len(wgt) or 1
        co = sum(1 for r in op if r.get("error_type")=="correct")
        fp = sum(1 for r in op if r.get("error_type")=="fp_mark")
        fn = sum(1 for r in op if r.get("error_type")=="fn")
        vo = sum(1 for r in op if r.get("validation_passed"))
        iv = sum(1 for r in op if not r.get("validation_passed"))
        ea = sum(1 for r in op if r.get("enforcement_attempted"))
        es = sum(1 for r in op if r.get("enforcement_attempted") and r.get("enforcement_result"))

        s = {**meta,
            "init_policy_latency_ms": round(init_lat,1),
            "operational_cycles": len(set(r.get("cycle_id") for r in op)),
            "total_flows": len(flows),
            "valid_outputs": vo, "invalid_outputs": iv,
            "correct": co, "correct_rate": round(co/ng,4) if wgt else None,
            "fp_mark": fp, "fp_rate": round(fp/ng,4) if wgt else None,
            "fn": fn, "fn_rate": round(fn/ng,4) if wgt else None,
            "enforcement_attempted": ea, "enforcement_success": es,
            "enforcement_rate": round(es/max(ea,1),4),
            "rules_installed": sum(1 for f in flows.values() if f.rule_installed),
            "cycle_latency": Summarizer.trimmed_stats(cycle_lats),
        }
        with open(os.path.join(out_dir,"run_summary.json"),"w") as f:
            json.dump(s,f,indent=2)
        # per-flow
        fr = []
        for fid,fs in flows.items():
            fr.append({"flow_id":fid,
                "five_tuple":list(fs.five_tuple) if fs.five_tuple else None,
                "duration_s":round(fs.duration,2),
                "avg_mbps":round(fs.avg_throughput/1e6,3),
                "total_bytes":fs.total_bytes, "obs":len(fs.observations),
                "final_action":fs.llm_action, "rule_installed":fs.rule_installed,
                "action_changes":fs.action_changes,
                "time_first_mark_s":round(fs.time_first_mark-fs.first_seen,2) if fs.time_first_mark else None,
                "time_first_correct_s":round(fs.time_first_correct-fs.first_seen,2) if fs.time_first_correct else None,
                "action_history":fs.action_history})
        with open(os.path.join(out_dir,"flow_summary.json"),"w") as f:
            json.dump(fr,f,indent=2)
        # telemetry arrivals log
        arr_log = [{"window":a.window_id, "flow_id":a.flow_id,
                     "wall_time":round(a.wall_time,4),
                     "dur_s":a.flow_duration_s,
                     "mbps":round(a.throughput_bps/1e6,3)}
                    for a in arrivals]
        with open(os.path.join(out_dir,"telemetry_arrivals.json"),"w") as f:
            json.dump(arr_log,f,indent=2)
        # csv
        with open(os.path.join(out_dir,"metrics_summary.csv"),"w",newline="") as f:
            w=csv.writer(f); w.writerow(["metric","value"])
            for k,v in s.items():
                if isinstance(v,dict):
                    for k2,v2 in v.items(): w.writerow([f"{k}.{k2}",v2])
                else: w.writerow([k,v])
        logger.info("Summaries -> %s/", out_dir)

# ===================================================================
# Main Controller
# ===================================================================
class Controller:
    def __init__(self, args):
        self.args = args
        self.state_reset_attempted = False
        self.state_reset_ok = False
        self.reset_detail = {}
        self.run_valid = True
        self.run_invalid_reason = ""
        self.run_id = args.run_id or str(uuid.uuid4())[:8]
        self.scenario_id = args.scenario_id or "default"
        self.model_id = args.model
        global ELEPHANT_BPS, ELEPHANT_DUR, SWITCH_ID, TEL_WINDOW_S
        ELEPHANT_BPS = args.elephant_bps; ELEPHANT_DUR = args.elephant_duration
        SWITCH_ID = args.switch_id; TEL_WINDOW_S = args.tel_window
        self.out = args.output_dir or f"results/{self.run_id}"
        os.makedirs(self.out, exist_ok=True)
        # Raw per-cycle request/response. The data is synthetic, so storing
        # the payloads is the default: they cannot be reconstructed later and
        # they are what makes a reported number auditable.
        self.raw_dir = os.path.join(self.out, "raw")
        os.makedirs(self.raw_dir, exist_ok=True)
        self.decisions_path = os.path.join(self.out, "decisions.jsonl")
        self._decisions_fh = open(self.decisions_path, "w")

        policy = {}
        if args.operator_policy_file and os.path.exists(args.operator_policy_file):
            with open(args.operator_policy_file) as f: policy = json.load(f)
            shutil.copy2(args.operator_policy_file, os.path.join(self.out, "_policy.json"))
            logger.info("Policy: %s", policy.get("policy_name",""))

        self.collector = Collector(args.iface, args.aggr_window)
        self.strategy = args.strategy
        self.context = getattr(args, 'context', 'SO')
        self.window_size = getattr(args, 'window_size', 3)
        self.memory_k = getattr(args, 'memory_k', 3)
        self.memory_max_size = getattr(args, 'memory_max_size', 1000)
        # Memory store is allocated only for EM, but kept on self for finalize logs
        self.memory_store = (MemoryStore(max_size=self.memory_max_size)
                             if self.context == "EM" else None)
        self.prompts = PromptBuilder(ELEPHANT_BPS, ELEPHANT_DUR, policy,
                                     strategy=self.strategy,
                                     context=self.context,
                                     window_size=self.window_size,
                                     memory_k=self.memory_k,
                                     memory_store=self.memory_store)
        self.ollama = OllamaClient(args.ollama_url, args.model,
            args.num_predict, args.num_ctx, args.seed)
        # Backend chosen from the central registry (Sec. 11): no `if "tev" in
        # model_name` anywhere. Decision models go to /v1/systemone.
        try:
            self.model_spec = model_spec(args.model)
        except ValueError:
            self.model_spec = None
        self.serialization = "AF" if self.strategy == "S1" else "RF"
        if self.model_spec and self.model_spec.backend == "systemone":
            self.backend = noms_backends.SystemOneBackend(
                args.ollama_url, args.model,
                keep_alive=getattr(args, "keep_alive", "10m"))
            self.serialization = "NA"
            self.backend_api = self.backend.api
        else:
            self.backend = noms_backends.OllamaChatBackend(
                self.ollama, self.prompts, self.serialization)
            self.backend_api = self.backend.api
        self.validator = Validator(forbid_drop=True, strategy=self.strategy,
                                   context=self.context)
        self.parser = Parser()
        self.enforcer = Enforcer(args.switch_thrift)
        self.scenario = ScenarioMgr(
            args.scenario_phase_file, args.ground_truth_file,
            scenario_file=getattr(args, "scenario_file", None)
            or os.path.join(self.out, "scenario.json"),
            scenario_id=self.scenario_id)
        self.ledger = Ledger(os.path.join(self.out, "ledger.jsonl"))
        self.num_cycles = args.num_cycles
        self.stabilization = args.stabilization
        self.cycle = 0; self.start_time = 0.0
        self.init_latency_ms = 0.0
        self.cycle_latencies: List[float] = []
        self.cycle_records: List[dict] = []      # one entry per cycle (Sec. 48.3)
        self.enforcement_attempted = 0
        self.rules_installed = 0
        self.rules_removed = 0
        self.enforcement_errors = 0
        self.valid_outputs = 0        # usable allow/mark decisions produced
        self.truncated_cycles = 0     # responses cut off by num_predict
        # Connectivity failure IS structural: an unreachable endpoint is not
        # a model result. Distinguished from a model that answers badly.
        self.backend_unreachable = False
        self.warmup_done = False      # Sec. 6: System One warm-up performed
        self.timeout = args.timeout

        m = {k:str(v) for k,v in vars(args).items()}; m["run_id"]=self.run_id
        # Disambiguation tags so old vs new runs are never silently mixed.
        if self.context == "SW":
            m["strategy_label"] = f"SW_N{self.window_size}"
        elif self.context == "EM":
            m["strategy_label"] = f"EM_K{self.memory_k}"
        else:
            m["strategy_label"] = "SO"
        m["context_impl"] = self.context
        m["context_version"] = self.prompts.CONTEXT_VERSION.get(self.context, self.context)
        m["serialization"] = self.serialization   # "NA" for decision models
        m["think"] = str(self.ollama.think)       # "None" = not sent to Ollama
        with open(os.path.join(self.out,"manifest.json"),"w") as f:
            json.dump(m,f,indent=2)

    # --- Phase 1: Policy Initialization ---
    def phase1_init_policy(self):
        logger.info("="*60)
        logger.info("PHASE 1: Policy Initialization")
        # Complete, verified run isolation (Sec. 46). Controller state AND
        # dataplane state, with readback. Cost is outside cycle latency.
        table_ok = self.enforcer.clear() and self.enforcer.table_is_empty()
        self.collector.reset()
        reset_ok, reset_detail = self.enforcer.reset_registers()
        reset_detail["table_reset_ok"] = table_ok
        reset_ok = reset_ok and table_ok
        self.state_reset_attempted = True
        self.state_reset_ok = reset_ok
        self.reset_detail = reset_detail
        if not reset_ok:
            self.run_valid = False
            self.run_invalid_reason = "state_reset_failed"
            _bad = {r: v for r, v in reset_detail.get("readback", {}).items()
                    if any(p.get("parsed") != 0 for p in v)}
            logger.error("RUN ABORTED: dataplane reset not verified "
                         "(table_ok=%s, reset_cmds=%s)",
                         reset_detail.get("table_reset_ok"),
                         reset_detail["reset_ok"])
            logger.error("  failing readbacks: %s",
                         json.dumps(_bad, default=str)[:1200] or "(none)")
            raise SystemExit(3)
        logger.info("Run state reset verified: %d/%d registers zeroed",
                    reset_detail["registers_reset_count"],
                    len(Enforcer.P4_REGISTERS))
        self.collector.start()  # start sniffing but not processing

        initial_prompt = self.prompts.build_initial()
        logger.info("Initial policy prompt: %d chars", len(initial_prompt))
        with open(os.path.join(self.out, "initial_policy_prompt.txt"), "w") as f:
            f.write(initial_prompt)

        if not self.backend.needs_policy_ack:
            # Decision models carry the policy in every question's criteria.
            # Faking a chat acknowledgement would not be the same experiment.
            # Skip only the chat acknowledgement, NOT the stabilization
            # window: the external protocol must be identical for every
            # backend, otherwise Tev/Nimble would start traffic earlier.
            logger.info("Backend %s needs no policy acknowledgement; skipping "
                        "ack but keeping stabilization.", self.backend_api)
            self.init_latency_ms = 0.0
            # Sec. 6: one real, discarded inference so cold model loading does
            # not contaminate the first measured cycle. Nothing from it is
            # recorded anywhere.
            if hasattr(self.backend, "warmup"):
                _t = time.perf_counter_ns()
                _ok = self.backend.warmup()
                logger.info("System One warm-up %s in %.0fms (discarded)",
                            "ok" if _ok else "FAILED",
                            (time.perf_counter_ns() - _t) / 1e6)
                self.warmup_done = True
                if not _ok:
                    logger.error("Warm-up inference failed: the endpoint is "
                                 "not usable. Aborting before traffic.")
                    raise SystemExit(2)
            logger.info("Stabilization: %ss (no traffic yet)", self.stabilization)
            time.sleep(self.stabilization)
            logger.info("PHASE 1 complete.")
            return
        raw, ms = self.ollama.query(
            "You are receiving the operator policy for this experiment. "
            "Read and acknowledge it.", initial_prompt)
        self.init_latency_ms = ms
        _ack_status = self.ollama.last_http_status
        _ack_struct = (
            True if _ack_status is None
            else noms_backends.classify_http_status(_ack_status)[1])
        if not raw and _ack_struct:
            # No HTTP response at all (unreachable endpoint, connection
            # refused, timeout) or HTTP 404 for a missing model: that is
            # infrastructure failure, not a model result.
            logger.error("Policy acknowledgement returned nothing; aborting "
                         "before traffic. An unreachable endpoint or a missing "
                         "model is infrastructure failure, not a model result.")
            raise SystemExit(2)
        if not raw:
            # An HTTP response WAS received, so the endpoint works and the
            # model was reached: the acknowledgement itself failed. That is a
            # model-output failure of initialization, exactly like a 5xx
            # during a cycle, and it must not abort the run.
            logger.error("Policy acknowledgement failed with HTTP %s: "
                         "model-output failure of initialization, not "
                         "structural. Continuing to Phase 2.", _ack_status)
        else:
            logger.info("Policy acknowledged in %.0fms", ms)
            logger.info("LLM response: %s", raw[:200])

        self.ledger.write({
            "phase_type": "initialization",
            "run_id": self.run_id, "scenario_id": self.scenario_id,
            "model_id": self.model_id, "timestamp": time.time(),
            "prompt_text": initial_prompt, "llm_raw_response": raw,
            "init_latency_ms": round(ms,1),
            "init_http_status": _ack_status,
            "init_ack_failed": not raw,
            "init_structural_failure": bool(not raw and _ack_struct),
        })

        logger.info("Stabilization: %ds (no traffic yet)", self.stabilization)
        time.sleep(self.stabilization)
        logger.info("PHASE 1 complete.")

    # --- Phase 2: Event-Driven Operational ---
    def phase2_run(self):
        logger.info("="*60)
        logger.info("PHASE 2: Operational (event-driven, max %d cycles)", self.num_cycles)

        # Enable event processing in collector
        self.collector.set_ready()
        self.start_time = time.time()
        self.cycles_expired = 0

        # Signal that traffic can start
        marker = os.path.join(self.out, "_ready_for_traffic")
        with open(marker, "w") as f: f.write(str(time.time()))
        logger.info("Ready for traffic. Waiting for telemetry events...")

        deadline = self.start_time + self.timeout

        while self.cycle < self.num_cycles:
            remaining = deadline - time.time()
            if remaining <= 0:
                logger.info("Timeout reached."); break

            snap = self.collector.dequeue(timeout=min(remaining, 30))
            if snap:
                self.run_cycle(snap)

        logger.info("Phase 2 complete: %d cycles (%d expired).",
                     self.cycle, self.cycles_expired)

    def run_cycle(self, snap: WindowSnapshot):
        ct0 = time.time(); self.cycle += 1
        # Monotonic clock for the cycle phases (Sec. 48.1).
        t0_ns = time.perf_counter_ns()
        cycle_id = f"{self.run_id}__c{self.cycle:04d}"
        elapsed = ct0 - self.start_time
        phase = self.scenario.phase(elapsed)
        wid = snap.window_id
        self.collector.windows_processed += 1

        logger.info("-"*40)
        logger.info("Cycle %d/%d | phase=%s | elapsed=%.0fs | window=%d | "
                     "dropped=%d | snap_age=%.1fs",
                     self.cycle, self.num_cycles, phase, elapsed, wid,
                     self.collector.windows_dropped,
                     ct0 - snap.close_time)

        # Use the snapshot's frozen flow state, not the live state
        # Sec. 7: a decision opportunity exists ONLY when the flow produced a
        # NEW observation in this cycle's window. A flow that ended must not
        # have its last telemetry repeated, must not get a new decision, and
        # must not be re-sent in the prompt. The old tolerance of
        # TEL_WINDOW_S + 5 kept dead flows alive for an extra cycle and
        # manufactured decisions from stale data.
        reported_now = {a.flow_id for a in snap.arrivals}
        active = {fid: fs for fid, fs in snap.flows.items()
                  if fs.curr and fid in reported_now}
        _stale = [fid for fid in snap.flows
                  if fid not in reported_now and snap.flows[fid].curr]
        if _stale:
            logger.info("  %d flow(s) with no new report this cycle, excluded: "
                        "%s", len(_stale), _stale)

        logger.info("Active: %d", len(active))
        if not active:
            self.cycle_latencies.append(0); return

        for fs in sorted(active.values(), key=lambda f:f.avg_throughput, reverse=True)[:5]:
            logger.info("  flow=%d avg=%.2fMbps dur=%.1fs obs=%d pol=%s",
                        fs.flow_id, fs.avg_throughput/1e6, fs.duration,
                        len(fs.observations), fs.llm_action)

        # Log arrivals from snapshot window
        arrivals = snap.arrivals
        if arrivals:
            spread = (arrivals[-1].wall_time - arrivals[0].wall_time)*1000 if len(arrivals)>1 else 0
            logger.info("  Window %d: %d arrivals, spread=%.1fms",
                        wid, len(arrivals), spread)

        # ONE ContextBuilder for every strategy and every backend.
        if self.context == "SW":
            strategy_label_for_context = ("SW_N5" if int(self.window_size) >= 5
                                          else "SW_N3")
        else:
            strategy_label_for_context = "SO"
        cycle_context = noms_context.build_context(
            active, strategy_label_for_context)
        user_prompt = (self.prompts.build_cycle(active)
                       if self.backend.needs_policy_ack else "")
        self._val_ns = 0; self._enf_ns = 0
        t1_ns = time.perf_counter_ns()          # context/prompt ready
        t2_ns = time.perf_counter_ns()          # immediately before backend
        bres = self.backend.decide(cycle_context, metadata={"flows": active})
        t3_ns = time.perf_counter_ns()          # backend finished
        raw, llm_ms = bres.raw, bres.wall_ms
        self._backend_result = bres
        # Sec. 5: ONE place, before any early return, so a truncated response
        # is counted exactly once whether or not its JSON parsed, whether or
        # not a candidate action survived, and whether or not any decision
        # came back.
        cycle_truncated = bool(bres.backend_metrics.get("truncated_output"))
        if cycle_truncated:
            self.truncated_cycles += 1
            logger.error("Cycle %s: response TRUNCATED (done_reason=length). "
                         "The answer was cut; the model did not fail.",
                         cycle_id)

        if not raw or (bres.error and not bres.decisions):
            if bres.error:
                logger.info("  backend error: %s", bres.error)
                # Classification comes from the backend, which decided it
                # from the response body plus one health check. A model that
                # breaks structured output is an experimental result; only a
                # backend that is genuinely broken invalidates the run.
                if bres.structural_failure:
                    self.backend_unreachable = True
                    logger.error("INFRASTRUCTURE failure (%s): %s",
                                 bres.error_class, bres.error)
                else:
                    logger.info("  model output failure (%s), run stays "
                                "valid: %s", bres.error_class or
                                "model_output_failure", bres.error)
            self.cycle_latencies.append(llm_ms)
            # A failed cycle still happened and still consumed time. Omitting
            # it would make latency and n_cycles look better precisely when
            # the system is failing.
            _t5 = time.perf_counter_ns()
            self.cycle_records.append(self._base_cycle_record(
                cycle_id, wid, phase, active, bres,
                n_expected=len(cycle_context), n_valid=0,
                timings={"context_build_ms": (t1_ns - t0_ns) / 1e6,
                         "backend_wall_ms": (t3_ns - t2_ns) / 1e6,
                         "parse_validation_ms": 0.0, "enforcement_ms": 0.0,
                         "n_decisions": 0},
                cycle_total_ms=(_t5 - t0_ns) / 1e6))
            # Sec. 3: ONE decision row per expected flow, through the same
            # writer as the normal path. A failure that does not reach
            # decisions.jsonl vanishes from the canonical denominator.
            _trunc = cycle_truncated
            for _c in cycle_context:
                _fid = _c["flow_id"]
                _fs = active.get(_fid)
                if not _fs:
                    continue
                _cu = noms_context.current_observation(_c)
                _exp = reference_action(_cu["avg_mbps"], _cu["dur_s"])
                self._write_decision_row({
                    "run_id": self.run_id, "cycle_id": cycle_id,
                    "decision_id": f"{cycle_id}__f{_fid}",
                    "scenario": self.scenario_id, "phase": phase,
                    "traffic_regime": ("elephant" if _cu["mbps"] >= 8.0
                                       else "mice"),
                    # Sec. 7: the role must survive every failure path, or D
                    # and F analyses silently lose rows they must count.
                    "flow_role": self.scenario.flow_role(_fs.five_tuple),
                    "model": self.model_id,
                    "backend": getattr(self, "backend_api", None),
                    "strategy_label": strategy_label_for_context,
                    "serialization": self.serialization,
                    "flow_id": _fid,
                    "current_mbps": _cu["mbps"],
                    "current_avg_mbps": _cu["avg_mbps"],
                    "current_dur_s": _cu["dur_s"],
                    "context_observation_count": len(_c["observations"]),
                    "expected_action": _exp,
                    "candidate_action": None,
                    "candidate_action_correct": False,
                    "decision_valid": False,
                    "response_valid_json": bool(
                        bres.backend_metrics.get("valid_json", False)),
                    "response_schema_valid": False,
                    "decision_schema_valid": False,
                    "field_order_valid": None,
                    "missing_decision": True,
                    "truncated_output": _trunc,
                    "backend_error": bres.error or "empty_response",
                    "timely_decision": True,
                    "effective_correct": False,
                    "error_type": (
                        "truncated_output" if _trunc
                        else (bres.error_class or "model_output_failure")
                        if not bres.structural_failure
                        else "infrastructure_failure"),
                    "http_status": bres.http_status,
                    "error_class": bres.error_class or None,
                    "structural_failure": bres.structural_failure,
                    "fp_mark": False, "fn": False,
                    "policy_version": POLICY_VERSION,
                    "ground_truth_source": "observed_telemetry",
                })
            self._dump_raw(cycle_id, bres)
            # NOTE: no _log_empty() here. The per-flow rows above already
            # represent every lost decision opportunity, and the failure is in
            # cycles.jsonl. A synthetic flow_id=None row would be counted by
            # compute_sw_metrics as a third decision and inflate n_decisions.
            return

        if bres.error and "exceeds" in bres.error and "context" in bres.error:
            # Never truncate, never shrink the payload, never proceed.
            self.run_valid = False
            self.run_invalid_reason = bres.error
            logger.error("RUN ABORTED: %s", bres.error)
            raise SystemExit(4)
        decisions = list(bres.decisions)
        summary = ""
        parse_err = bres.error
        # A flow the model failed to answer is still a decision opportunity.
        # It must stay in the denominator as "unclassified", never be dropped
        # (which would inflate accuracy) and never be invented as FP/FN.
        answered = {d.get("flow_id") for d in decisions}
        for _c in cycle_context:
            if _c["flow_id"] not in answered:
                decisions.append({"flow_id": _c["flow_id"], "action": None,
                                  "justification": "", "missing_decision": True})

        # Staleness check: how old is this decision relative to the snapshot?
        decision_time = time.time()
        decision_age = decision_time - snap.close_time
        stale = decision_age > TEL_WINDOW_S
        if stale:
            self.cycles_expired += 1
            logger.info("  STALE: decision_age=%.1fs > tel_window=%.1fs — "
                        "enforcement suppressed (cycle_expired=%d)",
                        decision_age, TEL_WINDOW_S, self.cycles_expired)

        for dec in decisions:
            vt0 = time.time()
            # Strict validation (noms.parsing) is what the tests exercise and
            # what the campaign now actually runs.
            _v0 = time.perf_counter_ns()
            # Sec. 14: a schema problem affecting flow B must not invalidate a
            # perfectly good decision for flow A. Response-level verdicts are
            # recorded separately from the per-decision verdict, and only the
            # per-decision one gates enforcement and effective correctness.
            _resp_errs = list(self._backend_result.backend_metrics.get(
                "schema_errors", []) or [])
            response_valid_json = bool(
                self._backend_result.backend_metrics.get("valid_json", True))
            response_schema_valid = bool(
                self._backend_result.backend_metrics.get("schema_valid",
                                                         not _resp_errs))
            _fid_tag = f"[{dec.get('flow_id')}]"
            verrs = [e for e in _resp_errs
                     if _fid_tag in e or "decision[" not in e]
            _act = str(dec.get("action") or "").lower()
            # This decision's own schema: the fields it needs, with usable
            # values. Independent of whether a sibling decision was broken.
            # Sec. 5: validity is LOCAL to this decision, produced by the
            # parser. No string-matching a global error list back to a flow.
            if self.serialization == "NA":
                decision_schema_valid = bool(
                    _act in ("allow", "mark")
                    and isinstance(dec.get("flow_id"), int)
                    and not dec.get("missing_decision"))
                decision_validation_errors = (
                    [] if decision_schema_valid else ["systemone_choice_invalid"])
            else:
                decision_schema_valid, decision_validation_errors = (
                    noms_parsing.validate_decision(dec, self.serialization))
            verrs = list(decision_validation_errors)
            # Sec. 15: field order is an experimental factor, recorded on its
            # own and never folded into action correctness.
            field_order_valid = None
            if self.serialization in ("AF", "RF"):
                _exp = (["flow_id", "action", "confidence", "justification"]
                        if self.serialization == "AF" else
                        ["flow_id", "check_mbps", "check_dur", "both_met",
                         "action", "confidence", "justification"])
                _got = [k for k in dec.keys() if k in _exp]
                field_order_valid = (_got == _exp)
            valid = decision_schema_valid and response_valid_json
            if valid and self.serialization == "RF" and "both_met" in dec:
                if not noms_parsing.rf_internally_consistent(dec):
                    valid = False
                    verrs.append("rf_internal_contradiction")
            self._val_ns += time.perf_counter_ns() - _v0

            vms = (time.time()-vt0)*1000
            fid = dec.get("flow_id")
            # may be None for a materialised missing decision
            action = str(dec.get("action") or "").lower()
            conf = dec.get("confidence", dec.get("systemone_confidence", 0))
            just = dec.get("justification", "")
            # System One per-DECISION fields. Call-level metadata (tokens,
            # HTTP status, schema validity) belongs to the cycle, not here,
            # and lives in cycles.jsonl so it is not duplicated per flow.
            so_fields = {
                "systemone_choice": dec.get("systemone_choice"),
                "p_allow": dec.get("p_allow"),
                "p_mark": dec.get("p_mark"),
                "systemone_confidence": dec.get("systemone_confidence"),
            } if self.serialization == "NA" else {}
            fs = active.get(fid)
            if not fs or not fs.five_tuple: continue

            # Ground truth: canonical policy on the OBSERVED telemetry exactly
            # as presented to the model. ScenarioMgr phases are analysis
            # metadata and are never the oracle (Sec. 44).
            _fctx = noms_context.build_flow_context(
                fid, fs.observations, strategy_label_for_context)
            _cur = noms_context.current_observation(_fctx)
            expected_action = reference_action(_cur["avg_mbps"], _cur["dur_s"])
            gt = expected_action

            if valid and action in ("allow", "mark"):
                self.valid_outputs += 1
            # Sec. 5F: diagnostic label only. NEVER the oracle.
            traffic_regime = ("elephant" if _cur["mbps"] >= 8.0 else "mice")
            # Sec. 6: which role this five-tuple plays in the scenario, so a
            # burst_* metric cannot silently include the background flow.
            flow_role = self.scenario.flow_role(fs.five_tuple)
            etype, candidate_correct, isc = classify_decision(
                action, expected_action, valid,
                missing=bool(dec.get("missing_decision")))

            pol_before = fs.llm_action; rule_before = fs.rule_installed

            ea=False; er=False; ecmd=""; ems=0.0
            _e0 = time.perf_counter_ns()
            # Only enforce if decision is fresh
            if stale:
                # Record the decision but do NOT enforce
                pass
            elif valid and action=="mark" and not fs.rule_installed:
                et0=time.time(); ea=True
                si,sp,di,dp,_ = fs.five_tuple
                er,ecmd = self.enforcer.mark(si,di,sp,dp)
                self.enforcement_attempted += 1
                if er: self.rules_installed += 1
                else:  self.enforcement_errors += 1
                ems=(time.time()-et0)*1000
                if er:
                    fs.rule_installed=True; fs.llm_action="mark"
                    # Propagate to live state
                    self._propagate_action(fid, "mark", True)
                logger.info("[MARK] flow=%d (%.2fMbps, %.1fs) — %s",
                            fid, fs.avg_throughput/1e6, fs.duration, just)
            elif valid and action=="allow" and fs.rule_installed:
                et0=time.time(); ea=True
                si,sp,di,dp,_ = fs.five_tuple
                er,ecmd = self.enforcer.unmark(si,di,sp,dp)
                self.enforcement_attempted += 1
                if er: self.rules_removed += 1
                else:  self.enforcement_errors += 1
                ems=(time.time()-et0)*1000
                if er:
                    fs.rule_installed=False; fs.llm_action="allow"
                    self._propagate_action(fid, "allow", False)
                logger.info("[UNMARK] flow=%d (%.2fMbps, %.1fs) — %s",
                            fid, fs.avg_throughput/1e6, fs.duration, just)
            elif valid and action=="allow":
                fs.llm_action = action
                self._propagate_action(fid, "allow", None)

            self._enf_ns += time.perf_counter_ns() - _e0
            fs.record_action(action, isc, time.time())
            tcms = (time.time()-ct0)*1000

            # ── Compute window of last N observations (used by SW logs
            # and CSV instrumentation). For SO/EM this is informational.
            recent_obs = fs.observations[-self.window_size:] if self.window_size else []
            mbps_window = [round(o.throughput_bps/1e6, 3) for o in recent_obs]
            window_avg = round(sum(mbps_window)/len(mbps_window), 3) if mbps_window else None

            # Values as presented to the model, kept for the ledger.
            cur_mbps_val = _cur["mbps"]
            cur_avg_val  = _cur["avg_mbps"]
            dur_val      = _cur["dur_s"]
            thr_m_val    = ELEPHANT_BPS / 1e6      # no int() truncation
            thr_d_val    = float(ELEPHANT_DUR)

            # ── Strategy / context labels emitted in the ledger so old vs
            # new SW are never silently mixed during analysis.
            ctx = self.context
            if ctx == "SW":
                strategy_label = f"SW_N{self.window_size}"
            elif ctx == "EM":
                strategy_label = f"EM_K{self.memory_k}"
            else:
                strategy_label = "SO"
            context_version = self.prompts.CONTEXT_VERSION.get(ctx, ctx)
            serialization = self.serialization    # "NA" for decision models

            # ── Policy consistency vs the canonical oracle, for every
            # context. Recorded, never used to overwrite the decision.
            policy_consistent: Optional[bool] = None
            error_subtype: str = ""
            if action in ("allow", "mark"):
                policy_consistent = (action == expected_action)
                if not policy_consistent:
                    error_subtype = ("policy_inconsistent_mark"
                                     if action == "mark"
                                     else "policy_inconsistent_allow")

            # ── EM-specific instrumentation ───────────────────────────
            em_log = None
            if ctx == "EM":
                hits = self.prompts.last_retrievals.get(fid, [])
                em_log = {
                    "retrieved_memory_count": len(hits),
                    "retrieved_state_ids": [h["state_id"] for h in hits],
                    "retrieved_state_ages_s": [round(time.time()-h["timestamp"],2) for h in hits],
                    "retrieved_distances": [h.get("_distance") for h in hits],
                    "retrieved_previous_actions": [h.get("previous_action") for h in hits],
                    "retrieved_phases": [h.get("phase_label") for h in hits],
                    "nearest_memory_phase": hits[0].get("phase_label") if hits else None,
                    "nearest_memory_previous_action": hits[0].get("previous_action") if hits else None,
                }
            # ── SW instrumentation: record the actual window content
            sw_log = None
            if ctx == "SW":
                sw_log = {
                    "sw_window_size": self.window_size,
                    "sw_window_mbps_oldest_to_newest": mbps_window,
                    "sw_window_avg_mbps": window_avg,
                    "sw_window_state_ids": [round(o.curr_ts, 3) for o in recent_obs],
                    "sw_window_phases": [],   # resolvable post-hoc by replaying ledger
                    "sw_window_previous_actions": fs.action_history[-self.window_size:],
                }

            self.ledger.write({
                "phase_type":"operational",
                "run_id":self.run_id, "scenario_id":self.scenario_id,
                "timestamp":time.time(), "cycle_id":self.cycle,
                "cycle_id":cycle_id,
                "window_id":wid, "snapshot_close_time":snap.close_time,
                "decision_age_s":round(decision_age, 2),
                "decision_stale":stale,
                "model_id":self.model_id, "strategy":self.strategy,
                "context":self.context, "window_size":self.window_size,
                # Disambiguation fields (NEW):
                "context_impl": ctx,
                "context_version": context_version,
                "strategy_label": strategy_label,
                "serialization": serialization,
                **so_fields,
                "memory_k": self.memory_k if ctx == "EM" else None,
                "switch_id":SWITCH_ID, "flow_id":fid,
                "five_tuple":list(fs.five_tuple),
                "scenario_phase":phase,
                "active_policy_before":pol_before,
                "telemetry_raw":{"amt_bytes":fs.curr.amt_bytes,
                    "prev_ts":fs.curr.prev_ts,"curr_ts":fs.curr.curr_ts,
                    "flow_duration_s":round(fs.curr.flow_duration_s,3)} if fs.curr else None,
                "features_current":{"mbps":round(fs.curr.throughput_bps/1e6,3) if fs.curr else None,
                    "avg_mbps":round(fs.avg_throughput/1e6,3),
                    "dur_s":round(fs.duration,2),"obs":len(fs.observations)},
                # Window content surfaced at top level for easy CSV extraction:
                "mbps_window_oldest_to_newest": mbps_window,
                "current_mbps": round(fs.curr.throughput_bps/1e6,3) if fs.curr else None,
                "thr_mbps_policy": thr_m_val,
                "thr_dur_s_policy": thr_d_val,
                # ── Canonical oracle provenance (Sec. 44.3). No policy
                # boolean is ever sent to the model; these exist only here.
                "policy_version": POLICY_VERSION,
                "ground_truth_source": "observed_telemetry",
                "expected_action": expected_action,
                "candidate_action_correct": candidate_correct,
                "decision_valid": valid,
                # A decision produced after the telemetry period is discarded
                # by the controller, so it cannot count as operational success
                # even when it is semantically right.
                "timely_decision": (not stale),
                "effective_correct": bool(candidate_correct and valid
                                          and not stale),
                "observed_avg_mbps": cur_avg_val,
                "observed_dur_s": dur_val,
                "observed_mbps": cur_mbps_val,
                "context_observation_count": len(_fctx["observations"]),
                "policy_consistent": policy_consistent,
                "error_subtype": error_subtype,
                "features_previous":{"mbps":round(fs.prev.throughput_bps/1e6,3)} if fs.prev else None,
                "feature_deltas":{"delta_mbps":round((fs.curr.throughput_bps-fs.prev.throughput_bps)/1e6,3)} if fs.curr and fs.prev else None,
                "prompt_text":user_prompt, "llm_raw_response":raw,
                "parsed_action":action, "parsed_confidence":conf,
                "parsed_justification":just,
                "validation_passed":valid, "validation_errors":verrs,
                "enforcement_attempted":ea, "enforcement_result":er,
                "enforcement_command":ecmd,
                "rule_before":rule_before, "rule_after":fs.rule_installed,
                "llm_latency_ms":round(llm_ms,1),
                "validation_latency_ms":round(vms,2),
                "enforcement_latency_ms":round(ems,1),
                "total_cycle_latency_ms":round(tcms,1),
                "ground_truth_action":gt, "is_correct":isc, "error_type":etype,
                "action_changed":action!=pol_before,
                "action_changes_total":fs.action_changes,
                "time_first_mark_s":round(fs.time_first_mark-fs.first_seen,2) if fs.time_first_mark else None,
                "window_arrivals":[{"flow":a.flow_id,"t":round(a.wall_time-self.start_time,3),
                    "dur":a.flow_duration_s,"mbps":round(a.throughput_bps/1e6,2)}
                    for a in arrivals],
                "em": em_log,
                "sw": sw_log,
            })
            # Decision-level stream, separate from the ledger: one line per
            # flow decision, with the oracle provenance and the System One
            # per-decision fields.
            self._write_decision_row({
                    "run_id": self.run_id, "cycle_id": cycle_id,
                    "decision_id": f"{cycle_id}__f{fid}",
                    "scenario": self.scenario_id, "phase": phase,
                    "model": self.model_id,
                    "backend": getattr(self, "backend_api", None),
                    "strategy_label": strategy_label_for_context,
                    "serialization": self.serialization,
                    "flow_id": fid,
                    "current_mbps": cur_mbps_val,
                    "current_avg_mbps": cur_avg_val,
                    "current_dur_s": dur_val,
                    "context_observation_count": len(_fctx["observations"]),
                    "expected_action": expected_action,
                    "candidate_action": action or None,
                    "candidate_action_correct": candidate_correct,
                    "decision_valid": valid,
                    "response_valid_json": response_valid_json,
                    "response_schema_valid": response_schema_valid,
                    "decision_schema_valid": decision_schema_valid,
                    "field_order_valid": field_order_valid,
                    "missing_decision": bool(dec.get("missing_decision")),
                    "truncated_output": cycle_truncated,
                    "backend_error": self._backend_result.error or None,
                    "traffic_regime": traffic_regime,
                    "flow_role": flow_role,
                    "fp_mark": etype == "fp_mark",
                    "fn": etype == "fn",
                    "timely_decision": (not stale),
                    "effective_correct": bool(candidate_correct and valid
                                              and not stale),
                    "error_type": etype,
                    "policy_version": POLICY_VERSION,
                    "ground_truth_source": "observed_telemetry",
                    **so_fields,
            })

            # ── EM: append the CURRENT state to memory AFTER this cycle's
            # prompt was already built. This guarantees the next cycle's
            # query sees this state, while the just-built prompt did not
            # see it (validation: never recover the current state).
            if ctx == "EM" and self.memory_store is not None:
                self.memory_store.append(
                    flow_id=fid,
                    timestamp=time.time(),
                    mbps=fs.curr.throughput_bps/1e6,
                    avg_mbps=fs.avg_throughput/1e6,
                    dur_s=fs.duration,
                    obs=len(fs.observations),
                    previous_action=action,
                    confidence=conf,
                    phase_label=phase,            # log-only
                    ground_truth_action=gt,       # log-only
                )

        t5_ns = time.perf_counter_ns()
        # Validation and enforcement interleave across flows, so the phases are
        # ACCUMULATED per decision rather than read off a single timestamp.
        cycle_total_ms = (t5_ns - t0_ns) / 1e6
        parse_validation_ms = self._val_ns / 1e6
        enforcement_ms = self._enf_ns / 1e6
        self.cycle_latencies.append(cycle_total_ms)
        # ONE record per cycle. Latency must never be aggregated over decision
        # rows, otherwise a two-flow cycle would count twice (Sec. 48.2).
        self._dump_raw(cycle_id, self._backend_result)
        self.cycle_records.append(self._base_cycle_record(
            cycle_id, wid, phase, active, self._backend_result,
            n_expected=len(cycle_context),
            n_valid=sum(1 for d in decisions
                        if str(d.get("action") or "").lower()
                        in ("allow", "mark")),
            timings={"context_build_ms": (t1_ns - t0_ns) / 1e6,
                     "backend_wall_ms": (t3_ns - t2_ns) / 1e6,
                     "parse_validation_ms": parse_validation_ms,
                     "enforcement_ms": enforcement_ms,
                     "n_decisions": len(decisions)},
            cycle_total_ms=cycle_total_ms))
        logger.info("Cycle %d: %d decisions in %.0fms", self.cycle, len(decisions), cycle_total_ms)

        # ── EM safety net: ensure every active flow contributes a memory
        # entry this cycle, even if the LLM omitted it from `decisions`.
        # Without this, gaps in memory could prevent retrieval next cycle.
        if self.context == "EM" and self.memory_store is not None:
            decided_fids = {d.get("flow_id") for d in decisions}
            for fid, fs in active.items():
                if fid in decided_fids: continue
                if not fs.curr: continue
                _mctx = noms_context.build_flow_context(
                    fid, fs.observations, strategy_label_for_context)
                _mcur = noms_context.current_observation(_mctx)
                gt_missing = reference_action(_mcur["avg_mbps"], _mcur["dur_s"])
                self.memory_store.append(
                    flow_id=fid,
                    timestamp=time.time(),
                    mbps=fs.curr.throughput_bps/1e6,
                    avg_mbps=fs.avg_throughput/1e6,
                    dur_s=fs.duration,
                    obs=len(fs.observations),
                    previous_action=fs.llm_action,   # last effective action
                    confidence=None,
                    phase_label=phase,
                    ground_truth_action=gt_missing,
                )

    def _write_decision_row(self, row):
        """Sec. 3: the ONLY way a decision row is produced.

        The canonical aggregator reads decisions.jsonl, so a failure that
        never reaches this file disappears from every denominator. Backend
        failure, timeout, empty response, invalid JSON, truncation, missing
        flow and schema violation all come through here.
        """
        try:
            self._decisions_fh.write(json.dumps(row) + "\n")
        except Exception as e:                               # noqa: BLE001
            logger.warning("decisions.jsonl write: %s", e)

    def _base_cycle_record(self, cycle_id, wid, phase, active, bres,
                           n_expected, n_valid, timings, cycle_total_ms):
        """Sec. 2: the ONE shape of a cycle record.

        The error path used to write a reduced record, so a truncated or
        unparseable cycle lost done_reason, the token counts and the payload
        hashes in cycles.jsonl — exactly the fields needed to explain it.
        """
        bm = bres.backend_metrics or {}
        rec = {
            "run_id": self.run_id, "cycle_id": cycle_id, "window_id": wid,
            "scenario": self.scenario_id, "phase": phase,
            "model": self.model_id,
            "backend": getattr(self, "backend_api", None),
            "serialization": self.serialization,
            "n_active_flows": len(active),
            "n_expected_decisions": n_expected,
            "n_valid_decisions": n_valid,
            "cycle_latency_ms": cycle_total_ms,
            "backend_latency_ms": bres.wall_ms,
            # Sec. 3: the deadline is defined ONLY by cycle latency.
            "deadline_miss": bool(cycle_total_ms > TEL_WINDOW_S * 1000),
            "http_status": bres.http_status,
            "model_reported": bres.model_reported,
            "usage_input_tokens": bres.usage_input_tokens,
            "usage_output_tokens": bres.usage_output_tokens,
            "backend_error": bres.error or None,
            "error_class": bres.error_class or None,
            "structural_failure": bres.structural_failure,
            "model_output_failure": bres.model_output_failure,
            "backend_unreachable": bres.backend_unreachable,
            "error_body": (bres.backend_metrics or {}).get("error_body"),
            "truncated_output": bool(bm.get("truncated_output")),
            "request_payload_sha256": bm.get("request_payload_sha256"),
            "response_payload_sha256": bm.get("response_payload_sha256"),
            "request_bytes": bm.get("request_bytes"),
            "response_bytes": bm.get("response_bytes"),
            "systemone_schema_valid": bm.get("systemone_schema_valid"),
            "n_questions": bm.get("n_questions"),
        }
        rec.update({k: v for k, v in bm.items() if k.startswith("ollama_")})
        rec.update(timings or {})
        return rec

    def _dump_raw(self, cycle_id, bres):
        """Write the exact HTTP exchange for one cycle (Sec. 1, 10).

        Three files, always, whether or not the response parsed:
          _request.json   the JSON actually POSTed
          _response.json  the complete JSON returned
          _content.txt    message.content handed to the parser, which may be
                          incomplete when the output was truncated
        Raw logging is never conditional on parsing having worked.
        """
        try:
            n = str(cycle_id).rsplit("__c", 1)[-1]
            for suffix, text in (
                    ("request.json", getattr(bres, "request_text", "")),
                    ("response.json", getattr(bres, "response_text", "")
                     or getattr(bres, "raw", "")),
                    ("content.txt", getattr(bres, "content_text", "")
                     or getattr(bres, "raw", ""))):
                with open(os.path.join(self.raw_dir, f"cycle_{n}_{suffix}"),
                          "w", encoding="utf-8") as f:
                    f.write(text or "")
        except Exception as e:                               # noqa: BLE001
            logger.warning("raw dump failed for %s: %s", cycle_id, e)

    def _log_empty(self, phase, prompt, llm_ms, ct0, wid):
        self.ledger.write({"phase_type":"operational",
            "run_id":self.run_id,"scenario_id":self.scenario_id,
            "timestamp":time.time(),"cycle_id":self.cycle,"window_id":wid,
            "model_id":self.model_id,"strategy":self.strategy,
            "context":self.context,"window_size":self.window_size,
            "scenario_phase":phase,
            "flow_id":None,"prompt_text":prompt,"llm_raw_response":"",
            "parsed_action":None,"validation_passed":False,
            "validation_errors":["empty_response"],
            "llm_latency_ms":round(llm_ms,1),
            "total_cycle_latency_ms":round((time.time()-ct0)*1000,1)})

    def _propagate_action(self, fid, action, rule_installed):
        """Propagate enforcement result from snapshot back to live flow state.
        The snapshot is a deep copy; we need to update the live Collector state."""
        with self.collector.lock:
            live = self.collector.flows.get(fid)
            if live:
                live.llm_action = action
                if rule_installed is not None:
                    live.rule_installed = rule_installed

    # --- Run ---
    def run(self):
        logger.info("Run=%s Scenario=%s Model=%s", self.run_id, self.scenario_id, self.model_id)
        if self.backend.needs_policy_ack:
            # Infrastructure failure is NOT experimental data: abort before
            # traffic rather than produce a long run of backend_failure rows.
            if not self.ollama.health():
                logger.error("Ollama preflight FAILED: endpoint unreachable "
                             "or model %s not available", self.model_id)
                raise SystemExit(2)
        else:
            pf = noms_backends.preflight_systemone(
                self.args.ollama_url, [self.model_id])
            if not pf["ok"]:
                logger.error("System One preflight FAILED: %s", pf["errors"])
                raise SystemExit(2)
            logger.info("System One preflight ok (Ollama %s)",
                        pf["ollama_version"])
        self.phase1_init_policy()
        try:
            self.phase2_run()
        except KeyboardInterrupt:
            logger.info("Interrupted.")
        finally:
            self._finalize()

    def _finalize(self):
        self.collector.stop(); self.ledger.close()
        try:
            self._decisions_fh.close()
        except Exception as e:                               # noqa: BLE001
            logger.warning("closing decisions.jsonl: %s", e)
        flows = self.collector.snapshot()
        # One row per CYCLE. Latency is aggregated from this file, never from
        # the decision rows (Sec. 48.2/48.3).
        with open(os.path.join(self.out, "cycles.jsonl"), "w") as _cf:
            for _rec in self.cycle_records:
                _cf.write(json.dumps(_rec) + "\n")
        Summarizer.generate(
            os.path.join(self.out,"ledger.jsonl"), flows, self.out,
            {"run_id":self.run_id,"scenario_id":self.scenario_id,
             "model_id":self.model_id,"strategy":self.strategy,
             "context":self.context,"window_size":self.window_size,
             "elephant_bps":ELEPHANT_BPS,"elephant_dur":ELEPHANT_DUR,
             "tel_window_s":TEL_WINDOW_S,"num_cycles":self.num_cycles,
             "windows_total":self.collector.window_id,
             "windows_produced":self.collector.windows_produced,
             "windows_processed":self.collector.windows_processed,
             "windows_dropped":self.collector.windows_dropped,
             "cycles_expired":getattr(self, 'cycles_expired', 0),
             # PROTOCOL AMENDMENT (pre-campaign, applied uniformly to every
             # model, strategy and configuration): a deadline miss does NOT
             # invalidate a run. If every expected cycle was collected and the
             # infrastructure behaved, the run is structurally valid; late
             # decisions are recorded as deadline misses and are already
             # excluded from enforcement by the staleness mechanism.
             # Sec. 3: the deadline is defined ONLY by cycle latency.
             # cycles_expired counts STALE snapshots, which is the separate
             # enforcement-suppression mechanism, and must never be reported
             # as a deadline miss or feed deadline_miss_rate.
             "deadline_miss_count":sum(
                 1 for c in self.cycle_records if c.get("deadline_miss")),
             "deadline_miss_rate":(
                 round(sum(1 for c in self.cycle_records
                           if c.get("deadline_miss")) / len(self.cycle_records), 6)
                 if self.cycle_records else 0.0),
             "overload_regime":bool(any(
                 c.get("deadline_miss") for c in self.cycle_records)),
             # legacy internal metric, kept for debugging only
             "cycles_expired_stale_snapshots":getattr(self, 'cycles_expired', 0),
             # Sec. 57: provenance and enforcement evidence
             "policy_version":POLICY_VERSION,
             "ground_truth_source":"observed_telemetry",
             "seed":getattr(self.args, 'seed', None),
             "n_cycles":len(self.cycle_records),
             "enforcement_attempted":self.enforcement_attempted,
             # distinct from the Summarizer's "rules_installed", which counts
             # rules still active at the END of the run
             "rules_install_success_count":self.rules_installed,
             "rules_removed":self.rules_removed,
             "enforcement_errors":self.enforcement_errors,
             "state_reset_attempted":self.state_reset_attempted,
             "state_reset_ok":self.state_reset_ok,
             "registers_reset_count":
                 self.reset_detail.get("registers_reset_count"),
             "table_reset_ok":self.reset_detail.get("table_reset_ok"),
             # A run with dropped snapshots, expired cycles or enforcement
             # errors is not evidence and must not enter the aggregate.
             "run_valid":bool(
                 self.run_valid
                 and self.state_reset_ok
                 and self.collector.windows_dropped == 0
                 and self.enforcement_errors == 0
                 and self.cycle >= self.num_cycles
                 # A run where the backend never returned a usable decision is
                 # an infrastructure failure, not a model result. Without this
                 # a total HTTP 400 run was reported as valid.
                 # NOT part of run_valid (Sec. 12): wrong action, invalid
                 # JSON, schema violation, missing decision, truncated output
                 # and deadline miss are EXPERIMENTAL RESULTS. run_valid says
                 # only that the experiment was executed correctly.
                 and not self.backend_unreachable),
             "truncated_cycles":self.truncated_cycles,
             "truncated_output_rate":(
                 round(self.truncated_cycles / len(self.cycle_records), 4)
                 if self.cycle_records else None),
             "backend_unreachable":self.backend_unreachable,
             "expected_cycles":self.num_cycles,
             "observed_cycles":self.cycle,
             "run_invalid_reason":(self.run_invalid_reason or ";".join(filter(None,[
                 "" if self.state_reset_ok else "state_reset_failed",
                 "" if self.collector.windows_dropped == 0 else
                     f"windows_dropped={self.collector.windows_dropped}",
                 "" if self.enforcement_errors == 0 else
                     f"enforcement_errors={self.enforcement_errors}",
                 "" if self.cycle >= self.num_cycles else
                     f"incomplete_cycles={self.cycle}/{self.num_cycles}",
                 "" if not self.backend_unreachable else
                     "backend_unreachable"])))},
            self.init_latency_ms, self.cycle_latencies,
            self.collector.arrivals)
        # Dump EM memory snapshot for offline inspection
        if self.memory_store is not None:
            mem_dump = []
            for fid, lst in self.memory_store._states.items():
                for s in lst:
                    mem_dump.append({k: v for k, v in s.items()})
            with open(os.path.join(self.out, "memory_dump.json"), "w") as f:
                json.dump(mem_dump, f, indent=2, default=str)
            logger.info("EM memory dumped: %d entries across %d flows",
                         len(mem_dump), len(self.memory_store._states))
        logger.info("Finalized -> %s/", self.out)

# ===================================================================
# CLI
# ===================================================================
def parse_args():
    p = argparse.ArgumentParser(description="Event-driven two-phase LLM P4 controller")
    p.add_argument("--iface", default="s1-eth3")
    p.add_argument("--switch-thrift", type=int, default=9090)
    p.add_argument("--switch-id", type=int, default=1)
    p.add_argument("--ollama-url", default="http://localhost:11434")
    p.add_argument("--model", default="qwen2.5:3b")
    # 512, not 256: measured output for the RF format with two concurrent
    # flows reaches 282 tokens (ministral-3:3b) and 267 (qwen3.5:4b), so 256
    # truncated valid responses mid-JSON. Truncation is an output-budget
    # failure, not a model result, and 512 is ~1.8x the largest measurement.
    # 2048 (Sec. 11). 256 truncated RF responses with two concurrent flows
    # (measured: 282 tokens for ministral-3:3b, 267 for qwen3.5:4b). 2048
    # leaves room for every model and serialization; truncation that still
    # happens is recorded as a model output failure, not a run failure.
    p.add_argument("--num-predict", type=int, default=2048)
    p.add_argument("--num-ctx", type=int, default=2048)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--elephant-bps", type=int, default=ELEPHANT_BPS)
    p.add_argument("--elephant-duration", type=float, default=ELEPHANT_DUR)
    p.add_argument("--tel-window", type=float, default=TEL_WINDOW_S,
                   help="Telemetry window in seconds (must match P4)")
    p.add_argument("--aggr-window", type=float, default=AGGR_WINDOW_S,
                   help="Aggregation window in seconds (default: 0.5)")
    p.add_argument("--num-cycles", type=int, default=10,
                   help="Max operational cycles (default: 10)")
    p.add_argument("--stabilization", type=int, default=5,
                   help="Seconds between phase 1 and phase 2")
    p.add_argument("--timeout", type=float, default=300,
                   help="Max seconds for phase 2 (default: 300)")
    p.add_argument("--operator-policy-file", default=None)
    p.add_argument("--strategy", default="S1", choices=["S1","S2"],
                   help="Prompt strategy: S1=action-first (baseline), S2=reason-first (CoT)")
    p.add_argument("--context", default="SO", choices=["SO","SW","EM"],
                   help="Context mode: SO=state-only, "
                        "SW=sliding-window (ordered sequence of last N obs), "
                        "EM=external-memory (top-k similar past states)")
    p.add_argument("--window-size", type=int, default=3,
                   help="Window size N for SW (typical: 3 or 5)")
    p.add_argument("--memory-k", type=int, default=3,
                   help="EM: number of similar past states to retrieve per flow (default: 3)")
    p.add_argument("--memory-max-size", type=int, default=1000,
                   help="EM: max number of states stored per flow before eviction (default: 1000)")
    p.add_argument("--run-id", default=None)
    p.add_argument("--scenario-id", default="default")
    p.add_argument("--scenario-phase-file", default=None)
    p.add_argument("--ground-truth-file", default=None)
    p.add_argument("--output-dir", default=None)
    return p.parse_args()

if __name__ == "__main__":
    Controller(parse_args()).run()
