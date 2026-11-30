"""Sections 45, 53 and 54: oracle leakage, context shape, boundary equality.

These inspect the FINAL payload that would be sent to Ollama, not intermediate
objects. They need no Mininet/BMv2/Ollama.
"""
import itertools, json, os, sys, types

HERE = os.path.dirname(os.path.abspath(__file__))
CTRL = os.path.join(HERE, "..", "controller")
sys.path.insert(0, CTRL)

# minimal scapy stub so llm_controller imports without the real dependency
if "scapy" not in sys.modules:
    sc = types.ModuleType("scapy"); al = types.ModuleType("scapy.all")
    class _P:
        fields_desc = []
        def __init__(self, *a, **k): pass
    for n in ("Packet", "Ether", "IP", "UDP"):
        setattr(al, n, type(n, (_P,), {}))
    for n in ("BitField", "ShortField", "IntField", "LongField", "ByteField",
              "XByteField", "IPField", "FieldLenField", "PacketListField",
              "StrLenField", "ConditionalField"):
        setattr(al, n, type(n, (), {"__init__": lambda self, *a, **k: None}))
    al.sniff = lambda *a, **k: None
    al.bind_layers = lambda *a, **k: None
    sys.modules["scapy"] = sc; sys.modules["scapy.all"] = al

from noms.policy import reference_action, MARK, ALLOW
from noms import context as noms_context
import llm_controller as L

FAIL = []
def check(c, label):
    if not c: FAIL.append(label)


class Obs:
    """Stand-in for FlowObs with only the fields the builders read."""
    def __init__(self, mbps, dur):
        self.throughput_bps = mbps * 1e6
        self.flow_duration_s = dur
        self.wall_time = 0.0
        self.amt_bytes = int(mbps * 1e6 * 10 / 8)


class FS:
    def __init__(self, obs):
        self.observations = obs
        self.five_tuple = ("10.0.1.1", 9001, "10.0.2.2", 5001, 17)
    @property
    def curr(self): return self.observations[-1] if self.observations else None
    @property
    def prev(self): return self.observations[-2] if len(self.observations) > 1 else None
    @property
    def duration(self): return self.curr.flow_duration_s if self.curr else 0.0
    @property
    def avg_throughput(self):
        return sum(o.throughput_bps for o in self.observations) / len(self.observations)


# ── Sec. 54: equality at either threshold must be allow, in every path ──
BOUNDARY = [(8.0, 15.0, ALLOW), (8.0, 16.0, ALLOW), (9.0, 15.0, ALLOW),
            (8.000001, 15.000001, MARK), (8.0, 100.0, ALLOW),
            (100.0, 15.0, ALLOW), (7.999999, 100.0, ALLOW),
            (100.0, 14.999999, ALLOW)]
for avg, dur, exp in BOUNDARY:
    check(reference_action(avg, dur) == exp, f"policy({avg},{dur})->{exp}")

# ── Sec. 53: the window never changes the oracle ──
hist_a = [Obs(3, 5), Obs(6, 10), Obs(9, 16)]
hist_b = [Obs(12, 20), Obs(10, 30), Obs(7, 40)]
for hist, note in ((hist_a, "rising"), (hist_b, "falling")):
    seen = set()
    for label in ("SO", "SW_N3", "SW_N5"):
        c = noms_context.build_flow_context(1, hist, label)
        cur = noms_context.current_observation(c)
        seen.add(reference_action(cur["avg_mbps"], cur["dur_s"]))
    check(len(seen) == 1, f"oracle identical across SO/N3/N5 ({note}): {seen}")

# ── Sec. 28B: context shape ──
five = [Obs(1, 10), Obs(2, 20), Obs(3, 30), Obs(4, 40), Obs(5, 50)]
for label, n in (("SO", 1), ("SW_N3", 3), ("SW_N5", 5)):
    c = noms_context.build_flow_context(1, five, label)
    o = c["observations"]
    check(len(o) == n, f"{label} length {len(o)} != {n}")
    check(o[-1]["mbps"] == 5.0, f"{label} last element is the current observation")
    check(o == sorted(o, key=lambda x: x["obs"]), f"{label} ordered oldest->newest")
# no padding during warm-up
two = [Obs(1, 10), Obs(2, 20)]
for label in ("SW_N3", "SW_N5"):
    c = noms_context.build_flow_context(1, two, label)
    check(len(c["observations"]) == 2, f"{label} warm-up must not pad")

# ── Sec. 45: no oracle alias in the FINAL serialized payload ──
policy = json.load(open(os.path.join(CTRL, "operator_policy.json")))
policy = policy["policies"][0] if "policies" in policy else policy
flows = {1: FS([Obs(0.5, 10), Obs(0.5, 20), Obs(15.0, 30),
                Obs(15.0, 40), Obs(15.0, 50)]),
         2: FS([Obs(0.7, 10), Obs(0.7, 20), Obs(0.7, 30)])}

BANNED = ["policy_rule_mark", "expected_action", "ground_truth", "should_mark",
          "policy_met", "oracle", "is_elephant", "phase_expected",
          "current_above_thr", "dur_above_thr", "above_thr_window",
          "window_sustained", "scenario", "phase", "strategy_label"]

payloads = {}
for ctx, ws, label in (("SO", 3, "SO"), ("SW", 3, "SW_N3"), ("SW", 5, "SW_N5")):
    for strat, ser in (("S1", "AF"), ("S2", "RF")):
        pb = L.PromptBuilder(L.ELEPHANT_BPS, L.ELEPHANT_DUR, policy,
                             strategy=strat, context=ctx, window_size=ws)
        user = pb.build_cycle(flows)
        full = pb.system_cycle + "\n" + user + "\n" + pb.build_initial()
        payloads[(label, ser)] = (pb.system_cycle, user)
        for bad in BANNED:
            check(bad not in user, f"{label}+{ser}: '{bad}' leaked into telemetry")
        # the shipped observation count must match the strategy
        tel = json.loads(user.split("Telemetry:\n")[1].split("\nReply JSON")[0])
        check(len(tel[0]["observations"]) == {"SO": 1, "SW_N3": 3, "SW_N5": 5}[label],
              f"{label}+{ser}: wrong observation count")
        check(all(set(o) == {"flow_id", "mbps", "avg_mbps", "dur_s", "obs"}
                  for f in tel for o in f["observations"]),
              f"{label}+{ser}: unexpected fields in payload")

# SO and SW must carry the same field set: only the count differs
def _tel(u):
    return json.loads(u.split("Telemetry:\n")[1].split("\nReply JSON")[0])
fs_so = set(_tel(payloads[("SO", "AF")][1])[0]["observations"][0])
fs_n5 = set(_tel(payloads[("SW_N5", "AF")][1])[0]["observations"][0])
check(fs_so == fs_n5, f"SO and SW_N5 field sets differ: {fs_so} vs {fs_n5}")

# ── Sec. 63: the prompt must be IDENTICAL across SO/N3/N5; only the
# observation count may differ.
for ser in ("AF", "RF"):
    sys_set = {payloads[(l, ser)][0] for l in ("SO", "SW_N3", "SW_N5")}
    check(len(sys_set) == 1, f"{ser}: system prompt differs across strategies")
    # user prompts differ only in the telemetry JSON
    shells = set()
    for l in ("SO", "SW_N3", "SW_N5"):
        u = payloads[(l, ser)][1]
        shells.add(u.split("Telemetry:\n")[0] + "||" + u.split("\nReply JSON")[1])
    check(len(shells) == 1, f"{ser}: cycle template differs across strategies")

# ── The PRODUCTION path, not just noms.parsing: the backend the controller
# actually calls must reject prose, fences and missing flow ids.
from noms.backends import OllamaChatBackend, SystemOneBackend
from noms.registry import spec as _spec

class _FakeClient:
    def __init__(self, reply): self.reply = reply
    def query(self, system, user): return self.reply, 1.0

_pb = L.PromptBuilder(L.ELEPHANT_BPS, L.ELEPHANT_DUR, policy,
                      strategy="S1", context="SO", window_size=3)
_ctx = noms_context.build_context(flows, "SO")
GOOD = ('{"decisions":[{"flow_id":1,"action":"mark","confidence":0.9,'
        '"justification":"x"},{"flow_id":2,"action":"allow","confidence":0.9,'
        '"justification":"y"}]}')
CASES = [
    (GOOD, True,  "well-formed accepted"),
    ('prefix ' + GOOD + ' suffix', False, "prose around JSON rejected"),
    ('```json\n' + GOOD + '\n```', False, "markdown fence rejected"),
    ('{"decisions":[{"flow_id":1,"action":"mark","confidence":0.9,'
     '"justification":"x"}]}', False, "missing flow id rejected"),
    ('{"decisions":42}', False, "decisions=42 rejected"),
    ('', False, "empty response rejected"),
]
for reply, want, label in CASES:
    b = OllamaChatBackend(_FakeClient(reply), _pb, "AF")
    try:
        r = b.decide(_ctx, metadata={"flows": flows})
    except Exception as e:
        FAIL.append(f"production parser raised on {label}: {type(e).__name__}")
        continue
    check(r.valid == want, f"production path: {label} (valid={r.valid})")

# decision models must route to /v1/systemone, chosen from the registry
check(_spec("tev1:4b").backend == "systemone", "tev1 registry backend")
check(_spec("nimble:9b").backend == "systemone", "nimble registry backend")
check(_spec("gemma3:4b").backend == "ollama_chat", "gemma registry backend")
_so = SystemOneBackend("http://localhost:11434", "tev1:4b")
check(_so.api == "/v1/systemone", "systemone api path")
check(_so.needs_policy_ack is False, "no phase-1 ack for decision models")
check(OllamaChatBackend(_FakeClient(""), _pb, "AF").needs_policy_ack is True,
      "phase-1 ack kept for generative models")

print(f"{'FAILED' if FAIL else 'PASSED'}: {len(FAIL)} failures "
      f"({len(payloads)} payloads inspected)")
for f in FAIL:
    print("   -", f)
sys.exit(1 if FAIL else 0)
